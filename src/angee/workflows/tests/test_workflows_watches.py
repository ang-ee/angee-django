"""Transactional record observation, shared wake recovery and permission-safe reads."""

from datetime import timedelta

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models.functions import Now
from django.test import override_settings
from rebac import actor_context, system_context

from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for
from angee.workflows import schema as workflow_schema
from angee.workflows.runner import runner
from angee.workflows.steps import StepMode
from angee.workflows.testing.drivers import load_workflow, run_until, start_run
from angee.workflows.testing.scheduling import FakeScheduler
from angee.workflows.testing.steps import Echo, document
from angee.workflows.testing.watches import Watch, record_wakes, start_watcher

StepAttempt = apps.get_model("workflows", "StepAttempt")
StepRun = apps.get_model("workflows", "StepRun")
StepWatch = apps.get_model("workflows", "StepWatch")
Vault = apps.get_model("knowledge", "Vault")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("workflow_step_classes")]


@pytest.fixture
def watched_source(execution):
    """Use the native save signal and restore both its opt-in and receiver afterward."""
    actor, sent = execution
    record = vault_for(actor, name="Waiting")
    yield actor, sent, record


@pytest.mark.django_db(transaction=True)
def test_saved_record_wakes_once_rearms_and_then_settles(watched_source, register_step):
    actor, sent, record = watched_source
    register_step(Watch)
    run, step = start_watcher(Watch, record, actor)
    run_until(run)
    step.refresh_from_db()
    assert (step.status, step.waiting_kind, step.wake_at) == ("waiting", "record", None)
    assert step.state == {"observed": True} and step.retries == 0
    assert StepWatch.system_queryset().filter(step_run=step).count() == 1
    sent.clear()
    with transaction.atomic(), actor_context(actor):
        record.save(update_fields=("name",))
        record.save(update_fields=("name",))
        assert not record_wakes(sent)
    assert len(record_wakes(sent)) == 2
    assert [
        runner.wake_records(content_type_id=content_type_id, object_id=object_id)
        for content_type_id, object_id in record_wakes(sent)
    ] == [1, 0]
    assert not StepWatch.system_queryset().exists()
    run_until(run)
    assert StepWatch.system_queryset().filter(step_run=step, pending=False).count() == 1
    with actor_context(actor):
        record.name = "Ready"
        record.save(update_fields=("name",))
    assert runner.wake_records() == 1
    run_until(run)
    run.refresh_from_db()
    assert run.status == "succeeded" and run.output == {"value": 7}
    assert not StepWatch.system_queryset().exists()


@pytest.mark.django_db(transaction=True)
def test_rolled_back_save_does_not_wake_and_tick_recovers_lost_delivery(watched_source, register_step):
    actor, sent, record = watched_source
    register_step(Watch)
    run, _step = start_watcher(Watch, record, actor)
    run_until(run)
    sent.clear()
    with transaction.atomic(), actor_context(actor):
        record.save()
        transaction.set_rollback(True)
    assert not record_wakes(sent)
    assert not StepWatch.system_queryset().filter(pending=True).exists()
    with actor_context(actor):
        record.save()
    sent.clear()  # Simulate a lost broker message; the native pending fact remains.
    assert runner.tick()["records"] == 1
    assert runner.tick()["records"] == 0
    assert sum(name == "execute" for name, _ in sent) == 1


@pytest.mark.django_db(transaction=True)
def test_record_change_is_recoverable_after_scheduler_selection_returns(watched_source, register_step, caplog):
    actor, sent, record = watched_source
    register_step(Watch)
    run, step = start_watcher(Watch, record, actor)
    run_until(run)
    assert run.status == "waiting"
    sent.clear()

    with override_settings(ANGEE_WORKFLOW_SCHEDULER=None), actor_context(actor):
        record.name = "Ready"
        record.save(update_fields=["name"])

    record.refresh_from_db()
    assert record.name == "Ready"
    assert StepWatch.system_queryset().filter(step_run=step, pending=True).exists()
    assert record_wakes(sent) == []
    assert "Workflow watch is pending without a scheduler." in caplog.text

    assert runner.wake_records() == 1
    assert runner.wake_records() == 0
    run_until(run)
    assert run.status == "succeeded"
    assert not StepWatch.system_queryset().filter(step_run=step).exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("failure", [ValueError, ValidationError])
def test_watch_capture_logs_enqueue_failure_without_rolling_back_the_source(
    watched_source, register_step, monkeypatch, caplog, failure,
):
    actor, sent, record = watched_source
    register_step(Watch)
    run, step = start_watcher(Watch, record, actor)
    run_until(run)
    sent.clear()

    def fail_wake_registration(self, content_type_id, object_id):
        assert transaction.get_connection().in_atomic_block
        raise failure("Watch enqueue interrupted")

    monkeypatch.setattr(FakeScheduler, "wake_records", fail_wake_registration)
    with actor_context(actor):
        record.name = "Source write retained"
        record.save(update_fields=["name"])
    record.refresh_from_db()
    assert record.name == "Source write retained"
    assert not StepWatch.system_queryset().filter(step_run=step, pending=True).exists()
    assert record_wakes(sent) == []
    assert "Workflow watch capture failed" in caplog.text and "Watch enqueue interrupted" in caplog.text


@pytest.mark.parametrize("ending", ["done", "fail", "invalid", "next_page", "cancel"])
def test_watch_cleanup_follows_settlement_cancel_and_prune(watched_source, register_step, ending):
    actor, _sent, record = watched_source

    class Observe(Echo):
        key = "watch_cleanup"

        def run(self, ctx):
            if ctx.step_run.page_index:
                return ctx.done(ctx.input)
            ctx.watch(ctx.subject)
            if ending == "fail":
                return ctx.fail("Discard registration.")
            if ending == "invalid":
                return ctx.done({"value": "invalid"})
            if ending == "next_page":
                return ctx.next_page()
            return ctx.done(ctx.input) if ending == "done" else ctx.wait()

    register_step(Observe)
    run, step = start_watcher(Observe, record, actor)
    run_until(run)
    if ending == "cancel":
        assert StepWatch.system_queryset().filter(step_run=step).exists()
        WorkflowRun.objects.cancel(run, actor=actor)
    assert not StepWatch.system_queryset().exists()
    if ending in {"fail", "invalid"}:
        assert StepAttempt.system_queryset().get(step_run=step).result == "failed"


def test_retention_cascades_watches_from_a_failed_runs_open_branch(watched_source, register_step):
    actor, _sent, record = watched_source
    register_step(Watch)
    graph = {
        "nodes": {
            "entry": {"step": "echo", "next": {"done": ["watch", "failure"]}},
            "watch": {"step": Watch.key},
            "failure": {"step": "reject"},
        },
        "results": [{"from": "watch"}],
    }
    workflow = load_workflow(graph, actor=actor, subject_model=record._meta.label_lower)
    run = start_run(workflow, actor=actor, subject=record, input={"value": 7})
    run_until(run, node="watch")
    waiter = StepRun.system_queryset().get(run=run, node_key="watch")
    assert runner.execute(waiter.pk)
    run_until(run)
    assert run.status == "failed"
    assert StepWatch.system_queryset().filter(step_run=waiter).exists()
    WorkflowRun.system_queryset().filter(pk=run.pk).update(finished_at=Now() - timedelta(days=91))
    assert WorkflowRun.objects.prune() == 1
    assert not StepWatch.system_queryset().exists()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("case", ["timeout", "empty", "io", "same_body_change"])
def test_record_wait_admission_and_deadline_recovery(watched_source, register_step, case):
    actor, _sent, record = watched_source

    class Observe(Echo):
        key = "watch_contract"
        mode = StepMode.IO if case == "io" else StepMode.DATABASE

        def run(self, ctx):
            if case != "empty":
                ctx.watch(ctx.subject)
            if case == "same_body_change":
                ctx.subject.save()
            return ctx.wait(until=ctx.now - timedelta(seconds=1) if case == "timeout" else None)

    register_step(Observe)
    _run, step = start_watcher(Observe, record, actor)
    assert runner.execute(step.pk)
    step.refresh_from_db()
    if case in {"empty", "io"}:
        assert step.status == "failed" and not StepWatch.system_queryset().exists()
    else:
        assert step.status == "waiting" and step.waiting_kind == "record"
        assert (runner.wake() if case == "timeout" else runner.wake_records()) == 1
        assert not StepWatch.system_queryset().exists()


@pytest.mark.parametrize("access", ["readable", "private", "unsaved"])
def test_registration_requires_the_run_actors_read_permission(watched_source, register_step, access):
    admin, _sent, private = watched_source
    starter = create_user("watch-starter", audience="member")
    subject = vault_for(starter, name="First watched record")
    target = (vault_for(starter, name="Second watched record") if access == "readable"
              else private if access == "private" else Vault(name="Unsaved record"))

    class Observe(Echo):
        key = "watch_as_actor"

        def run(self, ctx):
            ctx.watch(ctx.subject, target)
            return ctx.wait()

    register_step(Observe)
    workflow = load_workflow(document("entry", step=Observe.key), actor=admin,
                             subject_model=subject._meta.label_lower)
    workflow.with_actor(admin).grant_record_access("commenter", starter)
    run = start_run(workflow, actor=starter, subject=subject, input={"value": 7})
    run_until(run)
    if access == "readable":
        assert StepWatch.system_queryset().filter(step_run__run=run).count() == 2
        with actor_context(starter):
            subject.save()
            target.save()
        assert runner.wake_records() == 1
        assert runner.wake_records() == 0
    else:
        assert run.status == "failed" and not StepWatch.system_queryset().exists()
        assert "Read access" in StepAttempt.system_queryset().get(step_run__run=run).error


def test_watch_resources_follow_run_reads_and_record_reference_owner(
    watched_source, register_step,
):
    actor, _sent, record = watched_source
    register_step(Watch)
    run, step = start_watcher(Watch, record, actor)
    run_until(run)
    reader, stranger = create_user("watch-reader", audience="member"), create_user("watch-stranger", audience="member")
    with system_context(reason="fixtures.load"):
        run.version.workflow.system_grant_record_access('viewer', reader)
    schema = addon_schema(workflow_schema.schemas, "console")
    query = """query($step: String!) {
      stepwatch(where: {step_run: {_eq: $step}}) { record_model record_id }
      steprun(where: {id: {_eq: $step}}) { watches { record_model record_id } }
    }"""
    reference = {"record_model": record._meta.label, "record_id": record.sqid}
    for viewer in (actor,):
        assert result_data(execute_schema(schema, query, {"step": step.sqid}, user=viewer)) == {
            "stepwatch": [reference], "steprun": [{"watches": [reference]}],
        }
    redacted = {"record_model": None, "record_id": None}
    assert result_data(execute_schema(schema, query, {"step": step.sqid}, user=reader)) == {
        "stepwatch": [redacted], "steprun": [{"watches": [redacted]}],
    }
    assert result_data(execute_schema(schema, query, {"step": step.sqid}, user=stranger)) == {
        "stepwatch": [], "steprun": [],
    }
