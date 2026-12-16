"""Bounded stream retries, paging and coverage over integrate's durable owners."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta
from typing import Any

from celery.exceptions import SoftTimeLimitExceeded
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from pydantic import BaseModel, ConfigDict, Field, model_validator
from rebac import system_context

from angee.base.models.identity import public_id_of
from angee.decisions.contracts import DecisionContext, DecisionProposal, DecisionRecordReference, DecisionRequest
from angee.integrate.errors import IntegrationError
from angee.integrate.impl import AdapterContractError, BridgeImpl
from angee.integrate.models import Bridge
from angee.integrate.net import AddressResolutionError
from angee.integrate.states import StreamPhase, SyncFailureKind
from angee.integrate.streams import advance_stream, begin_stream_cycle, open_stream
from angee.workflows.context import StepContext
from angee.workflows.decision_steps import DecisionStep
from angee.workflows.steps import (
    AttemptInterrupted,
    Retryable,
    RetryPolicy,
    Settlement,
    Step,
    StepMode,
    Superseded,
    Wait,
    Workload,
)


class StreamReference(BaseModel):
    """A declared partition, independent of its current stream generation."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    key: str = Field(min_length=1)
    partition: str = ""

    def current_stream(self, bridge: Bridge) -> Any:
        """Resolve the opened partition's current epoch through its durable owner."""
        manager = apps.get_model("integrate", "SyncStream").objects
        return _pull_only(manager.current_for_bridge(bridge, self.key).get(partition=self.partition))


class StreamStageInput(StreamReference):
    """One mapped partition and its page bound; SyncStream alone owns the cursor."""

    page_bound: int = Field(default=100, ge=1)


class StreamStageOutput(BaseModel):
    """Acknowledged page counts and current stream/failure evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    counts: dict[str, int]
    failure_ids: list[str]
    evidence: list[DecisionRecordReference]

    @classmethod
    def for_streams(cls, streams: list[Any], *, counts: dict[str, int]) -> StreamStageOutput:
        """Project unresolved truth through its manager for the admitted partitions."""
        failures = [row for stream in streams for row in stream.sync_failures(open_only=True)]
        links = {row.link.pk: row.link for row in failures if row.link is not None}

        return cls(
            counts=counts,
            failure_ids=[row.id for row in failures],
            evidence=[_reference(row) for row in [*streams, *links.values()]],
        )


class CoverageInput(BaseModel):
    """The distinct partition set whose coverage the admitted cycle requires."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    streams: list[StreamReference] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_streams(self) -> CoverageInput:
        """Reject repeated partitions rather than rescanning them twice."""
        identities = [(stream.key, stream.partition) for stream in self.streams]
        if len(identities) != len(set(identities)):
            raise ValueError("Coverage streams must be distinct.")
        return self

    def current_streams(self, bridge: Bridge) -> list[Any]:
        """Resolve each declared partition through the durable epoch owner."""
        return [row.current_stream(bridge) for row in self.streams]


class RescanConfig(BaseModel):
    """Bounded work and a retry horizon measured from the first pass."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    reconcile_seconds: int = Field(default=60, ge=1)
    rescan_bound: int = Field(default=100, ge=1)


class StreamStage(Step[StreamStageInput, StreamStageOutput, None]):
    """Retry due identities and commit one driver page per bounded attempt.

    Workflow checkpoints retain counts and continuation digests, never cursors. A worker
    lost after the page commits cannot replay that page; its unacknowledged
    count is absent because stream advancement and workflow settlement commit
    independently. Fan-out belongs to the native map step.

    A stage run is one drain of its partition: its first page opens the stream, which
    reconciles it with the adapter's current declaration (``open_stream``), and each
    later page resumes the stream that page opened. Before incremental extraction,
    ``begin_stream_cycle`` retries a bounded batch of due failures. Checkpoints
    continue while pages or retries due at the first pass remain, so recovery follows
    the workflow's dependency order even when a later stage prevents final rescan.
    Checkpoints exclude selected failure IDs from later passes even when the retry
    leaves them unchanged. Without identity reads, one baseline (including one
    already underway) exhausts recovery for this run.
    Backoff, pins and conflicts stay with the driver; this stage never waits for
    future retries.
    """

    key = "integrate_stream"
    icon = "refresh"
    label = "Advance sync stream"
    summary = "Fetch the next pages of an integration's sync stream."
    mode = StepMode.IO
    workload = Workload.BULK
    effect_idempotent = True
    retry = RetryPolicy(max_attempts=3)

    def run(self, ctx: StepContext) -> Settlement:
        """Retry a bounded batch, then apply one page through integrate's transactions."""
        bridge = _bridge_subject(ctx)
        started_at = ctx.state.get("started_at", ctx.now.isoformat())
        started = datetime.fromisoformat(started_at)
        selected_failure_ids = set(ctx.state.get("selected_failure_ids", ()))
        with bridge_io(ctx, bridge) as adapter:
            if isinstance(adapter, Wait):
                return adapter
            if ctx.state.get("progress") is None:
                stream = _pull_only(open_stream(bridge, ctx.input.key, ctx.input.partition, adapter))
            else:
                stream = ctx.input.current_stream(bridge)
            if stream.phase != StreamPhase.BASELINE:
                stream = begin_stream_cycle(
                    stream, adapter, page_bound=ctx.input.page_bound, due_by=started,
                    selected_failure_ids=selected_failure_ids,
                )
            page = advance_stream(stream, adapter, page_bound=ctx.input.page_bound)
            with system_context(reason="integrate.stream.cycle"):
                more = not page.exhausted or (
                    adapter.supports_identity_reads
                    and page.stream.accepts_rescan()
                    and bool(page.stream.links.model.objects.filter(stream=page.stream).rescan(
                        limit=1, due_by=started, exclude_ids=selected_failure_ids,
                    ))
                )
        progress, resets = page.check_continuation(
            previous=ctx.state.get("progress"),
            resets=ctx.state.get("resets", 0),
        )
        cycle_items = ctx.state.get("cycle_items", 0) + page.count
        if more:
            return ctx.next_page({
                "started_at": started_at,
                "selected_failure_ids": sorted(selected_failure_ids),
                "cycle_items": cycle_items, "progress": progress, "resets": resets,
            })
        return ctx.done(
            StreamStageOutput.for_streams(
                [page.stream],
                counts={"page_items": page.count, "cycle_items": cycle_items},
            )
        )


class Rescan(Step[CoverageInput, StreamStageOutput, RescanConfig]):
    """Rescan one partition per attempt and wait while a retry falls due.

    The driver owns due-identity selection, conflict exclusion and baseline
    fallback. Checkpoints retain selected failure IDs across partitions, pages and
    waits, so no failure is selected twice. Already-due work continues immediately;
    future retries can keep the step waiting only until the first pass plus
    ``reconcile_seconds``. Churning source hashes cannot extend that horizon.
    Without identity reads, one baseline per partition exhausts recovery for this
    run, including one already underway. Remaining failures stay on their links
    for a later cycle and the step finishes reporting them. A baseline's persisted
    phase survives lost workflow settlement; continuation carries the partition
    index and progress digest, never a cursor.
    """

    key = "integrate_rescan"
    icon = "refresh"
    label = "Recheck sync coverage"
    summary = "Recheck an integration's sync coverage and retry what is due."
    mode = StepMode.IO
    workload = Workload.BULK
    effect_idempotent = True
    retry = RetryPolicy(max_attempts=3)

    def run(self, ctx: StepContext) -> Settlement:
        """Bound recovery work before testing the current failure truth."""
        bridge = _bridge_subject(ctx)
        streams = ctx.input.current_streams(bridge)
        started_at = ctx.state.get("started_at", ctx.now.isoformat())
        index = ctx.state.get("rescan_index", 0)
        stream = streams[index]
        selected_failure_ids = set(ctx.state.get("selected_failure_ids", ()))
        page = None
        with bridge_io(ctx, bridge) as adapter:
            if isinstance(adapter, Wait):
                return adapter
            if stream.phase != StreamPhase.BASELINE:
                stream = begin_stream_cycle(
                    stream, adapter, page_bound=ctx.config.rescan_bound,
                    selected_failure_ids=selected_failure_ids,
                )
            if stream.resync_required or stream.phase == StreamPhase.BASELINE:
                page = advance_stream(stream, adapter, page_bound=ctx.config.rescan_bound)
        checkpoint = {"started_at": started_at, "selected_failure_ids": sorted(selected_failure_ids)}
        if page is not None:
            progress, resets = page.check_continuation(
                previous=ctx.state.get("progress"),
                resets=ctx.state.get("resets", 0),
            )
            if not page.exhausted:
                return ctx.next_page({**checkpoint, "rescan_index": index, "progress": progress, "resets": resets})
        if index + 1 < len(streams):
            return ctx.next_page({**checkpoint, "rescan_index": index + 1})
        current = ctx.input.current_streams(bridge)
        wake = datetime.fromisoformat(started_at) + timedelta(seconds=ctx.config.reconcile_seconds)
        with system_context(reason="integrate.stream.cycle"):
            if adapter.supports_identity_reads and ctx.now < wake:
                for cutoff in (ctx.now, wake):
                    if any(
                        row.accepts_rescan() and row.links.model.objects.filter(stream=row).rescan(
                            limit=1, due_by=cutoff, exclude_ids=selected_failure_ids,
                        )
                        for row in current
                    ):
                        state = {**checkpoint, "rescan_index": 0}
                        return ctx.next_page(state) if cutoff == ctx.now else ctx.wait(until=wake, state=state)
        return ctx.done(StreamStageOutput.for_streams(current, counts={"streams": len(streams)}))


class ConflictReview(DecisionStep[CoverageInput, StreamStageOutput, None]):
    """Ask independent questions; direct domain edits resolve the failures."""

    key = "integrate_conflicts"
    icon = "help"
    label = "Review sync conflicts"
    summary = "Ask a person to review sync conflicts."

    def ask(self, ctx: StepContext) -> Settlement:
        streams = ctx.input.current_streams(_bridge_subject(ctx))
        conflicts = [
            row for stream in streams for row in stream.sync_failures(open_only=True, kind=SyncFailureKind.CONFLICT)
        ]
        # Decisions reference permission-bearing owners, never a JSON state slot.
        records = tuple(
            {
                (owner._meta.label, owner.pk): owner
                for row in conflicts
                for owner in (row.link if row.link is not None else row.stream,)
            }.values()
        )

        if records:
            return ctx.ask(
                DecisionRequest(
                    kind="review-sync-conflict",
                    records=records,
                    assignees=(ctx.actor,),
                    requester=None,
                    proposal=DecisionProposal.model_validate(
                        {
                            "multiple": True,
                            "alternatives": [
                                {"key": public_id_of(row), "label": f"Recheck {row}", "outcome": "done"}
                                for row in records
                            ],
                        }
                    ),
                    context=DecisionContext(references=tuple(_reference(row.stream) for row in conflicts)),
                )
            )
        return ctx.done(StreamStageOutput.for_streams(streams, counts={"streams": len(streams)}))

    def continue_with(self, ctx: StepContext, decision: Any, outcome: str) -> Settlement:
        streams = ctx.input.current_streams(_bridge_subject(ctx))
        if any(stream.sync_failures(open_only=True, kind=SyncFailureKind.CONFLICT) for stream in streams):
            raise ValidationError({"conflicts": "Resolve the sync conflicts before retrying this step."})
        return ctx.done(StreamStageOutput.for_streams(streams, counts={"streams": len(streams)}))


def _pull_only(stream: Any) -> Any:
    """Admit a pull-only partition: no cycle stage pushes, so none could write or retry a refused write."""
    if stream.writes_back:
        raise ValidationError(
            f"Workflow sync cycles pull only; stream {stream.key!r} partition {stream.partition!r} writes back."
        )
    return stream


def _bridge_subject(ctx: StepContext) -> Bridge:
    """Require a bridge after StepContext resolves the actor-readable subject."""
    bridge = ctx.subject
    if not isinstance(bridge, Bridge):
        raise ValidationError("Sync steps require a Bridge workflow subject.")
    return bridge


@contextmanager
def bridge_io(ctx: StepContext, bridge: Bridge) -> Iterator[BridgeImpl | Wait]:
    """Serialize single-partition adapters and fence one bounded IO operation.

    A cap of exactly one uses the bridge's existing sync/webhook lock across
    partitions and workflow runs. Contention waits without marking an effect or
    charging retry budget; callers return the yielded native Wait unchanged.
    Other caps retain native map scheduling rather than promising a semaphore.

    A host that does not resolve is retried too: a resolver that is briefly offline
    answers "no such host" on some platforms (macOS), and a host that truly has no
    address still fails once the step's attempts run out.

    Readiness is checked before any IO or lock (discovery takes the bridge lock to
    run): a bridge awaiting connection discovery, as a re-entered secret leaves it,
    waits the same way, until discovery's next attempt is due, and notes the
    discovery message once per discovery attempt. While that attempt is already
    due (its worker has it) the step checks back after a wait that doubles from
    one second. One whose discovery failed fails with that message. Once the
    lock is held, readiness is asked again on the bridge as stored now; a refusal
    there waits like contention, and the next attempt's check decides.
    """
    try:
        bridge.require_discovery_ready()
    except IntegrationError as refusal:
        if not bridge.discovery_pending:
            raise
        assert bridge.discovery_retry_at is not None  # discovery_pending reads the persisted deadline.
        attempt = [bridge.discovery_generation, bridge.discovery_attempts]
        waited = ctx.state.get("discovery_wait")
        waits = waited["waits"] + 1 if waited is not None and waited["attempt"] == attempt else 0
        if not waits:
            ctx.note(refusal.public_message, tone="warning")
        # Doubling from one second, at most about seventeen minutes.
        until = max(ctx.now + timedelta(seconds=2 ** min(waits, 10)), bridge.discovery_retry_at)
        yield ctx.wait(until=until, state={**ctx.state, "discovery_wait": {"attempt": attempt, "waits": waits}})
        return
    try:
        with closing(bridge.capability_impl) as adapter:
            lock = bridge.sync_lock() if adapter.sync_parallelism == 1 else nullcontext(True)
            with lock as acquired:
                if acquired:
                    try:
                        # Asked again under the lock on the bridge as stored now: a secret re-entered while
                        # the step waited for the lock holds its IO back, and the next attempt's check decides.
                        bridge.require_stored_discovery_ready()
                    except IntegrationError:
                        acquired = False
                if not acquired:
                    yield ctx.wait(until=ctx.now + timedelta(seconds=1), state=ctx.state)
                    return
                ctx.heartbeat()
                ctx.begin_effect()
                yield adapter
    except AddressResolutionError as error:
        raise Retryable("The bridge host could not be resolved.") from error
    except (
        AdapterContractError,
        AttemptInterrupted,
        ImproperlyConfigured,
        PermissionDenied,
        ValidationError,
        Retryable,
        Superseded,
        SoftTimeLimitExceeded,
    ):
        raise
    except Exception as error:  # noqa: BLE001 -- adapters quarantine semantic errors in the page owner.
        raise Retryable("Stream transport failed.") from error


def _reference(record: Any) -> DecisionRecordReference:
    return DecisionRecordReference(model=record._meta.label, id=public_id_of(record))
