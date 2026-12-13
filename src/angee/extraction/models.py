"""Immutable evidence and identity-to-value access owned by extraction rows."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import replace
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models
from rebac import GenericTarget, generic_target

from angee.base.fields.implementation import ImplClassField
from angee.base.fields.state import StateField
from angee.base.models.append_only import AppendOnlyModel
from angee.base.models.audit import AuditMixin
from angee.base.models.base import AngeeDataModel, AngeeModel
from angee.base.models.derived import DerivedFrom
from angee.base.models.parent_access import ParentAccessMixin
from angee.base.refs import RecordRef
from angee.base.serialization import canonical_json
from angee.extraction.contracts import (
    DocumentPart,
    DocumentRef,
    ExtractionDiagnostic,
    ExtractionPartKind,
    LineRef,
    Result,
    Source,
    SourceRef,
    outcome_adapter,
)
from angee.extraction.enums import ExtractionErrorCode, ExtractionRole, ExtractionSourceKind, ExtractionStatus
from angee.extraction.inference import RETAINED_AUTHORITY_COMPLETION_REVIEW
from angee.extraction.managers import EvidenceManager, ExtractionManager
from angee.extraction.pointers import (
    JSON_POINTER_MISSING,
    json_pointer_value,
    json_pointer_value_or_missing,
    materialize_missing_json_pointer_path,
    result_selectors,
    set_json_pointer,
)
from angee.extraction.profiles import ExtractionProfile
from angee.provenance.evidence import FactAuthority

if TYPE_CHECKING:
    from angee.base.models.rules import PersistenceRulesMixin
    from angee.messaging.models import Message
    from angee.storage.models import File

    class _EvidenceBase(AppendOnlyModel, PersistenceRulesMixin): ...
else:
    _EvidenceBase = AppendOnlyModel


class RetainedEvidence(_EvidenceBase):
    """Let the retention owner admit inserts while generic insertion stays closed."""

    class Meta:
        abstract = True

    @classmethod
    def validate_persistence_operation(cls, operation: str, reason: str | None) -> None:
        """The complete-lineage owner may remove evidence, never rewrite its values."""
        if operation == "delete" and reason == "extraction.discard":
            return
        super().validate_persistence_operation(operation, reason)

    def retain(self) -> None:
        """Insert an owner-validated new evidence row, never update a retained row."""
        self._owner_insert()


class ExtractionLineage(RetainedEvidence, AngeeModel, concrete=True):
    """Private row locked while allocating a revision and advancing its head."""

    parent_content_type: models.ForeignKey[ContentType | None] = models.ForeignKey(
        ContentType,
        null=True,
        blank=True,
        default=None,
        db_default=None,
        on_delete=models.PROTECT,
        related_name="+",
        editable=False,
    )
    parent_object_id = models.PositiveBigIntegerField(
        null=True,
        blank=True,
        default=None,
        db_default=None,
        editable=False,
    )
    parent = GenericForeignKey("parent_content_type", "parent_object_id")
    """Canonical authority copied by the retention owner from the extraction target."""

    identity = models.CharField(max_length=64, unique=True, editable=False)
    head = models.ForeignKey("extraction.Extraction", null=True, on_delete=models.PROTECT, related_name="+")
    objects = EvidenceManager()

    class Meta:
        abstract = True
        indexes = (models.Index(fields=("parent_content_type", "parent_object_id")),)

    def advance_head(self, extraction: Any) -> None:
        """Advance under the retention transaction after checking the lineage."""
        if extraction.lineage_id != self.pk:
            raise ValueError("The head must belong to this lineage.")
        type(self).objects.filter(pk=self.pk).owner_update(head=extraction)
        self.head = extraction


class Extraction(ParentAccessMixin, RetainedEvidence, AuditMixin, AngeeDataModel, concrete=True):
    """One immutable schema candidate and the evidence supporting its facts."""

    @classmethod
    def parent_copy_source(cls) -> str:
        """Retention copies target_parent from the protected file or message target."""

        return "target"

    parent_content_type: models.ForeignKey[ContentType | None] = models.ForeignKey(
        ContentType,
        null=True,
        blank=True,
        default=None,
        db_default=None,
        on_delete=models.PROTECT,
        related_name="+",
        editable=False,
    )
    parent_object_id = models.PositiveBigIntegerField(
        null=True,
        blank=True,
        default=None,
        db_default=None,
        editable=False,
    )
    parent = GenericForeignKey("parent_content_type", "parent_object_id")
    """Canonical authority copied by the retention owner from the extraction target."""

    system_written = ('create', 'update', 'delete')
    system_write_reasons = (
        "retain authorized extraction snapshot",
        "discard unretained extraction carriers",
    )

    sqid_prefix = "ext_"
    rebac_grantable = {}
    revision = models.PositiveIntegerField(default=1, editable=False)
    lineage = models.ForeignKey("extraction.ExtractionLineage", on_delete=models.PROTECT, related_name="revisions")
    reuse_key = models.CharField(max_length=64, unique=True, editable=False)
    outcome = models.JSONField(editable=False)
    schema_id = models.CharField(max_length=255, editable=False)
    schema_digest = models.CharField(max_length=64, editable=False)
    schema = models.JSONField(editable=False)
    profile = ImplClassField(ExtractionProfile, editable=False
    )
    model = models.ForeignKey(
        "agents.InferenceModel", null=True, blank=True, on_delete=models.PROTECT, related_name="extraction_evidence"
    )
    recognition_model = models.ForeignKey(
        "agents.InferenceModel",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="recognition_extraction_evidence",
    )
    profile_config = models.JSONField(default=dict, editable=False)
    result = models.JSONField(editable=False)
    document_map = models.JSONField(default=list, editable=False)
    retired_identities = models.JSONField(default=list, editable=False)
    file = models.ForeignKey(
        "storage.File", null=True, blank=True, on_delete=models.PROTECT, related_name="extractions"
    )
    message = models.ForeignKey(
        "messaging.Message", null=True, blank=True, on_delete=models.PROTECT, related_name="extractions"
    )
    objects = ExtractionManager()

    class Meta:
        abstract = True
        ordering = ("lineage_id", "-revision")
        rebac_resource_type = "extraction/extraction"
        constraints = (
            models.UniqueConstraint(fields=("lineage", "revision"), name="uniq_extraction_revision"),
            models.CheckConstraint(
                condition=models.Q(file__isnull=False, message__isnull=True)
                | models.Q(file__isnull=True, message__isnull=False),
                name="extraction_one_target",
            ),
        )
        indexes = (models.Index(fields=("parent_content_type", "parent_object_id")),)

    @staticmethod
    def target_parent(target: File | Message) -> GenericTarget:
        """Use the source owner's canonical parent; extraction never invents one."""

        if target._meta.label not in {"storage.File", "messaging.Message"}:
            raise ValidationError("Extraction targets must be a file or message.")
        parent = target.parent
        if parent is None:
            raise ValidationError("The extraction target has no canonical access parent.")
        return generic_target(parent, using=target._state.db)

    @property
    def target(self) -> Any:
        """Return the one protected target record."""
        return self.file if self.file_id is not None else self.message

    def __str__(self) -> str:
        """Use the target's own reader label for retained evidence."""
        target = self.target
        return str(target) if target is not None else str(self._meta.verbose_name)

    @property
    def inference_configured(self) -> bool:
        """Whether this revision retains a mapping model for later inference."""
        return self.model_id is not None

    @property
    def record_model_label(self) -> str:
        return RecordRef.from_instance(self.target).model_label

    @property
    def record_public_id(self) -> str:
        return RecordRef.from_instance(self.target).public_id

    def retain(self) -> None:
        """Validate the exclusive outcome before inserting immutable evidence."""
        self.outcome = outcome_adapter.validate_python(self.outcome).model_dump(mode="json", exclude_none=True)
        super().retain()

    @property
    def document_refs(self) -> tuple[DocumentRef, ...]:
        """Expose document and line identity independently of printed values."""
        return tuple(
            DocumentRef(
                row["identity"],
                row["selector"],
                tuple(LineRef(line["identity"], line["selector"]) for line in row["lines"]),
            )
            for row in self.document_map
        )

    def document_ref(self, identity: str) -> DocumentRef:
        """Resolve an exact identity; unknown and retired identities raise KeyError."""
        for reference in self.document_refs:
            if reference.identity == identity:
                return reference
        raise KeyError(identity)

    def fact(self, pointer: str) -> Any:
        """Read a retained fact; missing raises KeyError while explicit null is None."""
        return json_pointer_value(self.result, pointer)

    def preserve_authority(
        self,
        candidate: Result,
        *,
        identity_mapping: Mapping[str, str],
        retired_identities: Mapping[str, str] | None = None,
        claim_part_positions: Mapping[int, int] | None = None,
    ) -> Result:
        """Fill only facts without source authority, using validated correspondence.

        The caller validates carrier continuity. Unchanged ordered carriers need
        no ``claim_part_positions``; remapped carriers require an exact position map.
        Neither retained evidence nor the candidate is mutated.
        """
        value, claims = deepcopy(candidate.value), deepcopy(candidate.claims)
        protected = {pointer for pointer, entries in self.claims.items() if entries}
        completed_missing = False
        for pointer in sorted(protected, key=lambda path: (len(path), path)):
            destination = self._authority_destination(pointer, identity_mapping, retired_identities or {})
            if destination is None:
                continue
            retained_value = json_pointer_value_or_missing(self.result, pointer)
            if retained_value is JSON_POINTER_MISSING:
                raise ValidationError("A retained authoritative fact is absent.")
            try:
                if json_pointer_value_or_missing(value, destination) is JSON_POINTER_MISSING:
                    materialize_missing_json_pointer_path(
                        value, destination, source=self.result, source_pointer=pointer
                    )
                    completed_missing = True
                set_json_pointer(value, destination, deepcopy(retained_value))
            except KeyError:
                raise ValidationError("The candidate omitted an authoritative fact path.") from None
            claims = {
                path: entries
                for path, entries in claims.items()
                if path != destination and not path.startswith(f"{destination}/")
            }
            if pointer in self.claims:
                try:
                    claims[destination] = [
                        {
                            **deepcopy(claim),
                            "part_position": claim["part_position"]
                            if claim_part_positions is None
                            else claim_part_positions[claim["part_position"]],
                        }
                        for claim in self.claims[pointer]
                    ]
                except KeyError:
                    raise ValidationError("An authoritative claim lacks a retained carrier.") from None
        metadata = deepcopy(candidate.provider_metadata or {})
        if completed_missing:
            metadata["unresolved_reasons"] = list(
                dict.fromkeys(
                    [
                        *metadata.get("unresolved_reasons", ()),
                        RETAINED_AUTHORITY_COMPLETION_REVIEW,
                    ]
                )
            )
        return replace(candidate, value=value, claims=claims, provider_metadata=metadata)

    def fresh_authority_matches(
        self, result: Any, claims: Mapping[str, Any], documents: Iterable[Mapping[str, Any]],
        retired: Mapping[str, str],
    ) -> bool:
        """Require a fresh read to prove the retained facts at their mapped identities."""
        mapping = {
            ref["selector"]: ref["identity"] for document in documents for ref in (document, *document["lines"])
        }
        for pointer, entries in self.claims.items():
            if not entries:
                continue
            try:
                destination = self._authority_destination(pointer, mapping, retired)
                if destination is not None and (
                    not claims.get(destination)
                    or canonical_json(self.fact(pointer)) != canonical_json(json_pointer_value(result, destination))
                ):
                    return False
            except (KeyError, ValidationError):
                return False
        return True

    def _authority_destination(
        self, pointer: str, mapping: Mapping[str, str], retired: Mapping[str, str]
    ) -> str | None:
        """Map one authoritative fact through its closest retained logical identity."""
        if not isinstance(pointer, str) or not pointer.startswith("/"):
            raise ValidationError("A retained authority pointer is invalid.")
        references: list[DocumentRef | LineRef] = []
        for document in self.document_refs:
            references.extend((document, *document.lines))
        matched = max(
            (
                ref
                for ref in references
                if not ref.selector or pointer == ref.selector or pointer.startswith(f"{ref.selector}/")
            ),
            key=lambda ref: len(ref.selector),
            default=None,
        )
        if matched is not None and matched.identity in retired:
            return None
        contained = {
            ref.selector: ref.identity for ref in references
            if ref.selector and ref.selector.startswith(f"{pointer}/")
        }
        if contained and contained != {
            selector: identity for selector, identity in mapping.items() if selector.startswith(f"{pointer}/")
        }:
            raise ValidationError("An authoritative identity container has different correspondence.")
        if matched is None:
            return pointer
        destination = next((selector for selector, identity in mapping.items() if identity == matched.identity), None)
        if destination is None:
            raise ValidationError("Authoritative facts require explicit identity correspondence.")
        return destination + pointer[len(matched.selector) :]

    @property
    def current_document_refs(self) -> tuple[DocumentRef, ...]:
        """Return only identities bound to this attempt's candidate values."""
        if self.awaiting_correspondence or self.outcome.get("identity_correspondence"):
            return ()
        return self.document_refs

    def selected_document(self, identity: str) -> tuple[Mapping[str, Any], DocumentRef]:
        """Resolve a document identity to its object and retained reference."""
        if self.awaiting_correspondence or self.outcome.get("identity_correspondence"):
            raise ValueError("The candidate requires correspondence before identity-based access.")
        reference = self.document_ref(identity)
        value = self.fact(reference.selector)
        if not isinstance(value, Mapping):
            raise ValueError("The document selector does not point to an object.")
        return value, reference

    def selected_line(self, document_identity: str, line_identity: str) -> tuple[Mapping[str, Any], LineRef]:
        """Resolve a line within its owning document without positional fallback."""
        _document, document_ref = self.selected_document(document_identity)
        for reference in document_ref.lines:
            if reference.identity == line_identity:
                value = self.fact(reference.selector)
                if not isinstance(value, Mapping):
                    raise ValueError("The line selector does not point to an object.")
                return value, reference
        raise KeyError(line_identity)

    def implicit_identity_correspondence(self, result: Any, *, layout: Any) -> dict[str, str] | None:
        """Return a complete correspondence only when retained positions are unambiguous."""
        requested = result_selectors(result, layout)
        previous = tuple(self.document_refs)
        if not previous:
            return {}
        if canonical_json(self.result) == canonical_json(result):
            return {
                selector: identity
                for ref in previous
                for selector, identity in (
                    (ref.selector, ref.identity),
                    *((line.selector, line.identity) for line in ref.lines),
                )
            }
        if len(previous) != 1 or len(requested) != 1:
            return None
        document = previous[0]
        selector, line_selectors = requested[0]
        if document.selector != selector:
            return None
        mapping = {selector: document.identity}
        if not document.lines:
            return mapping | dict.fromkeys(line_selectors, "new")
        if tuple(line.selector for line in document.lines) != line_selectors:
            return None
        if len(line_selectors) == 1:
            return mapping | {line_selectors[0]: document.lines[0].identity}
        try:
            unchanged = all(
                canonical_json(json_pointer_value(self.result, path))
                == canonical_json(json_pointer_value(result, path))
                for path in line_selectors
            )
        except KeyError:
            return None
        return mapping | {line.selector: line.identity for line in document.lines} if unchanged else None

    def document_parts(self) -> tuple[DocumentPart, ...]:
        """Return retained raw carriers without rereading or preparing source bytes."""
        return tuple(
            row.document_part()
            for row in self.parts.through_parent().select_related("source", "carrier_file").order_by("position")
        )

    def authority_carrier_positions(self, current_parts: Iterable[Any]) -> dict[int, int]:
        """Map uniquely matched physical carriers; absent or ambiguous matches are omitted.

        ``current_parts`` are the other revision's parts, read by the caller in its own scope.
        Required non-retired claims fail in ``preserve_authority`` when their
        position is absent. Source ordering and acquisition telemetry are not identity.
        """
        positions: dict[tuple[Any, ...], list[int]] = {}
        for part in current_parts:
            positions.setdefault(part.carrier_identity, []).append(part.position)
        related = self.parts.model.carrier_identity_related
        return {
            part.position: matches[0]
            for part in self.parts.through_parent().select_related(*related).order_by("position")
            if len(matches := positions.get(part.carrier_identity, [])) == 1
        }

    def document_sources(self) -> tuple[Source, ...]:
        """Return retained source identities; inference consumes the retained parts."""
        return tuple(
            Source(
                source_position=row.position,
                content_hash=row.content_hash,
                mime_type=row.mime_type,
                content=b"",
                file=row.file,
                message_part=row.message_part,
            )
            for row in self.sources.through_parent().order_by("position")
        )

    def require_target(self, target: Any) -> None:
        """Reject reinterpretation of retained evidence against another target."""
        if self.target != target:
            raise ValidationError("The extraction names a different target.")

    def require_request_digest(self, digest: str) -> None:
        """Refuse a request key reused for different retained evidence."""
        if self.outcome.get("request_digest") != digest:
            raise ValidationError("This request key already owns different evidence.")

    @property
    def used_model_roles(self) -> tuple[ExtractionRole, ...]:
        """Return model roles recorded during acquisition and interpretation."""
        return tuple(ExtractionRole(role) for role in self.outcome.get("used_model_roles", ()))

    @property
    def claims(self) -> Mapping[str, Any]:
        """Return scalar grounding by JSON pointer."""
        return self.outcome.get("claims", {})

    @property
    def stage_provenance(self) -> Mapping[str, Any]:
        """Return acquisition and processing metadata."""
        return self.outcome.get("document", {})

    @property
    def unresolved_reasons(self) -> tuple[str, ...]:
        """Return explicit reasons a retained candidate requires attention."""
        return tuple(self.outcome.get("unresolved_reasons", ()))

    @property
    def diagnostics(self) -> tuple[ExtractionDiagnostic, ...]:
        """Read the safe diagnostics recorded with this immutable evidence."""
        return tuple(ExtractionDiagnostic.model_validate(item) for item in self.outcome.get("diagnostics") or ())

    @property
    def awaiting_correspondence(self) -> bool:
        """Whether a candidate awaits explicit document/line correspondence."""
        return (
            self.outcome["kind"] == ExtractionStatus.FAILED
            and self.outcome.get("code") == ExtractionErrorCode.IDENTITY_CORRESPONDENCE_REQUIRED
        )

    def inference_admission(
        self,
        *,
        allow_inference: bool,
        identity_mapping: Mapping[str, str],
    ) -> Literal["correspondence_required", "unchanged", "correspondence", "infer"]:
        """Choose this candidate's next inference act, without reading sources or writing.

        ``correspondence_required`` and ``unchanged`` settle the request;
        ``correspondence`` finalizes a held candidate with the given mapping and
        ``infer`` calls the mapping model. A held candidate the mapping model has
        not read still owes its inference; correspondence is then judged on the
        inferred candidate.
        """
        profile = self.get_profile_impl()()
        corresponding = self.awaiting_correspondence and not (
            allow_inference
            and not identity_mapping
            and ExtractionRole.MAPPING not in self.used_model_roles
            and profile.inference_required(self.result, self.unresolved_reasons)
        )
        if corresponding and not identity_mapping:
            return "correspondence_required"
        if not self.awaiting_correspondence and (
            not allow_inference or not profile.inference_required(self.result, self.unresolved_reasons)
        ):
            return "unchanged"
        return "correspondence" if corresponding else "infer"

    def retained_inference_parts(self) -> tuple[DocumentPart, ...]:
        """Return the retained carriers inference reads; a source hold offers none."""
        return () if self.outcome.get("code") == "source_hold" else self.document_parts()

    def fact_authority(self, pointer: str) -> FactAuthority:
        """Classify a retained fact as source-grounded or unverified."""
        self.fact(pointer)
        return FactAuthority.SOURCE if self.claims.get(pointer) else FactAuthority.UNVERIFIED


class ExtractionSource(ParentAccessMixin, RetainedEvidence, DerivedFrom, concrete=True):
    """One derived-from source with retained position, digest and REBAC links."""

    @classmethod
    def parent_copy_source(cls) -> str:
        """Retention binds the extraction's authority; record retains the source identity."""

        return "extraction"

    parent_content_type: models.ForeignKey[ContentType | None] = models.ForeignKey(
        ContentType,
        null=True,
        blank=True,
        default=None,
        db_default=None,
        on_delete=models.PROTECT,
        related_name="+",
        editable=False,
    )
    parent_object_id = models.PositiveBigIntegerField(
        null=True,
        blank=True,
        default=None,
        db_default=None,
        editable=False,
    )
    parent = GenericForeignKey("parent_content_type", "parent_object_id")
    """Canonical authority copied by the retention owner from the extraction target."""

    record_ref_name = "record"

    system_written = ('create', 'update', 'delete')
    system_write_reasons = Extraction.system_write_reasons

    sqid_prefix = "exs_"
    extraction = models.ForeignKey("extraction.Extraction", on_delete=models.PROTECT, related_name="sources")
    file = models.ForeignKey(
        "storage.File", null=True, blank=True, on_delete=models.PROTECT, related_name="extraction_sources"
    )
    message_part = models.ForeignKey(
        "messaging.Part", null=True, blank=True, on_delete=models.PROTECT, related_name="extraction_sources"
    )
    position = models.PositiveIntegerField(editable=False)
    content_hash = models.CharField(max_length=64, editable=False)
    mime_type = models.CharField(max_length=200, editable=False)
    objects = EvidenceManager()

    class Meta:
        abstract = True
        ordering = ("position",)
        rebac_resource_type = "extraction/extraction_source"
        constraints = (
            models.UniqueConstraint(fields=("extraction", "position"), name="uniq_extraction_source_position"),
            models.CheckConstraint(
                condition=models.Q(file__isnull=False, message_part__isnull=True)
                | models.Q(file__isnull=True, message_part__isnull=False),
                name="extraction_source_one_input",
            ),
            models.UniqueConstraint(
                fields=("extraction", "content_type", "object_id"),
                name="uniq_extraction_source_record",
            ),
        )
        indexes = (models.Index(fields=("parent_content_type", "parent_object_id")),)

    @property
    def reference(self) -> SourceRef:
        """Return the exact file or message-part identity retained here."""
        source = self.file if self.file_id is not None else self.message_part
        if source is None:
            raise ValidationError("An extraction source requires a file or message part.")
        return SourceRef(
            ExtractionSourceKind.FILE if self.file_id is not None else ExtractionSourceKind.MESSAGE_PART,
            str(source.sqid),
            self.content_hash,
        )


class ExtractionPage(ParentAccessMixin, RetainedEvidence, AngeeDataModel, concrete=True):
    """One ordered page's recognized content and safe provider metadata."""

    @classmethod
    def parent_copy_source(cls) -> str:
        """Retention binds the owning extraction's authority."""

        return "extraction"

    parent_content_type: models.ForeignKey[ContentType | None] = models.ForeignKey(
        ContentType,
        null=True,
        blank=True,
        default=None,
        db_default=None,
        on_delete=models.PROTECT,
        related_name="+",
        editable=False,
    )
    parent_object_id = models.PositiveBigIntegerField(
        null=True,
        blank=True,
        default=None,
        db_default=None,
        editable=False,
    )
    parent = GenericForeignKey("parent_content_type", "parent_object_id")
    """Canonical authority copied by the retention owner from the extraction target."""

    system_written = ('create', 'update', 'delete')
    system_write_reasons = Extraction.system_write_reasons

    sqid_prefix = "exp_"
    extraction = models.ForeignKey("extraction.Extraction", on_delete=models.PROTECT, related_name="pages")
    source = models.ForeignKey("extraction.ExtractionSource", on_delete=models.PROTECT, related_name="pages")
    position = models.PositiveIntegerField(editable=False)
    source_page = models.PositiveIntegerField(editable=False)
    width = models.PositiveIntegerField(editable=False)
    height = models.PositiveIntegerField(editable=False)
    dpi = models.PositiveIntegerField(editable=False)
    duration_ms = models.PositiveIntegerField(default=0, editable=False)
    provider_metadata = models.JSONField(default=dict, editable=False)
    carrier_file = models.ForeignKey(
        "storage.File", null=True, blank=True, on_delete=models.PROTECT, related_name="extraction_pages"
    )
    objects = EvidenceManager()

    class Meta:
        abstract = True
        ordering = ("position",)
        rebac_resource_type = "extraction/extraction_page"
        constraints = (
            models.UniqueConstraint(fields=("extraction", "position"), name="uniq_extraction_page_position"),
            models.UniqueConstraint(fields=("source", "source_page"), name="uniq_extraction_source_page"),
        )
        indexes = (models.Index(fields=("parent_content_type", "parent_object_id")),)


class ExtractionPart(ParentAccessMixin, RetainedEvidence, AngeeDataModel, concrete=True):
    """One immutable text or structured carrier supporting a candidate."""

    @classmethod
    def parent_copy_source(cls) -> str:
        """Retention binds the owning extraction's authority."""

        return "extraction"

    parent_content_type: models.ForeignKey[ContentType | None] = models.ForeignKey(
        ContentType,
        null=True,
        blank=True,
        default=None,
        db_default=None,
        on_delete=models.PROTECT,
        related_name="+",
        editable=False,
    )
    parent_object_id = models.PositiveBigIntegerField(
        null=True,
        blank=True,
        default=None,
        db_default=None,
        editable=False,
    )
    parent = GenericForeignKey("parent_content_type", "parent_object_id")
    """Canonical authority copied by the retention owner from the extraction target."""

    system_written = ('create', 'update', 'delete')
    system_write_reasons = Extraction.system_write_reasons

    sqid_prefix = "exr_"
    extraction = models.ForeignKey("extraction.Extraction", on_delete=models.PROTECT, related_name="parts")
    source = models.ForeignKey("extraction.ExtractionSource", on_delete=models.PROTECT, related_name="parts")
    position = models.PositiveIntegerField(editable=False)
    source_page = models.PositiveIntegerField(null=True, blank=True, editable=False)
    mime_type = models.CharField(max_length=200, editable=False)
    kind = StateField(choices_enum=ExtractionPartKind, editable=False)
    method = models.CharField(max_length=128, editable=False)
    content_hash = models.CharField(max_length=64, editable=False)
    width = models.PositiveIntegerField(null=True, blank=True, editable=False)
    height = models.PositiveIntegerField(null=True, blank=True, editable=False)
    dpi = models.PositiveIntegerField(null=True, blank=True, editable=False)
    carrier_file = models.ForeignKey(
        "storage.File", on_delete=models.PROTECT, related_name="extraction_parts", editable=False
    )
    carrier_digest = models.CharField(max_length=64, editable=False)
    metadata = models.JSONField(default=dict, editable=False)
    duration_ms = models.PositiveIntegerField(default=0, editable=False)
    objects = EvidenceManager()
    carrier_identity_related: ClassVar[tuple[str, ...]] = ("source__file", "source__message_part")
    """The relations :attr:`carrier_identity` reads, for ``select_related`` on a part row set."""

    def document_part(self) -> DocumentPart:
        """Recover the exact part from its retained, digest-bound file."""
        from angee.extraction.acquisition import PartCarrier

        carrier = PartCarrier(
            source_position=self.source.position,
            source_page=self.source_page,
            kind=self.kind,
            file_id=str(self.carrier_file.sqid),
            content_hash=self.carrier_digest,
        )
        part = carrier.read(self.carrier_file)
        if (part.source_position, part.source_page, part.kind, part.content_hash) != (
            self.source.position, self.source_page, self.kind, self.content_hash
        ):
            raise ValidationError("The retained part carrier differs from its evidence row.")
        return replace(part, metadata=self.metadata)

    @property
    def value(self) -> Any:
        """Read content from the single protected carrier shared by revisions."""
        return self.document_part().value

    @property
    def carrier_identity(self) -> tuple[Any, ...]:
        """Physical source and carrier facts, independent of ordinal positions and telemetry."""
        return (
            self.source.reference,
            self.source_page,
            self.mime_type,
            self.kind,
            self.method,
            self.content_hash,
            self.width,
            self.height,
            self.dpi,
        )

    class Meta:
        abstract = True
        ordering = ("position",)
        rebac_resource_type = "extraction/extraction_part"
        constraints = (
            models.UniqueConstraint(fields=("extraction", "position"), name="uniq_extraction_part_position"),
        )
        indexes = (models.Index(fields=("parent_content_type", "parent_object_id")),)
