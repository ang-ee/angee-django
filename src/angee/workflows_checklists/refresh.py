"""One pass that brings a record's checklist runs up to date.

No participant owns this rule: the engine owns runs, the checklist owner owns
results and the record owns its items. The pass orchestrates their verbs and
holds no lock of its own, so any number of passes for one record may overlap:
starts repeat by request key and the checklist owner fences every recording.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any

from django.apps import apps
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from rebac import actor_context, system_context

from angee.checklists.contracts import ChecklistStatus
from angee.checklists.managers import StaleChecklistRevision
from angee.workflows.states import RunStatus, WaitingKind
from angee.workflows_checklists.subjects import ChecklistRunSubject, ItemOutcome

logger = logging.getLogger(__name__)

REQUEST_KEY_PREFIX = "checklist-item:"
UNCHECKED_DETAIL = "This item could not be checked."
CANCEL_TIMEOUT = timedelta(seconds=2)
"""How long a pass waits for a waiting run's lock; a run busy applying its answer ends by its own fence."""


class ChecklistRefresh:
    """Start, cancel and repair the runs of one record's checklist at its current content token."""

    def __init__(self, record: ChecklistRunSubject) -> None:
        self.record: Any = record
        self.runs = apps.get_model("workflows", "WorkflowRun")
        self.workflow = apps.get_model("workflows", "Workflow").system_queryset().select_related("user").get(
            key=record.checklist_workflow_key,
        )
        self.principal = self.workflow.user

    def run(self) -> None:
        """Apply the item rules in order, then let the checklist owner announce completion."""
        with actor_context(self.principal):
            token = self.record.checklist_revision()
        if token is None:
            return
        runs = list(
            self.runs.system_queryset().for_subject(self.record)
            .filter(version__workflow=self.workflow, parent_step__isnull=True)
            .annotate(_hold=self.runs.hold_expression()).order_by("pk")
        )
        self._cancel_waiting(runs, token)
        outcomes = dict(
            apps.get_model("workflows", "StepRun").system_queryset()
            .filter(run__in=[run.pk for run in runs]).values_list("run_id", "outcome")
        )
        with actor_context(self.principal):
            assessed = {item.key: item for item in self.record.checklist_assessment().items}
        for item in type(self.record).checklist().items:
            item_runs = [run for run in runs if run.input.get("key") == item.key]
            self._refresh_item(item.key, token, item_runs, outcomes, assessed[item.key])
        apps.get_model("checklists", "ChecklistResult").objects.announce_completion(self.record)

    def _refresh_item(
        self, key: str, token: str, runs: Sequence[Any], outcomes: Mapping[int, str], assessed: Any,
    ) -> None:
        current = [run for run in runs if run.input.get("revision") == token]
        latest = current[-1] if current else None
        fresh = assessed.result is not None and not assessed.stale
        if latest is not None and (latest.status == RunStatus.FAILED or latest._hold == WaitingKind.ERROR):
            # Only an operator's retry in place, or a new token, runs a failed item again.
            if not fresh:
                self._record_unchecked(key, token)
            return
        if latest is not None and not latest.is_terminal:
            return
        if fresh and (latest is None or outcomes.get(latest.pk) == ItemOutcome.DONE):
            # No run produced the current result, or the run that did finished its item.
            return
        if self._advances(runs, outcomes, since=assessed.recorded_at) >= settings.ANGEE_WORKFLOW_CHECKLIST_MAX_ADVANCES:
            # A resolution that never converges ends every run ``advanced``; stop starting it.
            if not fresh:
                self._record_unchecked(key, token)
            return
        self._start(key, token, ended=len(current))

    @staticmethod
    def _advances(runs: Sequence[Any], outcomes: Mapping[int, str], *, since: datetime | None) -> int:
        """Count the item's runs, at any token, that ended ``advanced`` after its latest result."""
        return sum(
            outcomes.get(run.pk) == ItemOutcome.ADVANCED
            and (since is None or (run.finished_at is not None and run.finished_at > since))
            for run in runs
        )

    def _cancel_waiting(self, runs: Sequence[Any], token: str) -> None:
        """Cancel runs left waiting at another token; they cannot notice the change themselves."""
        for run in runs:
            if run.status != RunStatus.WAITING or run.input.get("revision") == token:
                continue
            try:
                self.runs.objects.cancel(run, actor=self.principal, timeout=CANCEL_TIMEOUT)
            except ValidationError:
                logger.info("Checklist run %s is busy; its own fence ends it.", run.pk)

    def _start(self, key: str, token: str, *, ended: int) -> None:
        """Start one run as the workflow's principal; the request key makes a second pass a repeat."""
        identity = (self.workflow.key, self.record._meta.label, str(self.record.pk), key, token, str(ended))
        request_key = REQUEST_KEY_PREFIX + sha256("\x1f".join(identity).encode()).hexdigest()
        try:
            self.runs.objects.start(
                self.workflow, actor=self.principal, subject=self.record,
                input={"key": key, "revision": token}, request_key=request_key,
            )
        except (PermissionDenied, ValidationError):
            logger.exception(
                "Could not start checklist item %r of %s %s.", key, self.record._meta.label, self.record.pk,
            )

    def _record_unchecked(self, key: str, token: str) -> None:
        """Record that the item could not be checked, unless the record has moved on."""
        try:
            with system_context(reason="workflows_checklists.unchecked"):
                self.record.checklist_record(key, ChecklistStatus.UNRESOLVED, UNCHECKED_DETAIL, revision=token)
        except StaleChecklistRevision:
            return
