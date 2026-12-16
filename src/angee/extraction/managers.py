"""Authorized immutable retention and atomic lineage allocation."""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, models, transaction
from rebac import generic_target, system_context, to_subject_ref

from angee.base.managers import AngeeManager
from angee.base.models.append_only import AppendOnlyQuerySet
from angee.base.models.identity import public_id_of
from angee.base.models.rules import lock_binding_targets
from angee.base.permissions import actor_user_id
from angee.base.querysets import AngeeQuerySet
from angee.base.refs import RecordRef
from angee.base.serialization import canonical_json_sha256, strip_null_bytes
from angee.base.validators import validate
from angee.extraction.acquisition import ExtractionConfig, PageCarrier, PartCarrier, PreparedDocument, prepare_pages
from angee.extraction.contracts import (
    CurrentExtraction,
    DocumentPart,
    ExtractionDiagnostic,
    ExtractionPartKind,
    PipelineError,
    Result,
    Source,
)
from angee.extraction.enums import ExtractionErrorCode, ExtractionRole, ExtractionStatus
from angee.extraction.pointers import json_pointer_value, result_selectors
from angee.provenance.evidence import EvidenceReference, readable_records
from angee.storage.models import UploadState

if TYPE_CHECKING:
    from angee.extraction.models import Extraction


logger = logging.getLogger(__name__)


class StaleExtraction(ValidationError):
    """The requested revision is no longer the lineage head."""


class ExtractionSourceAmbiguity(ValidationError):
    """Several retained histories claim one target and extraction contract."""

    def __init__(self, candidates: tuple[str, ...] = ()) -> None:
        self.candidates = candidates
        super().__init__("More than one retained source matches the extraction contract.", code="source_ambiguity")


class EvidenceQuerySet[EvidenceT: models.Model](AppendOnlyQuerySet[EvidenceT], AngeeQuerySet[EvidenceT]):
    """Close generic insertion as well as edits and deletion."""

    def validate_insert(self) -> None:
        raise ValueError("Extraction evidence can only be inserted by its retention owner.")


EvidenceManager = AngeeManager.from_queryset(EvidenceQuerySet)


class ExtractionManager[ExtractionT: Extraction](EvidenceManager[ExtractionT]):
    """Retain evidence after actor, schema, source and identity validation."""

    def discard_exact(self, extraction_ids: Collection[int], *, actor: Any) -> int:
        """Discard complete managed lineages, retaining source files and all outside protection.

        The lineage lock serializes with revision allocation. Its entire current set
        of revisions must equal the caller's IDs; new or missing revisions refuse
        rather than silently widening a reset. Native collectors protect cited rows
        and roll back the head and all children if any outside reference survives.
        """
        return self._discard(extraction_ids, actor=actor)

    def discard_after(self, kept_id: int, extraction_ids: Collection[int], *, actor: Any) -> int:
        """Discard exactly the revisions newer than ``kept_id``, which becomes its lineage's head again.

        For a caller that must keep one revision, because a record still cites it,
        while it resets the readings made after it. ``kept_id``, every older revision
        and the lineage stay unchanged but for the head, so the next retention
        allocates the revision after ``kept_id``. The caller's IDs must equal the
        current newer revisions under the same lock and protection as
        :meth:`discard_exact`.
        """
        return self._discard(extraction_ids, actor=actor, kept_id=kept_id)

    def _discard(self, extraction_ids: Collection[int], *, actor: Any, kept_id: int | None = None) -> int:
        """Lock, verify and delete exactly ``extraction_ids``: whole lineages, or one lineage after ``kept_id``."""
        if actor is None:
            raise PermissionDenied("Discarding extraction evidence requires an explicit managing actor.")
        expected = frozenset(extraction_ids)
        lineage_model = self.model._meta.apps.get_model("extraction", "ExtractionLineage")
        with transaction.atomic(), system_context(reason="extraction.discard"):
            selected = self.filter(pk__in=expected) if kept_id is None else self.filter(pk=kept_id)
            lineage_ids = selected.order_by().values("lineage_id")
            lineages = list(lineage_model.objects.filter(pk__in=lineage_ids).order_by("pk").lock_if_supported())
            ids = [lineage.pk for lineage in lineages]
            revisions = self.filter(lineage_id__in=ids)
            kept = None
            if kept_id is not None:
                kept = self.filter(pk=kept_id, lineage_id__in=ids).first()
                if kept is None:
                    raise ValidationError("The kept extraction revision does not exist.")
                revisions = revisions.filter(revision__gt=kept.revision)
            discarded = list(revisions.order_by("pk").lock_if_supported())
            if {revision.pk for revision in discarded} != expected:
                raise ValidationError(
                    "Discard requires the complete unchanged extraction lineage." if kept is None
                    else "Discard requires every unchanged revision after the kept one."
                )
            for revision in discarded:
                revision.require_access("manage", actor)
            lineage_model.objects.filter(pk__in=ids).owner_update(head=kept)
            for name in ("ExtractionPart", "ExtractionPage", "ExtractionSource"):
                model = self.model._meta.apps.get_model("extraction", name)
                model.objects.filter(extraction_id__in=expected).owner_delete()
            self.filter(pk__in=expected).owner_delete()
            if kept is None:
                lineage_model.objects.filter(pk__in=ids).owner_delete()
        return len(expected)

    def prepare_pages(
        self,
        files: Sequence[Any],
        message_parts: Sequence[Any],
        *,
        profile: Any,
        config: ExtractionConfig,
        actor: Any,
        heartbeat: Any,
    ) -> PreparedDocument:
        """Acquire bounded carriers through the extraction domain owner."""
        return prepare_pages(files, message_parts, profile=profile, config=config, actor=actor, heartbeat=heartbeat)

    def authorized_document_sources(self, extraction: Any, *, actor: Any) -> tuple[Source, ...]:
        """Authorize retained inputs before disclosing their carriers to inference."""
        if actor is None or not (extraction).with_actor(actor).has_access("read"):
            raise PermissionDenied("Read access to retained evidence and its sources is required.")
        references = tuple(source.record_ref for source in extraction.sources.order_by("position"))
        readable_records(
            tuple(EvidenceReference(model=ref.model_label, id=ref.public_id) for ref in references),
            (actor,),
        )
        return extraction.document_sources()

    def retain_result(
        self,
        *,
        sources: Sequence[Source],
        result: Result,
        target: Any,
        actor: Any,
        profile: str,
        schema: dict[str, Any],
        request_key: str,
        profile_config: Mapping[str, Any] | None = None,
        pages: Sequence[PageCarrier] = (),
        part_carriers: Sequence[PartCarrier] = (),
        model: Any = None,
        recognition_model: Any = None,
        base: Any = None,
        anchor: ExtractionT | None = None,
        error_code: str | None = None,
        failure: PipelineError | None = None,
        diagnostics: Sequence[PipelineError] = (),
        identity_mapping: Mapping[str, str] | None = None,
        retired_identities: Mapping[str, str] | None = None,
    ) -> Any:
        """Allocate or reuse a complete immutable revision in one transaction.

        ``base`` pins the current head and supplies retained sources/pages.
        A source reread may supply an explicitly proven public ``anchor`` when
        historical target-level lookup is ambiguous. Anchor selection requires
        the profile's correspondence authority. Exact request retries return their revision even after head advances.
        """
        if target._meta.label not in {"storage.File", "messaging.Message"}:
            raise ValidationError("Extraction targets must be a file or message.")
        if error_code == "":
            raise ValidationError("An empty failure code is not an outcome.")
        profile_type = self.model.profile.field.resolve_class(profile)
        profile_type.require_retention(
            target, actor=actor, correspondence=bool(anchor or identity_mapping or retired_identities),
        )
        if actor is None or not (target).with_actor(actor).has_access("read"):
            raise PermissionDenied("Read access to retained evidence and its sources is required.")
        if not request_key:
            raise ValidationError("Retention requires a stable request key.")
        if anchor is not None:
            if base is not None:
                raise ValidationError("A source reread anchor cannot also pin retained inference sources.")
            self._readable_attempt(anchor, actor)
            anchor.require_target(target)
        if base is not None:
            if actor is None or not (base).with_actor(actor).has_access("read"):
                raise PermissionDenied("Read access to retained evidence and its sources is required.")
            base.require_target(target)
            retained_sources = base.document_sources()
            if sources and [(s.file, s.message_part, s.content_hash) for s in sources] != [
                (s.file, s.message_part, s.content_hash) for s in retained_sources
            ]:
                raise ValidationError("A retained base owns its source snapshot.")
            if pages:
                raise ValidationError("A retained base already owns its pages.")
            if canonical_json_sha256(
                [dict(asdict(part), metadata=part.metadata or {}) for part in result.parts]
            ) != canonical_json_sha256([asdict(part) for part in base.document_parts()]):
                raise ValidationError("Inference cannot replace retained evidence parts.")
            sources = retained_sources
        if not sources or [s.source_position for s in sources] != list(range(len(sources))):
            raise ValidationError("Evidence requires contiguous ordered sources.")
        for source in sources:
            if (source.file is None) == (source.message_part is None):
                raise ValidationError("A source requires exactly one file or message part.")
            if not (
                source.file is not None
                and target._meta.label == "storage.File"
                and source.file.pk == target.pk
                or source.file is not None
                and target._meta.label == "messaging.Message"
                and target.parts.model.system_queryset().filter(message_id=target.pk, file_id=source.file.pk).exists()
                or source.message_part is not None
                and target._meta.label == "messaging.Message"
                and source.message_part.message_id == target.pk
                # A file delivered by a message keeps that message's parts as context.
                or source.message_part is not None
                and target._meta.label == "storage.File"
                and source.message_part._meta.model.system_queryset()
                .filter(
                    message_id=source.message_part.message_id,
                    file_id=target.pk,
                )
                .exists()
            ):
                raise ValidationError("Every source must be the extraction target or belongs to the extraction target.")
        readable_records(tuple(source.evidence_reference for source in sources), (actor,))
        for source in sources:
            row = source.record
            digest = row.content_hash if source.file is not None else row.fragment.hash
            if base is None and source.content_hash != str(digest):
                raise ValidationError("The source content identity differs from its retained record.")
        for candidate in (model, recognition_model):
            if candidate is not None:
                if actor is None or not (candidate).with_actor(actor).has_access("read"):
                    raise PermissionDenied("Read access to retained evidence and its sources is required.")
        roles = set(result.used_model_roles)
        if not roles <= set(ExtractionRole):
            raise ValidationError("Extraction reported an unsupported model role.")
        if (ExtractionRole.MAPPING in roles and model is None) or (
            ExtractionRole.RECOGNITION in roles and recognition_model is None
        ):
            raise ValidationError("Extraction reported use of an unconfigured inference model.")
        if (
            profile_config is not None
            and "evidence_layout" in profile_config
            and profile_config["evidence_layout"] != profile_type.evidence_layout.model_dump()
        ):
            raise ValidationError("The selected profile owns its evidence layout.")
        config = profile_type.normalize_config(
            {key: value for key, value in (profile_config or {}).items() if key != "evidence_layout"}
        )
        config["evidence_layout"] = profile_type.evidence_layout.model_dump()
        schema_id = profile_type.check_schema(schema)
        if not isinstance(result.value, dict) or not isinstance(result.claims, dict):
            raise ValidationError("Extraction result and claims must be objects.")
        for part in result.parts:
            if not isinstance(part, DocumentPart) or not 0 <= part.source_position < len(sources):
                raise ValidationError("A part names an absent source.")
            if part.kind not in ExtractionPartKind.values:
                raise ValidationError("A part has an unsupported carrier kind.")
        for pointer, claims in result.claims.items():
            try:
                json_pointer_value(result.value, pointer)
            except KeyError, ValueError:
                raise ValidationError("A claim names an absent fact.") from None
            if not isinstance(claims, list) or any(
                not isinstance(c, dict)
                or type(c.get("part_position")) is not int
                or not 0 <= c["part_position"] < len(result.parts)
                for c in claims
            ):
                raise ValidationError("A claim names an absent evidence part.")
            for claim in claims:
                text = result.parts[claim["part_position"]].value
                if isinstance(text, str) and (
                    type(claim.get("start")) is not int
                    or type(claim.get("end")) is not int
                    or not 0 <= claim["start"] < claim["end"] <= len(text)
                ):
                    raise ValidationError("A text claim requires a valid retained span.")
        source_values = []
        for source in sources:
            target_ref = generic_target(source.record)
            source_values.append(
                {
                    "position": source.source_position,
                    "file_id": source.file.pk if source.file is not None else None,
                    "message_part_id": source.message_part.pk if source.message_part is not None else None,
                    "content_type_id": target_ref.content_type.pk,
                    "object_id": target_ref.object_id,
                    "content_hash": source.content_hash,
                    "mime_type": source.mime_type,
                }
            )
        reference = RecordRef.from_instance(target)
        source_identity = {
            "original_source": reference.public_id if reference.model_label == "storage.File" else None,
            "target": {
                "model_label": reference.model_label,
                "object_id": str(reference.object_id),
                "resource_type": reference.resource_type,
            },
        }
        schema_digest = canonical_json_sha256(schema)
        lineage_identity = self._retention_identity(
            source_identity, profile=profile, schema_digest=schema_digest, base=base or anchor,
        )
        metadata = dict(result.provider_metadata or {})
        if failure is not None:
            error_code = error_code or failure.code or "pipeline_failed"
        outcome: dict[str, Any] = {
            "claims": result.claims,
            "used_model_roles": list(result.used_model_roles),
            "unresolved_reasons": list(metadata.get("unresolved_reasons", ())),
            "document": metadata,
            "kind": ExtractionStatus.FAILED if error_code else ExtractionStatus.SUCCEEDED,
        }
        if error_code is not None:
            outcome["code"] = error_code
            outcome["stage"] = failure.stage if failure is not None else None
        reported = (*diagnostics, failure) if failure is not None else diagnostics
        retained_diagnostics = {
            ExtractionDiagnostic(stage=error.stage, code=error.diagnostic)
            for error in reported if error.diagnostic is not None
        }
        if retained_diagnostics:
            outcome["diagnostics"] = [
                item.model_dump(mode="json")
                for item in sorted(retained_diagnostics, key=lambda item: (item.stage, item.code))
            ]
        page_values = []
        file_model = self.model._meta.apps.get_model("storage.File")
        readable_files = file_model.objects.through_parent(actor=actor)
        for page in pages:
            carrier = None
            if page.image_file_id:
                carrier = readable_files.from_public_id(page.image_file_id)
                if carrier is None:
                    raise PermissionDenied("The raster carrier is absent or inaccessible.")
                if carrier.content_hash != page.image_digest:
                    raise ValidationError("The raster carrier content identity differs from its retained record.")
            page_values.append(
                {
                    "source_position": page.source_position,
                    "source_page": page.page_position,
                    "width": page.width,
                    "height": page.height,
                    "dpi": page.dpi,
                    "carrier_file_id": carrier.pk if carrier else None,
                }
            )
        part_values = [dict(asdict(part), metadata=part.metadata or {}) for part in result.parts]
        request = {
            "lineage": lineage_identity,
            "sources": source_values,
            "schema": schema,
            "profile": profile,
            "config": config,
            "result": result.value,
            "outcome": outcome,
            "pages": page_values,
            "parts": part_values,
            "base": base.pk if base else None,
            "mapping": dict(identity_mapping or {}),
            "retired": dict(retired_identities or {}),
            "model": model.pk if model else None,
            "recognition_model": recognition_model.pk if recognition_model else None,
        }
        try:
            request_digest = canonical_json_sha256(request)
        except TypeError, ValueError:
            raise ValidationError("Retained evidence must contain finite JSON values.") from None
        outcome["request_digest"] = request_digest
        reuse_key = canonical_json_sha256({"lineage": lineage_identity, "request": request_key})
        values = dict(
            **self.model.target_parent(target).lookups(self.model, "parent"),
            lineage_identity=lineage_identity,
            reuse_key=reuse_key,
            outcome=outcome,
            schema_id=schema_id,
            schema_digest=schema_digest,
            schema=schema,
            profile=profile,
            profile_config=config,
            result=result.value,
            file=target if target._meta.label == "storage.File" else None,
            message=target if target._meta.label == "messaging.Message" else None,
            model=model,
            recognition_model=recognition_model,
            created_by_id=actor_user_id(to_subject_ref(actor)),
        )
        return self._retain(
            values,
            source_values,
            page_values,
            part_values,
            base,
            identity_mapping,
            retired_identities,
            actor=actor,
            part_carriers=part_carriers,
        )

    def _retention_identity(
        self, source: Mapping[str, Any], *, profile: str, schema_digest: str, base: ExtractionT | None,
    ) -> str:
        """Keep a compatible legacy lineage, and otherwise pin new lineages to their contract."""
        pinned = canonical_json_sha256({"target": source["target"], "profile": profile, "schema": schema_digest})
        legacy = {
            canonical_json_sha256(source),
            canonical_json_sha256({**source, "original_source": None}),
        }
        if base is not None:
            identity = base.lineage.identity
            if identity not in legacy | {pinned} or base.schema_digest != schema_digest or str(base.profile) != profile:
                raise ValidationError("The retained inference base has a different evidence contract.")
            return identity
        matches = list(self.model._base_manager.filter(
            pk=models.F("lineage__head_id"), lineage__identity__in=sorted(legacy),
            profile=profile, schema_digest=schema_digest,
        ).values_list("lineage__identity", flat=True)[:2])
        if len(matches) > 1:
            raise ExtractionSourceAmbiguity()
        return matches[0] if matches else pinned

    def _retain(
        self,
        values: dict[str, Any],
        sources: list[dict[str, Any]],
        pages: list[dict[str, Any]],
        parts: list[dict[str, Any]],
        base: Any,
        mapping: Any,
        retirement: Any,
        *,
        actor: Any = None,
        part_carriers: Sequence[PartCarrier] = (),
    ) -> Any:
        """Prepare and verify part carriers, then allocate the revision; discard carriers a failure leaves.

        Carrier storage writes and verified reads run before the lineage
        transaction. A failed allocation offers each carrier this call created to
        :meth:`File.purge_if_unretained`, which keeps one anything else retains;
        a cleanup failure is logged and the allocation's error propagates.
        """
        envelope = [values[name] for name in ("schema", "result", "outcome", "profile_config", "schema_id")]
        envelope.extend((sources, pages, parts, mapping, retirement))
        if strip_null_bytes(envelope) != envelope:
            raise ValidationError("Retained evidence cannot contain null characters.")
        existing = self.model._base_manager.filter(reuse_key=values["reuse_key"]).first()
        if existing is not None:
            existing.require_request_digest(values["outcome"]["request_digest"])
            return existing
        created: list[Any] = []
        verified: list[tuple[Any, str]] = []
        try:
            if base is None:
                if part_carriers and len(part_carriers) != len(parts):
                    raise ValidationError("Each evidence part requires its matching carrier.")
                file_model = self.model._meta.apps.get_model("storage.File")
                first_file_id = next((source["file_id"] for source in sources if source["file_id"]), None)
                drive_id = (
                    str(file_model._base_manager.select_related("drive").get(pk=first_file_id).drive.sqid)
                    if first_file_id
                    else ""
                )
                for position, part in enumerate(parts):
                    carrier, acquired = (
                        (part_carriers[position], False)
                        if part_carriers
                        else PartCarrier.retain(DocumentPart(**part), actor=actor, drive_id=drive_id)
                    )
                    file = file_model._base_manager.get(sqid=carrier.file_id)
                    if acquired:
                        created.append(file)
                    recovered = carrier.read(file)
                    if dict(asdict(recovered), metadata=recovered.metadata or {}) != part:
                        raise ValidationError("The part carrier differs from the retained evidence.")
                    verified.append((file.pk, carrier.content_hash))
            return self._retain_prepared(values, sources, pages, parts, base, mapping, retirement, verified=verified)
        except Exception:
            with system_context(reason="discard unretained extraction carriers"):
                for file in created:
                    try:
                        file.purge_if_unretained()
                    except Exception:
                        # The allocation's own failure is the one to report.
                        logger.exception("extraction carrier %s was not discarded", file.pk)
            raise

    def _retain_prepared(
        self,
        values: dict[str, Any],
        sources: list[dict[str, Any]],
        pages: list[dict[str, Any]],
        parts: list[dict[str, Any]],
        base: Any,
        mapping: Any,
        retirement: Any,
        *,
        verified: Sequence[tuple[Any, str]],
    ) -> Any:
        """Allocate one revision under the lineage lock from carriers verified beforehand.

        Locks are taken in one order: the target, then the lineage row; then, for a revision
        without a base, its source and carrier ``storage.File`` rows together in
        one key-ordered read; then its source message parts. Under those locks the
        sources must still carry their retained digests and each verified carrier
        must still be the READY, untrashed bytes it read.
        """
        lineage_model = self.model._meta.apps.get_model("extraction.ExtractionLineage")
        target = values["file"] if values["file"] is not None else values["message"]
        with (
            transaction.atomic(),
            lock_binding_targets([target]) as locked,
            system_context(reason="retain authorized extraction snapshot"),
        ):
            parent = self.model.target_parent(locked[0])
            if any(values[name] != value for name, value in parent.lookups(self.model, "parent").items()):
                raise StaleExtraction("The extraction target changed authority during carrier preparation.")
            lineage = lineage_model.objects.filter(identity=values["lineage_identity"]).first()
            if lineage is None:
                try:
                    with transaction.atomic():
                        lineage = lineage_model(
                            identity=values["lineage_identity"],
                            **parent.lookups(lineage_model, "parent"),
                        )
                        lineage.retain()
                except IntegrityError:
                    lineage = lineage_model.objects.get(identity=values["lineage_identity"])
            lineage = lineage_model.objects.lock_if_supported().get(pk=lineage.pk)
            existing = self.model._base_manager.filter(reuse_key=values["reuse_key"]).first()
            if existing is not None:
                existing.require_request_digest(values["outcome"]["request_digest"])
                return existing
            files = self._lock_prepared_inputs(sources, verified) if base is None else {}
            previous = self._retained_head(lineage.head_id)
            if values["outcome"]["kind"] == ExtractionStatus.FAILED and (mapping or retirement):
                raise ValidationError("A retained source hold cannot remap or retire identities.")
            if base is not None and (previous is None or previous.pk != base.pk):
                raise StaleExtraction("The extraction base is no longer current.")
            if previous is not None and (
                str(previous.profile) != values["profile"] or previous.schema_digest != values["schema_digest"]
            ):
                raise StaleExtraction("The current evidence contract differs from the retained request.")
            authority = self._identity_authority(previous) if previous is not None else None
            base_parts = [] if base is None else list(
                base.parts.system_context(reason="retain authorized extraction snapshot")
                .select_related(*base.parts.model.carrier_identity_related).order_by("position")
            )
            document_map: list[dict[str, Any]] = []
            retired: list[dict[str, str]] = []
            mapped = False
            outcome = values["outcome"]
            if outcome["kind"] == ExtractionStatus.SUCCEEDED or values["result"]:
                try:
                    document_map, retired = self._document_mapping(
                        values["result"], values["profile_config"]["evidence_layout"], authority, mapping, retirement
                    )
                    mapped = True
                except ValidationError:
                    if previous is None or mapping or retirement:
                        raise
                    outcome.update(
                        kind=ExtractionStatus.FAILED,
                        code=ExtractionErrorCode.IDENTITY_CORRESPONDENCE_REQUIRED,
                        stage="correspondence",
                    )
            if mapped and authority is not None:
                if base is None:
                    if not authority.fresh_authority_matches(
                        values["result"], outcome["claims"], document_map, retirement or {},
                    ):
                        mapped = False
                        outcome.update(
                            kind=ExtractionStatus.FAILED,
                            code=ExtractionErrorCode.SOURCE_AUTHORITY_CONFLICT,
                            stage="correspondence",
                        )
                elif outcome["kind"] == ExtractionStatus.SUCCEEDED:
                    self._preserve_authority(values, parts, authority, base_parts, document_map, retirement)
                else:
                    # An unsuccessful inference may have reused its base's candidate values.
                    mapped = False
            if authority is not None and not mapped:
                document_map, retired = authority.document_map, authority.retired_identities
                outcome["identity_correspondence"] = {
                    "last_known_revision": authority.revision,
                    "expected_base_id": public_id_of(authority),
                }
            if values["outcome"]["kind"] == ExtractionStatus.SUCCEEDED:
                try:
                    validate(values["schema"], values["result"])
                except ValidationError:
                    raise ValidationError("Extraction output does not match its retained schema.") from None
            if base is not None:
                if len(base_parts) != len(parts):
                    raise ValidationError("The retained base has different evidence parts.")
                for part, retained in zip(parts, base_parts, strict=True):
                    part["carrier_file_id"] = retained.carrier_file_id
                    part["carrier_digest"] = retained.carrier_digest
            else:
                for part, (file_pk, digest) in zip(parts, verified, strict=True):
                    carrier = files.get(file_pk)
                    if (
                        carrier is None
                        or carrier.content_hash != digest
                        or carrier.is_trashed
                        or carrier.upload_state != UploadState.READY
                    ):
                        raise ValidationError("The prepared part carrier changed before retention.")
                    part["carrier_file_id"] = file_pk
                    part["carrier_digest"] = digest
            values["lineage"] = lineage
            values.pop("lineage_identity", None)
            extraction = self.model(
                revision=previous.revision + 1 if previous else 1,
                document_map=document_map,
                retired_identities=retired,
                **values,
            )
            extraction.retain()
            self._retain_children(extraction, sources, pages, parts, base)
            lineage.advance_head(extraction)
            return extraction

    def _lock_prepared_inputs(
        self,
        sources: Sequence[Mapping[str, Any]],
        verified: Sequence[tuple[Any, str]],
    ) -> dict[Any, Any]:
        """Lock the source and carrier files in one key-ordered read, then the source message parts.

        Require each source to still carry the digest its carriers were prepared
        from, and return the locked files by key for the carrier recheck.
        """
        file_model: Any = self.model._meta.apps.get_model("storage.File")
        part_model: Any = (
            self.model._meta.apps.get_model("extraction.ExtractionSource")._meta.get_field("message_part").related_model
        )
        file_digests = {
            source["file_id"]: source["content_hash"] for source in sources if source["file_id"] is not None
        }
        part_digests = {
            source["message_part_id"]: source["content_hash"]
            for source in sources
            if source["message_part_id"] is not None
        }
        files = (
            file_model.system_queryset()
            .lock_if_supported(no_key=True)
            .order_by("pk")
            .in_bulk([*file_digests, *(pk for pk, _digest in verified)])
        )
        parts = part_model._base_manager.select_for_update().order_by("pk").in_bulk(list(part_digests))
        for pk, digest in file_digests.items():
            if pk not in files or str(files[pk].content_hash) != digest:
                raise ValidationError("The source changed during carrier preparation.")
        for pk, digest in part_digests.items():
            fragment = parts[pk].fragment if pk in parts else None
            if fragment is None or str(fragment.hash) != digest:
                raise ValidationError("The source changed during carrier preparation.")
        return files

    @staticmethod
    def _preserve_authority(
        values: dict[str, Any],
        parts: list[dict[str, Any]],
        authority: Any,
        base_parts: Sequence[Any],
        document_map: list[dict[str, Any]],
        retirement: Mapping[str, str] | None,
    ) -> None:
        """Compose fact authority with validated identities and unchanged carriers."""
        retained_parts = tuple(DocumentPart(**part) for part in parts)
        positions = authority.authority_carrier_positions(base_parts)
        mapping = {
            ref["selector"]: ref["identity"] for document in document_map for ref in (document, *document["lines"])
        }
        outcome = values["outcome"]
        result = authority.preserve_authority(
            Result(values["result"], retained_parts, outcome["claims"], provider_metadata=outcome["document"]),
            identity_mapping=mapping,
            retired_identities=retirement,
            claim_part_positions=positions,
        )
        values["result"] = result.value
        outcome.update(
            claims=result.claims,
            document=result.provider_metadata,
            unresolved_reasons=list((result.provider_metadata or {}).get("unresolved_reasons", ())),
        )

    def _retain_children(
        self,
        extraction: Any,
        sources: list[dict[str, Any]],
        pages: list[dict[str, Any]],
        parts: list[dict[str, Any]],
        base: Any,
    ) -> None:
        registry = self.model._meta.apps
        source_model = registry.get_model("extraction.ExtractionSource")
        parent = generic_target(extraction.parent)
        retained = source_model._base_manager.owner_bulk_create(
            [
                source_model(extraction=extraction, **parent.lookups(source_model, "parent"), **value)
                for value in sources
            ]
        )
        by_position = {row.position: row for row in retained}
        if base is not None:
            base_pages = base.pages.system_context(reason="retain authorized extraction snapshot")
            pages = [
                {
                    "source_position": row.source.position,
                    "source_page": row.source_page,
                    "width": row.width,
                    "height": row.height,
                    "dpi": row.dpi,
                    "duration_ms": row.duration_ms,
                    "provider_metadata": row.provider_metadata,
                    "carrier_file_id": row.carrier_file_id,
                }
                for row in base_pages.select_related("source").order_by("position")
            ]
        for name, rows in (("ExtractionPage", pages), ("ExtractionPart", parts)):
            child_model = registry.get_model("extraction", name)
            children = []
            for position, raw in enumerate(rows):
                values = dict(raw)
                source_position = values.pop("source_position")
                if source_position not in by_position:
                    raise ValidationError("A page or part names an absent source.")
                if name == "ExtractionPart":
                    values["metadata"] = values["metadata"] or {}
                    values.pop("value")
                children.append(
                    child_model(
                        extraction=extraction,
                        source=by_position[source_position],
                        position=position,
                        **parent.lookups(child_model, "parent"),
                        **values,
                    )
                )
            child_model._base_manager.owner_bulk_create(children)

    @staticmethod
    def _document_mapping(
        result: Any, layout: Any, original: Any, identity_mapping: Any, retired_identities: Any
    ) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        requested = result_selectors(result, layout)
        previous = original.document_refs if original else ()
        mapping = dict(identity_mapping or {})
        retirement = dict(retired_identities or {})
        if previous and not mapping:
            mapping = original.implicit_identity_correspondence(result, layout=layout) or {}
        old = {ref.identity: ref for ref in previous}
        old_lines = {line.identity for ref in previous for line in ref.lines}
        selectors = {selector for document, lines in requested for selector in (document, *lines)}
        if set(mapping) - selectors:
            raise ValidationError("Identity mapping names an absent selector.")
        carried: set[str] = set()
        rows = []
        for selector, lines in requested:
            identity = mapping.get(selector, "new" if not previous else None)
            if identity == "new":
                identity = uuid4().hex
            elif not isinstance(identity, str) or identity not in old:
                raise ValidationError("Document correspondence requires an existing identity or new.")
            if identity in carried or identity in old_lines:
                raise ValidationError("Document identity is duplicated or has another kind.")
            carried.add(identity)
            prior_lines = {line.identity for line in old[identity].lines} if identity in old else set()
            line_rows = []
            for line in lines:
                line_id = mapping.get(line, "new" if not previous else None)
                if line_id == "new":
                    line_id = uuid4().hex
                elif not isinstance(line_id, str) or line_id not in prior_lines:
                    raise ValidationError("Line correspondence must name an identity in its document or new.")
                if line_id in carried or line_id in old:
                    raise ValidationError("Line identity is duplicated or has another kind.")
                carried.add(line_id)
                line_rows.append({"identity": line_id, "selector": line})
            rows.append({"identity": identity, "selector": selector, "lines": line_rows})
        absent = (set(old) | old_lines) - carried
        if set(retirement) != absent or any(
            not isinstance(reason, str) or not reason.strip() for reason in retirement.values()
        ):
            raise ValidationError("Retired identities require explicit retained reasons.")
        retired = list(original.retired_identities) if original else []
        retired.extend(
            {"identity": identity, "kind": "document" if identity in old else "line", "reason": retirement[identity]}
            for identity in sorted(absent)
        )
        return rows, retired

    def current_for(
        self, target: Any, *, profile: str, schema: dict[str, Any], actor: Any,
    ) -> CurrentExtraction[ExtractionT] | None:
        """Read the current attempt of one profile/schema on an authorized file or message."""
        if actor is None or not target.with_actor(actor).has_access("read"):
            raise PermissionDenied("Read access to the extraction target is required.")
        if target._meta.label not in {"storage.File", "messaging.Message"}:
            raise ValidationError("Extraction targets must be a file or message.")
        relation = "file" if target._meta.label == "storage.File" else "message"
        rows = self.model._base_manager.filter(
            pk=models.F("lineage__head_id"), profile=profile, schema_digest=canonical_json_sha256(schema),
            **{relation: target},
        )
        try:
            head = rows.get()
        except self.model.DoesNotExist:
            return None
        except self.model.MultipleObjectsReturned:
            candidates = tuple(public_id_of(self._readable_attempt(row, actor)) for row in rows.order_by("pk"))
            raise ExtractionSourceAmbiguity(candidates) from None
        return self.current_for_attempt(head, profile=profile, schema=schema, actor=actor)

    def current_for_attempt(
        self, anchor: ExtractionT, *, profile: str, schema: dict[str, Any], actor: Any,
    ) -> CurrentExtraction[ExtractionT]:
        """Read the pinned current attempt from its immutable public anchor."""
        result = self._current_for_attempts((anchor.pk,), profile=profile, schema=schema, actor=actor)[anchor.pk]
        if isinstance(result, (PermissionDenied, ValidationError)):
            raise result
        return result

    def current_for_attempts(
        self, attempt_ids: Iterable[int], *, profile: str, schema: dict[str, Any], actor: Any,
    ) -> dict[int, CurrentExtraction[ExtractionT]]:
        """Read a page's pinned evidence, keyed by integer database primary keys.

        Strings (including public IDs), booleans and other non-integers raise
        ValidationError. Uses three actor-scoped evidence queries and one
        identity-integrity query, independent of page size or revision count.
        Missing/unreadable attempts and attempts whose current
        view fails contract or authority validation are omitted, just as a
        caller of :meth:`current_for_attempt` would discard PermissionDenied or
        ValidationError. No older readable head or anchor is substituted. The
        returned rows belong to this reader; nothing is cached on input rows.
        """
        attempt_ids = tuple(attempt_ids)
        if any(type(key) is not int for key in attempt_ids):
            raise ValidationError("Attempt IDs must be integer database primary keys.")
        return {
            key: value
            for key, value in self._current_for_attempts(
                attempt_ids, profile=profile, schema=schema, actor=actor,
            ).items()
            if isinstance(value, CurrentExtraction)
        }

    @contextmanager
    def lock_current_for_attempt(
        self, anchor: ExtractionT, *, profile: str, schema: dict[str, Any], actor: Any,
    ) -> Iterator[CurrentExtraction[ExtractionT]]:
        """Yield the readable current attempt, preventing replacement until transaction exit.

        Take this lock before source File or Part locks, as retention does. A
        caller's enclosing transaction keeps the lock after the context exits.
        """
        with transaction.atomic():
            self._readable_attempt(anchor, actor)
            with system_context(reason="lock extraction lineage"):
                lineage = self.model._meta.apps.get_model("extraction.ExtractionLineage")
                lineage.objects.lock_if_supported().get(pk=anchor.lineage_id)
            # Resolve the head after acquiring the lock: retention may have
            # advanced it while this statement was waiting. Reads stay scoped.
            yield self.current_for_attempt(anchor, profile=profile, schema=schema, actor=actor)

    def _current_for_attempts(
        self, attempt_ids: Iterable[Any], *, profile: str, schema: dict[str, Any], actor: Any,
    ) -> dict[Any, CurrentExtraction[ExtractionT] | PermissionDenied | ValidationError]:
        answers: dict[Any, CurrentExtraction[ExtractionT] | PermissionDenied | ValidationError] = {
            key: PermissionDenied("Read access to retained evidence and its target is required.")
            for key in attempt_ids
        }
        if actor is None or not answers:
            return answers
        digest = canonical_json_sha256(schema)
        readable = self.get_queryset().with_actor(actor)
        # The lineage owner validates the head's contract before checking its
        # readability. Project only those structural facts, never its evidence.
        anchors = list(readable.filter(pk__in=answers).annotate(
            _current_head_id=models.F("lineage__head_id"),
            _current_head_lineage_id=models.F("lineage__head__lineage_id"),
            _current_head_profile=models.F("lineage__head__profile"),
            _current_head_schema_digest=models.F("lineage__head__schema_digest"),
        ))
        heads = {
            row.pk: row
            for row in readable.filter(pk__in={row._current_head_id for row in anchors}).annotate(
                # Choose the actual first revision, then authorize that exact
                # row below. Taking the first *readable* revision could replace
                # an unreadable anchor and silently change the pinned history.
                _contract_anchor_revision=models.Min(
                    "lineage__revisions__revision",
                    filter=models.Q(
                        lineage__revisions__profile=models.F("profile"),
                        lineage__revisions__schema_digest=models.F("schema_digest"),
                    ),
                ),
            )
        }
        required = models.Q(pk__in=[])
        authority_required = models.Q(pk__in=[])
        for head in heads.values():
            revisions = [head._contract_anchor_revision]
            if correspondence := head.outcome.get("identity_correspondence"):
                revision = correspondence.get("last_known_revision")
                revisions.append(revision)
                authority_required |= models.Q(lineage_id=head.lineage_id, revision=revision)
            required |= models.Q(lineage_id=head.lineage_id, revision__in=revisions)
        retained = {
            (row.lineage_id, row.revision): row
            for row in readable.filter(required, profile=profile, schema_digest=digest)
        }
        # Match _identity_authority's validation-before-read order, including
        # invalid hidden revisions. These structural rows are never returned;
        # only the independently actor-scoped retained rows can supply evidence.
        authorities = {
            (row.lineage_id, row.revision): row
            for row in self.model._base_manager.filter(
                authority_required, profile=profile, schema_digest=digest,
            ).only("lineage_id", "revision", "document_map", "outcome")
        }
        for anchor in anchors:
            try:
                if str(anchor.profile) != profile or anchor.schema_digest != digest:
                    raise ValidationError("The extraction anchor has a different evidence contract.")
                self._require_head_contract(
                    cast(ExtractionT, anchor),
                    lineage_id=anchor._current_head_lineage_id,
                    profile=anchor._current_head_profile,
                    schema_digest=anchor._current_head_schema_digest,
                )
                current = heads.get(anchor._current_head_id)
                if current is None:
                    raise PermissionDenied("Read access to retained evidence and its target is required.")
                head_attempt = cast(ExtractionT, current)
                first = retained.get((current.lineage_id, current._contract_anchor_revision))
                if first is None:
                    raise PermissionDenied("Read access to the retained evidence anchor is required.")
                authority = self._identity_authority(head_attempt, revisions=authorities)
                if authority is not None and authority.pk != head_attempt.pk:
                    authority = retained.get((authority.lineage_id, authority.revision))
                    if authority is None:
                        raise PermissionDenied("Read access to the retained identity authority is required.")
                answers[anchor.pk] = CurrentExtraction(
                    anchor=first,
                    attempt=head_attempt,
                    current_documents=head_attempt.current_document_refs,
                    identity_authority=authority,
                )
            except (PermissionDenied, ValidationError) as error:
                answers[anchor.pk] = error
        return answers

    def current_revision_expression(self, relation: str) -> models.Subquery:
        """The current revision of a public retained Extraction relation, for input freshness SQL."""
        return models.Subquery(
            self.model._base_manager.filter(
                pk=models.OuterRef(relation),
                lineage__head__profile=models.F("profile"),
                lineage__head__schema_digest=models.F("schema_digest"),
            ).values("lineage__head__revision")[:1],
        )

    @staticmethod
    def _readable_attempt(attempt: ExtractionT, actor: Any) -> ExtractionT:
        bound = attempt.with_actor(actor) if actor is not None else None
        if bound is None or not bound.has_access('read'):
            raise PermissionDenied("Read access to retained evidence and its target is required.")
        return bound

    def inference_current_head(self, base: ExtractionT, *, actor: Any) -> ExtractionT:
        """Return this lineage's current actor-readable evidence with exactly the base contract."""
        self._readable_attempt(base, actor)
        return self._readable_attempt(self._lineage_head(base), actor)

    @staticmethod
    def _require_head_contract(
        base: ExtractionT, *, lineage_id: Any, profile: Any, schema_digest: str | None,
    ) -> None:
        """Validate structural facts before authorizing access to the head's evidence."""
        if (
            lineage_id != base.lineage_id
            or schema_digest != base.schema_digest or str(profile) != str(base.profile)
        ):
            raise ValidationError("The current evidence contract differs from the base.")

    def _lineage_head(self, base: ExtractionT) -> ExtractionT:
        with system_context(reason="resolve extraction lineage head"):
            lineage = self.model._meta.apps.get_model("extraction.ExtractionLineage").objects
            head = self._retained_head(lineage.get(pk=base.lineage_id).head_id)
        if head is None:
            raise ValidationError("The current evidence contract differs from the base.")
        self._require_head_contract(
            base, lineage_id=head.lineage_id, profile=head.profile, schema_digest=head.schema_digest,
        )
        return head

    def _retained_head(self, head_id: Any) -> ExtractionT | None:
        """Resolve the retained FK through this manager's composed model."""
        return self.model._base_manager.get(pk=head_id) if head_id is not None else None

    def reused_inference(
        self, base: ExtractionT, request_key: str, *, actor: Any, correspondence: bool = False,
    ) -> ExtractionT | None:
        """Find an exact retained attempt, checking the profile's admission before replay."""
        profile_type = self.model.profile.field.resolve_class(str(base.profile))
        profile_type.require_retention(base.target, actor=actor, correspondence=correspondence)
        self._readable_attempt(base, actor)
        reuse_key = canonical_json_sha256({"lineage": base.lineage.identity, "request": request_key})
        with system_context(reason="resolve retained extraction retry"):
            row = self.model._base_manager.filter(reuse_key=reuse_key, lineage_id=base.lineage_id).first()
        if row is not None and (
            not row.with_actor(actor).has_access("read") or row.schema_digest != base.schema_digest
            or str(row.profile) != str(base.profile)
        ):
            raise PermissionDenied("Read access to retained evidence and its sources is required.")
        return row

    def _identity_authority(
        self, attempt: ExtractionT, *, revisions: Mapping[tuple[Any, int], ExtractionT] | None = None,
    ) -> ExtractionT | None:
        """Resolve the retained attempt whose values own these document identities."""
        if not attempt.document_map:
            return None
        correspondence = attempt.outcome.get("identity_correspondence")
        if not correspondence:
            return attempt
        if revisions is None:
            authority = self.model._base_manager.filter(
                lineage_id=attempt.lineage_id,
                revision=correspondence.get("last_known_revision"),
                profile=attempt.profile,
                schema_digest=attempt.schema_digest,
            ).first()
        else:
            authority = revisions.get((attempt.lineage_id, correspondence.get("last_known_revision")))
        if (
            authority is None or authority.document_map != attempt.document_map
            or public_id_of(authority) != correspondence.get("expected_base_id")
            or authority.outcome.get("identity_correspondence")
        ):
            raise ValidationError("The retained identity authority is unavailable.")
        return authority

    def inference_authority_base(self, base: ExtractionT, *, actor: Any) -> ExtractionT:
        """Resolve the readable attempt whose retained facts may carry into inference."""
        self._readable_attempt(base, actor)
        return self._readable_attempt(self._identity_authority(base) or base, actor)

    def inference_candidate_selectors(self, base: Any) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """Expose selectors of a retained correspondence candidate."""
        if not base.awaiting_correspondence:
            raise ValidationError("The evidence is not awaiting correspondence.")
        return result_selectors(base.result, base.profile_config["evidence_layout"])
