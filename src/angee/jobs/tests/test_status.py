"""Snapshot contracts over the actual management command and fake broker boundaries."""

import hashlib
import json
import logging
import os
import threading
import time
from contextlib import nullcontext
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import kombu
import pytest
from celery.app.control import Control
from celery.concurrency.thread import TaskPool
from celery.worker import state
from celery.worker.control import Panel
from django.core.management import call_command
from kombu import Connection

from angee.jobs.celery import app
from angee.jobs.testing import run_worker

GENERAL = "worker=prefork:celery,workflows,agents,bulk"
CONTROL = "control=threads:control"
LAYOUT = f"{GENERAL};{CONTROL}"
NORMAL = "control=threads:control;worker=prefork:agents,bulk,celery,workflows"
ROUTING = {"control": "control", "agent": "", "workflow": "", "bulk": ""}
URL = "redis://:SECRET-PW@broker.invalid/5"
FIELDS = {"v", "role", "pid", "layout", "routing", "pool", "concurrency", "queues", "per_queue", "active"}


def fingerprint(layout=NORMAL):
    return hashlib.sha256(layout.encode()).hexdigest()[:12]


def replies(layout=LAYOUT, routing=ROUTING):
    roles = {}
    for entry in layout.split(";"):
        role, spec = entry.split("=")
        pool, queues = spec.split(":")
        roles[role] = (pool, queues.split(","))
    normalized = ";".join(f"{k}={p}:{','.join(sorted(q))}" for k, (p, q) in sorted(roles.items()))
    return [
        {
            f"{role}@host": dict(
                v=1,
                role=role,
                pid=1,
                layout=fingerprint(normalized),
                routing=routing.copy(),
                pool=pool,
                concurrency=2,
                queues=queues,
                per_queue={},
                active=[],
            )
        }
        for role, (pool, queues) in roles.items()
    ]


@pytest.fixture
def broker(settings, monkeypatch, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    settings.ANGEE_JOB_LAYOUT = LAYOUT
    settings.ANGEE_CONTROL_QUEUE = "control"
    settings.ANGEE_JOB_QUEUES = "custom,celery"
    monkeypatch.setenv("CELERY_BROKER_URL", URL)
    channel = Mock(unacked_key="unacked")
    channel.conn_or_acquire.return_value = nullcontext(channel.client)
    channel.client.hlen.return_value = 1
    channel.client.hscan.return_value = (0, {b"tag": b'[{"body":"SECRET-PAYLOAD"},"","bulk"]'})
    channel._size.return_value = 0
    fake = SimpleNamespace(channel=channel, replies=replies(), connect=Mock(), close=Mock(), calls=[])

    def broadcast(control, command, *, reply, timeout, limit, connection, callback):
        fake.calls.append((command, reply, timeout, limit, connection, control.mailbox.producer_pool))
        for body in fake.replies:
            callback(body)

    monkeypatch.setattr(Control, "broadcast", broadcast)
    monkeypatch.setattr(Connection, "ensure_connection", fake.connect)
    monkeypatch.setattr(Connection, "default_channel", channel)
    monkeypatch.setattr(Connection, "close", fake.close)
    yield fake
    captured = capsys.readouterr()
    assert "SECRET-" not in captured.out + captured.err + caplog.text


def status(*args, check=True, as_json=True):
    out, err = StringIO(), StringIO()
    code = 0
    try:
        call_command(
            "jobs",
            "status",
            *(["--check", "coverage"] if check else []),
            *(["--json"] if as_json else []),
            *args,
            stdout=out,
            stderr=err,
        )
    except SystemExit as exc:
        code = exc.code
    assert "SECRET-" not in out.getvalue() + err.getvalue()
    return code, json.loads(out.getvalue()) if as_json else out.getvalue()


def test_isolated_inspect_and_complete_scan(broker, monkeypatch):
    assert logging.getLogger("kombu").isEnabledFor(logging.DEBUG)
    monkeypatch.setenv("CELERY_BROKER_URL", URL.replace("redis:", "rediss:"))
    broker.channel.client.hscan.side_effect = [
        (7, {b"a": b'[{},"","bulk"]'}),
        (0, {b"a": b'[{},"","bulk"]', b"b": b'[{},"","control"]'}),
    ]
    code, result = status()
    assert code == result["coverage"] == 0
    assert result["layout"] == NORMAL and result["fingerprint"] == fingerprint()
    assert result["routing"] == ROUTING
    assert result["unacked_by_queue"] == {"bulk": 1, "control": 1}
    assert result["queues"]["custom"]["ready"] == 0
    assert result["queues"]["control"]["consumers"] == ["control@host"]
    assert result["queues"]["control"]["kinds"] == ["control"]
    assert result["queues"]["control"]["routed_by"] == ["control"]
    (call,) = broker.calls
    assert call[:4] == ("angee_jobs", True, 1, None)
    conn = call[4]
    assert call[5] is None and conn.ssl and conn.virtual_host == "5"
    assert conn.transport_options["socket_timeout"] == 2
    assert conn.transport_options["socket_connect_timeout"] == 1
    assert conn.transport.Channel.sweep_bindings(None) == 0
    qos = conn.transport.Channel.QoS
    assert not qos.restore_at_shutdown
    assert qos.restore_visible(None) is qos.restore_unacked(None) is None
    broker.connect.assert_called_once_with(max_retries=1)
    broker.close.assert_called_once()
    broker.channel.client.hscan.assert_called_with("unacked", cursor=7, count=500)


def test_late_reply_never_writes_unacked(broker):
    assert status()[0] == 0
    transport = broker.calls[0][4].transport
    # Simulate Channel.close reading a BRPOP after the reply consumer was cancelled.
    channel = object.__new__(transport.Channel)
    channel._qos = None
    channel.conn_or_acquire = MagicMock()
    transport.channels = [channel]
    transport._reject_inbound_message(
        {"properties": {"delivery_tag": "late", "delivery_info": {"exchange": "reply", "routing_key": "ticket"}}}
    )
    channel.qos.ack("late")
    channel.qos.restore_by_tag("late")
    channel.conn_or_acquire.assert_not_called()


@pytest.mark.parametrize(
    "layout",
    [None, "", "bad", "a=bad:q", "=threads:q", "a=threads:", "a=threads:q,q", "a=threads:q,", LAYOUT + ";" + GENERAL],
)
def test_invalid_or_missing_layout(broker, settings, layout):
    settings.ANGEE_JOB_LAYOUT = layout
    assert status()[0] == 2
    code, result = status(check=False)
    assert code == 0 and "service destroy" not in str(result)
    assert status("--layout", NORMAL)[0] == 0


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "duplicate_node",
        "duplicate_role",
        "extra",
        "no_role",
        "older_worker",
        "worker_error",
        "malformed",
        "bad_body",
        "bad_node",
    ],
)
def test_incomplete_worker_inventory(broker, case):
    first, second = broker.replies
    if case == "missing":
        broker.replies.pop()
    elif case == "duplicate_node":
        broker.replies[1] = {"worker@host": second["control@host"]}
    elif case == "duplicate_role":
        broker.replies.append({"another": first["worker@host"]})
    elif case in ("extra", "no_role"):
        broker.replies.append({"another": dict(first["worker@host"], role="old" if case == "extra" else None)})
    elif case == "bad_node":
        broker.replies.append({URL: {"error": "SECRET-REPLY"}})
    else:
        broker.replies.append(
            {
                "older": {
                    "older_worker": {"error": "KeyError('angee_jobs')"},
                    "worker_error": {"v": 1, "error": "SECRET-REPLY"},
                    "malformed": {"v": 1, "raw": "SECRET-REPLY"},
                    "bad_body": "SECRET-REPLY",
                }[case]
            }
        )
    code, result = status()
    assert code == 2
    if case.startswith("duplicate"):
        assert sum(w["classification"] == "duplicate" for w in result["workers"]) == 2
    if case in ("older_worker", "worker_error", "malformed"):
        assert case in {w["classification"] for w in result["workers"]}
    code, diagnostic = status(check=False, as_json=False)
    assert code == 0 and "worker@host" in diagnostic
    if case == "missing":
        assert "not answering" in diagnostic
    if case == "older_worker":
        assert "older_worker" in diagnostic and "unobservable" in diagnostic


@pytest.mark.parametrize(
    "field,value",
    [
        ("v", True),
        ("v", 2),
        ("pid", "1"),
        ("role", 42),
        ("concurrency", False),
        ("queues", ["a", 1]),
        ("layout", "SECRET-REPLY"),
        ("pool", "SECRET-REPLY"),
        ("routing", {}),
        ("routing", dict(ROUTING, extra="")),
        ("per_queue", {"bulk": dict(active=True, reserved=0, scheduled=0)}),
        ("active", [dict(name="task", started=None, queue="q", args="SECRET-ARG")]),
        ("active", [dict(name="task", started=None, queue="q")] * 51),
        ("prompt", "SECRET-PROMPT"),
    ],
)
def test_strict_reply_allowlist(broker, field, value):
    broker.replies[0]["worker@host"][field] = value
    code, result = status()
    assert code == 2 and result["workers"][0]["classification"] == "malformed"


@pytest.mark.parametrize(
    "case,expected",
    [
        ("queues", 1),
        ("pool", 1),
        ("layout", 1),
        ("routing", 1),
        ("fixed", 1),
        ("live", 1),
        ("incompatible", 1),
        ("backlog", 1),
        ("custom_worker", 2),
        ("custom_local", 2),
    ],
)
def test_coverage_verdict(broker, settings, case, expected):
    general = broker.replies[0]["worker@host"]
    if case == "queues":
        general["queues"].append("other")
    if case == "pool":
        broker.replies[1]["control@host"]["pool"] = "prefork"
    if case == "layout":
        general["layout"] = "0" * 12
    if case == "routing":
        general["routing"]["agent"] = "agents"
    if case in ("fixed", "incompatible"):
        settings.ANGEE_JOB_LAYOUT = (
            LAYOUT.replace(",bulk", "") if case == "fixed" else LAYOUT.replace("prefork", "threads")
        )
        broker.replies = replies(settings.ANGEE_JOB_LAYOUT)
    if case == "live":
        settings.ANGEE_JOB_EXPLICIT_QUEUES = {"live": f"{__name__}.live"}
    if case == "backlog":
        broker.channel._size.side_effect = lambda queue: int(queue == "custom")
    if case == "custom_worker":
        general["routing"]["workflow"] = "custom"
    if case == "custom_local":
        settings.ANGEE_AGENT_QUEUE = "custom"
    code, result = status()
    assert code == result["coverage"] == expected
    assert result["findings"]
    if case == "queues":
        assert result["queues"]["other"]["ready"] == 0


def live():
    return {"live-session"}


def test_custom_default_still_requires_celery(broker, settings, monkeypatch):
    monkeypatch.setitem(app.conf, "task_default_queue", "general")
    settings.ANGEE_JOB_LAYOUT = LAYOUT.replace("celery", "general")
    broker.replies = replies(settings.ANGEE_JOB_LAYOUT)
    assert status()[0] == 1


def test_invalid_local_names_are_never_printed(broker, settings):
    settings.ANGEE_JOB_QUEUES = URL
    settings.ANGEE_AGENT_QUEUE = URL
    assert status()[0] == 2
    assert status(as_json=False)[0] == 2


def test_unknown_inventory_source_is_redacted(broker, settings):
    settings.ANGEE_JOB_EXPLICIT_QUEUES = {"live": "SECRET-PROMPT"}
    assert status()[0] == 2


def write_render(tmp_path, layout):
    manifest = tmp_path / "angee.yaml"
    manifest.write_text(
        f"services:\n  django:\n    env:\n      ANGEE_JOB_LAYOUT: '{layout}'\n      ANGEE_CONTROL_QUEUE: control\n"
    )
    return str(manifest)


def test_render_rejects_stale_shell_and_workers(broker, settings, tmp_path):
    staged = LAYOUT + ";bulk=prefork:bulk"
    dedicated = staged.replace(",bulk", "")
    settings.ANGEE_JOB_LAYOUT = dedicated
    settings.ANGEE_BULK_QUEUE = "bulk"
    broker.replies = replies(dedicated, dict(ROUTING, bulk="bulk"))
    assert status()[0] == 0  # The old shell and the unrestarted workers agree.
    args = ("--layout-from", write_render(tmp_path, staged))
    code, result = status(*args)
    assert code == 2 and "checker layout differs from render" in result["findings"]
    settings.ANGEE_JOB_LAYOUT = staged
    assert status(*args)[0] == 2  # Shell routing is still stale.
    settings.ANGEE_BULK_QUEUE = ""
    assert status(*args)[0] == 1  # Only the workers are stale now.
    broker.replies = replies(staged)
    assert status(*args)[0] == 0


def test_render_uses_normalized_layout(broker, settings, tmp_path):
    manifest = write_render(tmp_path, NORMAL)
    for layout in (LAYOUT, None):
        settings.ANGEE_JOB_LAYOUT = layout
        assert status("--layout-from", manifest)[0] == 0
    call_command("jobs", "status", "--check", "coverage", layout_from=manifest, stdout=StringIO())


@pytest.mark.parametrize(
    "content", [None, "SECRET-REPLY: [", "services: {}", "services: {django: {env: {ANGEE_JOB_LAYOUT: []}}}"]
)
def test_bad_render_never_falls_back_to_shell(broker, tmp_path, content):
    manifest = tmp_path / "angee.yaml"
    if content is not None:
        manifest.write_text(content)
    for as_json in (True, False):
        assert status("--layout-from", str(manifest), as_json=as_json)[0] == 2
    broker.connect.assert_not_called()


def test_staged_enable_and_bulk_removal(broker, settings):
    staged = LAYOUT + ";bulk=prefork:bulk"
    dedicated = staged.replace(",bulk", "")
    for layout, routing in [(LAYOUT, ""), (staged, ""), (dedicated, "bulk")]:
        settings.ANGEE_BULK_QUEUE = routing
        settings.ANGEE_JOB_LAYOUT = layout
        broker.replies = replies(layout, dict(ROUTING, bulk=routing))
        assert status()[0] == 0
    settings.ANGEE_JOB_LAYOUT = staged
    settings.ANGEE_BULK_QUEUE = ""
    old = broker.replies[0]
    broker.replies = replies(staged)
    broker.replies[0] = old
    assert status()[0] == 1
    broker.replies = replies(staged)
    assert status()[0] == 0
    settings.ANGEE_JOB_LAYOUT = LAYOUT
    broker.replies = replies(LAYOUT) + broker.replies[-1:]
    code, result = status(as_json=False)
    assert code == 2 and "service destroy" in result
    broker.replies.pop()
    assert status()[0] == 0
    assert status("--layout", NORMAL)[0] == 0


@pytest.mark.parametrize("case", ["amqp", "sentinel", "prefix", "no_ack", "5.7.1", "5.7.0rc1", "5.8.0"])
def test_unsupported_broker(broker, monkeypatch, case):
    if case == "prefix":
        monkeypatch.setitem(app.conf.broker_transport_options, "global_keyprefix", "private")
    elif case == "no_ack":
        monkeypatch.setitem(app.conf.broker_transport_options, "ack_emulation", False)
    elif case.startswith("5."):
        monkeypatch.setattr(kombu, "__version__", case)
    else:
        monkeypatch.setenv("CELERY_BROKER_URL", URL.replace("redis", case))
    assert status()[0] == 2
    code, diagnostic = status(check=False, as_json=False)
    assert code == 2 and "unsupported" in diagnostic
    assert "not answering" not in diagnostic
    assert not broker.connect.called


@pytest.mark.parametrize(
    "case", ["connect", "broadcast", "depth", "scan", "decode", "iterations", "fields", "bytes", "time", "deadline"]
)
def test_unknown_evidence_is_redacted(broker, case, monkeypatch):
    from angee.jobs import status as collector

    now = 0
    monkeypatch.setattr(collector, "monotonic", lambda: now)
    error = RuntimeError(f"{URL} SECRET-PROMPT SECRET-REPLY")
    scan = broker.channel.client.hscan
    if case == "connect":
        broker.connect.side_effect = error
    if case == "broadcast":
        monkeypatch.setattr(Control, "broadcast", Mock(side_effect=error))
    if case == "depth":
        broker.channel._size.side_effect = error
    if case == "scan":
        scan.side_effect = error
    if case == "decode":
        scan.return_value = (0, {b"tag": b"SECRET-PAYLOAD"})
    if case == "iterations":
        scan.return_value = (1, {})
    if case == "fields":
        scan.return_value = (0, {str(i): b'[{},"","bulk"]' for i in range(20001)})
    if case == "bytes":
        scan.return_value = (0, {b"tag": b'[{},"","bulk"]' + b" " * (32 * 1024**2)})
    if case == "time":

        def late(*args, **kwargs):
            nonlocal now
            now += 2.1
            return 0, {}

        scan.side_effect = late
    if case == "deadline":
        first = broker.replies[0]

        def delayed():
            nonlocal now
            now += 11
            yield first

    for as_json in (True, False):
        if case == "deadline":
            broker.replies = delayed()
        code, data = status(as_json=as_json)
        assert code == 2
        if as_json:
            assert data["unacked_by_queue"] is None
            if case == "deadline":
                assert "worker@host" in str(data) and "deadline" in str(data)
            if case == "connect":
                assert "RuntimeError" in str(data)
                assert data["workers"] == []
    if case == "iterations":
        assert scan.call_count == 2000


def test_cli_abandons_stalled_connection(broker):
    release = threading.Event()
    broker.connect.side_effect = lambda **kwargs: release.wait(4)
    start = time.monotonic()
    try:
        code, data = status("--timeout", "0.05", check=False)
        assert code == 2 and "deadline" in str(data)
        assert time.monotonic() - start < 2
    finally:
        release.set()


@pytest.mark.django_db
def test_panel_in_memory_only(settings, monkeypatch, django_assert_num_queries, caplog):
    caplog.set_level(logging.DEBUG)
    assert logging.getLogger("kombu").isEnabledFor(logging.DEBUG)
    settings.ANGEE_JOB_ROLE = "control"
    settings.ANGEE_JOB_LAYOUT = LAYOUT
    settings.ANGEE_CONTROL_QUEUE = "control"

    class Request:
        args = kwargs = "SECRET-ARG"
        time_start = 123.5

        def __init__(self, name, key):
            self.name = name
            self.delivery_info = {"routing_key": key}

        def info(self, *args, **kwargs):
            pytest.fail("Request.info would expose arguments")

    active = Request("registered", "control")
    monkeypatch.setattr(state, "active_requests", {active, Request("SECRET-ARG", "control")})
    monkeypatch.setattr(state, "reserved_requests", {*state.active_requests, Request("", None)})
    monkeypatch.setattr(state, "scheduled_requests", {Request("rate-limited", "control")})
    consumer = SimpleNamespace(
        pool=TaskPool(limit=2),
        task_consumer=SimpleNamespace(queues=[SimpleNamespace(name="control", arguments={"text": "SECRET-ARG"})]),
    )
    panel = SimpleNamespace(consumer=consumer, app=SimpleNamespace(tasks={"registered": active}))
    handler = Panel.data["angee_jobs"]
    with django_assert_num_queries(0):
        result = handler(panel)
    assert result.keys() == FIELDS
    assert result["role"] == "control" and result["layout"] == fingerprint()
    assert result["pool"] == "threads" and result["concurrency"] == 2
    assert result["queues"] == ["control"] and result["routing"] == ROUTING
    assert result["per_queue"] == {
        "control": dict(active=2, reserved=0, scheduled=1),
        "?": dict(active=0, reserved=1, scheduled=0),
    }
    assert sorted(result["active"], key=lambda row: row["name"]) == [
        dict(name=name, queue="control", started=123.5) for name in ("registered", "unregistered")
    ]
    assert "SECRET-" not in json.dumps(result)
    monkeypatch.setattr(state, "active_requests", {Request("", "q") for _ in range(51)})
    assert len(handler(panel)["active"]) == 50
    assert handler(panel)["per_queue"]["q"]["active"] == 51
    consumer.pool = object()
    assert handler(panel)["error"] == "AttributeError"

    class Broken:
        @property
        def consumer(self):
            raise RuntimeError("SECRET-REPLY")

    assert handler(Broken()) == {"v": 1, "error": "RuntimeError"}
    assert "SECRET-" not in caplog.text


def test_panel_retries_concurrent_request_changes(monkeypatch):
    consumer = SimpleNamespace(pool=TaskPool(limit=1), task_consumer=SimpleNamespace(queues=[]))
    panel = SimpleNamespace(consumer=consumer)
    changing = MagicMock()
    changing.__iter__.side_effect = [RuntimeError("changed size"), iter(())]
    monkeypatch.setattr(state, "active_requests", changing)
    handler = Panel.data["angee_jobs"]
    assert handler(panel)["active"] == []
    changing.__iter__.side_effect = [RuntimeError("changed size")] * 3
    assert handler(panel) == {"v": 1, "error": "RuntimeError"}


@pytest.mark.slow
@pytest.mark.django_db(transaction=True)
def test_redis_snapshot_never_restores(tmp_path, monkeypatch):
    url = os.environ.get("ANGEE_TEST_CHANNEL_REDIS_URL")
    if not url:
        pytest.skip("Requires ANGEE_TEST_CHANNEL_REDIS_URL pointing to disposable Redis")
    monkeypatch.setenv("ANGEE_JOB_ROLE", "probe")
    monkeypatch.setenv("ANGEE_JOB_LAYOUT", "probe=threads:probe")
    run_worker(tmp_path, REDIS_PROBE, pool="threads", queues=["probe"], broker=url, remote_control=True)
    result = json.loads((tmp_path / "snapshot").read_text())
    (worker,) = result["workers"]
    assert worker["classification"] == "ok" and worker["role"] == "probe"
    assert worker.keys() == FIELDS | {"classification", "node"}
    assert result["queues"]["bulk"]["ready"] == 1
    assert result["unacked_by_queue"] == {"bulk": 1}


REDIS_PROBE = """
import json, os, signal, threading, time
from pathlib import Path
from celery.signals import worker_ready
from redis import Redis
from angee.jobs.celery import app
from angee.jobs.status import snapshot
from kombu.transport.redis import Channel

# The real worker has its own visibility sweep. Keep it away from the evidence
# keys while leaving the control exchange in the same disposable database.
options = app.conf.broker_transport_options
app.conf.broker_transport_options = dict(options, unacked_key="probe-hash",
    unacked_index_key="probe-index", unacked_mutex_key="probe-mutex")

@worker_ready.connect
def ready(**kwargs):
    threading.Thread(target=probe, daemon=True).start()

def probe():
    client = Redis.from_url(os.environ["CELERY_BROKER_URL"])
    lists = ["bulk" + (Channel.sep + str(n) if n else "") for n in Channel.priority_steps]
    entry = b'[{"body":"test"},"","bulk"]'
    try:
        # worker_ready precedes the first poll that subscribes to pidbox.
        end = time.monotonic() + 5
        while not client.pubsub_numpat():
            assert time.monotonic() < end
            time.sleep(0.01)
        assert not client.exists(*lists, "unacked", "unacked_index", "unacked_mutex")
        client.rpush(lists[1], b"ready")
        client.hset("unacked", "expired", entry)
        client.zadd("unacked_index", {"expired": time.time() - 7200})
        app.conf.broker_transport_options = options
        try:
            # WATCH detects even a transient acquire/release of the mutex.
            with client.pipeline() as pipe:
                pipe.watch("unacked_mutex", "unacked", "unacked_index", *lists)
                result = snapshot()
                pipe.multi()
                pipe.hget("unacked", "expired")
                for name in lists:
                    pipe.lrange(name, 0, -1)
                assert pipe.execute() == [entry, [], [b"ready"], [], []]
            Path("snapshot").write_text(json.dumps(result))
        finally:
            client.delete(lists[1])
            client.hdel("unacked", "expired")
            client.zrem("unacked_index", "expired")
    finally:
        os.kill(os.getpid(), signal.SIGTERM)
"""


SINCE = "2026-12-16T09:25:00-04:00"
DRAIN = ("--report", "drained=bulk", "--since", SINCE)
QUIET = ("--report", "quiesced")


def sample_provider(*, now, since):
    from django.db import connection

    from angee.jobs.inflight import Evidence
    from angee.jobs.kinds import JobKind

    assert connection.in_atomic_block and now.tzinfo
    if since:
        assert since.isoformat() == SINCE
    return [
        Evidence(
            "sample.waiting",
            frozenset({JobKind.BULK}),
            1,
            blocks=frozenset({"quiesced", "drained"}),
            sample=(("parent_1", "row_1"),),
            recovery_behind=True,
        )
    ]


def failed_provider(*, now, since):
    from django.db import DatabaseError

    raise DatabaseError("SECRET-PROMPT SECRET-ERROR SECRET-PAYLOAD")


def unknown_provider(*, now, since):
    from angee.jobs.inflight import Evidence

    return [Evidence("sample.cutoff", frozenset(), None)]


@pytest.fixture
def inventory(broker, settings, transactional_db):
    broker.channel.client.hlen.return_value = 0
    broker.channel.client.hscan.return_value = (0, {})
    settings.ANGEE_JOB_KINDS = {"tick": "control", "integrate.sync_bridge_now": "bulk"}
    return broker


@pytest.mark.parametrize("args", [QUIET, DRAIN])
@pytest.mark.parametrize("as_json", [False, True])
def test_advisory_reports(inventory, args, as_json, settings, tmp_path):
    settings.ANGEE_JOB_LAYOUT = None
    args_from_render = ("--layout-from", write_render(tmp_path, LAYOUT))
    control = inventory.replies[1]["control@host"]
    control["active"] = [dict(name="tick", queue="control", started=None)]
    control["per_queue"]["control"] = dict(active=1, reserved=0, scheduled=1)
    inventory.channel._size.side_effect = lambda q: int(q == "celery")
    code, output = status(*args, *args_from_render, check=False, as_json=as_json)
    assert code == 0
    text = str(output).lower()
    assert "no blocker observed in this sample" in text
    assert not any(word in text for word in ("safe", "quiesced", "drained", "certified"))
    assert "scheduled" in text and "ready" in text
    assert "live bridge sessions keep running and are restarted by the reconciler" in text
    for word in (
        "django",
        "beat",
        *(
            ("submissions", "approval", "workflow", "ingress", "commit")
            if args == QUIET
            else ("fallback", "restoration", "3600", "sweep", SINCE.lower())
        ),
    ):
        assert word in text


@pytest.mark.parametrize("named", [True, False])
def test_live_session_only_blocks_its_own_drain(inventory, settings, named):
    settings.ANGEE_JOB_KINDS = {"integrate.run_bridge_session": "live"}
    settings.ANGEE_JOB_EXPLICIT_QUEUES = {"live": f"{__name__}.live"}
    settings.ANGEE_JOB_LAYOUT = LAYOUT + ";live=threads:live-session"
    inventory.replies = replies(settings.ANGEE_JOB_LAYOUT)
    worker = inventory.replies[-1]["live@host"]
    worker["per_queue"]["live-session"] = dict(active=1, reserved=int(not named), scheduled=0)
    if named:
        worker["active"] = [dict(name="integrate.run_bridge_session", queue="live-session", started=None)]
    code, data = status(*QUIET, check=False)
    assert code == 0 and not data["blockers"]
    if named:
        assert "integrate.run_bridge_session" in str(data["workers"])
    assert status("--report", "drained=live-session", "--since", SINCE, check=False)[0] == 1


@pytest.mark.parametrize(
    "case", ["ready", "unacked", "active", "reserved", "scheduled", "local_route", "worker_route", "domain"]
)
def test_drain_blockers(inventory, case, settings):
    worker = inventory.replies[0]["worker@host"]
    if case == "ready":
        inventory.channel._size.side_effect = lambda q: int(q == "bulk")
    if case == "unacked":
        inventory.channel.client.hlen.return_value = 1
        inventory.channel.client.hscan.return_value = (0, {b"tag": b'[{"body":"SECRET-PAYLOAD"},"","bulk"]'})
    if case in ("active", "reserved", "scheduled"):
        counts = dict(active=0, reserved=0, scheduled=0)
        counts[case] = 1
        worker["per_queue"]["bulk"] = counts
        if case == "active":
            worker["active"] = [dict(name="integrate.sync_bridge_now", queue="bulk", started=None)]
    if case == "local_route":
        settings.ANGEE_BULK_QUEUE = "bulk"
    if case == "worker_route":
        worker["routing"]["bulk"] = "bulk"
    if case == "domain":
        settings.ANGEE_JOB_INFLIGHT = {"probe": f"{__name__}.sample_provider"}
    code, data = status(*DRAIN, check=False)
    assert code == 1 and data["blockers"] and data["fences"]
    assert status("--report", "drained=agents", "--since", SINCE, check=False)[0] == 0


@pytest.mark.parametrize("case", ["active", "reserved", "domain"])
def test_quiesce_blockers(inventory, settings, case):
    worker = inventory.replies[0]["worker@host"]
    if case == "domain":
        settings.ANGEE_JOB_INFLIGHT = {"probe": f"{__name__}.sample_provider"}
    else:
        worker["per_queue"]["bulk"] = dict(active=int(case == "active"), reserved=int(case == "reserved"), scheduled=0)
        if case == "active":
            worker["active"] = [dict(name="integrate.sync_bridge_now", queue="bulk", started=None)]
    code, data = status(*QUIET, check=False)
    assert code == 1 and data["blockers"] and data["fences"]


@pytest.mark.parametrize("args", [QUIET, DRAIN])
@pytest.mark.parametrize(
    "case",
    [
        "older",
        "missing",
        "duplicate",
        "extra",
        "malformed",
        "error",
        "layout",
        "broker",
        "scan",
        "provider",
        "count",
        "budget",
        "deadline",
        "unattributed",
    ],
)
def test_report_unknown_wins(inventory, settings, case, args):
    inventory.channel._size.return_value = 1
    if case == "older":
        inventory.replies[0] = {"old": {"error": "KeyError('angee_jobs')"}}
    if case == "missing":
        inventory.replies.pop()
    if case == "duplicate":
        inventory.replies.append(inventory.replies[0])
    if case == "extra":
        inventory.replies.extend(replies("extra=threads:control"))
    if case == "malformed":
        inventory.replies.append({"bad": {"args": "SECRET-REPLY"}})
    if case == "error":
        inventory.replies.append({"bad": {"v": 1, "error": "SECRET-ERROR"}})
    if case == "layout":
        settings.ANGEE_JOB_LAYOUT = None
    if case == "broker":
        inventory.connect.side_effect = RuntimeError(URL)
    if case == "scan":
        inventory.channel.client.hscan.return_value = (1, {})
    if case == "unattributed":
        inventory.replies[0]["worker@host"]["per_queue"]["?"] = dict(active=1, reserved=0, scheduled=0)
    if case in ("provider", "count", "budget"):
        path = "unknown_provider" if case == "count" else "failed_provider"
        settings.ANGEE_JOB_INFLIGHT = {"bad": f"{__name__}.{path}", "good": f"{__name__}.sample_provider"}
        if case == "budget":
            args = (*args, "--timeout", "2")
    if case == "deadline":
        args = (*args, "--timeout", "0.000001")
    for render in (True, False):
        code, data = status(*args, check=False, as_json=render)
        assert code == 2 and "no blocker observed" not in str(data)
        if case == "older":
            assert "unobservable" in str(data) and "control@host" in str(data)
        if case == "provider":
            assert "DatabaseError" in str(data) and "row_1" in str(data)
        if case == "budget":
            assert "DatabaseError" not in str(data) and "row_1" not in str(data)


@pytest.mark.parametrize("args", [(), ("--since", "2026-12-16T10:00:00"), ("--since", "SECRET-PAYLOAD")])
def test_switch_time_required(inventory, args):
    code, data = status("--report", "drained=bulk", *args, check=False)
    assert code == 2 and ("offset" if args else "switch time is required") in str(data)


def test_unmeasured_queue(inventory):
    assert status("--report", "drained=unlisted", "--since", SINCE, check=False)[0] == 2


def test_plain_provider_diagnostics(inventory, settings):
    settings.ANGEE_JOB_INFLIGHT = {"sample": f"{__name__}.sample_provider", "bad": f"{__name__}.failed_provider"}
    for render in (True, False):
        code, data = status(check=False, as_json=render)
        assert code == 0
        for word in ("sample.waiting", "row_1", "recovery_behind", "DatabaseError"):
            assert word in str(data)
    assert status()[0] == 0


@pytest.mark.django_db(transaction=True)
def test_beat_heuristic_and_database_clock(broker, settings):
    from datetime import datetime, timedelta

    from django.utils import timezone
    from django_celery_beat.models import IntervalSchedule, PeriodicTask

    settings.ANGEE_JOB_KINDS = {"tick": "control"}
    settings.CELERY_BEAT_SCHEDULE = {key: dict(task="tick", schedule=15.0) for key in ("none", "off", "never", "old")}
    interval = IntervalSchedule.objects.create(every=15, period="seconds")
    for key in ("off", "never", "old"):
        PeriodicTask.objects.create(
            name=key,
            task="tick",
            interval=interval,
            enabled=key != "off",
            last_run_at=timezone.now() - timedelta(seconds=300) if key == "old" else None,
        )
    code, data = status(check=False)
    assert code == 0 and datetime.fromisoformat(data["database_time"]).tzinfo
    assert "beat_stale" in str(data["findings"])
    for word in ("missing", "disabled", "never run", "last recorded scheduling attempt"):
        assert word in str(data["beat"])
    assert status(*QUIET, check=False)[0] == 0


def locked_provider(*, now, since):
    from django.db import OperationalError, connection
    from django_celery_beat.models import IntervalSchedule

    from angee.base.transactions import QUERY_CANCELED, sqlstate

    assert connection.in_atomic_block
    try:
        IntervalSchedule.objects.select_for_update().get(every=321)
    except OperationalError as error:
        assert sqlstate(error) == QUERY_CANCELED
        raise
    return []


@pytest.mark.django_db(transaction=True)
def test_provider_statement_timeout(broker, settings):
    from django.db import connection, transaction
    from django_celery_beat.models import IntervalSchedule

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL transaction-local statement timeout")
    settings.ANGEE_JOB_INFLIGHT = {"a": f"{__name__}.locked_provider", "b": f"{__name__}.sample_provider"}
    row = IntervalSchedule.objects.create(every=321, period="seconds")
    with transaction.atomic():
        IntervalSchedule.objects.select_for_update().get(pk=row.pk)
        start = time.monotonic()
        code, data = status(*QUIET, check=False)
        assert 1.8 <= time.monotonic() - start < 6
    assert code == 2 and "OperationalError" in str(data) and "row_1" in str(data)


@pytest.mark.parametrize("case", ["inconsistent", "missing_key", "bad_provider", "beat_error"])
def test_partial_evidence_cannot_look_clean(inventory, settings, case, monkeypatch):
    from angee.jobs import inflight

    worker = inventory.replies[0]["worker@host"]
    if case == "inconsistent":
        worker["active"] = [dict(name="task", queue="bulk", started=None)]
    if case == "missing_key":
        worker["per_queue"]["?"] = dict(active=0, reserved=1, scheduled=0)
    if case == "bad_provider":
        settings.ANGEE_JOB_INFLIGHT = {"bad": f"{__name__}.invalid_provider"}
    if case == "beat_error":
        monkeypatch.setattr(inflight, "beat_sample", Mock(side_effect=RuntimeError("SECRET-PAYLOAD")))
    code, data = status(*DRAIN, check=False)
    if case == "beat_error":
        assert code == 0 and data["database_time"] and "RuntimeError" in str(data["findings"])
    else:
        assert code == 2 and data["fences"]


def invalid_provider(*, now, since):
    return ["SECRET-PAYLOAD"]


def test_beat_clock_cost(inventory, django_assert_num_queries):
    from angee.jobs.inflight import beat_sample

    with django_assert_num_queries(1):
        now, entries = beat_sample()
    assert now.tzinfo and entries == {}
