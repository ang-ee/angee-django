"""Neutral step implementations used by the L0/L1 workflow proofs."""

from datetime import timedelta

import pytest
from django.apps import apps
from pydantic import BaseModel

from angee.workflows.awaits import AwaitRunInput
from angee.workflows.steps import Retryable, RetryPolicy, Step
from angee.workflows.testing.drivers import load_workflow, run_until, start_run


class Value(BaseModel):
    """A scalar envelope passed between nodes."""

    value: int = 0


class RouteConfig(BaseModel):
    """The declared branch chosen by the fixture step."""

    outcome: str = "done"


class Echo(Step[Value, Value, None]):
    """Return the admitted scalar unchanged."""

    key = "echo"

    def run(self, ctx):
        """Complete using the parsed input."""
        return ctx.done(ctx.input)


class Route(Step[Value, Value, RouteConfig]):
    """Choose a declared named outcome from config."""

    key = "route"
    outcomes = {"done": "Done", "left": "Left", "right": "Right"}

    def run(self, ctx):
        """Emit the configured outcome."""
        return ctx.done(ctx.input, outcome=ctx.config.outcome)


class Pause(Step[Value, Value, None]):
    """Wait once, preserving a checkpoint and stable idempotency identity."""

    key = "pause"

    def run(self, ctx):
        """Return after a due time wake."""
        if ctx.state:
            return ctx.done(ctx.input)
        return ctx.wait(until=ctx.now - timedelta(seconds=1), state={"resumed": True})


class Retry(Step[Value, Value, None]):
    """Fail transiently for as many attempts as the input value, then complete in the same step row."""

    key = "retry"
    retry = RetryPolicy(max_attempts=2, backoff=timedelta())

    def run(self, ctx):
        """Exercise attempt counters independently of dispatches."""
        if ctx.attempt.number <= ctx.input.value:
            raise Retryable("Try again.")
        return ctx.done(ctx.input)


class Reject(Step[Value, Value, None]):
    """Fail permanently so routing can recover through error."""

    key = "reject"

    def run(self, ctx):
        """Produce the built-in failure outcome."""
        return ctx.fail("Rejected by the fixture.")


class Visible(Step[Value, Value, None]):
    """Count plain ORM rows under the execution actor."""

    key = "visible"

    def run(self, ctx):
        """Read without an explicit actor or system queryset."""
        return ctx.done({"value": apps.get_model("knowledge", "Vault").objects.count()})


@pytest.fixture
def workflow_step_classes(register_step):
    """Contribute neutral steps through the normal registry setting."""
    for step in (Echo, Route, Pause, Retry, Reject, Visible):
        register_step(step)


def document(*keys, step="echo"):
    """Build a linear declaration with a result producer."""
    return {
        "nodes": {
            key: {"step": step, **({"next": {"done": keys[index + 1]}} if index + 1 < len(keys) else {})}
            for index, key in enumerate(keys)
        },
        "results": [{"from": keys[-1]}],
    }


@pytest.fixture
def child_graph(execution, register_step):
    """Build parents whose child admission is performed by a real claimed step."""
    actor, sent = execution
    admitted = []

    def build(*, relation="owned", await_child=True, repeat=False, next_page=False, request_key=None, subject=None,
              subject_model="", run_actor=None, grant_child=True, child_step="echo"):
        child_workflow = load_workflow(
            document("entry", step=child_step), key=f"child-{len(admitted)}", actor=actor,
            subject_model=subject_model,
        )

        class StartChild(Step[Value, AwaitRunInput, None]):
            """Start again after a time wait when exercising derived-key replay."""

            key = "start_child"

            def run(self, ctx):
                child = ctx.start_run(
                    child_workflow, input=ctx.input.model_dump(), relation=relation,
                    request_key=request_key, subject=subject,
                )
                admitted.append(child)
                if repeat and not ctx.state:
                    if next_page:
                        return ctx.next_page({"again": True})
                    return ctx.wait(until=ctx.now - timedelta(seconds=1), state={"again": True})
                return ctx.done({"run_id": str(child.sqid)})

        class Finish(Step[None, None, None]):
            """Close every observed child outcome without requiring a value on cancellation."""

            key = "finish_child"

            def run(self, ctx):
                return ctx.done(ctx.input)

        register_step(StartChild)
        register_step(Finish)
        nodes = {"start": {"step": StartChild.key}}
        if await_child:
            nodes["start"]["next"] = {"done": "await"}
            nodes["await"] = {
                "step": "await_run", "config": {"expects": child_workflow.key},
                "next": {outcome: "finish" for outcome in ("done", "error", "canceled", "interrupted")},
            }
            nodes["finish"] = {"step": Finish.key}
        parent_workflow = load_workflow({"nodes": nodes}, key=f"parent-{len(admitted)}", actor=actor)
        if run_actor is not None:
            parent_workflow.with_actor(actor).grant_record_access("starter", run_actor)
            if grant_child:
                child_workflow.with_actor(actor).grant_record_access("starter", run_actor)
        runs = apps.get_model("workflows", "WorkflowRun").objects
        parent = runs.start(parent_workflow, actor=run_actor or actor, input={"value": 7})
        return parent, child_workflow

    return actor, sent, admitted, build


class MapEcho(Step[None, None, None]):
    """Return each item's JSON through the same contract as a normal body."""

    key = "map_echo"

    def run(self, ctx):
        return ctx.done(ctx.input)



@pytest.fixture
def map_steps(register_step):
    """Restore the registered fixture body after each test and worker."""
    register_step(MapEcho)



def map_document(body=MapEcho.key, *, routed=False, body_input=None):
    """Declare a map, optionally handling its partial failure through a successor."""
    nested = {"step": body}
    if body_input is not None:
        nested["input"] = body_input
    node = {"step": "map", "body": nested}
    nodes = {"items": node}
    if routed:
        node["next"] = {"done": "collect", "failed": "collect"}
        nodes["collect"] = {"step": MapEcho.key}
    return {"nodes": nodes, "results": [{"from": "collect" if routed else "items"}]}



def start_map(actor, items, **kwargs):
    """Reach the real map wait, before any of its body rows execute."""
    workflow = load_workflow(map_document(**kwargs), actor=actor)
    run = start_run(workflow, actor=actor, input={"items": items})
    run_until(run, node="items.body")
    return run, apps.get_model("workflows", "StepRun").system_queryset().get(run=run, node_key="items")



def body_rows(run):
    """Read body identities in the declared item order."""
    rows = apps.get_model("workflows", "StepRun").system_queryset()
    return rows.filter(run=run, node_key="items.body").order_by("map_index")

