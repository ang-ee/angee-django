"""Step notes survive failed attempts, carry typed data, and stay within the per-step cap."""

from datetime import timedelta

import pytest
from django.apps import apps

from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.workflows import schema as workflow_schema

from angee.workflows.runner import runner
from angee.workflows.steps import Retryable, RetryPolicy, Step
from angee.workflows.testing.drivers import load_workflow, run_until, start_run
from angee.workflows.testing.steps import Echo
from angee.workflows.testing.steps import Value


def step_runs():
    return apps.get_model("workflows", "StepRun")


class NotedRetry(Step[Value, Value, None]):
    key = "noted_retry"
    retry = RetryPolicy(max_attempts=2, backoff=timedelta())

    def run(self, ctx):
        if ctx.attempt.number == 1:
            ctx.note("Source timed out.", tone="warning", kind="fetch", data={"host": "example.test"})
            raise Retryable("Try again.")
        ctx.note("Fetched on the second try.")
        return ctx.done(ctx.input)


def test_a_failed_attempts_notes_survive_its_retry(execution, register_step):
    actor, _sent = execution
    register_step(NotedRetry)
    workflow = load_workflow({"nodes": {"entry": {"step": NotedRetry.key}}}, key="noted-retry", actor=actor)

    run = run_until(start_run(workflow, actor=actor, input={"value": 1}))
    assert runner.wake() == 1  # the zero backoff is due at once
    run = run_until(run)

    [step] = step_runs().system_queryset().filter(run_id=run.pk)
    assert run.status == "succeeded"
    attempts = list(step.attempts.system_context(reason="test").order_by("number").values_list("result", "notes"))
    assert attempts == [
        ("failed", [{"tone": "warning", "message": "Source timed out.", "kind": "fetch",
                     "data": {"host": "example.test"}}]),
        ("succeeded", [{"tone": "info", "message": "Fetched on the second try."}]),
    ]


def test_an_attempts_notes_stay_within_the_cap_and_say_how_many_were_dropped():
    attempts = apps.get_model("workflows", "StepAttempt")
    added = [{"tone": "info", "message": f"Note {index}"} for index in range(attempts.MAX_NOTES + 5)]
    added[0]["message"] = "x" * (attempts.MAX_NOTE_MESSAGE + 20)
    added[1]["data"] = {"blob": "y" * attempts.MAX_NOTE_DATA}

    kept = attempts.keep_notes(added)

    assert len(kept) == attempts.MAX_NOTES
    assert len(kept[0]["message"]) == attempts.MAX_NOTE_MESSAGE
    assert "data" not in kept[1]
    assert kept[-1] == {"tone": "warning", "message": "6 more notes were not kept."}


@pytest.fixture
def schema():
    return addon_schema(workflow_schema.schemas, "console")


def test_a_reprocessed_step_reads_the_notes_of_the_attempts_that_produced_it(execution, register_step, schema):
    actor, _sent = execution
    register_step(NotedRetry)
    register_step(Echo)
    graph = {"nodes": {"entry": {"step": NotedRetry.key, "next": {"done": "after"}}, "after": {"step": "echo"}}}
    workflow = load_workflow(graph, key="noted-reprocess", actor=actor)
    run = run_until(start_run(workflow, actor=actor, input={"value": 1}))
    assert runner.wake() == 1
    run = run_until(run)
    replacement = run_until(type(run).objects.reprocess(run, actor=actor, from_node="after"))

    query = """query($run: String!) { workflowrun_by_pk(id: $run) {
      step_runs { node_key attempt notes { attempt tone message kind } }
    } }"""
    expected = [
        {"attempt": 1, "tone": "warning", "message": "Source timed out.", "kind": "fetch"},
        {"attempt": 2, "tone": "info", "message": "Fetched on the second try.", "kind": ""},
    ]
    for shown in (run, replacement):
        steps = result_data(execute_schema(schema, query, {"run": shown.sqid}, user=actor))["workflowrun_by_pk"]
        entry = next(step for step in steps["step_runs"] if step["node_key"] == "entry")
        assert entry["notes"] == expected
    assert entry["attempt"] == 0  # the replacement reused the result; it ran no attempt of its own
