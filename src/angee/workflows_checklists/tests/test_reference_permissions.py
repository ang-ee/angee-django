"""A human's relation answer and statement commit only with the service's admitted finding."""

import pytest
from django.apps import apps
from rebac import actor_context
from tests.referencepermissions.fixtures import references as references
from tests.referencepermissions.fixtures import revoke

from angee.provenance.evidence import EvidenceReference
from angee.provenance.statements import SourceKind
from angee.workflows.execution import executor
from angee.workflows.states import RunStatus, StepRunStatus
from angee.workflows.testing.drivers import load_workflow, run_until, start_run

StepRun = apps.get_model("workflows", "StepRun")
Result = apps.get_model("checklists", "ChecklistResult")
Evidence = apps.get_model("checklists", "ChecklistEvidence")
Selection = apps.get_model("referencepermissions", "Selection")


@pytest.mark.parametrize("revoked", [False, True])
def test_human_apply_and_service_record_share_one_transaction(references, workflow_scheduler, monkeypatch, revoked):
    r = references
    workflow = load_workflow({"nodes": {"check": {"step": "checklist_item"}}},
                             actor=r.admin, subject_model=Selection._meta.label)
    workflow.with_actor(r.admin).grant_record_access("commenter", r.service)
    with actor_context(r.service):
        revision = r.selection.checklist_revision()
    run = start_run(workflow, actor=r.service, subject=r.selection, input={"key": "selection", "revision": revision})
    run_until(run)
    step = StepRun.system_queryset().select_related("decision").get(run=run)
    assert step.status == StepRunStatus.WAITING and step.decision_id
    decision = step.decision.decide(actor=r.human, chosen=["select"])
    results_before = Result.system_queryset().count()
    if revoked:
        finding = Selection.checklist_finding

        def revoke_after_evaluation(record, key, *, actor):
            evaluated = finding(record, key, actor=actor)
            revoke(r.source, "referencer", r.service)
            return evaluated

        monkeypatch.setattr(Selection, "checklist_finding", revoke_after_evaluation)
    assert executor.wake_decisions(decision.pk) == 1
    run_until(run)
    selected = Selection.system_queryset().get(pk=r.selection.pk)
    statements = Selection.statements.model._base_manager.filter(subject=selected, source_kind=SourceKind.PERSON)
    if revoked:
        assert run.status == RunStatus.FAILED
        assert "Every participant requires the declared permission" in run.failure_reason
        assert selected.selected_id is None
        assert not statements.exists()
        assert Result.system_queryset().count() == results_before
        assert not Evidence.system_queryset().exists()
    else:
        assert run.status == RunStatus.SUCCEEDED, run.failure_reason
        assert selected.selected_id == r.source.pk
        statement = statements.get()
        assert statement.asserted_by == f"auth/user:{r.human.pk}"
        assert [EvidenceReference.model_validate(value) for value in statement.evidence] == [
            EvidenceReference.of(decision),
        ]
        assert Result.system_queryset().count() == results_before + 1
        assert Evidence.system_queryset().count() == 1
