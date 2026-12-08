"""Step notes survive failed attempts, carry typed data, and stay within the per-step cap."""

from datetime import timedelta

from django.apps import apps

from angee.workflows.runner import runner
from angee.workflows.steps import Retryable, RetryPolicy, Step
from angee.workflows.testing.drivers import load_workflow, run_until, start_run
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
    assert step.notes == [
        {"tone": "warning", "message": "Source timed out.", "attempt": 1, "kind": "fetch",
         "data": {"host": "example.test"}},
        {"tone": "info", "message": "Fetched on the second try.", "attempt": 2},
    ]


def test_notes_stay_within_the_cap_and_say_how_many_were_dropped():
    added = [{"tone": "info", "message": f"Note {index}", "attempt": 1} for index in range(step_runs().MAX_NOTES + 5)]
    added[0]["message"] = "x" * (step_runs().MAX_NOTE_MESSAGE + 20)
    added[1]["data"] = {"blob": "y" * step_runs().MAX_NOTE_DATA}

    kept = step_runs().keep_notes([], added)

    assert len(kept) == step_runs().MAX_NOTES
    assert len(kept[0]["message"]) == step_runs().MAX_NOTE_MESSAGE
    assert "data" not in kept[1]
    assert kept[-1] == {"tone": "warning", "message": "6 more notes were not kept.", "attempt": 1}
    assert step_runs().keep_notes(kept, added[:3]) == kept
