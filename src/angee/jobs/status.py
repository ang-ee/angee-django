"""One fresh worker, Redis and database observation. Only validated projections reach the caller."""

import json
import ssl
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import cached_property
from pathlib import Path
from threading import Thread
from time import monotonic
from typing import Any

import kombu
import yaml
from celery.app.control import Control
from celery.app.defaults import DEFAULTS
from django.conf import settings
from django.db import connections
from kombu.transport import redis
from pydantic import ValidationError

from angee.jobs.celery import app
from angee.jobs.inflight import Domain, occurrence
from angee.jobs.inspection import Reply
from angee.jobs.kinds import CONTRACTS, JobKind
from angee.jobs.lanes import Layout, incompatible_kinds, queue_kinds, rendered_queues, routing, valid_name


class _EvidenceQoS(redis.QoS):
    """Never track or restore deliveries, even when close rejects a late pidbox reply."""

    restore_at_shutdown = False

    def append(self, message: Any, delivery_tag: str) -> None:
        pass

    def ack(self, delivery_tag: str) -> None:
        pass

    def reject(self, delivery_tag: str, requeue: bool = False) -> None:
        pass

    def restore_by_tag(self, tag: str, client: Any = None, leftmost: bool = False) -> None:
        pass

    def restore_visible(self, *args: Any, **kwargs: Any) -> None:
        pass

    def restore_unacked(self, *args: Any, **kwargs: Any) -> None:
        pass


class _EvidenceChannel(redis.Channel):
    QoS = _EvidenceQoS

    def sweep_bindings(self, limit: int = 100) -> int:
        # The idle reply consumer also tries to delete other exchanges' expired bindings.
        return 0


class _EvidenceTransport(redis.Transport):
    Channel = _EvidenceChannel


class _DeadlineReached(Exception):
    pass


def _scan(client: Any, key_name: str, deadline: float) -> dict[str, int] | None:
    """COUNT is a hint. Discard the whole split unless HSCAN finishes within all four budgets."""
    end = min(deadline, monotonic() + 2)
    seen: set[bytes] = set()
    counts: Counter[str] = Counter()
    cursor = size = 0
    for _ in range(1000):
        if monotonic() >= end:
            return None
        cursor, entries = client.hscan(key_name, cursor=cursor, count=500)
        for tag, value in entries.items():
            size += len(value)
            if size > 32 * 1024**2 or monotonic() >= end:
                return None
            if tag in seen:
                continue
            if len(seen) == 20_000:
                return None
            seen.add(tag)
            # No Kombu object hooks or task deserialization. Retain only the routing key.
            envelope = json.loads(value)
            if not isinstance(envelope, list) or len(envelope) != 3:
                return None
            key = envelope[2]
            if not isinstance(key, str) or not valid_name(key):
                return None
            counts[key] += 1
        if cursor == 0:
            return dict(counts) if monotonic() < end else None
    return None


@dataclass
class Worker:
    node: str | None
    classification: str
    reply: Reply | None = None
    role: str | None = None

    @classmethod
    def read(cls, raw: Any) -> Worker:
        """Preserve one observation per delivery, even for a repeated node name."""
        if not isinstance(raw, dict) or len(raw) != 1:
            return cls(None, "malformed")
        node, body = next(iter(raw.items()))
        if not isinstance(node, str) or not valid_name(node):
            return cls(None, "malformed")
        if body == {"error": "KeyError('angee_jobs')"}:
            return cls(node, "older_worker")
        if isinstance(body, dict) and "error" in body:
            return cls(node, "worker_error")
        try:
            reply = Reply.model_validate(body)
        except ValidationError:
            return cls(node, "malformed")
        return cls(node, "ok", reply, reply.role)

    def diagnostic(self) -> dict[str, Any]:
        fields = self.reply.model_dump() if self.reply else {"role": self.role}
        return dict(node=self.node, classification=self.classification, **fields)


@dataclass
class _Evidence:
    """Mutable only during collection. No worker response is flattened by hostname."""

    expected: Layout | None = None
    layout_error: str | None = None
    by_queue: dict[str, set[JobKind]] = field(default_factory=dict)
    routes: dict[str, str] = field(default_factory=dict)
    names: set[str] = field(default_factory=set)
    replies: list[Any] = field(default_factory=list, repr=False)
    asked: bool = False
    ready: dict[str, int] = field(default_factory=dict)
    unacked: int | None = None
    split: dict[str, int] | None = None
    broker: str = "unknown"
    domain: Domain = field(default_factory=Domain)

    @cached_property
    def workers(self) -> list[Worker]:
        # Read only after the broadcast ends, including an interrupted collection.
        if not self.asked:
            return []
        return _inventory(self.replies, set(self.expected.roles) if self.expected else set())

    def _read_render(self, path: Path, routes: dict[str, str]) -> None:
        """Bind the checker to this stage without importing the stack's other settings."""
        try:
            with path.open("rb") as stream:
                env = yaml.safe_load(stream)["services"]["django"]["env"]
            self.expected = Layout.parse(env["ANGEE_JOB_LAYOUT"])
        except OSError, ValueError, KeyError, TypeError, yaml.YAMLError:
            self.layout_error = "cannot read rendered layout"
            return
        if not self.expected:
            self.layout_error = "invalid rendered layout"
        elif settings.ANGEE_JOB_LAYOUT is not None and Layout.parse(settings.ANGEE_JOB_LAYOUT) != self.expected:
            self.layout_error = "checker layout differs from render"
        elif any(env.get(CONTRACTS[JobKind(kind)].lane_setting, "") != target for kind, target in routes.items()):
            self.layout_error = "checker routing differs from render"

    def collect(self, layout: str | Path | None, deadline: float) -> None:
        def check_time() -> None:
            if monotonic() >= deadline:
                raise _DeadlineReached

        def received(raw: Any) -> None:
            self.replies.append(raw)
            check_time()

        try:
            routes = routing()
            if isinstance(layout, Path):
                self._read_render(layout, routes)
                if self.layout_error:
                    return
            else:
                self.expected = Layout.parse(settings.ANGEE_JOB_LAYOUT if layout is None else layout)
            by_queue = queue_kinds()
            # The stack default remains a required physical queue across host overrides.
            by_queue.setdefault(DEFAULTS["task_default_queue"], set())
            names = set(by_queue) | (rendered_queues() or set())
            if self.expected:
                for _, subscriptions in self.expected.roles.values():
                    names.update(subscriptions)
            if not all(map(valid_name, names)):
                raise ValueError("Invalid queue name")
            self.by_queue, self.names, self.routes = by_queue, names, routes
            url = app.conf.broker_url
            options = app.conf.broker_transport_options
            if (
                kombu.__version__ != "5.7.0"
                or not isinstance(url, str)
                or not url.startswith(("redis://", "rediss://"))
                or ";" in url
                or options.get("global_keyprefix")
                or not options.get("ack_emulation", True)
                or app.conf.broker_transport not in (None, "redis", "rediss")
                or app.conf.broker_read_url != url
                or app.conf.broker_write_url != url
            ):
                self.broker = "unsupported"
                return
            # Kombu's implicit rediss TLS setup depends on the transport *name*.
            tls = app.conf.broker_use_ssl
            if url.startswith("rediss://") and not tls:
                tls = {"ssl_cert_reqs": ssl.CERT_REQUIRED}
            connection = app.connection_for_read(url, transport=_EvidenceTransport, ssl=tls)
            try:
                check_time()
                connection.ensure_connection(max_retries=1)
                check_time()
                # Even with an explicit connection Celery's shared mailbox publishes
                # via the app producer pool. A private Control uses the supplied channel.
                control = Control(app=app)
                control.mailbox.producer_pool = None
                self.asked = True
                control.broadcast(
                    "angee_jobs", reply=True, timeout=1.0, limit=None, connection=connection, callback=received
                )
                check_time()
                for worker in self.workers:
                    if worker.reply:
                        names.update(worker.reply.queues)
                channel = connection.default_channel
                for name in sorted(names):
                    check_time()
                    self.ready[name] = channel._size(name)
                check_time()
                # Use the synchronous pool like _size, away from the outstanding reply BRPOP.
                with channel.conn_or_acquire() as client:
                    self.unacked = client.hlen(channel.unacked_key)
                    self.split = _scan(client, channel.unacked_key, deadline)
                check_time()
                self.broker = "ok" if self.split is not None else "unacked_unknown"
            finally:
                connection.close()
        except _DeadlineReached:
            self.broker = "deadline"
        except Exception as exc:
            self.broker = type(exc).__name__


def _inventory(replies: list[Any], roles: set[str]) -> list[Worker]:
    workers = [Worker.read(raw) for raw in replies]
    nodes = Counter(w.node for w in workers if w.node)
    answered = Counter(w.role for w in workers if w.role)
    for worker in workers:
        if (worker.node and nodes[worker.node] > 1) or (worker.role and answered[worker.role] > 1):
            worker.classification = "duplicate"
        elif worker.reply and roles and worker.role not in roles:
            worker.classification = "extra"
    workers.extend(Worker(None, "missing", role=role) for role in sorted(roles - answered.keys()))
    return workers


def snapshot(
    *,
    layout: str | Path | None = None,
    timeout: float = 10,
    report: str | None = None,
    since: str | None = None,
    coverage_only: bool = False,
    on_start: Callable[[Thread], None] | None = None,
) -> dict[str, Any]:
    """Take one sample. A caller limiting concurrency can track a thread past the deadline."""
    deadline = monotonic() + timeout
    evidence = _Evidence()
    cutoff = occurrence(since)

    def collect(sample: _Evidence) -> None:
        try:
            sample.collect(layout, deadline)
            if not coverage_only and monotonic() < deadline:
                domain = Domain()
                domain.collect(since=cutoff, deadline=deadline)
                sample.domain = domain
        finally:
            connections.close_all()

    thread = Thread(target=collect, args=(evidence,), daemon=True)
    thread.start()
    if on_start is not None:
        on_start(thread)
    thread.join(max(0, deadline - monotonic()))
    if thread.is_alive() or monotonic() >= deadline:
        # Detach from a publish or socket call still running on the abandoned thread.
        evidence = replace(
            evidence,
            replies=evidence.replies.copy(),
            names=evidence.names.copy(),
            ready=evidence.ready.copy(),
            split=None,
            broker="deadline",
        )
    result = _report(evidence)
    if report is not None:
        result.update(_maintenance(evidence, report, cutoff, since is not None, result))
    return result


def _report(evidence: _Evidence) -> dict[str, Any]:
    """Unknown evidence takes precedence over known drift. Heuristics never decide coverage."""
    expected, workers = evidence.expected, evidence.workers
    by_queue, routes = evidence.by_queue, evidence.routes
    roles = expected.roles if expected else {}
    subscriptions = {q for _, queues in roles.values() for q in queues}
    consumers: dict[str, list[Worker]] = defaultdict(list)
    unknown: list[str] = []
    failures: list[str] = []
    hints: list[str] = []
    if evidence.layout_error:
        unknown.append(evidence.layout_error)
    elif not expected:
        unknown.append("no expected layout")
    if evidence.broker != "ok":
        unknown.append(f"broker {evidence.broker}")
    fingerprint = expected.fingerprint if expected else None

    def check_routes(source: str, values: dict[str, str]) -> None:
        for kind, destination in values.items():
            if destination and destination != CONTRACTS[JobKind(kind)].fixed_queue:
                unknown.append(f"custom lane {kind} on {source}")

    check_routes("checker", routes)
    for worker in workers:
        if worker.classification != "ok":
            reason = {
                "missing": "not answering",
                "extra": "extra worker: stop, then service destroy",
                "older_worker": "older_worker: accepted work unobservable",
            }.get(worker.classification, worker.classification)
            unknown.append(f"{worker.node or worker.role or '?'}: {reason}")
        reply = worker.reply
        if not reply:
            continue
        for queue in reply.queues:
            consumers[queue].append(worker)
        check_routes(str(worker.node), reply.routing)
        if worker.classification != "ok" or not reply.role or not expected or not by_queue:
            continue
        pool, queues = roles[reply.role]
        if set(reply.queues) != queues:
            failures.append(f"{reply.role}: queues mismatch")
        if reply.pool != pool:
            failures.append(f"{reply.role}: pool mismatch")
        if reply.layout != fingerprint:
            failures.append(f"{reply.role}: layout mismatch")
        if reply.routing != routes:
            failures.append(f"{reply.role}: routing mismatch")
        for queue, kinds in incompatible_kinds(reply.pool, reply.queues, by_queue=by_queue).items():
            failures.append(f"{reply.role}: incompatible pool on {queue} for {', '.join(kinds)}")

    diagnostics = {}
    for queue in sorted(evidence.names | evidence.ready.keys() | consumers.keys()):
        ready = evidence.ready.get(queue)
        listeners = consumers[queue]
        if expected and queue in by_queue and queue not in subscriptions:
            failures.append(f"{queue}: absent from layout")
        if ready and not listeners:
            failures.append(f"{queue}: ready without consumer")
        if ready and any(
            w.reply and not any(c.active or c.reserved for c in w.reply.per_queue.values()) for w in listeners
        ):
            hints.append(f"{queue}: idle_with_backlog (one-sample heuristic)")
        diagnostics[queue] = dict(
            kinds=sorted(by_queue.get(queue, set())),
            routed_by=sorted(kind for kind, target in routes.items() if target == queue),
            ready=ready,
            consumers=[w.node for w in listeners],
        )
    domain = evidence.domain
    hints.extend(f"{item.key}: recovery_behind" for item in domain.evidence if item.recovery_behind and item.count)
    hints.extend(f"{name}: beat_stale (heuristic)" for name, state in domain.beat.items() if state.get("stale"))
    return dict(
        database_time=domain.now.isoformat() if domain.now else None,
        inflight=domain.diagnostics(),
        beat=domain.beat,
        layout=str(expected) if expected else None,
        fingerprint=fingerprint,
        routing=routes,
        workers=[w.diagnostic() for w in workers],
        queues=diagnostics,
        broker=evidence.broker,
        unacked=evidence.unacked,
        unacked_by_queue=evidence.split,
        coverage=2 if unknown else 1 if failures else 0,
        findings=unknown + failures + hints + domain.unknown + domain.notes,
        observed=bool(domain.now or evidence.ready or any(w.node for w in workers)),
        note="Only named queues are measured. Unconfigured queues are not discovered.",
    )


def _maintenance(
    evidence: _Evidence, report: str, since: datetime | None, supplied: bool, result: dict[str, Any]
) -> dict[str, Any]:
    """List observed blockers separately from the fences that no sample can establish."""
    mode, separator, queue = report.partition("=")
    blockers: list[str] = []
    missing: list[str] = []
    exempt = {JobKind.CONTROL, JobKind.LIVE}
    fences = ["live bridge sessions keep running and are restarted by the reconciler"]
    if report == "quiesced":
        fences += [
            "Keep submissions, approval resumptions and workflow dispatch paused.",
            "Close ingress and wait for outstanding writes to commit.",
            "Django and beat are not observed.",
        ]
        if supplied:
            missing.append("Unexpected switch time")
    elif mode == "drained" and separator and queue:
        fences += [
            f"Restart every producer, including Django and beat, after {since.isoformat() if since else 'the switch'} "
            "with routing excluding the queue.",
            "Keep fallback consumers running.",
            "Repeat after broker restoration (visibility 3600 s) and a sweep cycle.",
        ]
        if since is None:
            missing.append("Use an ISO-8601 time with an offset" if supplied else "the switch time is required")
        if queue not in evidence.ready:
            missing.append("Queue not measured")
        elif evidence.ready[queue]:
            blockers.append(f"{queue}: ready")
        if evidence.split and evidence.split.get(queue):
            blockers.append(f"{queue}: unacked")
        if queue in evidence.routes.values():
            blockers.append(f"{queue}: checker routing")
    else:
        missing.append("Invalid report")

    for worker in evidence.workers:
        reply = worker.reply
        if not reply:
            continue
        named = Counter(task.queue for task in reply.active)
        if any(key not in reply.per_queue or n > reply.per_queue[key].active for key, n in named.items()):
            missing.append(f"{worker.node}: inconsistent active counts")
        if report == "quiesced":
            for task in reply.active:
                if settings.ANGEE_JOB_KINDS.get(task.name) not in exempt:
                    blockers.append(f"{worker.node}: active {task.name} on {task.queue}")
            # v1 names only the first 50 active tasks and has no reserved names.
            for key, counts in reply.per_queue.items():
                if counts.active > named[key] or counts.reserved:
                    owners = evidence.by_queue.get(key)
                    if key == "?":
                        missing.append(f"{worker.node}: unknown delivery queue")
                    elif not owners or owners - exempt:
                        blockers.append(f"{worker.node}: active or reserved on {key}")
        elif queue:
            if queue in reply.routing.values():
                blockers.append(f"{worker.node}: routing to {queue}")
            if deliveries := reply.per_queue.get(queue):
                for state, count in deliveries.model_dump().items():
                    if count:
                        blockers.append(f"{worker.node}: {state} on {queue}")
            if "?" in reply.per_queue:
                missing.append(f"{worker.node}: unknown delivery queue")

    kinds = evidence.by_queue.get(queue, set())
    for item in evidence.domain.evidence:
        if mode in item.blocks and item.count and (not queue or item.kinds & kinds):
            blockers.append(f"{item.key}: {item.count}")
    result["findings"].extend(missing)
    incomplete = result["coverage"] == 2 or missing or evidence.domain.unknown or not evidence.domain.now
    code = 2 if incomplete else 1 if blockers else 0
    return dict(
        report_exit=code,
        blockers=blockers,
        fences=fences,
        verdict=("no blocker observed in this sample", "blocker observed", "incomplete evidence")[code],
    )
