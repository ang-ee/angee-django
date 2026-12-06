"""Canonical checklist roots and the native recorder's persistence boundary."""

from types import SimpleNamespace

import pytest
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied, ValidationError
from rebac import (
    RelationshipTuple,
    actor_context,
    generic_target,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from tests.checklistdemo.models import CraneInspection, Inspection, Report

from angee.iam.testing import create_user

ChecklistEvidence = apps.get_model("checklists", "ChecklistEvidence")
ChecklistResult = apps.get_model("checklists", "ChecklistResult")


@pytest.fixture
def roots(db):
    writer, reader, source_reader = (create_user(name) for name in ("writer", "reader", "source-reader"))
    with system_context(reason="tests.checklists.roots"):
        checked = CraneInspection.objects.create(name="Crane")
        other = Inspection.objects.create(name="Other inspection")
        source = Report.objects.create(name="Source")
    write_relationships([
        RelationshipTuple(to_object_ref(checked.inspection_ptr), "writer", to_subject_ref(writer)),
        RelationshipTuple(to_object_ref(checked.inspection_ptr), "reader", to_subject_ref(reader)),
        RelationshipTuple(to_object_ref(source), "reader", to_subject_ref(writer)),
        RelationshipTuple(to_object_ref(source), "reader", to_subject_ref(source_reader)),
    ])
    return SimpleNamespace(
        checked=checked, other=other, source=source, writer=writer, reader=reader, source_reader=source_reader,
    )


@pytest.mark.parametrize("caller", ("actor", "bridge"))
def test_native_recorder_binds_evidence_to_the_canonical_checked_root(roots, caller):
    scope = actor_context(roots.writer) if caller == "actor" else system_context(reason="tests.bridge.apply")
    with scope:
        result = roots.checked.checklist_record("owner", "passed", evidence=(roots.source, roots.source))
    evidence = ChecklistEvidence._base_manager.get(result=result)
    canonical = generic_target(roots.checked)
    assert canonical.content_type.model_class() is Inspection
    assert (result.content_type_id, result.object_id) == (canonical.content_type.pk, canonical.object_id)
    assert (evidence.root_content_type_id, evidence.root_object_id) == (result.content_type_id, result.object_id)
    assert evidence.record_ref.model_label == "checklistdemo.Report"
    assert evidence.object_id == roots.source.pk
    assert ChecklistEvidence.record_ref_field().name == "record"
    assert ChecklistEvidence.objects.with_actor(roots.reader).filter(pk=evidence.pk).exists()
    assert not ChecklistEvidence.objects.with_actor(roots.source_reader).filter(pk=evidence.pk).exists()


@pytest.mark.parametrize("permission", ("read", "comment", "write", "manage", "create", "delete"))
def test_composed_permissions_admit_only_the_checked_root_authority(roots, permission):
    """Both initially empty definitions inherit the checked root, never the evidence source."""

    with actor_context(roots.writer):
        result = roots.checked.checklist_record("owner", "passed", evidence=(roots.source,))
    evidence = ChecklistEvidence.objects.with_actor(roots.writer).get(result=result)
    for row in (result, evidence):
        for actor, allowed in ((roots.writer, True), (roots.source_reader, False)):
            assert row.with_actor(actor).has_access(permission) is allowed
            rows = type(row).objects.with_actor(actor).with_action(permission).scoped()
            assert rows.filter(pk=row.pk).exists() is allowed


def test_root_authority_does_not_admit_unreadable_source_evidence(roots):
    write_relationships([
        RelationshipTuple(to_object_ref(roots.checked.inspection_ptr), "writer", to_subject_ref(roots.reader)),
    ])
    with actor_context(roots.reader), pytest.raises(PermissionDenied):
        roots.checked.checklist_record("owner", "passed", evidence=(roots.source,))
    assert not ChecklistResult._base_manager.exists()
    assert not ChecklistEvidence._base_manager.exists()


@pytest.mark.parametrize("path", ("save_base", "objects", "_base_manager"))
def test_evidence_uses_the_persisted_result_root_despite_unsaved_parent_edits(roots, path):
    with actor_context(roots.writer):
        result = roots.checked.checklist_record("owner", "passed")
    result.record = roots.other
    candidate = ChecklistEvidence(result=result, **generic_target(roots.source).lookups(ChecklistEvidence, "record"))
    assert candidate.root is None
    with system_context(reason="checklists.record_evidence"):
        if path == "save_base":
            candidate.save_base(force_insert=True)
        else:
            getattr(ChecklistEvidence, path).bulk_create([candidate])
    assert candidate.root == roots.checked.inspection_ptr
    stored = ChecklistEvidence._base_manager.get(pk=candidate.pk)
    assert stored.root == stored.result.record == roots.checked.inspection_ptr


@pytest.mark.parametrize("path", ("save_base", "objects", "_base_manager"))
@pytest.mark.parametrize("forged", ("other", "mti-child", "partial"))
def test_evidence_inserts_refuse_forged_roots_on_every_writer(roots, path, forged):
    with actor_context(roots.writer):
        result = roots.checked.checklist_record("owner", "passed")
    candidate = ChecklistEvidence(result=result, **generic_target(roots.source).lookups(ChecklistEvidence, "record"))
    candidate.root_content_type = ContentType.objects.get_for_model(
        CraneInspection if forged == "mti-child" else Inspection,
    )
    candidate.root_object_id = None if forged == "partial" else (
        roots.other.pk if forged == "other" else roots.checked.pk
    )
    with system_context(reason="checklists.record_evidence"), pytest.raises(ValidationError, match="canonical root"):
        if path == "save_base":
            candidate.save_base(force_insert=True)
        else:
            getattr(ChecklistEvidence, path).bulk_create([candidate])
    assert not ChecklistEvidence._base_manager.exists()


@pytest.mark.parametrize("path", ("save_base", "objects", "_base_manager"))
@pytest.mark.parametrize("kind", ("result", "evidence"))
def test_checklist_roots_cannot_be_rebound_even_by_native_system_writers(roots, path, kind):
    with actor_context(roots.writer):
        result = roots.checked.checklist_record("owner", "passed", evidence=(roots.source,))
    row = result if kind == "result" else ChecklistEvidence._base_manager.get(result=result)
    field = "object_id" if kind == "result" else "root_object_id"
    reason = "checklists.record" if kind == "result" else "checklists.record_evidence"
    with system_context(reason=reason), pytest.raises(ValidationError, match="binding"):
        if path == "save_base":
            setattr(row, field, roots.other.pk)
            row.sudo(reason=reason).save_base(update_fields=[field])
        else:
            getattr(type(row), path).filter(pk=row.pk).owner_update(**{field: roots.other.pk})
    assert getattr(type(row)._base_manager.get(pk=row.pk), field) == roots.checked.pk


@pytest.mark.parametrize("reason", ("base.persistence.read", "tests.bridge.apply"))
@pytest.mark.parametrize("kind", ("result", "evidence"))
def test_foreign_scopes_cannot_insert_checklist_evidence_directly(roots, reason, kind):
    with actor_context(roots.writer):
        result = roots.checked.checklist_record("owner", "passed")
    candidate = (
        ChecklistResult(
            key="owner", status="passed", **generic_target(roots.checked).lookups(ChecklistResult, "record"),
        )
        if kind == "result"
        else ChecklistEvidence(result=result, **generic_target(roots.source).lookups(ChecklistEvidence, "record"))
    )
    with system_context(reason=reason), pytest.raises(PermissionDenied, match="audited system scope"):
        candidate.save_base(force_insert=True)


def test_result_insert_refuses_a_noncanonical_mti_root(roots):
    candidate = ChecklistResult(record=roots.checked, key="owner", status="passed")
    with system_context(reason="checklists.record"), pytest.raises(ValidationError, match="canonical identity"):
        candidate.save_base(force_insert=True)
