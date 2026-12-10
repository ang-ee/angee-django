"""Single and batch evidence admission share the checked record's declared policy."""

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied
from rebac import actor_context
from tests.referencepermissions.fixtures import grant, revoke
from tests.referencepermissions.fixtures import references as references
from tests.referencepermissions.models import Reference

from angee.base.testing.signals import observe
from angee.checklists.contracts import ChecklistFinding, ChecklistStatus

Result = apps.get_model("checklists", "ChecklistResult")
Evidence = apps.get_model("checklists", "ChecklistEvidence")
Selection = apps.get_model("referencepermissions", "Selection")


def record(r, *, batch, evidence, actor=None):
    with actor_context(actor or r.service):
        finding = ChecklistFinding("selection", ChecklistStatus.PASSED, "Checked.", evidence)
        if batch:
            return r.selection.checklist_record_batch(revision=r.selection.checklist_revision(), results=(
                finding, ChecklistFinding("label", ChecklistStatus.PASSED, "Named."),
            ))
        return (r.selection.checklist_record(finding.key, finding.status, finding.detail, evidence=evidence),)


@pytest.mark.parametrize("batch", [False, True])
def test_recording_admits_only_declared_service_references(references, batch):
    r = references
    rows = record(r, batch=batch, evidence=(r.source,))
    assert len(rows) == (2 if batch else 1)
    assert Evidence.system_queryset().filter(result=rows[0]).count() == 1
    # Admission lends neither the referenced row nor its children to ordinary readers.
    assert not Reference.objects.with_actor(r.service).filter(pk__in=[r.source.pk, r.child.pk]).exists()
    assert rows[0].evidence.with_actor(r.service).get().record is None
    assert rows[0].evidence.with_actor(r.human).get().record == r.source


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("failure", ["missing", "revoked", "unknown", "empty", "other_actor", "child"])
def test_refused_recording_is_atomic(references, monkeypatch, batch, failure):
    r = references
    actor, evidence = r.service, r.source
    if failure == "missing":
        evidence = r.other
    elif failure == "revoked":
        revoke(r.source, "referencer", r.service)
    elif failure in {"unknown", "empty"}:
        monkeypatch.setattr(Selection, "reference_permission", "unknown" if failure == "unknown" else "")
    elif failure == "other_actor":
        actor = r.outsider
        grant(r.selection, "writer", actor)
    else:
        evidence = r.child
    with observe(Result) as events, pytest.raises((PermissionDenied, ValueError)):
        record(r, batch=batch, evidence=(evidence,), actor=actor)
    assert events == []
    assert not Result.system_queryset().exists()
    assert not Evidence.system_queryset().exists()


def test_batch_keeps_each_items_own_reference_permission(references):
    r = references
    with actor_context(r.service), pytest.raises(PermissionDenied):
        r.selection.checklist_record_batch(revision=r.selection.checklist_revision(), results=(
            ChecklistFinding("selection", ChecklistStatus.PASSED, "Admitted.", (r.source,)),
            ChecklistFinding("label", ChecklistStatus.PASSED, "Ordinary read required.", (r.source,)),
        ))
    assert not Result.system_queryset().exists()
    assert not Evidence.system_queryset().exists()
