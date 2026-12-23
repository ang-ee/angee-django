"""Delivery reservations and completed attempt evidence."""

from datetime import timedelta

import pytest
from django.apps import apps
from django.utils import timezone
from django.utils.module_loading import import_string
from rebac import system_context

from angee.workflows.runner import runner
from angee.workflows.states import AttemptResult, RunStatus, StepRunStatus
from angee.workflows.testing.drivers import load_workflow
from angee.workflows.testing.steps import document


@pytest.mark.django_db
def test_other_scheduler(workflow_scheduler, settings, django_assert_num_queries):
    provider = import_string(settings.ANGEE_JOB_INFLIGHT["workflows_celery"])
    with django_assert_num_queries(0):
        result = provider(now=timezone.now(), since=None)
    assert result.note == "steps are not Celery work"


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("workflow_step_classes")
def test_failed_run_preserves_dormant_sibling(celery_execution, settings):
    actor, _ = celery_execution
    workflow = load_workflow(
        {
            "nodes": {
                "entry": {"step": "echo", "next": {"done": ["failure", "sibling"]}},
                "failure": {"step": "reject"},
                "sibling": {"step": "echo"},
            }
        },
        key="dormant_sibling",
        actor=actor,
    )
    run = apps.get_model("workflows", "WorkflowRun").objects.start(workflow, actor=actor)
    steps = apps.get_model("workflows", "StepRun").system_queryset().filter(run=run)
    assert runner.execute(steps.get(node_key="entry").pk)
    assert steps.ready_for_delivery().filter(dispatches=1).count() == 2
    assert runner.execute(steps.get(node_key="failure").pk)
    run.refresh_from_db()
    assert run.status == RunStatus.FAILED
    assert runner.execute(steps.get(node_key="sibling").pk) is False
    sibling = steps.get(node_key="sibling")
    assert sibling.status == StepRunStatus.READY and sibling.dispatches == 1
    assert not steps.ready_for_delivery().exists()

    provider = import_string(settings.ANGEE_JOB_INFLIGHT["workflows_celery"])
    evidence = {e.key: e for e in provider(now=timezone.now(), since=sibling.dispatched_at)}
    assert (evidence["steps.ready_dispatched"].count, evidence["steps.ready_dispatched_before_switch"].count) == (0, 0)
    assert not evidence["steps.ready_dispatched"].sample


@pytest.mark.usefixtures("workflow_step_classes")
def test_reservations_and_completed_attempts(celery_execution, settings, django_assert_num_queries):
    actor, _ = celery_execution
    now = timezone.now()
    steps = apps.get_model("workflows", "StepRun")._base_manager
    attempts = apps.get_model("workflows", "StepAttempt")._base_manager
    workflow = load_workflow(document("entry"), key="evidence", actor=actor)
    run = apps.get_model("workflows", "WorkflowRun").objects.start(workflow, actor=actor)
    with system_context(reason="fixtures.load"):
        first = steps.get(run=run)
        steps.filter(pk=first.pk).update(dispatches=3, dispatched_at=now, input={"v": "SECRET-INPUT"})
        second = steps.create(run=run, node_key="later", rank=2, dispatches=4, dispatched_at=now + timedelta(seconds=1))
        steps.create(run=run, node_key="never", rank=3, dispatches=0, dispatched_at=now - timedelta(days=1))
        for i, seconds in enumerate((61, 60)):
            steps.create(
                run=run,
                node_key=f"running{i}",
                rank=4 + i,
                status=StepRunStatus.RUNNING,
                deadline_at=now - timedelta(seconds=seconds),
            )
        for step, hours in [(first, [1, 2, 24]), (second, [1, 2, 25])]:
            for i, hour in enumerate(hours, 1):
                attempts.create(
                    step_run=step, number=i, result=AttemptResult.INTERRUPTED, finished_at=now - timedelta(hours=hour)
                )
        for i, (result, hour) in enumerate(
            [(AttemptResult.FAILED, 1), (AttemptResult.TIMED_OUT, 0), (AttemptResult.FAILED, 2)], 4
        ):
            attempts.create(
                step_run=first, number=i, result=result, finished_at=now - timedelta(hours=hour), error="SECRET-ERROR"
            )
    provider = import_string(settings.ANGEE_JOB_INFLIGHT["workflows_celery"])
    with django_assert_num_queries(4) as queries:
        evidence = {e.key: e for e in provider(now=now, since=now)}
    assert "SECRET-" not in str(evidence)
    assert all('"input"' not in q["sql"] and '"output"' not in q["sql"] for q in queries)
    assert evidence["steps.ready"].count == 3 and not evidence["steps.ready"].blocks
    ready = evidence["steps.ready_dispatched"]
    assert ready.count == 2 and ready.oldest == now and ready.max_dispatches == 4 and ready.blocks == {"quiesced"}
    assert (run.sqid, first.sqid) in ready.sample
    cutoff = evidence["steps.ready_dispatched_before_switch"]
    assert cutoff.count == 1 and cutoff.kinds == {"workflow", "bulk"} and cutoff.blocks == {"drained"}
    assert evidence["steps.running"].count == 2 and evidence["steps.running"].blocks == {"quiesced"}
    assert evidence["steps.past_deadline"].count == 1 and evidence["steps.past_deadline"].recovery_behind
    assert evidence["attempts.failed_recent"].count == 2
    assert evidence["attempts.repeat_interrupted"].count == 1
    assert evidence["attempts.repeat_interrupted"].sample == ((run.sqid, first.sqid),)
