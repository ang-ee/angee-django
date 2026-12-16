"""Exercise the console field and real 7a deadline with no network or provider I/O."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from threading import Event, current_thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import strawberry
from django.core.cache import cache, caches
from kombu import Connection
from rebac import ObjectRef, SubjectRef
from strawberry.schema.config import StrawberryConfig

from angee.jobs.inflight import Domain
from angee.operator import schema as operator

FIELDS = """
  freshness collecting age_seconds coverage findings
  workers { role node classification pool concurrency queues active reserved scheduled }
  queues { name ready consumers kinds routed_by }
  inflight { key count age_seconds seconds_to_deadline }
  beat { name state age_seconds stale }
  unacked
"""
ACTOR = SubjectRef.of("auth/user", "admin")


@pytest.fixture(autouse=True)
def admin(settings, monkeypatch):
    settings.CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
    cache.clear()
    monkeypatch.setenv("CELERY_BROKER_URL", "redis://:SECRET-PW@broker.invalid/5")
    monkeypatch.setattr(operator, "current_actor", lambda: ACTOR)
    monkeypatch.setattr(operator, "backend", lambda: "backend")
    gate = Mock(return_value=SimpleNamespace(allowed=True))
    monkeypatch.setattr(operator, "check_field_access", gate)
    monkeypatch.setattr(Connection, "ensure_connection", Mock(side_effect=OSError("SECRET-PW")))
    monkeypatch.setattr(Domain, "collect", Mock())
    return gate


def query(refresh=True):
    from angee.operator_jobs.schema import JobsQuery

    schema = strawberry.Schema(query=JobsQuery, config=StrawberryConfig(auto_camel_case=False))
    args = "(refresh: null)" if refresh is None else "(refresh: true)" if refresh else ""
    result = schema.execute_sync(f"{{ jobsStatus{args} {{ {FIELDS} }} }}")
    assert result.errors is None
    return result.data["jobsStatus"]


def test_nullable_refresh_does_not_collect():
    assert query(None)["freshness"] == "unknown"
    Domain.collect.assert_not_called()


@pytest.mark.parametrize("actor", [None, ACTOR])
@pytest.mark.parametrize("refresh", [False, True])
def test_denied_before_cache(actor, refresh, admin, monkeypatch):
    monkeypatch.setattr(operator, "current_actor", lambda: actor)
    admin.return_value.allowed = False
    for method in ("get", "add"):
        monkeypatch.setattr(caches["default"], method, Mock(side_effect=AssertionError("unauthorized cache access")))
    assert query(refresh) is None
    assert admin.call_count == int(actor is not None)


def test_admin_checked_for_each_read_and_refresh(admin):
    assert query(False)["freshness"] == "unknown"
    assert query()["freshness"] == "fresh"
    assert query(False)["freshness"] == "fresh"
    assert query()["freshness"] == "fresh"
    assert admin.call_count == 4
    admin.assert_called_with(
        "backend", subject=ACTOR, resource=ObjectRef("operator/connection", "default"), action="read"
    )
    admin.return_value.allowed = False
    assert query() is None


def test_single_flight(monkeypatch):
    entered, finish = Event(), Event()

    def blocked(*args, **kwargs):
        assert current_thread().daemon
        entered.set()
        finish.wait(4)

    collect = Mock(side_effect=blocked)
    monkeypatch.setattr(Domain, "collect", collect)
    with ThreadPoolExecutor() as pool:
        first = pool.submit(query)
        try:
            assert entered.wait(2)
            second = query()
            assert second["freshness"] == "unknown" and second["collecting"]
        finally:
            finish.set()
        assert first.result()["freshness"] == "fresh"
    collect.assert_called_once()


def test_floor_age_and_ttl(monkeypatch):
    from angee.operator_jobs import status

    clock = Mock(return_value=100.0)
    monkeypatch.setattr(status, "time", clock)
    write = Mock(wraps=cache.set)
    monkeypatch.setattr(caches["default"], "set", write)
    assert query()["freshness"] == "fresh"
    assert write.call_args.kwargs["timeout"] == 300
    clock.return_value += 14.99
    assert query()["freshness"] == "fresh"
    assert Domain.collect.call_count == 1
    clock.return_value += 1
    old = query(False)
    assert old["freshness"] == "stale" and old["age_seconds"] == pytest.approx(15.99)
    assert query()["freshness"] == "fresh"
    assert Domain.collect.call_count == 2


def test_timeout_unknown_and_live_thread_blocks_next_refresh(monkeypatch):
    from angee.operator_jobs import status

    assert status.DEADLINE == 8
    monkeypatch.setattr(status, "DEADLINE", 0.1)
    finish = Event()
    threads = []

    def stuck(*args, **kwargs):
        threads.append(current_thread())
        finish.wait(4)

    monkeypatch.setattr(Domain, "collect", stuck)
    try:
        assert query()["freshness"] == "unknown"
        assert query(False)["freshness"] == "unknown"
        cache.clear()  # even beyond both the snapshot and lease lifetime
        assert query()["freshness"] == "unknown"
        assert len(threads) == 1 and threads[0].is_alive()
    finally:
        finish.set()
        for thread in threads:
            thread.join(1)


def test_replaced_lease_is_neither_deleted_nor_published_over(monkeypatch):
    from angee.operator_jobs.status import cache_key

    lock = cache_key() + ":lock"
    add = Mock(wraps=cache.add)
    monkeypatch.setattr(caches["default"], "add", add)
    monkeypatch.setattr(Domain, "collect", lambda *a, **kw: cache.set(lock, "successor"))
    result = query()
    assert add.call_args.args[0] == lock and add.call_args.kwargs["timeout"] == 30
    assert cache.get(lock) == "successor"
    assert result["collecting"] and result["freshness"] == "unknown"


def test_key_scopes_broker_database_normalized_layout_and_routes(settings, monkeypatch):
    from angee.operator_jobs.status import cache_key

    settings.ANGEE_JOB_LAYOUT = "worker=prefork:b,a"
    key = cache_key()
    assert re.fullmatch("angee:jobs:status:v1:[a-f0-9]{16}", key)
    settings.ANGEE_JOB_LAYOUT = "worker=prefork:a,b"
    assert cache_key() == key
    for field in ("NAME", "HOST", "PORT"):
        with monkeypatch.context() as patch:
            patch.setitem(settings.DATABASES["default"], field, "other")
            assert cache_key() != key
    with monkeypatch.context() as patch:
        patch.setenv("CELERY_BROKER_URL", "redis://other.invalid")
        assert cache_key() != key
    settings.ANGEE_JOB_LAYOUT = "worker=prefork:a"
    assert cache_key() != key
    settings.ANGEE_JOB_LAYOUT = "worker=prefork:a,b"
    settings.ANGEE_CONTROL_QUEUE = "other"
    assert cache_key() != key


@pytest.mark.parametrize("failure", [False, True])
def test_graphql_and_cache_redaction(failure, monkeypatch, caplog):
    from angee.jobs import status as jobs
    from angee.operator_jobs.status import cache_key

    sample = dict(
        coverage=0,
        findings=[],
        broker="ok",
        unacked=1,
        raw="SECRET-REPLY",
        workers=[
            dict(
                role="worker",
                node="w",
                classification="ok",
                pool="threads",
                concurrency=2,
                queues=["a"],
                per_queue={"a": dict(active=1, reserved=2, scheduled=3)},
                active=[dict(name="task", args="SECRET-ARG")],
            )
        ],
        queues={"a": dict(ready=4, kinds=[], consumers=["w"], routed_by=[], payload="SECRET-PAYLOAD")},
        inflight={
            "turns.pending": dict(count=2, age_seconds=7, sample=[("SECRET-SQID", "SECRET-ROW")], note="SECRET-PROMPT")
        },
        beat={"tick": dict(state="disabled", error="SECRET-ERROR")},
    )
    monkeypatch.setattr(
        jobs, "snapshot", Mock(return_value=sample, side_effect=OSError("SECRET-PW") if failure else None)
    )
    result = query()
    if failure:
        assert result["freshness"] == "unknown"
    else:
        assert result["workers"][0]["scheduled"] == 3
        assert result["inflight"][0]["age_seconds"] == 7
        assert result["coverage"] == "certified"
    assert "SECRET-" not in json.dumps(result) + repr(cache.get(cache_key())) + caplog.text
