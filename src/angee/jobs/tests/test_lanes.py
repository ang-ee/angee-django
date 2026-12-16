"""Publication and worker policy must agree even while producers change settings."""

from types import SimpleNamespace

import pytest
from celery.concurrency import get_implementation
from celery.concurrency.thread import TaskPool
from django.core.checks import run_checks

from angee.jobs import bootsteps
from angee.jobs.enqueue import celery_app
from angee.jobs.kinds import CONTRACTS, JobKind
from angee.jobs.testing import routed_tasks as routed_tasks


def live_queues():
    return {"live-test"}


@pytest.fixture
def lanes(settings):
    settings.ANGEE_JOB_EXPLICIT_QUEUES = {"live": f"{__name__}.live_queues"}
    settings.ANGEE_CONTROL_QUEUE = "control"
    settings.ANGEE_WORKFLOW_QUEUE = "workflows"
    settings.ANGEE_AGENT_QUEUE = "agents"
    settings.ANGEE_BULK_QUEUE = "bulk"
    return settings


@pytest.mark.parametrize("enabled", [False, True])
def test_each_kind_routes_by_exact_name(lanes, routed_tasks, enabled):
    queues = {"agent": "agents", "workflow": "workflows", "bulk": "bulk", "control": "control"}
    if not enabled:
        lanes.ANGEE_AGENT_QUEUE = lanes.ANGEE_WORKFLOW_QUEUE = lanes.ANGEE_BULK_QUEUE = lanes.ANGEE_CONTROL_QUEUE = ""
    lanes.ANGEE_JOB_KINDS = {f"probe.{kind}": kind for kind in (*queues, "default", "live")}
    for name in lanes.ANGEE_JOB_KINDS:
        celery_app.send_task(name, queue="live-test" if name == "probe.live" else None)
    celery_app.send_task("probe.agent.unknown")
    celery_app.send_task("probe.workflow", queue="override")
    assert routed_tasks == [
        *((f"probe.{kind}", queue if enabled else "celery") for kind, queue in queues.items()),
        ("probe.default", "celery"),
        ("probe.live", "live-test"),
        ("probe.agent.unknown", "celery"),
        ("probe.workflow", "override"),
    ]


def test_kind_contracts_cover_all_kinds():
    assert set(CONTRACTS) == set(JobKind) == {"control", "default", "workflow", "agent", "bulk", "live"}
    assert all(c.recovery and c.runtime_bound and c.retries and c.min_grace for c in CONTRACTS.values())


@pytest.mark.parametrize(
    "setting,value",
    [
        ("ANGEE_JOB_KINDS", {"invalid": "unknown"}),
        ("ANGEE_JOB_KINDS", {"probe.*": "bulk"}),
        ("ANGEE_WORKFLOW_QUEUE", "celery"),
        ("ANGEE_AGENT_QUEUE", "bulk"),
        ("ANGEE_CONTROL_QUEUE", "live-test"),
        ("ANGEE_BULK_QUEUE", "shared"),
    ],
)
def test_job_checks_refuse_ambiguous_lanes(lanes, setting, value):
    lanes.ANGEE_WORKFLOW_QUEUE = "shared"
    setattr(lanes, setting, value)
    assert any(e.id.startswith("jobs.E") and setting in e.msg for e in run_checks(tags=["jobs"]))


def test_enabled_lanes_require_rendered_consumers(lanes):
    lanes.ANGEE_AGENT_QUEUE = "turns"
    lanes.ANGEE_BULK_QUEUE = ""
    lanes.ANGEE_JOB_QUEUES = "celery, control , workflows ,agents"
    errors = [e for e in run_checks(tags=["jobs"]) if e.id == "jobs.E003"]
    assert len(errors) == 1
    assert "ANGEE_AGENT_QUEUE" in errors[0].msg and "turns" in errors[0].msg
    for queues in (None, "control,workflows,turns"):
        lanes.ANGEE_JOB_QUEUES = queues
        assert not run_checks(tags=["jobs"])


def test_default_queue_follows_celery_configuration(lanes, monkeypatch):
    monkeypatch.setitem(celery_app.conf, "task_default_queue", "general")
    lanes.ANGEE_AGENT_QUEUE = "general"
    assert any(e.id == "jobs.E002" and "general" in e.msg for e in run_checks(tags=["jobs"]))
    lanes.ANGEE_AGENT_QUEUE = "agents"
    for queues in ("", "general"):
        with pytest.raises(SystemExit, match="general.*default"):
            worker("threads", queues)
    worker("threads", "celery")


class CustomPool(TaskPool):
    pass


def worker(pool, queues):
    if isinstance(pool, str):
        pool = get_implementation(pool)
    selected = dict.fromkeys(queues.split(",")) if queues else {}
    amqp = SimpleNamespace(queues=SimpleNamespace(consume_from=selected))
    assert bootsteps.LaneCheck in celery_app.steps["worker"]
    bootsteps.LaneCheck(SimpleNamespace(app=SimpleNamespace(amqp=amqp), pool_cls=pool))


@pytest.mark.parametrize(
    "pool,queues,reason",
    [
        ("threads", "", "celery.*default"),
        ("threads", "celery", "celery.*default"),
        ("threads", "bulk", "bulk"),
        ("threads", "agents,workflows", "workflows.*workflow"),
        ("threads", "custom-work", "custom-work.*workflow"),
        ("prefork", "live-test", "live-test.*live"),
        ("prefork", "control,live-test", "live-test.*live"),
        ("solo", "custom", "solo"),
        (CustomPool, "agents", "CustomPool"),
        ("gevent", "custom", "gevent"),
        (type("TaskPool", (), {"__module__": "celery.concurrency.eventlet"}), "custom", "eventlet"),
    ],
)
def test_incompatible_subscription_refused(lanes, pool, queues, reason):
    lanes.ANGEE_BULK_QUEUE = ""
    lanes.ANGEE_WORKFLOW_QUEUE = "custom-work"
    with pytest.raises(SystemExit, match=reason):
        worker(pool, queues)


@pytest.mark.parametrize(
    "pool,queues",
    [
        ("threads", "agents"),
        ("threads", "control,agents,custom"),
        ("threads", "live-test"),
        ("processes", "celery,workflows,agents,bulk"),
        ("prefork", "control,custom"),
        ("prefork", ""),
    ],
)
def test_compatible_subscription_starts(lanes, pool, queues):
    worker(pool, queues)


@pytest.mark.parametrize("queues", ["celery", "agents", "current-agents"])
def test_turn_grace_uses_effective_delay(lanes, queues):
    lanes.ANGEE_AGENT_QUEUE = "current-agents"
    lanes.ANGEE_JOBS_DRAIN_DELAY = 31
    worker("prefork", queues)
    lanes.ANGEE_JOBS_STOP_GRACE = "60"
    worker("threads", "control")
    with pytest.raises(SystemExit, match="ANGEE_JOBS_STOP_GRACE"):
        worker("prefork", queues)
    lanes.ANGEE_JOBS_DRAIN_DELAY = "30"
    worker("prefork", queues)
