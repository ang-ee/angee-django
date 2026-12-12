"""A step still waiting on its open question asks it again when its asker wakes it."""

from types import SimpleNamespace

import pytest
from django.apps import apps
from rebac import RelationshipTuple, system_context, to_object_ref, to_subject_ref, write_relationships
from rebac.roles import grant as grant_role

from angee.decisions.contracts import DecisionProposal, DecisionRequest
from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for
from angee.workflows.decision_steps import DecisionStep
from angee.workflows.execution import executor
from angee.workflows.testing.drivers import decide, load_workflow, run_until, start_run

Decision = apps.get_model("decisions", "Decision")
StepRecord = apps.get_model("workflows", "StepRecord")
StepRun = apps.get_model("workflows", "StepRun")


@pytest.fixture
def approval(execution, register_step, settings):
    """A member's run waits on a question put to whoever approves now; the member is no participant of it."""
    settings.REBAC_ENABLED = True
    admin, _sent = execution
    principal = create_user("reask-principal")
    first, second = create_user("reask-first"), create_user("reask-second")
    with system_context(reason="test reask runner"):
        grant_role(actor=principal, role="workflows/role:runner")
    subject = vault_for(principal, name="Reask subject")
    write_relationships(
        [RelationshipTuple(to_object_ref(subject), "viewer", to_subject_ref(person)) for person in (first, second)]
    )
    approvers = [first]

    class Approve(DecisionStep[None, None, None]):
        key = "reask_approve"
        outcomes = {"approved": "Approved", "unasked": "Nobody to ask"}

        def ask(self, ctx):
            if not approvers:
                return ctx.done(outcome="unasked")
            return ctx.ask(DecisionRequest(
                kind="reask_approval", records=(subject,), assignees=tuple(approvers), requester=None,
                proposal=DecisionProposal(alternatives=[{"key": "approve", "label": "Approve", "outcome": "approved"}]),
            ))

    register_step(Approve)
    workflow = load_workflow({
        "nodes": {"approve": {"step": Approve.key}},
        "results": [{"from": "approve", "when": [outcome], "as": outcome} for outcome in ("approved", "unasked")],
    }, key="reask", actor=admin)
    run = run_until(start_run(workflow, actor=principal, subject=subject))
    step = StepRun.system_queryset().get(run=run, node_key="approve")
    assert (step.status, step.waiting_kind) == ("waiting", "decision")
    return SimpleNamespace(principal=principal, first=first, second=second, approvers=approvers, run=run, step=step)


def held(step):
    return Decision.system_queryset().get(pk=StepRun.system_queryset().get(pk=step.pk).decision_id)


def assignees(question):
    return set(question.assignees.sudo(reason="test reask assignees").values_list("pk", flat=True))


def test_a_waiting_step_asks_its_open_question_again_of_its_current_approvers(approval):
    world = approval
    stale = held(world.step)
    assert assignees(stale) == {world.first.pk}
    world.approvers[:] = [world.second]

    assert executor.reask_decision(stale.pk) == 1
    run_until(world.run)

    current = held(world.step)
    replaced = Decision.system_queryset().get(pk=stale.pk)
    assert (replaced.verdict, replaced.superseded_by_id) == ([], current.pk)
    assert current.is_open and assignees(current) == {world.second.pk}
    assert StepRecord.system_queryset().filter(run=world.run, operation="created", object_id=stale.pk).exists()
    # The run's principal reads the questions its step asked and answers neither.
    for question in (replaced, current):
        assert question.with_actor(world.principal).has_access("read")
        assert not question.with_actor(world.principal).has_access("write")

    assert executor.reask_decision(stale.pk) == 0
    decide(current, actor=world.second, chosen=["approve"])
    assert executor.reask_decision(current.pk) == 0
    assert executor.wake_decisions(current.pk) == 1
    run_until(world.run)
    assert (world.run.status, world.run.outcome) == ("succeeded", "approved")


def test_an_unchanged_question_is_kept_when_asked_again(approval):
    world = approval
    asked = held(world.step)

    assert executor.reask_decision(asked.pk) == 1
    run_until(world.run)

    assert held(world.step).pk == asked.pk and held(world.step).is_open
    assert Decision.system_queryset().count() == 1


def test_a_step_that_no_longer_asks_withdraws_its_open_question(approval):
    world = approval
    asked = held(world.step)
    world.approvers.clear()

    assert executor.reask_decision(asked.pk) == 1
    run_until(world.run)

    assert (world.run.status, world.run.outcome) == ("succeeded", "unasked")
    withdrawn = Decision.system_queryset().get(pk=asked.pk)
    assert (withdrawn.verdict, withdrawn.withdrawal_reason) == ([], "Its step finished without asking it again.")
