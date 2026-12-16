"""Closed execution contracts shared by producers and worker startup."""

from dataclasses import dataclass
from enum import StrEnum

from angee.jobs.timeouts import TASK_SETTLEMENT_RESERVE_SECONDS


class JobKind(StrEnum):
    CONTROL = "control"
    DEFAULT = "default"
    WORKFLOW = "workflow"
    AGENT = "agent"
    BULK = "bulk"
    LIVE = "live"


@dataclass(frozen=True)
class KindContract:
    """A lane's fixed name stays reserved while producers change settings."""

    lane_setting: str | None
    fixed_queue: str | None
    pools: frozenset[str]
    runtime_bound: str
    retries: str
    min_grace: int  # Seconds, in addition to the drain delay for turns.
    recovery: str


_PREFORK = frozenset({"prefork"})
_EITHER = _PREFORK | {"threads"}
_STEP_RECOVERY = "Redispatch READY steps after 60 s and reap RUNNING claims at their deadlines."

CONTRACTS = {
    JobKind.CONTROL: KindContract(
        "ANGEE_CONTROL_QUEUE",
        "control",
        _EITHER,
        "Tick recovery 10 s, turn sweep phases 4 s. Redispatch and fan-out only bound individual publishes.",
        "Cancellation only, unlimited with backoff up to 15 s.",
        30,
        "Next beat occurrence. Cancellation is best effort and can be lost.",
    ),
    JobKind.DEFAULT: KindContract(
        None,
        None,
        _PREFORK,
        "Global Celery limits.",
        "Per task, including mail countdowns, embedding ETAs and checklist retries.",
        60,
        "Delivery lease and release, webform redelivery, embedding reconciliation, checklist sweeps, pending "
        "discoveries and the next periodic occurrence. Lost decision notices rely on the daily digest.",
    ),
    JobKind.WORKFLOW: KindContract(
        "ANGEE_WORKFLOW_QUEUE",
        "workflows",
        _PREFORK,
        "Global limits and IO budget at claim.",
        "None. Retry policy lives in rows.",
        60,
        f"{_STEP_RECOVERY} Tick recovery covers wakes.",
    ),
    JobKind.AGENT: KindContract(
        "ANGEE_AGENT_QUEUE",
        "agents",
        _EITHER,
        "Work budget, absolute cap and renewable 60 s lease. Global limits on prefork.",
        "None. Never replay a started turn.",
        TASK_SETTLEMENT_RESERVE_SECONDS,
        "Sweep resends the PENDING head after 60 s and fails expired RUNNING turns.",
    ),
    JobKind.BULK: KindContract(
        "ANGEE_BULK_QUEUE",
        "bulk",
        _PREFORK,
        "Global limits and sync budget.",
        "Sync autoretries three times with backoff up to 600 s.",
        60,
        f"Recover stale queued syncs after 300 s. {_STEP_RECOVERY}",
    ),
    JobKind.LIVE: KindContract(
        None,
        None,
        frozenset({"threads"}),
        "Cooperative wake loop and optional process isolation.",
        "None.",
        70,
        "Reconcile desired bridge sessions every 60 s.",
    ),
}
