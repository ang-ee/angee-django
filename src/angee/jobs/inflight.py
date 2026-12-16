"""Domain observations contributed through ANGEE_JOB_INFLIGHT."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from time import monotonic
from typing import Any

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Count, Max, Q, QuerySet, Window
from django.db.models.functions import Now
from django.utils.module_loading import import_string
from django_celery_beat.models import PeriodicTask

from angee.base.transactions import database_timeout, statement_deadline
from angee.jobs.kinds import JobKind

type Sample = tuple[tuple[str, str], ...]
SAMPLE_LIMIT = 5


@dataclass(frozen=True)
class Evidence:
    """One count, or unknown. Only the CLI may expose the bounded public identifiers."""

    key: str
    kinds: frozenset[JobKind]
    count: int | None
    oldest: datetime | None = None
    max_dispatches: int | None = None
    blocks: frozenset[str] = frozenset()
    sample: Sample = ()
    deadline: bool = False
    recovery_behind: bool = False
    note: str = ""


@dataclass(frozen=True)
class NotApplicable:
    """A provider positively identified work belonging to another scheduler."""

    note: str


def summarize(rows: QuerySet, parent: str, **aggregates: Any) -> tuple[dict[str, Any], Sample]:
    """Count the entire selection while returning at most five ordered pairs in the same query."""
    windows = {name: Window(expr) for name, expr in aggregates.items()}
    parent_id = f"{parent}__sqid"
    records = list(rows.values(parent_id, "sqid", total=Window(Count("pk")), **windows)[:SAMPLE_LIMIT])
    totals = records[0] if records else {"total": 0}
    return totals, tuple((r[parent_id], r["sqid"]) for r in records)


def occurrence(value: object) -> datetime | None:
    """An ISO switch or occurrence is comparable only with an explicit UTC offset."""
    if isinstance(value, str):
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError:
            return None
        if timestamp.tzinfo is not None:
            return timestamp
    return None


type Provider = Callable[..., list[Evidence] | NotApplicable]


@contextmanager
def _read(deadline: float) -> Iterator[None]:
    """Own the PostgreSQL local setting and refuse further statements after abandonment."""
    with statement_deadline(deadline), transaction.atomic(), database_timeout(timedelta(seconds=2), restore=False):
        yield


class BeatState(StrEnum):
    """Stable observation names with the existing jobs status text and JSON values."""

    missing = "missing"
    disabled = "disabled"
    never_run = "never run"
    last_recorded_scheduling_attempt = "last recorded scheduling attempt"

    # The text command prints the observation dictionary.
    __repr__ = str.__repr__


def beat_sample() -> tuple[datetime, dict[str, dict[str, object]]]:
    """Read database time even with no periodic rows, in the same statement as the control entries."""
    entries = {
        name: entry["schedule"]
        for name, entry in getattr(settings, "CELERY_BEAT_SCHEDULE", {}).items()
        if settings.ANGEE_JOB_KINDS.get(entry["task"]) == JobKind.CONTROL
    }
    fields: dict[str, Any] = {}
    for i, name in enumerate(entries):
        match = Q(name=name)
        fields[f"present{i}"] = Count("pk", filter=match)
        fields[f"enabled{i}"] = Count("pk", filter=match & Q(enabled=True))
        fields[f"last{i}"] = Max("last_run_at", filter=match)
    rows = PeriodicTask.objects.filter(name__in=entries) if entries else PeriodicTask.objects.filter(pk__isnull=True)
    data = rows.aggregate(clock=Max(Now(), default=Now()), **fields)
    now = data["clock"]
    beat: dict[str, dict[str, object]] = {}
    for i, (name, interval) in enumerate(entries.items()):
        last = data[f"last{i}"]
        if not data[f"present{i}"]:
            beat[name] = {"state": BeatState.missing}
        elif not data[f"enabled{i}"]:
            beat[name] = {"state": BeatState.disabled}
        elif not last:
            beat[name] = {"state": BeatState.never_run}
        else:
            age = (now - last).total_seconds()
            seconds = interval.total_seconds() if isinstance(interval, timedelta) else interval
            stale = isinstance(seconds, (int, float)) and age > seconds + 240
            beat[name] = {"state": BeatState.last_recorded_scheduling_attempt, "age_seconds": age, "stale": stale}
    return now, beat


@dataclass
class Domain:
    """One database clock, independent provider transactions and no retained exceptions."""

    now: datetime | None = None
    beat: dict[str, dict[str, object]] = field(default_factory=dict)
    evidence: list[Evidence] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def collect(self, *, since: datetime | None, deadline: float) -> None:
        try:
            with _read(deadline):
                self.now, self.beat = beat_sample()
        except Exception as exc:
            # A missing beat table must not decide a report. Read the clock alone.
            self.notes.append(f"beat unknown ({type(exc).__name__})")
            try:
                with _read(deadline):
                    clock = ContentType.objects.filter(pk__isnull=True).aggregate(clock=Max(Now(), default=Now()))
                    self.now = clock["clock"]
            except Exception as error:
                self.unknown.append(f"database time unknown ({type(error).__name__})")
                return
        for name, path in sorted(settings.ANGEE_JOB_INFLIGHT.items()):
            if deadline - monotonic() < 2.5:
                self.unknown.append(f"{name} skipped (deadline)")
                continue
            try:
                with _read(deadline):
                    provider: Provider = import_string(path)
                    result = provider(now=self.now, since=since)
                if isinstance(result, NotApplicable):
                    self.notes.append(result.note)
                else:
                    if not isinstance(result, list) or not all(isinstance(row, Evidence) for row in result):
                        raise TypeError
                    self.evidence.extend(result)
                    self.unknown.extend(f"{item.key} unknown" for item in result if item.count is None)
            except Exception as exc:
                self.unknown.append(f"{name} unknown ({type(exc).__name__})")

    def diagnostics(self) -> dict[str, Any]:
        """Project counts and relative times. Report masks and raw datetimes stay internal."""
        readings = {}
        for item in self.evidence:
            detail: dict[str, Any] = {"count": item.count}
            if item.oldest is not None and self.now is not None:
                age = (self.now - item.oldest).total_seconds()
                if item.deadline:
                    detail["seconds_to_deadline"] = -age
                else:
                    detail["age_seconds"] = age
            if item.max_dispatches is not None:
                detail["max_dispatches"] = item.max_dispatches
            if item.sample:
                detail["sample"] = item.sample[:SAMPLE_LIMIT]
            if item.note:
                detail["note"] = item.note
            readings[item.key] = detail
        return readings
