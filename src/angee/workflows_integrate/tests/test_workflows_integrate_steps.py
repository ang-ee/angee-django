"""Bridge paging and split coverage use real workflow and integration owners."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, connections
from django.db.models.functions import Now
from django.utils import timezone
from pydantic import ValidationError
from rebac import system_context
from rebac.actors import to_subject_ref

from angee.integrate.errors import IntegrationFailure
from angee.integrate.impl import BridgeImpl
from angee.integrate.models import RecordLinkQuerySet
from angee.integrate.net import AddressResolutionError
from angee.integrate.states import (
    ConflictKeep,
    LinkStatus,
    StreamDefinition,
    StreamDirection,
    StreamKind,
    StreamPhase,
    SyncFailureKind,
    SyncFailureStatus,
)
from angee.integrate.streams import (
    ApplyResult,
    CursorInvalid,
    RecordChange,
    SemanticError,
    StreamPage,
    advance_stream,
    open_stream,
)
from angee.integrate.testing.records import make_integration
from angee.integrate.testing.streams import applied_history, failure_state
from angee.provenance.statements import (
    SourceKind,
)
from angee.workflows.runner import runner
from angee.workflows.steps import Retryable, Wait
from angee.workflows.testing.drivers import decide, load_workflow, run_until, step_notes
from angee.workflows_celery.testing import deliver_decision_wakes
from angee.workflows_integrate import steps
from angee.workflows_integrate.steps import ConflictReview, CoverageInput, Rescan, StreamStage

Decision = apps.get_model("decisions", "Decision")
Party = apps.get_model("parties", "Party")
RecordLink = apps.get_model("integrate", "RecordLink")
StepAttempt = apps.get_model("workflows", "StepAttempt")
StepRun = apps.get_model("workflows", "StepRun")
SyncStream = apps.get_model("integrate", "SyncStream")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")
SyncCycleTestBridge = apps.get_model("workflows_integrate_testing", "SyncCycleTestBridge")
ConnectionBridge = apps.get_model("workflows_integrate_testing", "ConnectionBridge")

pytestmark = pytest.mark.django_db(transaction=True)


class WorkerLost(BaseException):
    """Interrupt the worker after an independently committed driver page."""


@pytest.fixture
def cycle(celery_execution, register_step, monkeypatch):
    """A real owner-scoped bridge with deterministic bounded transport."""
    administrator, sent = celery_execution
    bridge = make_integration("workflow-stream", model=SyncCycleTestBridge)
    extracted, applied, rescanned, declared, closed = [], [], [], [], []
    local_keys = set()
    transport = SimpleNamespace(
        identity_reads=True,
        partitions=("",),
        size=2,
        pages=None,
        direction=StreamDirection.PULL,
        authoritative=False,
        parallelism=None,
        reconcile_interval=None,
    )

    class Adapter(BridgeImpl):
        @property
        def supports_identity_reads(self):
            return transport.identity_reads

        @property
        def sync_parallelism(self):
            return transport.parallelism

        def close(self):
            closed.append(self)

        def streams(self, *, deadline=None):
            declared.append(transport.partitions)
            return tuple(
                StreamDefinition(
                    "records",
                    partition=partition,
                    kind=StreamKind.RECORD_REPLICA,
                    direction=transport.direction,
                    authoritative=transport.authoritative,
                    reconcile_interval=transport.reconcile_interval,
                )
                for partition in transport.partitions
            )

        def record(self, stream, offset):
            key = f"{stream.partition}:{offset}"
            return RecordChange(
                external_key=key,
                source_payload={"offset": offset},
                source_hash=f"source-{offset}",
                mapped_payload={"offset": offset},
                projection={"offset": offset} if key in local_keys else None,
            )

        def extract(self, stream, page_bound, *, deadline=None):
            assert not connection.in_atomic_block
            offset = stream.cursor.get("offset", 0)
            extracted.append((stream.partition, stream.generation, offset, page_bound))
            if transport.pages is not None:
                page = transport.pages.pop(0)
                if isinstance(page, Exception):
                    raise page
                return page
            end = min(transport.size, offset + page_bound)
            return StreamPage(
                records=tuple(self.record(stream, index) for index in range(offset, end)),
                cursor={"offset": end},
                exhausted=end == transport.size,
            )

        def read_keys(self, stream, keys):
            assert not connection.in_atomic_block
            rescanned.append((stream.partition, tuple(keys)))
            return tuple(self.record(stream, int(key.rsplit(":", 1)[1])) for key in keys)

        def apply_record(self, stream, record):
            assert connection.in_atomic_block
            applied.append(record.external_key)
            local_keys.add(record.external_key)
            return ApplyResult(mapped_payload=record.mapped_payload)

    monkeypatch.setattr(SyncCycleTestBridge, "capability_impl", property(Adapter))
    for step in (StreamStage, Rescan, ConflictReview):
        register_step(step)

    def start(step, value, *, config=None, mapped=False, subject=None):
        subject = bridge if subject is None else subject
        node = {"step": "map", "body": {"step": step.key}} if mapped else {"step": step.key}
        if config is not None:
            node["config"] = config
        workflow = load_workflow(
            {"nodes": {"entry": node}, "results": [{"from": "entry"}]},
            key=bridge.sync_workflow_key,
            actor=administrator,
            subject_model=subject._meta.label,
        )
        workflow.grant_record_access("commenter", subject.owner)
        return WorkflowRun.objects.start(workflow, actor=subject.owner, subject=subject, input=value)

    return SimpleNamespace(
        bridge=bridge,
        adapter=Adapter(bridge),
        transport=transport,
        start=start,
        extracted=extracted,
        applied=applied,
        rescanned=rescanned,
        declared=declared,
        closed=closed,
        adapter_class=Adapter,
        sent=sent,
    )


def step_row(run):
    return StepRun.system_queryset().get(run=run)


def wake(run):
    """Move only time forward; wakeup and dispatch remain engine-owned."""
    with system_context(reason="test bridge coverage deadline"):
        with system_context(reason="fixtures.load"):
            StepRun.objects.filter(run=run, status="waiting", waiting_kind="time").update(
                wake_at=Now() - timedelta(seconds=1),
            )
    assert runner.wake() == 1


def conflict(cycle, stream, offset):
    with system_context(reason='fixtures.load'):
        link = RecordLink.objects.observe(stream, f"{stream.partition}:{offset}")
        return link.record_failure(
            kind=SyncFailureKind.CONFLICT, code=f"conflict_{offset}", source_hash=f"source-{offset}"
        )


def test_stream_pages_commit_cursors_and_sum_only_finalized_counts(cycle):
    run = cycle.start(StreamStage, {"key": "records", "page_bound": 1})
    assert runner.execute(step_row(run).pk)
    retained = step_row(run)
    stream = SyncStream.objects.current_for_bridge(cycle.bridge, "records").get()
    assert stream.cursor == {"offset": 1}
    assert retained.status == "ready" and retained.page_index == 1
    assert retained.state["cycle_items"] == 1 and retained.state["resets"] == 0
    assert len(retained.state["progress"]) == 64 and "cursor" not in retained.state

    run_until(run)

    assert run.status == "succeeded"
    assert run.output["counts"] == {"page_items": 1, "cycle_items": 2}
    assert cycle.extracted == [("", 1, 0, 1), ("", 1, 1, 1)]
    assert applied_history().count() == 2
    cycle.bridge.refresh_from_db()
    assert cycle.bridge.last_sync_items == 2


@pytest.mark.parametrize(("size", "identity_reads"), [(1, True), (3, True), (3, False)])
def test_stream_stage_retries_held_items_before_a_later_stage_fails(
    cycle, monkeypatch, celery_execution, workflow_step_classes, size, identity_reads,
):
    """An earlier partition releases old held records before a failure prevents the final rescan."""
    cycle.transport.size = size
    cycle.transport.partitions = ("dependency", "held")
    cycle.transport.identity_reads = identity_reads
    apply_record = cycle.adapter_class.apply_record

    def require_dependency(self, stream, record):
        if stream.partition == "held" and not RecordLink.objects.filter(
            stream__integration=cycle.bridge, external_key="dependency:0", status=LinkStatus.CURRENT,
        ).exists():
            raise SemanticError("dependency_unavailable", kind=SyncFailureKind.MISSING_DEPENDENCY)
        return apply_record(self, stream, record)

    monkeypatch.setattr(cycle.adapter_class, "apply_record", require_dependency)
    stream = open_stream(cycle.bridge, "records", "held", cycle.adapter)
    page = advance_stream(stream, cycle.adapter)
    assert page.exhausted and page.count == 0
    stream = page.stream
    assert stream.phase == StreamPhase.DELTA and stream.cursor == {"offset": size}
    with system_context(reason="test due held stream records"):
        failures = stream.sync_failures(open_only=True)
        assert len(failures) == size
        for failure in failures:
            failure.retry()
    cycle.extracted.clear()
    cycle.declared.clear()

    administrator, _sent = celery_execution
    workflow = load_workflow(
        {
            "nodes": {
                "dependency": {
                    "step": StreamStage.key,
                    "input": {"key": {"value": "records"}, "partition": {"value": "dependency"}},
                    "next": {"done": "held"},
                },
                "held": {
                    "step": StreamStage.key,
                    "input": {
                        "key": {"value": "records"}, "partition": {"value": "held"},
                        "page_bound": {"value": 1},
                    },
                    "next": {"done": "later"},
                },
                "later": {"step": "reject", "input": {}, "next": {"done": "rescan"}},
                "rescan": {
                    "step": Rescan.key,
                    "input": {"streams": {"value": [{"key": "records", "partition": "held"}]}},
                },
            },
            "results": [{"from": "rescan"}],
        },
        key=cycle.bridge.sync_workflow_key, actor=administrator, subject_model=cycle.bridge._meta.label,
    )
    workflow.grant_record_access("commenter", cycle.bridge.owner)
    run = WorkflowRun.objects.start(workflow, actor=cycle.bridge.owner, subject=cycle.bridge, input={})

    run_until(run)

    assert run.status == "failed"
    assert StepRun.system_queryset().get(run=run, node_key="later").status == "failed"
    assert not StepAttempt.system_queryset().filter(step_run__run=run, step_run__node_key="rescan").exists()
    assert [(failure_state(row).link.status, failure_state(row).status) for row in failures] == [
        (LinkStatus.CURRENT, SyncFailureStatus.RESOLVED),
    ] * size
    assert all(failure_state(row).attempts == 1 for row in failures)
    assert cycle.applied == [f"dependency:{index}" for index in range(size)] + [
        f"held:{index}" for index in range(size)
    ]
    held = StepRun.system_queryset().get(run=run, node_key="held")
    assert held.status == "succeeded" and held.retries == 0
    assert held.page_index == (size - 1 if identity_reads else size)
    assert len(cycle.declared) == 2  # One declaration per partition, including retry checkpoints.
    current = SyncStream.objects.current_for_bridge(cycle.bridge, "records").get(partition="held")
    assert current.cursor == {"offset": size} and current.phase == StreamPhase.DELTA
    if identity_reads:
        assert current.pk == stream.pk
        assert cycle.rescanned == [("held", (f"held:{index}",)) for index in range(size)]
        assert [offset for partition, _, offset, _ in cycle.extracted if partition == "held"] == [size] * size
        assert held.output["counts"] == {"page_items": 0, "cycle_items": 0}
    else:
        assert current.generation == stream.generation + 1
        assert not cycle.rescanned
        assert held.output["counts"] == {"page_items": 1, "cycle_items": size}


@pytest.mark.parametrize("kind", [SyncFailureKind.SEMANTIC, SyncFailureKind.CONFLICT])
def test_stream_stage_leaves_backoff_and_conflicts_to_their_owners(cycle, kind):
    stream = open_stream(cycle.bridge, "records", "", cycle.adapter)
    advance_stream(stream, cycle.adapter)
    with system_context(reason="test retained stream retry policy"):
        failure = RecordLink.objects.get(stream=stream, external_key=":0").record_failure(
            kind=kind, code="held", source_hash="source-0",
        )
        if kind == SyncFailureKind.SEMANTIC:
            failure = failure_state(failure, retry_at=timezone.now() + timedelta(hours=1))
        else:
            failure = failure.retry()
    cycle.applied.clear()
    run = cycle.start(StreamStage, {"key": "records", "page_bound": 1})

    run_until(run)

    assert run.status == "succeeded"
    assert cycle.rescanned == [] and cycle.applied == []
    retained = failure_state(failure)
    assert retained.is_open and retained.attempts == 1 and retained.retry_at == failure.retry_at
    assert run.output["failure_ids"] == [failure.id]


def test_stream_stage_finishes_after_a_due_retry_backs_off(cycle, monkeypatch):
    stream = open_stream(cycle.bridge, "records", "", cycle.adapter)
    advance_stream(stream, cycle.adapter)
    with system_context(reason="test repeated missing dependency"):
        failure = RecordLink.objects.get(stream=stream, external_key=":0").record_failure(
            kind=SyncFailureKind.MISSING_DEPENDENCY, code="dependency_unavailable", source_hash="source-0",
        ).retry()

    def unavailable(self, stream, record):
        raise SemanticError("dependency_unavailable", kind=SyncFailureKind.MISSING_DEPENDENCY)

    monkeypatch.setattr(cycle.adapter_class, "apply_record", unavailable)
    run = cycle.start(StreamStage, {"key": "records", "page_bound": 1})

    run_until(run, max_steps=3)

    assert run.status == "succeeded" and step_row(run).page_index == 0
    assert cycle.rescanned == [("", (":0",))]
    retained = failure_state(failure)
    assert retained.is_open and retained.attempts == 2 and retained.retry_at > timezone.now()
    assert run.output["failure_ids"] == [failure.id]


@pytest.mark.parametrize("step", [StreamStage, Rescan])
@pytest.mark.parametrize("held_write", [False, True], ids=["child", "held_write"])
def test_sync_steps_finish_after_selecting_untouched_failures_once(cycle, monkeypatch, step, held_write):
    """An unchanged due failure cannot starve later identities or keep a run alive."""
    stream = open_stream(cycle.bridge, "records", "", cycle.adapter)
    advance_stream(stream, cycle.adapter)
    failures, holds = [], []
    with system_context(reason="test untouched retry evidence"):
        for offset in range(2):
            root = RecordLink.objects.get(stream=stream, external_key=f":{offset}")
            link = root if held_write else RecordLink.objects.observe(stream, f"member:{offset}", parent=root)
            failures.append(failure_state(
                link.record_failure(kind=SyncFailureKind.MISSING_DEPENDENCY, code="dependency", source_hash="child"),
                retry_at=timezone.now() - timedelta(seconds=1),
            ))
            if held_write:
                holds.append(failure_state(
                    link.record_failure(kind=SyncFailureKind.REMOTE_REJECTED, code="held_write", outbox=True),
                    retry_at=timezone.now() + timedelta(hours=1),
                ))
    if held_write:
        # Retained outbound failures may outlive a stream's write-back configuration.
        # A newer observation during transport makes the retry stale, leaving both
        # the due inbound failure and the outbound hold untouched.
        read_keys = cycle.adapter_class.read_keys
        version = 0

        def observed_during_read(self, stream, keys):
            nonlocal version
            records = read_keys(self, stream, keys)
            for record in records:
                version += 1
                RecordLink.objects.observe(stream, record.external_key, remote_version=str(version))
            return records

        monkeypatch.setattr(cycle.adapter_class, "read_keys", observed_during_read)
    cycle.applied.clear()
    value = {"key": "records", "page_bound": 1} if step is StreamStage else {"streams": [{"key": "records"}]}
    # A later run must get its own retry budget even though these failures never changed.
    for _ in range(2):
        cycle.rescanned.clear()
        run = cycle.start(step, value, config={"rescan_bound": 1} if step is Rescan else None)
        for _ in range(6):
            assert runner.execute(step_row(run).pk)
            run.refresh_from_db()
            if run.is_terminal:
                break
            if run.status == "waiting":
                wake(run)

        assert run.status == "succeeded"
        assert cycle.rescanned == [("", (":0",)), ("", (":1",))]
        assert set(run.output["failure_ids"]) == {row.id for row in [*failures, *holds]}
        for row in [*failures, *holds]:
            retained = failure_state(row)
            assert retained.status == SyncFailureStatus.OPEN
            assert retained.attempts == row.attempts and retained.retry_at == row.retry_at
    assert cycle.applied == ([] if held_write else [":0", ":1"] * 2)


@pytest.mark.parametrize("resuming", [False, True])
def test_rescan_fallback_finishes_when_baseline_leaves_selected_failures_due(cycle, resuming):
    cycle.transport.reconcile_interval = timedelta(microseconds=1)
    stream = open_stream(cycle.bridge, "records", "", cycle.adapter)
    advance_stream(stream, cycle.adapter, page_bound=1 if resuming else 100)
    cycle.transport.identity_reads = False
    with system_context(reason="test untouched baseline fallback failures"):
        failures = [
            RecordLink.objects.observe(stream, key).record_failure(
                kind=SyncFailureKind.MISSING_DEPENDENCY, code="missing",
            ).retry()
            for key in (":8", ":9")
        ]
    first_generation = 1 if resuming else 2
    for generation in (first_generation, first_generation + 1):
        cycle.extracted.clear()
        run = cycle.start(Rescan, {"streams": [{"key": "records"}]}, config={"rescan_bound": 1})
        for _ in range(10):
            assert runner.execute(step_row(run).pk)
            run.refresh_from_db()
            if run.is_terminal:
                break
            if run.status == "waiting":
                wake(run)

        assert run.status == "succeeded"
        assert not cycle.rescanned
        # A resumed baseline consumes this run's fallback too; the next run gets its own.
        offsets = (1,) if resuming and generation == first_generation else (0, 1)
        assert cycle.extracted == [("", generation, offset, 1) for offset in offsets]
        current = SyncStream.objects.current_for_bridge(cycle.bridge, "records").get()
        assert current.generation == generation and current.phase == StreamPhase.DELTA
        assert set(run.output["failure_ids"]) == {row.id for row in failures}
        assert [failure_state(row).attempts for row in failures] == [1, 1]
        assert all(failure_state(row).retry_at < timezone.now() for row in failures)


@pytest.mark.parametrize("reconcile_interval", [30, 120])
def test_rescan_churning_failures_finish_at_the_first_pass_horizon(
    cycle, monkeypatch, register_step, reconcile_interval,
):
    """New failure IDs cannot extend the run when every read changes the source."""
    cycle.transport.size = 1
    cycle.transport.reconcile_interval = timedelta(seconds=reconcile_interval)
    stream = open_stream(cycle.bridge, "records", "", cycle.adapter)
    advance_stream(stream, cycle.adapter)
    with system_context(reason="test churning remote failures"):
        failure = RecordLink.objects.get(stream=stream, external_key=":0").record_failure(
            kind=SyncFailureKind.MISSING_DEPENDENCY, code="dependency", source_hash="source-0",
        ).retry()
    record = cycle.adapter_class.record

    def changed_record(self, stream, offset):
        return replace(record(self, stream, offset), source_hash=f"changed-{len(cycle.rescanned)}")

    def unavailable(self, stream, record):
        raise SemanticError("dependency", kind=SyncFailureKind.MISSING_DEPENDENCY)

    monkeypatch.setattr(cycle.adapter_class, "record", changed_record)
    monkeypatch.setattr(cycle.adapter_class, "apply_record", unavailable)
    started = now = timezone.now()

    class ClockedRescan(Rescan):
        key = "test_clocked_rescan"

        def run(self, ctx):
            # Move the step's clock without changing the executor's real lease clock.
            return super().run(replace(ctx, now=now))

    register_step(ClockedRescan)
    run = cycle.start(ClockedRescan, {"streams": [{"key": "records"}]}, config={"reconcile_seconds": 300})
    failure_ids = {failure.id}
    for elapsed in (0, 1, 300):
        now = started + timedelta(seconds=elapsed)
        # The transport retry becomes due between deliveries, without a real-time sleep.
        with system_context(reason="test churning retry deadline"):
            failure_state(failure, retry_at=timezone.now() - timedelta(seconds=1))
        assert runner.execute(step_row(run).pk)
        run.refresh_from_db()
        with system_context(reason="test churning remote failure evidence"):
            failure = stream.sync_failures(open_only=True)[-1]
        assert failure.id not in failure_ids and failure.attempts == 1
        failure_ids.add(failure.id)
        if elapsed < 300:
            assert run.status == "waiting"
            assert step_row(run).wake_at == started + timedelta(seconds=300)
            wake(run)

    assert run.status == "succeeded"
    assert step_row(run).state["started_at"] == started.isoformat()
    assert len(cycle.rescanned) == 3
    assert failure.id in run.output["failure_ids"]


@pytest.mark.parametrize("step", [StreamStage, Rescan])
@pytest.mark.parametrize("identity_reads", [True, False])
def test_pinned_due_failure_does_not_keep_a_sync_step_open(cycle, step, identity_reads):
    stream = open_stream(cycle.bridge, "records", "", cycle.adapter)
    advance_stream(stream, cycle.adapter)
    cycle.transport.identity_reads = identity_reads
    with system_context(reason="test pinned retry eligibility"):
        link = RecordLink.objects.get(stream=stream, external_key=":0")
        failure = link.record_failure(kind=SyncFailureKind.SEMANTIC, code="held", source_hash="source-0").retry()
        link.pin()
    cycle.applied.clear()
    cycle.extracted.clear()
    value = {"key": "records", "page_bound": 1} if step is StreamStage else {"streams": [{"key": "records"}]}
    run = cycle.start(step, value)

    run_until(run, max_steps=3)

    assert run.status == "succeeded" and step_row(run).page_index == 0
    assert not cycle.rescanned and not cycle.applied
    assert len(cycle.extracted) == (1 if step is StreamStage else 0)
    retained = failure_state(failure)
    assert retained.is_open and retained.attempts == 1 and retained.retry_at == failure.retry_at
    assert run.output["failure_ids"] == [failure.id]


def test_stream_stage_retries_each_failure_once_when_the_run_outlasts_backoff(cycle, monkeypatch):
    cycle.transport.reconcile_interval = timedelta(microseconds=1)
    stream = open_stream(cycle.bridge, "records", "", cycle.adapter)
    advance_stream(stream, cycle.adapter)
    with system_context(reason="test retry cutoff"):
        failures = [
            RecordLink.objects.get(stream=stream, external_key=f":{offset}").record_failure(
                kind=SyncFailureKind.MISSING_DEPENDENCY, code="dependency_unavailable", source_hash=f"source-{offset}",
            ).retry()
            for offset in range(2)
        ]

    def unavailable(self, stream, record):
        raise SemanticError("dependency_unavailable", kind=SyncFailureKind.MISSING_DEPENDENCY)

    monkeypatch.setattr(cycle.adapter_class, "apply_record", unavailable)
    run = cycle.start(StreamStage, {"key": "records", "page_bound": 1})
    assert runner.execute(step_row(run).pk)
    assert step_row(run).status == "ready"
    first_attempt = StepAttempt.system_queryset().get(step_run=step_row(run), number=1)
    assert failure_state(failures[0]).retry_at < timezone.now()

    run_until(run, max_steps=4)

    assert run.status == "succeeded"
    assert cycle.rescanned == [("", (":0",)), ("", (":1",))]
    assert [failure_state(row).attempts for row in failures] == [2, 2]
    assert step_row(run).state["started_at"] == first_attempt.started_at.isoformat()

    # Both remain eligible for a later run, including the first one's elapsed backoff.
    run = cycle.start(StreamStage, {"key": "records", "page_bound": 1})
    run_until(run, max_steps=3)
    assert run.status == "succeeded"
    assert cycle.rescanned == [("", (":0",)), ("", (":1",))] * 2
    assert [failure_state(row).attempts for row in failures] == [3, 3]


def test_stream_stage_fallback_runs_one_baseline_even_when_failures_remain_due(cycle):
    cycle.transport.reconcile_interval = timedelta(microseconds=1)
    stream = open_stream(cycle.bridge, "records", "", cycle.adapter)
    advance_stream(stream, cycle.adapter)
    cycle.transport.identity_reads = False
    with system_context(reason="test missing identities across fallback baselines"):
        failures = [
            RecordLink.objects.observe(stream, key).record_failure(
                kind=SyncFailureKind.SEMANTIC, code="missing",
            ).retry()
            for key in (":8", ":9")
        ]
    for generation in (2, 3):
        cycle.extracted.clear()
        run = cycle.start(StreamStage, {"key": "records", "page_bound": 1})
        for _ in range(5):
            assert runner.execute(step_row(run).pk)
            run.refresh_from_db()
            if run.is_terminal:
                break

        assert run.status == "succeeded"
        current = SyncStream.objects.current_for_bridge(cycle.bridge, "records").get()
        assert current.generation == generation and current.phase == StreamPhase.DELTA
        assert cycle.extracted == [("", generation, 0, 1), ("", generation, 1, 1)]
        assert not cycle.rescanned
        assert set(run.output["failure_ids"]) == {row.id for row in failures}
        assert [failure_state(row).attempts for row in failures] == [1, 1]


def test_stream_stage_resumes_a_baseline_without_restarting_it_for_due_failures(cycle):
    cycle.transport.size = 3
    cycle.transport.identity_reads = False
    stream = open_stream(cycle.bridge, "records", "", cycle.adapter)
    advance_stream(stream, cycle.adapter, page_bound=1)
    with system_context(reason="test due failure in a partially drained baseline"):
        failure = RecordLink.objects.observe(stream, ":9").record_failure(
            kind=SyncFailureKind.SEMANTIC, code="missing",
        ).retry()
    cycle.extracted.clear()
    run = cycle.start(StreamStage, {"key": "records", "page_bound": 1})

    run_until(run, max_steps=4)

    assert run.status == "succeeded"
    current = SyncStream.objects.current_for_bridge(cycle.bridge, "records").get()
    assert current.pk == stream.pk and current.phase == StreamPhase.DELTA
    assert cycle.extracted == [("", 1, 1, 1), ("", 1, 2, 1)]
    assert run.output["failure_ids"] == [failure.id]
    assert failure_state(failure).retry_at == failure.retry_at


@pytest.mark.parametrize("step", [StreamStage, Rescan])
def test_sync_steps_select_retries_in_the_drivers_system_scope(cycle, monkeypatch, step):
    """A stream read as an actor must not lend that actor to automatic retry selection."""
    stream = open_stream(cycle.bridge, "records", "", cycle.adapter)
    advance_stream(stream, cycle.adapter)
    with system_context(reason="test retry selection scope"):
        for offset in range(2):
            RecordLink.objects.get(stream=stream, external_key=f":{offset}").record_failure(
                kind=SyncFailureKind.SEMANTIC, code="held", source_hash=f"source-{offset}",
            ).retry()
    scopes = []
    rescan = RecordLinkQuerySet.rescan
    current_stream = steps.StreamReference.current_stream
    advance = steps.advance_stream

    def actor_stream(self, bridge):
        return current_stream(self, bridge).with_actor(bridge.owner)

    def actor_page(*args, **kwargs):
        page = advance(*args, **kwargs)
        page.stream.with_actor(cycle.bridge.owner)
        return page

    def select(self, **kwargs):
        scopes.append(self.effective_actor(strict=True)[1])
        return rescan(self, **kwargs)

    monkeypatch.setattr(RecordLinkQuerySet, "rescan", select)
    monkeypatch.setattr(steps.StreamReference, "current_stream", actor_stream)
    monkeypatch.setattr(steps, "advance_stream", actor_page)
    value = {"key": "records", "page_bound": 1} if step is StreamStage else {"streams": [{"key": "records"}]}
    run = cycle.start(step, value, config={"rescan_bound": 1} if step is Rescan else None)

    assert runner.execute(step_row(run).pk)

    assert len(scopes) == 2 and all(scopes)


@pytest.mark.parametrize("failure", [None, RuntimeError, WorkerLost, SoftTimeLimitExceeded])
def test_serialized_bridge_io_releases_its_lock_after_every_exit(cycle, failure):
    cycle.transport.parallelism = 1
    ctx = SimpleNamespace(heartbeat=Mock(), begin_effect=Mock())

    def operation():
        with steps.bridge_io(ctx, cycle.bridge) as adapter:
            assert isinstance(adapter, BridgeImpl)
            assert cycle.bridge.sync_is_locked()
            if failure is not None:
                raise failure()

    if failure is None:
        operation()
    else:
        with pytest.raises(Retryable if failure is RuntimeError else failure):
            operation()
    assert not cycle.bridge.sync_is_locked()
    assert len(cycle.closed) == 1
    ctx.heartbeat.assert_called_once()
    ctx.begin_effect.assert_called_once()


def test_busy_bridge_wait_preserves_checkpoint_without_beginning_an_effect(cycle):
    cycle.transport.parallelism = 1
    checkpoint = {"cycle_items": 7, "progress": "retained"}
    ctx = SimpleNamespace(now=timezone.now(), state=checkpoint, heartbeat=Mock(), begin_effect=Mock(),
                          wait=lambda **values: Wait(**values))
    with cycle.bridge.sync_lock() as held:  # another sync owns the bridge's IO
        assert held
        with steps.bridge_io(ctx, cycle.bridge) as result:
            assert isinstance(result, Wait)
            assert result.state is checkpoint
            assert result.until == ctx.now + timedelta(seconds=1)
    ctx.heartbeat.assert_not_called()
    ctx.begin_effect.assert_not_called()
    assert len(cycle.closed) == 1


@pytest.mark.skipif(connection.vendor != "postgresql", reason="Separate PostgreSQL advisory-lock sessions required.")
def test_two_partition_runs_wait_without_retry_or_effect_while_bridge_io_is_owned(cycle, monkeypatch):
    """The execution lock covers independent runs, beyond a single map planner."""
    bridge = make_integration("serialized-workflow", model=ConnectionBridge)
    # Its capability learns its account at discovery, which a new bridge awaits: settled, so only the bridge's
    # IO lock holds the second run back (a run on a bridge awaiting discovery waits before any IO or lock).
    with system_context(reason="test serialized bridge discovered"):
        assert bridge.finish_discovery(credential_pk=bridge.credential_id, generation=bridge.discovery_generation)
    adapter_type = cycle.adapter_class
    cycle.transport.parallelism = 1
    monkeypatch.setattr(ConnectionBridge, "capability_impl", property(adapter_type))
    cycle.transport.partitions = ("left", "right")
    entered, release = Event(), Event()
    extract = adapter_type.extract

    def paused_extract(self, stream, page_bound, *, deadline=None):
        if stream.partition == "left":
            entered.set()
            assert release.wait(10)
        return extract(self, stream, page_bound, deadline=deadline)

    monkeypatch.setattr(adapter_type, "extract", paused_extract)
    left, right = [cycle.start(StreamStage, {"key": "records", "partition": partition}, subject=bridge)
                   for partition in cycle.transport.partitions]
    checkpoint = {"retained": "unchanged"}
    with system_context(reason="workflows.advance"):
        StepRun.objects.filter(run=right).update(state=checkpoint)

    def execute(step_pk):
        close_old_connections()
        try:
            return runner.execute(step_pk)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(execute, step_row(left).pk)
        assert entered.wait(10)
        try:
            assert pool.submit(execute, step_row(right).pk).result(timeout=10)
            waiting = step_row(right)
            assert (waiting.status, waiting.waiting_kind, waiting.retries, waiting.page_index) == (
                "waiting", "time", 0, 0,
            )
            assert waiting.state == checkpoint
            attempt = StepAttempt.system_queryset().get(step_run=waiting)
            assert attempt.effect_started_at is None and attempt.error == ""
            assert not cycle.extracted
        finally:
            release.set()
        assert first.result(timeout=10)
    assert not bridge.sync_is_locked()
    wake(right)
    run_until(right)
    left.refresh_from_db()
    assert left.status == right.status == "succeeded"
    assert [item[0] for item in cycle.extracted] == ["left", "right"]


def test_a_drain_opens_an_existing_stream_against_its_current_declaration(cycle):
    """A declaration that became authoritative reaches a stream the cycle did not create, and its subjects re-rank."""
    with system_context(reason="test stream became authoritative"):
        owner = get_user_model().objects.create_user(username="authority-owner")
        party = Party._base_manager.create(display_name="Ada (me)", created_by=owner)
        stream = open_stream(cycle.bridge, "records", "", cycle.adapter)
        link = RecordLink.objects.observe(stream, "partner-1", target=party)
        party.with_actor(owner).statements.set(aspect="identity", values={"display_name": "Ada (me)"})
        Party.statements.model._base_manager.create(
            subject=party,
            aspect="identity",
            asserted_by=str(to_subject_ref(cycle.bridge)),
            source_kind=SourceKind.SYSTEM_OF_RECORD,
            link=link,
            display_name="Ada (source)",
        )
        Party.statements.resolve(subject=party, aspect="identity")
    party.refresh_from_db()
    assert not stream.authoritative and party.display_name == "Ada (me)"

    cycle.transport.authoritative = True
    cycle.declared.clear()
    run = cycle.start(StreamStage, {"key": "records", "page_bound": 1})
    run_until(run)

    assert run.status == "succeeded"
    assert SyncStream.objects.current_for_bridge(cycle.bridge, "records").get().authoritative is True
    party.refresh_from_db()
    assert party.display_name == "Ada (source)"
    # Two pages, one declaration: the first page opens the stream, the second resumes it.
    assert len(cycle.extracted) == 2 and len(cycle.declared) == 1


def test_lost_lease_resumes_after_the_committed_cursor(cycle, monkeypatch):
    real_advance = steps.advance_stream
    lost = False

    def commit_then_lose_worker(*args, **kwargs):
        nonlocal lost
        page = real_advance(*args, **kwargs)
        if not lost:
            lost = True
            raise WorkerLost()
        return page

    monkeypatch.setattr(steps, "advance_stream", commit_then_lose_worker)
    run = cycle.start(StreamStage, {"key": "records", "page_bound": 1})
    row = step_row(run)
    with pytest.raises(WorkerLost):
        runner.execute(row.pk)
    assert SyncStream.objects.current_for_bridge(cycle.bridge, "records").get().cursor == {"offset": 1}
    assert step_row(run).state == {}
    with system_context(reason="test lost stream worker lease"):
        with system_context(reason="fixtures.load"):
            StepRun.objects.filter(pk=row.pk).update(deadline_at=Now() - timedelta(seconds=1))
    assert runner.reap() == 1
    wake(run)

    run_until(run)

    assert run.status == "succeeded"
    assert cycle.applied == [":0", ":1"]
    assert cycle.extracted == [("", 1, 0, 1), ("", 1, 1, 1)]
    assert applied_history().count() == 2
    # Settlement counts acknowledge outputs; the first page committed independently.
    assert run.output["counts"]["cycle_items"] == 1
    assert list(
        StepAttempt.system_queryset().filter(step_run=row).order_by("number").values_list("result", flat=True)
    ) == ["timed_out", "succeeded"]


def test_map_keeps_each_partition_cursor_and_collects_its_counts(cycle):
    cycle.transport.partitions = ("east", "west")
    run = cycle.start(
        StreamStage,
        {
            "items": [
                {"key": "records", "partition": partition, "page_bound": 1} for partition in cycle.transport.partitions
            ]
        },
        mapped=True,
    )

    run_until(run)

    assert run.status == "succeeded"
    assert [item["output"]["counts"]["cycle_items"] for item in run.output] == [2, 2]
    assert sorted(cycle.applied) == ["east:0", "east:1", "west:0", "west:1"]
    # Four pages over two partitions: the adapter declares once per drained partition.
    assert len(cycle.extracted) == 4 and len(cycle.declared) == 2
    cycle.bridge.refresh_from_db()
    assert cycle.bridge.last_sync_items == 4


def _rediscovering(cycle, monkeypatch):
    """A subject whose capability learns its account at discovery, sent to discover again by a re-entered secret."""
    monkeypatch.setattr(ConnectionBridge, "capability_impl", property(cycle.adapter_class))
    with system_context(reason="test a re-entered secret under a sync cycle"):
        bridge = make_integration("rediscovering-cycle", model=ConnectionBridge)
        assert bridge.finish_discovery(credential_pk=bridge.credential_id, generation=bridge.discovery_generation)
        bridge.credential.replace_material({"api_key": "re-entered"})
        bridge.refresh_from_db()
    assert bridge.discovery_pending
    return bridge


def test_a_step_waits_for_pending_discovery_without_an_attempt_and_resumes_once_it_settles(cycle, monkeypatch):
    bridge = _rediscovering(cycle, monkeypatch)
    run = cycle.start(StreamStage, {"key": "records", "page_bound": 1}, subject=bridge)

    assert runner.execute(step_row(run).pk)

    waiting = step_row(run)
    assert (waiting.status, waiting.waiting_kind, waiting.retries) == ("waiting", "time", 0)
    assert step_notes(waiting)[-1]["message"] == "Connection discovery must finish before syncing."
    attempt = StepAttempt.system_queryset().get(step_run=waiting)
    assert attempt.effect_started_at is None and attempt.error == ""
    assert cycle.extracted == []
    with system_context(reason="test discovery settles under a waiting cycle"):
        assert bridge.finish_discovery(credential_pk=bridge.credential_id, generation=bridge.discovery_generation)
    wake(run)

    run_until(run)

    assert run.status == "succeeded" and step_row(run).retries == 0
    assert run.output["counts"]["cycle_items"] == 2


def test_a_step_waiting_on_a_due_discovery_backs_off_and_notes_once_per_attempt(cycle, monkeypatch):
    bridge = _rediscovering(cycle, monkeypatch)
    run = cycle.start(StreamStage, {"key": "records", "page_bound": 1}, subject=bridge)
    message = "Connection discovery must finish before syncing."
    delays = []
    # The discovery's retry time has passed: its worker holds the attempt, and the step checks back.
    for _ in range(3):
        if delays:
            wake(run)
        started = timezone.now()
        assert runner.execute(step_row(run).pk)
        delays.append(step_row(run).wake_at - started)
    assert delays[1] > timedelta(seconds=1.5) and delays[2] > timedelta(seconds=3)
    assert [note["message"] for note in step_notes(step_row(run))] == [message]
    with system_context(reason="test discovery starts another attempt"):
        type(bridge).objects.filter(pk=bridge.pk).update(discovery_attempts=bridge.discovery_attempts + 1)
    wake(run)
    assert runner.execute(step_row(run).pk)
    assert [note["message"] for note in step_notes(step_row(run))] == [message, message]
    assert step_row(run).retries == 0 and cycle.extracted == []


def test_a_step_fails_with_the_discovery_message_once_discovery_failed(cycle, monkeypatch):
    bridge = _rediscovering(cycle, monkeypatch)
    with system_context(reason="test rediscovery refused the re-entered secret"):
        assert bridge.finish_discovery(
            credential_pk=bridge.credential_id, generation=bridge.discovery_generation,
            error=IntegrationFailure("This key reads another account."),
        )
    run = cycle.start(StreamStage, {"key": "records", "page_bound": 1}, subject=bridge)

    assert runner.execute(step_row(run).pk)

    attempt = StepAttempt.system_queryset().get(step_run=step_row(run))
    assert (attempt.result, attempt.error) == ("failed", "IntegrationError: This key reads another account.")
    # A failed discovery needs the operator: the step fails at once, nothing read, rather than retrying.
    assert step_row(run).status == "failed" and cycle.extracted == []


# A resolver that is briefly offline can answer "no such host" (macOS does), so that is transport too.
@pytest.mark.parametrize("failure", [ConnectionError("The transport is unavailable."), AddressResolutionError()])
def test_transport_failure_uses_native_retry_without_advancing_cursor(cycle, failure):
    cycle.transport.pages = [failure]
    run = cycle.start(StreamStage, {"key": "records", "page_bound": 1})
    assert runner.execute(step_row(run).pk)
    row = step_row(run)
    assert row.status == "waiting" and row.retries == 1
    assert SyncStream.objects.current_for_bridge(cycle.bridge, "records").get().cursor == {}
    cycle.transport.pages = None
    wake(run)

    run_until(run)

    assert run.status == "succeeded"
    assert run.output["counts"]["cycle_items"] == 2


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (
            ConnectionError("Connection refused by the source."),
            "Retryable: Stream transport failed.; caused by ConnectionError: Connection refused by the source.",
        ),
        (
            AddressResolutionError(),
            "Retryable: The bridge host could not be resolved.; "
            "caused by AddressResolutionError: URL host could not be resolved.",
        ),
    ],
)
def test_transport_failure_attempt_names_its_cause(cycle, failure, error):
    """The attempt's error keeps the transport exception behind the step's generic retry message."""
    cycle.transport.pages = [failure]
    run = cycle.start(StreamStage, {"key": "records", "page_bound": 1})
    assert runner.execute(step_row(run).pk)
    attempt = StepAttempt.system_queryset().get(step_run=step_row(run))
    assert (attempt.result, attempt.error) == ("failed", error)


def test_rescan_rotates_bounded_identity_reads_before_waiting(cycle):
    cycle.transport.partitions = ("east", "west")
    for partition in cycle.transport.partitions:
        stream = open_stream(cycle.bridge, "records", partition, cycle.adapter)
        advance_stream(stream, cycle.adapter)
        with system_context(reason='fixtures.load'):
            for offset in range(2):
                failure_state(
                    RecordLink.objects.get(stream=stream, external_key=f"{partition}:{offset}").record_failure(
                        kind=SyncFailureKind.SEMANTIC, code=f"retry_{offset}", source_hash=f"source-{offset}"
                    ),
                    retry_at=timezone.now(),
                )
    run = cycle.start(
        Rescan,
        {"streams": [{"key": "records", "partition": partition} for partition in cycle.transport.partitions]},
        config={"rescan_bound": 1},
    )

    assert runner.execute(step_row(run).pk)
    assert cycle.rescanned == [("east", ("east:0",))]
    assert step_row(run).state["rescan_index"] == 1
    assert len(step_row(run).state["selected_failure_ids"]) == 1
    assert runner.execute(step_row(run).pk)
    assert cycle.rescanned == [("east", ("east:0",)), ("west", ("west:0",))]
    assert step_row(run).status == "ready"
    assert (
        sum(
            len(row.sync_failures(open_only=True))
            for row in SyncStream.objects.current_for_bridge(cycle.bridge, "records").with_actor(cycle.bridge.owner)
        )
        == 2
    )
    run_until(run)

    assert run.status == "succeeded"
    assert [keys for _, keys in cycle.rescanned] == [("east:0",), ("west:0",), ("east:1",), ("west:1",)]
    assert not any(
        row.sync_failures(open_only=True)
        for row in SyncStream.objects.current_for_bridge(cycle.bridge, "records").with_actor(cycle.bridge.owner)
    )
    assert run.output["counts"] == {"streams": 2}


@pytest.mark.parametrize("fallback", [False, True])
def test_rescan_completes_requested_baseline_one_page_per_attempt(cycle, fallback):
    stream = open_stream(cycle.bridge, "records", "", cycle.adapter)
    advance_stream(stream, cycle.adapter)
    if fallback:
        cycle.transport.identity_reads = False
        with system_context(reason='fixtures.load'):
            failure_state(
                RecordLink.objects.get(stream=stream, external_key=":0").record_failure(
                    kind=SyncFailureKind.SEMANTIC, code="retry_baseline", source_hash="source-0"
                ),
                retry_at=timezone.now(),
            )
    else:
        SyncStream.objects.request_resync(stream)
    run = cycle.start(Rescan, {"streams": [{"key": "records"}]}, config={"rescan_bound": 1})

    assert runner.execute(step_row(run).pk)
    replacement = SyncStream.objects.current_for_bridge(cycle.bridge, "records").get()
    assert replacement.generation == 2 and replacement.phase == StreamPhase.BASELINE
    assert replacement.cursor == ({} if fallback else {"offset": 1})
    assert runner.execute(step_row(run).pk)
    replacement.refresh_from_db()
    assert replacement.cursor == {"offset": 1 if fallback else 2}, list(
        StepAttempt.system_queryset().filter(step_run__run=run).values_list("error", flat=True)
    )
    assert replacement.phase == (StreamPhase.BASELINE if fallback else StreamPhase.DELTA)

    run_until(run)

    assert run.status == "succeeded"
    replacement.refresh_from_db()
    assert replacement.cursor == {"offset": 2} and replacement.phase == StreamPhase.DELTA


def test_rescan_leaves_conflicts_to_review_without_applying_them(cycle):
    stream = open_stream(cycle.bridge, "records", "", cycle.adapter)
    advance_stream(stream, cycle.adapter)
    failure = conflict(cycle, stream, 0)
    cycle.applied.clear()
    run = cycle.start(Rescan, {"streams": [{"key": "records"}]})

    run_until(run)

    assert run.status == "succeeded"
    assert cycle.rescanned == [] and cycle.applied == []
    failure = failure_state(failure)
    assert failure.is_open
    assert run.output["failure_ids"] == [failure.id]


def test_rescan_finishes_when_the_remaining_failures_back_off_past_its_interval(cycle):
    stream = open_stream(cycle.bridge, "records", "", cycle.adapter)
    advance_stream(stream, cycle.adapter)
    with system_context(reason='fixtures.load'):
        failure = failure_state(
            RecordLink.objects.get(stream=stream, external_key=":0").record_failure(
                kind=SyncFailureKind.SEMANTIC, code="invalid_vat", source_hash="source-0"
            ),
            retry_at=timezone.now() + timedelta(minutes=2),
        )
    run = cycle.start(Rescan, {"streams": [{"key": "records"}]}, config={"reconcile_seconds": 60})

    run_until(run)

    assert run.status == "succeeded"
    assert cycle.rescanned == []
    assert failure_state(failure).is_open
    assert run.output["failure_ids"] == [failure.id]


def test_conflicts_share_one_multiple_decision_and_retry_with_its_answer(cycle):
    stream = open_stream(cycle.bridge, "records", "", cycle.adapter)
    advance_stream(stream, cycle.adapter)
    conflicts = [conflict(cycle, stream, index) for index in range(2)]
    run = cycle.start(ConflictReview, {"streams": [{"key": "records"}]})
    run_until(run)
    row = step_row(run)
    decision = Decision.system_queryset().get(pk=row.decision_id)
    assert decision.records.with_actor(cycle.bridge.owner).count() == 2 and row.waiting_kind == "decision"
    decide(decision, actor=cycle.bridge.owner, chosen=[record.link.public_id for record in conflicts])
    assert deliver_decision_wakes(cycle.sent, decision.pk) == [1]
    run_until(run)
    assert run.status == "failed"
    assert len(SyncStream.objects.with_actor(cycle.bridge.owner).get(pk=stream.pk).sync_failures(open_only=True)) == 2
    for failure in conflicts:
        failure.resolve_conflict(keep=ConflictKeep.REMOTE)
    with system_context(reason="fixtures.load"):
        row.run.version.workflow.system_grant_record_access("editor", cycle.bridge.owner)
    StepRun.objects.retry_step(row, actor=cycle.bridge.owner)
    run_until(run)
    assert run.status == "succeeded" and run.output["failure_ids"] == []
    assert Decision.system_queryset().count() == 1


def test_unresolved_conflict_fails_without_asking_another_question(cycle):
    stream = open_stream(cycle.bridge, "records", "", cycle.adapter)
    advance_stream(stream, cycle.adapter)
    conflict(cycle, stream, 0)
    run = cycle.start(ConflictReview, {"streams": [{"key": "records"}]})
    run_until(run)
    decision = Decision.system_queryset().get(pk=step_row(run).decision_id)
    decide(decision, actor=cycle.bridge.owner, chosen=[decision.proposal["alternatives"][0]["key"]])
    assert deliver_decision_wakes(cycle.sent, decision.pk) == [1]
    run_until(run)
    assert run.status == "failed" and Decision.system_queryset().count() == 1
    assert len(SyncStream.objects.with_actor(cycle.bridge.owner).get(pk=stream.pk).sync_failures(open_only=True)) == 1


@pytest.mark.parametrize("step", [StreamStage, Rescan])
def test_sync_cycles_refuse_a_stream_that_writes_back(cycle, step):
    """No cycle stage pushes, so a two-way partition is refused rather than left with refusals nothing retries."""
    cycle.transport.direction = StreamDirection.BIDIRECTIONAL
    if step is Rescan:
        open_stream(cycle.bridge, "records", "", cycle.adapter)
    value = {"key": "records"} if step is StreamStage else {"streams": [{"key": "records"}]}
    run = cycle.start(step, value)

    run_until(run)

    assert run.status == "failed"
    assert not cycle.extracted and not cycle.rescanned
    failure = StepAttempt.system_queryset().filter(step_run=step_row(run)).latest("number")
    assert "Workflow sync cycles pull only" in failure.error


def test_coverage_rejects_duplicate_partitions():
    with pytest.raises(ValidationError, match="distinct"):
        CoverageInput(streams=[{"key": "records"}, {"key": "records"}])


@pytest.mark.parametrize("step", [StreamStage, Rescan])
@pytest.mark.parametrize("fault", ["stalled", "reset"])
def test_sync_steps_stop_stalled_pages_and_repeated_baseline_resets(cycle, step, fault):
    """Both drivers must terminate malformed continuation rather than page forever."""
    cycle.transport.pages = (
        [CursorInvalid(), CursorInvalid()]
        if fault == "reset"
        else [
            StreamPage((), {}, exhausted=False),
            StreamPage((), {}, exhausted=False),
        ]
    )
    if step is Rescan:
        open_stream(cycle.bridge, "records", "", cycle.adapter)
    value = {"key": "records"} if step is StreamStage else {"streams": [{"key": "records"}]}
    run = cycle.start(step, value)

    run_until(run, max_steps=3)

    assert run.status == "failed"
    assert len(cycle.extracted) == 2
    row = step_row(run)
    assert row.attempt == 2 and row.page_index == 1
    failure = StepAttempt.system_queryset().get(step_run=row, number=2)
    assert ("fresh baseline" if fault == "reset" else "repeated a page") in failure.error
    assert "cursor" not in row.state
    cycle.bridge.refresh_from_db()
    assert cycle.bridge.sync_error == "Sync workflow failed."


@pytest.mark.parametrize("step", [StreamStage, Rescan])
def test_same_cursor_with_changed_replica_hashes_makes_progress(cycle, step):
    """Opaque cursors can remain fixed while their replica observations advance."""
    cycle.transport.pages = [
        StreamPage((RecordChange("record", {}, "first", mapped_payload={"value": "first"}),), {}, exhausted=False),
        StreamPage(
            (
                RecordChange(
                    "record",
                    {},
                    "second",
                    mapped_payload={"value": "second"},
                    projection={"value": "first"},
                ),
            ),
            {},
            exhausted=False,
        ),
        StreamPage((), {}),
    ]
    if step is Rescan:
        open_stream(cycle.bridge, "records", "", cycle.adapter)
    value = {"key": "records"} if step is StreamStage else {"streams": [{"key": "records"}]}
    run = cycle.start(step, value)

    run_until(run, max_steps=4)

    assert run.status == "succeeded"
    assert cycle.applied == ["record", "record"]
    assert list(applied_history().order_by("history_date").values_list("source_hash", flat=True)) == [
        "first",
        "second",
    ]


def test_a_secret_re_entered_while_the_step_waits_for_the_bridge_lock_holds_its_io_back(cycle, monkeypatch):
    monkeypatch.setattr(ConnectionBridge, "capability_impl", property(cycle.adapter_class))
    cycle.transport.parallelism = 1
    with system_context(reason="test a secret re-entered under a waiting step"):
        bridge = make_integration("re-entered-under-lock", model=ConnectionBridge)
        assert bridge.finish_discovery(credential_pk=bridge.credential_id, generation=bridge.discovery_generation)
    sync_lock = ConnectionBridge.sync_lock

    @contextmanager
    def re_entered_while_waiting(self):
        with system_context(reason="test the secret re-entered meanwhile"):
            self.credential.replace_material({"api_key": "re-entered"})
        with sync_lock(self) as acquired:
            yield acquired

    monkeypatch.setattr(ConnectionBridge, "sync_lock", re_entered_while_waiting)
    ctx = SimpleNamespace(
        now=timezone.now(), state={}, heartbeat=Mock(), begin_effect=Mock(), wait=lambda **values: Wait(**values),
    )
    with steps.bridge_io(ctx, bridge) as result:
        # Admitted on the row as loaded, asked again under the lock: no IO on the re-entered secret.
        assert isinstance(result, Wait)
    ctx.begin_effect.assert_not_called()


def test_stream_step_passes_interruption_through(cycle):
    """Stopping at the stream boundary closes the adapter without a transport retry."""
    run = cycle.start(StreamStage, {"key": "records", "page_bound": 1})
    runner.stopping.set()
    try:
        assert runner.execute(step_row(run).pk)
    finally:
        runner.stopping.clear()
    step = step_row(run)
    assert step.status == "ready" and step.retries == 0 and step.page_index == 0
    attempt = StepAttempt.system_queryset().get(step_run=step)
    assert attempt.result == "interrupted" and attempt.effect_started_at is None
    assert cycle.closed and not cycle.extracted
