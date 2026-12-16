"""Canonical checklist parents and the native recorder's persistence boundary."""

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


@pytest.mark.parametrize(
    "mapping, value", [("direct_permissions", "reader"), ("conditional_permissions", ("read", "reader"))],
)
def test_bounded_runtime_proof_refuses_non_parent_mappings(parents, monkeypatch, mapping, value):
    assert ChecklistResult.bounded_parent_permission_matches(Inspection, "read")
    monkeypatch.setattr(ChecklistResult, mapping, {"read": value})
    assert not ChecklistResult.bounded_parent_permission_matches(Inspection, "read")


@pytest.fixture
def parents(db):
    writer, reader, source_reader = (create_user(name) for name in ("writer", "reader", "source-reader"))
    with system_context(reason="tests.checklists.parents"):
        checked = CraneInspection.objects.create(name="Crane")
        other = Inspection.objects.create(name="Other inspection")
        source = Report.objects.create(name="Source")
    write_relationships(
        [
            RelationshipTuple(to_object_ref(checked.inspection_ptr), "writer", to_subject_ref(writer)),
            RelationshipTuple(to_object_ref(checked.inspection_ptr), "reader", to_subject_ref(reader)),
            RelationshipTuple(to_object_ref(source), "reader", to_subject_ref(writer)),
            RelationshipTuple(to_object_ref(source), "reader", to_subject_ref(source_reader)),
        ]
    )
    return SimpleNamespace(
        checked=checked,
        other=other,
        source=source,
        writer=writer,
        reader=reader,
        source_reader=source_reader,
    )


@pytest.mark.parametrize("caller", ("actor", "bridge"))
def test_native_recorder_binds_evidence_to_the_canonical_checked_parent(parents, caller):
    scope = actor_context(parents.writer) if caller == "actor" else system_context(reason="tests.bridge.apply")
    with scope:
        result = parents.checked.checklist_record("owner", "passed", evidence=(parents.source, parents.source))
    evidence = ChecklistEvidence._base_manager.get(result=result)
    canonical = generic_target(parents.checked)
    assert canonical.content_type.model_class() is Inspection
    assert (result.parent_content_type_id, result.parent_object_id) == (canonical.content_type.pk, canonical.object_id)
    assert (evidence.parent_content_type_id, evidence.parent_object_id) == (
        result.parent_content_type_id,
        result.parent_object_id,
    )
    assert evidence.record_ref.model_label == "checklistdemo.Report"
    assert evidence.object_id == parents.source.pk
    assert ChecklistEvidence.record_ref_field().name == "record"
    assert ChecklistEvidence.objects.with_actor(parents.reader).filter(pk=evidence.pk).exists()
    assert not ChecklistEvidence.objects.with_actor(parents.source_reader).filter(pk=evidence.pk).exists()


@pytest.mark.parametrize("context", [None, {}, {"purpose": "inspection"}])
@pytest.mark.parametrize("action", ["read", "write"])
def test_unsaved_bounded_result_checks_its_own_parent(parents, context, action):
    with actor_context(parents.writer):
        parents.checked.checklist_record("owner", "passed")
        assert ChecklistResult(parent=parents.checked.inspection_ptr).check_access(action, context=context).allowed
        assert not ChecklistResult(parent=parents.other).check_access(action, context=context).allowed
        assert not ChecklistResult().check_access(action, context=context).allowed


@pytest.mark.parametrize("permission", ("read", "comment", "write", "manage", "create", "delete"))
def test_composed_permissions_admit_only_the_checked_parent_authority(parents, permission):
    """Both initially empty definitions inherit the checked parent, never the evidence source."""

    with actor_context(parents.writer):
        result = parents.checked.checklist_record("owner", "passed", evidence=(parents.source,))
    evidence = ChecklistEvidence.objects.with_actor(parents.writer).get(result=result)
    for row in (result, evidence):
        for actor, allowed in ((parents.writer, True), (parents.source_reader, False)):
            assert row.with_actor(actor).has_access(permission) is allowed
            rows = type(row).objects.with_actor(actor).with_action(permission).scoped()
            assert rows.filter(pk=row.pk).exists() is allowed


def test_parent_authority_does_not_admit_unreadable_source_evidence(parents):
    write_relationships(
        [
            RelationshipTuple(to_object_ref(parents.checked.inspection_ptr), "writer", to_subject_ref(parents.reader)),
        ]
    )
    with actor_context(parents.reader), pytest.raises(PermissionDenied):
        parents.checked.checklist_record("owner", "passed", evidence=(parents.source,))
    assert not ChecklistResult._base_manager.exists()
    assert not ChecklistEvidence._base_manager.exists()


@pytest.mark.parametrize("path", ("save_base", "objects", "_base_manager"))
def test_evidence_uses_the_persisted_result_parent_despite_unsaved_parent_edits(parents, path):
    with actor_context(parents.writer):
        result = parents.checked.checklist_record("owner", "passed")
    result.parent = parents.other
    candidate = ChecklistEvidence(result=result, **generic_target(parents.source).lookups(ChecklistEvidence, "record"))
    assert candidate.parent is None
    with system_context(reason="checklists.record_evidence"):
        if path == "save_base":
            candidate.save_base(force_insert=True)
        else:
            getattr(ChecklistEvidence, path).bulk_create([candidate])
    assert candidate.parent == parents.checked.inspection_ptr
    stored = ChecklistEvidence._base_manager.get(pk=candidate.pk)
    assert stored.parent == stored.result.parent == parents.checked.inspection_ptr


@pytest.mark.parametrize("path", ("save_base", "objects", "_base_manager"))
@pytest.mark.parametrize("forged", ("other", "mti-child", "partial"))
def test_evidence_inserts_refuse_forged_parents_on_every_writer(parents, path, forged):
    with actor_context(parents.writer):
        result = parents.checked.checklist_record("owner", "passed")
    candidate = ChecklistEvidence(result=result, **generic_target(parents.source).lookups(ChecklistEvidence, "record"))
    candidate.parent_content_type = ContentType.objects.get_for_model(
        CraneInspection if forged == "mti-child" else Inspection,
    )
    candidate.parent_object_id = (
        None if forged == "partial" else (parents.other.pk if forged == "other" else parents.checked.pk)
    )
    with system_context(reason="checklists.record_evidence"), pytest.raises(ValidationError, match="canonical parent"):
        if path == "save_base":
            candidate.save_base(force_insert=True)
        else:
            getattr(ChecklistEvidence, path).bulk_create([candidate])
    assert not ChecklistEvidence._base_manager.exists()


@pytest.mark.parametrize("path", ("save_base", "objects", "_base_manager"))
@pytest.mark.parametrize("kind", ("result", "evidence"))
def test_checklist_parents_cannot_be_rebound_even_by_native_system_writers(parents, path, kind):
    with actor_context(parents.writer):
        result = parents.checked.checklist_record("owner", "passed", evidence=(parents.source,))
    row = result if kind == "result" else ChecklistEvidence._base_manager.get(result=result)
    field = "parent_object_id"
    reason = "checklists.record" if kind == "result" else "checklists.record_evidence"
    with system_context(reason=reason), pytest.raises(ValidationError, match="binding"):
        if path == "save_base":
            setattr(row, field, parents.other.pk)
            row.sudo(reason=reason).save_base(update_fields=[field])
        else:
            getattr(type(row), path).filter(pk=row.pk).owner_update(**{field: parents.other.pk})
    assert getattr(type(row)._base_manager.get(pk=row.pk), field) == parents.checked.pk


@pytest.mark.parametrize("reason", ("base.persistence.read", "tests.bridge.apply"))
@pytest.mark.parametrize("kind", ("result", "evidence"))
def test_foreign_scopes_cannot_insert_checklist_evidence_directly(parents, reason, kind):
    with actor_context(parents.writer):
        result = parents.checked.checklist_record("owner", "passed")
    candidate = (
        ChecklistResult(
            key="owner",
            status="passed",
            **generic_target(parents.checked).lookups(ChecklistResult, "parent"),
        )
        if kind == "result"
        else ChecklistEvidence(result=result, **generic_target(parents.source).lookups(ChecklistEvidence, "record"))
    )
    with system_context(reason=reason), pytest.raises(PermissionDenied, match="audited system scope"):
        candidate.save_base(force_insert=True)


def test_result_rejects_a_missing_parent(parents):
    candidate = ChecklistResult(
        parent_content_type=ContentType.objects.get_for_model(Inspection),
        parent_object_id=parents.other.pk + 100,
        key="owner",
        status="passed",
    )
    with system_context(reason="checklists.record"), pytest.raises(ValidationError, match="parent must exist"):
        candidate.save_base(force_insert=True)


def test_result_insert_refuses_a_noncanonical_mti_parent(parents):
    candidate = ChecklistResult(parent=parents.checked, key="owner", status="passed")
    with system_context(reason="checklists.record"), pytest.raises(ValidationError, match="canonical identity"):
        candidate.save_base(force_insert=True)
