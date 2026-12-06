"""Durable evidence, identity continuity, and retention authorization proofs."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
from threading import Barrier
from traceback import format_exception
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import FieldDoesNotExist, PermissionDenied, ValidationError
from django.db import close_old_connections, connection, connections, transaction
from django.db.models import CharField
from django.db.models.deletion import PROTECT
from rebac import actor_context, generic_target, system_context
from tests.mtidemo.models import MtiChild

from angee.agents.backends import InferenceDiagnostic
from angee.base.fields.state import StateField
from angee.base.models.derived import DerivedFrom
from angee.base.testing.locks import submit, wait_for_lock
from angee.base.testing.verbs import manager_and_queryset_verbs
from angee.extraction.acquisition import AcquisitionFailure, ExtractionConfig, PageCarrier, PartCarrier, prepare_pages
from angee.extraction.autoconfig import SETTINGS
from angee.extraction.contracts import PipelineError, Source
from angee.extraction.managers import StaleExtraction
from angee.extraction.testing.fixtures import SCHEMA
from angee.extraction.testing.fixtures import evidence as evidence
from angee.extraction.testing.profiles import NotesProfile as NotesProfile
from angee.iam.testing import create_platform_admin
from angee.messaging.testing.fixtures import part_tree as part_tree
from angee.provenance.evidence import FactAuthority
from angee.storage.models import FileManager
from angee.storage.testing import drive as drive
from angee.workflows_extraction.steps import InferEvidenceInput, InferEvidenceStep

Drive = apps.get_model("storage", "Drive")
Extraction = apps.get_model("extraction", "Extraction")
ExtractionLineage = apps.get_model("extraction", "ExtractionLineage")
ExtractionPage = apps.get_model("extraction", "ExtractionPage")
ExtractionPart = apps.get_model("extraction", "ExtractionPart")
ExtractionSource = apps.get_model("extraction", "ExtractionSource")
File = apps.get_model("storage", "File")


def test_extraction_models_and_verbs() -> None:
    registered = set(apps.get_app_config("extraction").get_models())
    assert registered == {Extraction, ExtractionLineage, ExtractionPage, ExtractionPart, ExtractionSource}

    assert manager_and_queryset_verbs(registered, addon="angee.extraction") == {
        "Extraction.manager": {
            "authorized_document_sources", "current_for", "current_for_attempt", "current_revision_expression",
            "inference_authority_base", "inference_candidate_selectors", "inference_current_head",
            "lock_current_for_attempt", "prepare_pages", "retain_result", "reused_inference",
        },
        "Extraction.queryset": {"validate_insert"},
        "ExtractionLineage.queryset": {"validate_insert"},
        "ExtractionPage.queryset": {"validate_insert"},
        "ExtractionPart.queryset": {"validate_insert"},
        "ExtractionSource.queryset": {"validate_insert"},
    }


def test_extraction_setting_surface() -> None:
    assert {name for name in SETTINGS if name.startswith("ANGEE_EXTRACTION_")} == {
        "ANGEE_EXTRACTION_MAX_BYTES",
        "ANGEE_EXTRACTION_PROFILE_CLASSES",
    }


def test_extraction_storage_shape_has_one_target_and_outcome():
    """The model owns the FK target, revision link and exclusive outcome storage."""
    assert not isinstance(ExtractionLineage._meta.pk, CharField)
    for name in ("lineage", "file", "message"):
        assert Extraction._meta.get_field(name).remote_field.on_delete is PROTECT
    assert "extraction_one_target" in {constraint.name for constraint in Extraction._meta.constraints}
    assert isinstance(ExtractionPart._meta.get_field("kind"), StateField)
    for old in ("lineage_key", "status", "error_code", "provenance", "content_type", "object_id"):
        with pytest.raises(FieldDoesNotExist):
            Extraction._meta.get_field(old)


def test_retention_preserves_sources_parts_pages_and_typed_missing_values(evidence):
    retain, values = evidence
    image = PageCarrier(source_position=0, page_position=0, width=40, height=60, dpi=100)
    row = retain(pages=(image,))

    assert str(row) == str(row.target)

    assert row.revision == 1
    assert row.sources.count() == row.parts.count() == row.pages.count() == 1
    retained_source = row.document_sources()[0]
    assert retained_source.file.pk == values["target"].pk
    assert retained_source.content_hash == values["sources"][0].content_hash
    assert retained_source.mime_type == "text/plain"
    assert row.document_parts()[0].value == values["result"].parts[0].value
    reference = row.document_refs[0]
    document, selected = row.selected_document(reference.identity)
    assert selected == reference and document["title"] == "Note"
    line, line_reference = row.selected_line(reference.identity, reference.lines[1].identity)
    assert line["text"] == "Second line" and line_reference == reference.lines[1]
    assert row.fact("/documents/0/optional") is None
    assert row.fact_authority("/documents/0/title") is FactAuthority.SOURCE
    source = row.sources.get()
    assert isinstance(source, DerivedFrom)
    target = generic_target(values["target"])
    assert (source.content_type, source.object_id) == (target.content_type, target.object_id)
    assert source.record == values["target"]
    with pytest.raises(KeyError):
        row.fact("/documents/0/absent")
    with pytest.raises(KeyError):
        row.selected_line(reference.identity, "unknown")
    assert ExtractionLineage.objects.get(pk=row.lineage_id).head_id == row.pk


def test_message_body_fragments_keep_their_sources_without_consuming_file_pages(evidence, part_tree, settings):
    _, values = evidence
    message, tree = part_tree
    parts = apps.get_model("messaging", "Part").objects.body_text_parts(message, html_fallback=True)
    assert parts == (tree["plain"], tree["forwarded_plain"], tree["empty_plain"])
    config = ExtractionConfig(max_pages=1)
    prepare = dict(profile=NotesProfile(), config=config, actor=values["actor"], heartbeat=lambda: None)

    prepared = prepare_pages((values["target"],), parts, **prepare)

    assert [(page.source_position, page.page_position) for page in prepared.pages] == [(0, 0)]
    assert [source.public_id for source in prepared.sources[1:]] == [str(part.sqid) for part in parts]
    assert [source.content_hash for source in prepared.sources[1:]] == [part.fragment.hash for part in parts]
    for position, (carrier, part) in enumerate(zip(prepared.parts[1:], parts, strict=True), start=1):
        file = File.objects.from_public_id(carrier.file_id)
        assert file is not None
        restored = carrier.read(file)
        assert (restored.source_position, restored.source_page, restored.value) == (position, 0, part.fragment.text)

    with pytest.raises(ValidationError, match="page or text limit"):
        prepare_pages((), parts, **{**prepare, "config": ExtractionConfig(max_pages=1, max_text_bytes=1)})
    settings.ANGEE_EXTRACTION_MAX_BYTES = len(parts[0].fragment.text.encode())
    with pytest.raises(ValidationError, match="Message sources exceed their byte limit"):
        prepare_pages((), parts, **prepare)


def test_acquisition_codes_raw_and_prepared_text_limits(evidence, part_tree, settings):
    _, values = evidence
    message, _ = part_tree
    parts = apps.get_model("messaging", "Part").objects.body_text_parts(message, html_fallback=True)
    prepare = dict(profile=NotesProfile(), actor=values["actor"], heartbeat=lambda: None)

    with pytest.raises(ValidationError, match="page or text limit") as caught:
        prepare_pages((), parts, config=ExtractionConfig(max_text_bytes=1), **prepare)
    assert caught.value.code == AcquisitionFailure.TEXT_LIMIT

    settings.ANGEE_EXTRACTION_MAX_BYTES = len(parts[0].fragment.text.encode())
    with pytest.raises(ValidationError, match="Message sources exceed their byte limit") as caught:
        prepare_pages((), parts, config=ExtractionConfig(), **prepare)
    assert caught.value.code == AcquisitionFailure.TEXT_LIMIT


def test_revision_reuses_one_protected_part_carrier(evidence):
    retain, values = evidence
    first = retain()
    second = retain(base=first, request_key="next")
    assert isinstance(first.lineage_id, int) and second.lineage_id == first.lineage_id
    assert first.parts.get().carrier_file_id == second.parts.get().carrier_file_id
    assert second.document_parts()[0].value == values["result"].parts[0].value
    with pytest.raises(FieldDoesNotExist):
        ExtractionPart._meta.get_field("value")


def test_inference_retry_returns_its_revision_before_head_comparison(evidence):
    retain, values = evidence
    base = retain()
    attempt = retain(base=base, request_key="retry-attempt")
    later = retain(base=attempt, request_key="later-attempt")
    assert later.pk != attempt.pk
    ctx = SimpleNamespace(
        actor=values["actor"],
        input=InferEvidenceInput(
            base_extraction_id=str(base.sqid), base_revision=base.revision,
            target_model="storage.File", target_id=str(values["target"].sqid),
        ),
        idempotency_key="retry-attempt",
        load=lambda model, public_id: base if model is Extraction else values["target"],
        done=lambda output, *, outcome: (output, outcome),
    )
    output, outcome = InferEvidenceStep().run(ctx)
    assert outcome == "inferred" and output.extraction_id == str(attempt.sqid)


def test_exact_retry_reuses_revision_and_conflicting_request_is_rejected(evidence):
    retain, values = evidence
    first = retain()
    assert retain().pk == first.pk
    changed = deepcopy(values["result"].value)
    changed["documents"][0]["optional"] = "Other"
    with pytest.raises(ValidationError):
        retain(result=replace(values["result"], value=changed))
    assert Extraction.objects.count() == 1


def test_retained_inference_admission_settles_without_reading_sources(evidence, monkeypatch):
    retain, values = evidence
    row = retain()
    unresolved = replace(values["result"], provider_metadata={"unresolved_reasons": ["missing total"]})
    pending = retain(result=unresolved, request_key="unresolved")
    diagnostic = PipelineError(
        "Private provider detail.", stage="inference", code="request_failed",
        diagnostic=InferenceDiagnostic.CONTEXT_LIMIT,
    )
    held = retain(result=unresolved, request_key="held", error_code="source_hold", failure=diagnostic)
    replay = retain(result=unresolved, request_key="held", error_code="source_hold", failure=diagnostic)
    monkeypatch.setattr(Extraction, "document_sources", lambda self: pytest.fail("Admission must not read sources."))

    assert row.inference_admission(allow_inference=True, identity_mapping={}) == "unchanged"
    assert pending.inference_admission(allow_inference=False, identity_mapping={}) == "unchanged"
    assert pending.inference_admission(allow_inference=True, identity_mapping={}) == "infer"
    assert row.retained_inference_parts() == row.document_parts()
    assert held.retained_inference_parts() == ()
    assert held.pk == replay.pk
    assert held.outcome["code"] == "source_hold"
    assert replay.diagnostics == held.diagnostics
    assert held.diagnostics[0].code is InferenceDiagnostic.CONTEXT_LIMIT
    assert "Private provider detail." not in repr(held.outcome)


@pytest.mark.django_db(transaction=True)
def test_carrier_storage_writes_and_reads_precede_the_lineage_transaction(evidence, monkeypatch):
    retain, _values = evidence
    ingest, read = FileManager.ingest_bytes, File.read_verified
    calls = []

    def ingest_outside(self, *args, **kwargs):
        assert not connection.in_atomic_block
        calls.append("write")
        return ingest(self, *args, **kwargs)

    def read_outside(self, *args, **kwargs):
        assert not connection.in_atomic_block
        calls.append("read")
        return read(self, *args, **kwargs)

    monkeypatch.setattr(FileManager, "ingest_bytes", ingest_outside)
    monkeypatch.setattr(File, "read_verified", read_outside)
    row = retain()
    assert calls == ["write", "read"]
    assert row.parts.count() == 1


def test_failed_allocation_discards_only_the_carrier_it_created(evidence):
    retain, _values = evidence
    with system_context(reason="test extraction carrier inventory"):
        before = set(File.objects.values_list("pk", flat=True))

    with pytest.raises(ValidationError, match="does not match its retained schema"):
        retain(schema={**SCHEMA, "required": [*SCHEMA.get("required", ()), "absent"]})
    with system_context(reason="test extraction carrier cleanup"):
        assert set(File.objects.values_list("pk", flat=True)) == before


def test_a_carrier_a_retained_revision_holds_is_never_purged(evidence):
    retain, _values = evidence
    with system_context(reason="test extraction held carrier"):
        carrier = retain().parts.get().carrier_file
        assert not carrier.purge_if_unretained()
        assert File.objects.filter(pk=carrier.pk).exists()


def _replace_external_source(source):
    """Publish changed bytes at the test drive's indexed source key."""
    content = b"Revised note at the same source key.\n"
    with system_context(reason="test extraction external source change"):
        path = source.local_path()
        assert path is not None
        path.write_bytes(content)
        digest = sha256(content).hexdigest()
        updated = File.objects.index_external(
            drive=source.drive, storage_path=source.storage_path, filename=source.filename,
            content_hash=digest, size_bytes=len(content), mime_type="text/plain",
        )
    assert updated.pk == source.pk and updated.content_hash == digest != source.content_hash


def test_allocation_rechecks_the_source_identity_after_carrier_preparation(evidence, monkeypatch):
    retain, values = evidence
    read = PartCarrier.read
    with system_context(reason="test extraction carrier inventory"):
        before = set(File.objects.values_list("pk", flat=True))

    def change_source(self, file):
        part = read(self, file)
        _replace_external_source(values["target"])
        return part

    monkeypatch.setattr(PartCarrier, "read", change_source)
    with pytest.raises(ValidationError, match="source changed during carrier preparation"):
        retain()
    assert Extraction.objects.count() == 0
    with system_context(reason="test extraction carrier cleanup"):
        assert set(File.objects.values_list("pk", flat=True)) == before


def test_lineage_compare_and_swap_rejects_a_stale_parent(evidence):
    retain, _values = evidence
    first = retain()
    second = retain(base=first, request_key="second")
    assert second.revision == 2
    assert second.document_refs == first.document_refs
    with pytest.raises(ValidationError):
        retain(base=first, request_key="stale")
    assert ExtractionLineage.objects.get(pk=first.lineage_id).head_id == second.pk
    assert Extraction.objects.count() == 2


def test_file_extraction_rejects_sources_outside_its_target(evidence):
    retain, values = evidence
    other, _created = File.objects.ingest_bytes(
        b"Another note",
        filename="other.txt",
        drive_id=str(values["target"].drive.sqid),
    )
    original = values["sources"][0]
    additional = Source(1, other.content_hash, "text/plain", b"Another note", file=other)
    with pytest.raises(ValidationError, match="belongs to the extraction target"):
        retain(sources=(original, additional))


def test_extraction_rejects_targets_outside_file_and_message(evidence):
    """Explicit target fields cannot reinterpret an unrelated row with the same PK."""
    retain, values = evidence
    with system_context(reason="tests extraction unsupported target"):
        child = MtiChild.objects.create(pk=values["target"].pk, title="Unrelated target")
    with pytest.raises(ValidationError, match="file or message"):
        retain(target=child)
    assert Extraction.objects.count() == 0


@pytest.mark.parametrize(
    "invalid",
    [
        "schema",
        "source_position",
        "claim_position",
        "claim_shape",
        "claim_span",
        "source_digest",
        "unknown_role",
        "unconfigured_role",
        "nonfinite_metadata",
        "page_source",
    ],
)
def test_invalid_candidate_rolls_back_the_whole_evidence_family(evidence, invalid):
    retain, values = evidence
    result = values["result"]
    sources = values["sources"]
    pages = ()
    if invalid == "schema":
        result = replace(result, value={"documents": [{"title": 3, "lines": []}]})
    elif invalid == "source_position":
        result = replace(result, parts=(replace(result.parts[0], source_position=9),))
    elif invalid == "claim_position":
        result = replace(result, claims={"/documents/0/title": [{"part_position": 9, "start": 0, "end": 4}]})
    elif invalid == "claim_shape":
        result = replace(result, claims={"/documents/0/title": ["not a claim"]})
    elif invalid == "claim_span":
        result = replace(result, claims={"/documents/0/title": [{"part_position": 0, "start": 0, "end": 999}]})
    elif invalid == "source_digest":
        sources = (replace(sources[0], content_hash="a" * 64),)
    elif invalid == "unknown_role":
        result = replace(result, used_model_roles=("unknown",))
    elif invalid == "unconfigured_role":
        result = replace(result, used_model_roles=("mapping",))
    elif invalid == "nonfinite_metadata":
        result = replace(result, provider_metadata={"duration": float("nan")})
    else:
        pages = (PageCarrier(source_position=99, page_position=0, width=40, height=60, dpi=100),)
    with pytest.raises(ValidationError):
        retain(result=result, sources=sources, pages=pages)
    for model in (Extraction, ExtractionLineage, ExtractionSource, ExtractionPage, ExtractionPart):
        assert model.objects.count() == 0


@pytest.mark.django_db(transaction=True)
def test_competing_revision_requests_allocate_exactly_one_successor(evidence):
    """Race native PostgreSQL locks; SQLite checks the same CAS serially."""

    retain, _values = evidence
    base = retain()
    parallel = connection.vendor == "postgresql"
    ready = Barrier(2) if parallel else None

    def revise(key):
        close_old_connections()
        try:
            if ready is not None:
                ready.wait(timeout=10)
            try:
                return retain(base=base, request_key=key).pk
            except StaleExtraction:
                return None
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2 if parallel else 1) as pool:
        results = list(pool.map(revise, ("left", "right")))
    assert results.count(None) == 1
    winner = next(value for value in results if value is not None)
    assert ExtractionLineage.objects.get(pk=base.lineage_id).head_id == winner
    assert list(Extraction.objects.order_by("revision").values_list("revision", flat=True)) == [1, 2]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", ["carrier purge", "source edit"])
def test_retention_waits_for_a_held_file_and_refuses_its_committed_change(evidence, change):
    """Retention locks its source and carrier files before rechecking them, so a held purge or edit wins."""

    if connection.vendor != "postgresql":
        pytest.skip("Row-lock waits need PostgreSQL.")
    retain, values = evidence
    carrier, _created = PartCarrier.retain(
        values["result"].parts[0],
        actor=values["actor"],
        drive_id=str(values["target"].drive.sqid),
    )
    held = File._base_manager.get(sqid=carrier.file_id) if change == "carrier purge" else values["target"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            with system_context(reason="test extraction holds a file"):
                locked = File.system_queryset(lock=("self",)).get(pk=held.pk)
            future, pid = submit(pool, lambda: retain(part_carriers=(carrier,)))
            wait_for_lock(pid, future)
            with system_context(reason="test extraction changes the held file"):
                if change == "carrier purge":
                    locked.purge()
                else:
                    _replace_external_source(locked)
        expected = "carrier changed before retention" if change == "carrier purge" else "source changed"
        with pytest.raises(ValidationError, match=expected):
            future.result(timeout=10)
    assert Extraction.objects.count() == 0


def test_explicit_correspondence_preserves_reordered_lines_and_records_retirement(evidence):
    retain, values = evidence
    first = retain()
    reference = first.document_refs[0]
    changed = deepcopy(values["result"].value)
    changed["documents"][0]["lines"] = [{"text": "Second line"}, {"text": "New line"}]
    next_row = retain(
        base=first,
        request_key="correspondence",
        result=replace(values["result"], value=changed),
        identity_mapping={
            "/documents/0": reference.identity,
            "/documents/0/lines/0": reference.lines[1].identity,
            "/documents/0/lines/1": "new",
        },
        retired_identities={reference.lines[0].identity: "Removed from the revised evidence"},
    )
    next_ref = next_row.document_refs[0]
    assert next_ref.identity == reference.identity
    assert next_ref.lines[0].identity == reference.lines[1].identity
    assert next_ref.lines[1].identity not in {item.identity for item in reference.lines}
    assert next_row.retired_identities == [
        {
            "identity": reference.lines[0].identity,
            "kind": "line",
            "reason": "Removed from the revised evidence",
        }
    ]


def test_unknown_correspondence_cannot_create_arbitrary_identities(evidence):
    retain, values = evidence
    first = retain()
    reference = first.document_refs[0]
    with pytest.raises(ValidationError):
        retain(
            base=first,
            request_key="invalid-correspondence",
            result=values["result"],
            identity_mapping={
                "/documents/0": reference.identity,
                "/documents/0/lines/0": "invented",
                "/documents/0/lines/1": reference.lines[1].identity,
            },
        )
    assert Extraction.objects.count() == 1


def test_retained_rows_reject_instance_and_collection_mutation(evidence):
    retain, _values = evidence
    extraction = retain(
        pages=(PageCarrier(source_position=0, page_position=0, width=40, height=60, dpi=100),),
    )
    with system_context(reason="tests.extraction immutable evidence"):
        rows = (
            extraction,
            ExtractionLineage.objects.get(pk=extraction.lineage_id),
            extraction.sources.get(),
            extraction.pages.get(),
            extraction.parts.get(),
        )
        for row in rows:
            with pytest.raises((ValidationError, ValueError)):
                row.save()
            with pytest.raises((ValidationError, ValueError)):
                row.delete()
            for manager in (type(row).objects, type(row)._base_manager):
                with pytest.raises(ValueError, match="only be inserted by its retention owner"):
                    manager.bulk_create([])
                with pytest.raises(ValidationError):
                    manager.filter(pk=row.pk).update(pk=row.pk)
                with pytest.raises(ValidationError):
                    manager.filter(pk=row.pk).delete()
    assert Extraction.objects.count() == 1


@pytest.mark.parametrize("protected", ["source", "target"])
def test_retention_requires_independent_source_and_target_read_access(evidence, protected):
    retain, values = evidence
    outsider = get_user_model().objects.create_user(username="evidence-outsider")
    with actor_context(outsider), system_context(reason="tests.extraction separate source and target"):
        other_drive = Drive.objects.create(
            backend=values["target"].drive.backend,
            slug="private",
            name="Private",
            prefix="private",
            created_by=outsider,
            updated_by=outsider,
        )
        other, _created = File.objects.ingest_bytes(
            b"Other evidence",
            filename="other.txt",
            drive_id=str(other_drive.sqid),
            owner_id=outsider.pk,
        )
    if protected == "source":
        changes = {"sources": (replace(values["sources"][0], file=other),)}
    else:
        changes = {"target": other}
    expected = ValidationError if protected == "source" else PermissionDenied
    with pytest.raises(expected):
        retain(**changes)
    assert Extraction.objects.count() == 0


def test_target_reader_inherits_evidence_access_without_becoming_its_creator(evidence):
    retain, values = evidence
    owner = values["actor"]
    author = create_platform_admin("evidence-author")
    row = retain(actor=author)
    outsider = get_user_model().objects.create_user(username="evidence-reader-outsider")
    assert row.created_by_id == author.pk
    for evidence_row in (row, row.sources.get(), row.parts.get()):
        assert evidence_row.with_actor(owner).has_access("read")
        assert not evidence_row.with_actor(outsider).has_access("read")


@pytest.mark.parametrize("queryset", [False, True])
def test_administrator_can_delete_an_extraction_creator_without_changing_evidence(evidence, queryset):
    retain, _values = evidence
    author = create_platform_admin("evidence-deleted-author")
    admin = create_platform_admin("evidence-account-administrator")
    row = retain(actor=author)
    retained = (row.result, row.document_map, row.file_id, row.lineage_id)
    if queryset:
        get_user_model().objects.with_actor(admin).filter(pk=author.pk).delete()
    else:
        author.with_actor(admin).delete()
    row.refresh_from_db()
    assert row.created_by_id is None
    assert (row.result, row.document_map, row.file_id, row.lineage_id) == retained
    assert row.sources.exists() and row.parts.exists()
    with pytest.raises(ValidationError):
        row.with_actor(admin).delete()


def test_target_reader_can_read_bound_parts_but_cannot_share(evidence):
    retain, values = evidence
    owner = values["actor"]
    reader = get_user_model().objects.create_user(username="target-only-reader")
    onward = get_user_model().objects.create_user(username="onward-reader")
    target = values["target"]
    row = retain()
    part = row.parts.get()
    target.with_actor(owner).grant_record_access("viewer", reader)
    assert row.with_actor(reader).has_access("read")
    assert part.with_actor(reader).has_access("read")
    with actor_context(reader), pytest.raises(PermissionDenied):
        row.with_actor(reader).grant_record_access("viewer", onward)
    row.with_actor(owner).grant_record_access("viewer", onward)
    assert row.with_actor(onward).has_access("read")
    assert not part.with_actor(onward).has_access("read")
    target.with_actor(owner).revoke_record_access("viewer", reader)
    assert not part.with_actor(reader).has_access("read")


def test_target_access_uses_protected_field_relation(evidence):
    retain, values = evidence
    author = create_platform_admin("field-author")
    row = retain(actor=author)
    assert row.file_id == values["target"].pk and row.message_id is None
    assert row.with_actor(values["actor"]).has_access("read")


def test_source_and_target_reader_cannot_share_an_extraction_onward(evidence):
    retain, values = evidence
    row = retain()
    reader = get_user_model().objects.create_user(username="source-reader")
    onward = get_user_model().objects.create_user(username="source-onward-reader")
    values["target"].with_actor(values["actor"]).grant_record_access("viewer", reader)
    assert row.with_actor(reader).has_access("read")
    with actor_context(reader), pytest.raises(PermissionDenied):
        row.with_actor(reader).grant_record_access("viewer", onward)


@pytest.mark.parametrize("existing", [False, True])
def test_read_only_target_access_cannot_retain_or_advance_lineage(evidence, existing):
    retain, values = evidence
    base = retain() if existing else None
    reader = get_user_model().objects.create_user(username="retention-reader")
    values["target"].with_actor(values["actor"]).grant_record_access("viewer", reader)
    assert values["target"].with_actor(reader).has_access("read")
    assert not values["target"].with_actor(reader).has_access("write")
    with pytest.raises(PermissionDenied, match="Write access"):
        retain(actor=reader, base=base, request_key="read-only-revision")
    assert Extraction.objects.count() == int(existing)
    if base is not None:
        assert ExtractionLineage.objects.get(pk=base.lineage_id).head_id == base.pk


def test_profile_can_admit_derived_capture_without_admitting_correspondence(evidence, monkeypatch):
    retain, values = evidence
    owner = values["actor"]
    target = values["target"]
    reader = get_user_model().objects.create_user(username="derived-capture-reader")
    target.with_actor(owner).grant_record_access("viewer", reader)
    default = NotesProfile.require_retention

    def derived_capture(cls, source, *, actor, correspondence):
        if correspondence:
            default(source, actor=actor, correspondence=True)
        else:
            source.require_access("read", actor=actor)

    monkeypatch.setattr(NotesProfile, "require_retention", classmethod(derived_capture))
    retained = retain(actor=reader)
    assert retained.created_by_id == reader.pk
    with pytest.raises(PermissionDenied, match="Write access"):
        retain(actor=reader, request_key="replace-identities", identity_mapping={"/documents/0": "new"})


def test_actor_scoped_carrier_reads_do_not_join_guarded_sources_around_an_elevated_base_copy(evidence):
    """The reader's carrier and page reads stay in its scope; retaining over its base copies the base as system work."""
    retain, values = evidence
    first = retain(pages=(PageCarrier(source_position=0, page_position=0, width=40, height=60, dpi=100),))
    scoped = Extraction.objects.with_actor(values["actor"]).get(pk=first.pk)
    assert scoped.document_parts()[0].value == values["result"].parts[0].value
    second = retain(base=scoped, request_key="scoped-copy")
    assert scoped.authority_carrier_positions(second.parts.order_by("position")) == {0: 0}
    assert second.pages.get().source_page == 0


def test_schema_error_does_not_disclose_rejected_document_values(evidence):
    retain, values = evidence
    value = deepcopy(values["result"].value)
    value["documents"][0]["title"] = {"private": "rejected document content"}
    with pytest.raises(ValidationError) as raised:
        retain(result=replace(values["result"], value=value))
    assert "rejected document content" not in "".join(format_exception(raised.value))


def test_missing_claim_path_does_not_disclose_document_values_in_tracebacks(evidence):
    retain, values = evidence
    result = replace(values["result"], value={"documents": [], "private": "protected source content"},
                     claims={"/absent": [{"part_position": 0, "start": 0, "end": 4}]})
    with pytest.raises(ValidationError) as raised:
        retain(result=result)
    assert "protected source content" not in "".join(format_exception(raised.value))


def test_nul_in_retained_part_is_rejected_by_the_retention_owner(evidence):
    retain, values = evidence
    part = replace(values["result"].parts[0], value="Rejected\x00text")
    with pytest.raises(ValidationError, match="null characters"):
        retain(result=replace(values["result"], parts=(part,)))
    assert Extraction.objects.count() == 0
