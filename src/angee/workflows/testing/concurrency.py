"""Shared workflow race setup for native threaded tests."""

from django.apps import apps
from django.db import close_old_connections, connections

from angee.workflows.runner import runner
from angee.workflows.testing.drivers import load_workflow


def in_connection(fn, *args):
    """Run a worker on its own connection and close it even after a failed assertion."""
    close_old_connections()
    try:
        return fn(*args)
    finally:
        connections.close_all()



def row(run, key=None):
    """Read one durable step without changing the ambient worker principal."""
    query = apps.get_model("workflows", "StepRun").system_queryset().filter(run=run)
    return query.get(node_key=key) if key else query.get()



def fanout(actor, key):
    """Admit two ready branches converging on an explicitly bound join."""
    workflow = load_workflow(
        {
            "nodes": {
                "entry": {"step": "echo", "next": {"done": ["left", "right"]}},
                "left": {"step": "echo", "next": {"done": "join"}},
                "right": {"step": "echo", "next": {"done": "join"}},
                "join": {"step": "echo", "join": "all", "input": {"from": "left"}},
            },
            "results": [{"from": "join"}],
        },
        key=key,
        actor=actor,
    )
    run = apps.get_model("workflows", "WorkflowRun").objects.start(workflow, actor=actor, input={"value": 12})
    assert runner.execute(row(run).pk)
    return run

