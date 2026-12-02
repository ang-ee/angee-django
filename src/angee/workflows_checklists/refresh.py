"""Start one run of a record's checklist at its current content token.

The workflow itself does the work: its map runs each item, collects a failed
one and reports every item's outcome on the run. This module only decides
whether a run is needed and which items it carries.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Any

from django.apps import apps
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from rebac import actor_context

from angee.checklists.contracts import ChecklistStatus
from angee.checklists.managers import StaleChecklistRevision
from angee.workflows.states import RunStatus
from angee.workflows_checklists.steps import UNCHECKED_DETAIL
from angee.workflows_checklists.subjects import ChecklistRunSubject, ItemOutcome

logger = logging.getLogger(__name__)

REQUEST_KEY_PREFIX = "checklist:"
CANCEL_TIMEOUT = timedelta(seconds=2)
"""How long to wait for a waiting run's lock; a run busy applying an answer ends by its own fence."""


class ChecklistRefresh:
    """Decide whether a record's checklist needs a run at its current token, and start it."""

    def __init__(self, record: ChecklistRunSubject) -> None:
        self.record: Any = record
        self.runs = apps.get_model("workflows", "WorkflowRun")
        self.workflow = apps.get_model("workflows", "Workflow").system_queryset().select_related("user").get(
            key=record.checklist_workflow_key,
        )
        self.principal = self.workflow.user

    def run(self) -> None:
        """Start a run for the items without a current result, unless one is already at work."""
        with actor_context(self.principal):
            token = self.record.checklist_revision()
        if token is None:
            return
        history = self.runs.system_queryset().for_subject(self.record).filter(
            version__workflow=self.workflow, parent_step__isnull=True,
        )
        open_runs = list(history.exclude(status__in=RunStatus.terminal_values()))
        if any(self._token(run) == token for run in open_runs):
            return
        for run in open_runs:
            # A waiting run cannot notice the change; cancelling withdraws its questions.
            if run.status == RunStatus.WAITING:
                self._cancel(run)
        cap = settings.ANGEE_WORKFLOW_CHECKLIST_MAX_ADVANCES
        recent = list(history.order_by("-pk")[: cap * 2 + 1])
        latest = apps.get_model("checklists", "ChecklistResult").objects.latest_results(self.record)
        keys = []
        for key in type(self.record).checklist().keys:
            result = latest.get(key)
            if result is not None and result.revision == token:
                continue
            if self._advances(key, recent, since=result.created_at if result is not None else None) >= cap:
                # Its resolution never converges: every run moved the record again.
                self._record_unchecked(key, token)
            else:
                keys.append(key)
        if keys:
            self._start(keys, token, after=recent[0].pk if recent else 0)
        apps.get_model("checklists", "ChecklistResult").objects.announce_completion(self.record)

    @staticmethod
    def _token(run: Any) -> str | None:
        """The content token a run was started for; every item of a run carries the same one."""
        items = run.input.get("items") or [{}]
        return items[0].get("revision")

    @staticmethod
    def _advances(key: str, runs: Sequence[Any], *, since: datetime | None) -> int:
        """Count the runs, after the item's latest result, in which the item ended ``advanced``."""
        count = 0
        for run in runs:
            if run.status != RunStatus.SUCCEEDED or (since is not None and run.finished_at <= since):
                continue
            keys = [item.get("key") for item in run.input.get("items", [])]
            count += any(
                keys[outcome["index"]] == key and outcome["outcome"] == ItemOutcome.ADVANCED
                for outcome in run.output if outcome["index"] < len(keys)
            )
        return count

    def _cancel(self, run: Any) -> None:
        try:
            self.runs.objects.cancel(run, actor=self.principal, timeout=CANCEL_TIMEOUT)
        except ValidationError:
            logger.info("Checklist run %s is busy; its own fence ends it.", run.pk)

    def _start(self, keys: Sequence[str], token: str, *, after: int) -> None:
        """Start one run as the workflow's principal; naming its predecessor makes a second start a repeat."""
        identity = (self.workflow.key, self.record._meta.label, str(self.record.pk), token, str(after))
        request_key = REQUEST_KEY_PREFIX + sha256("\x1f".join(identity).encode()).hexdigest()
        try:
            self.runs.objects.start(
                self.workflow, actor=self.principal, subject=self.record,
                input={"items": [{"key": key, "revision": token} for key in keys]}, request_key=request_key,
            )
        except (PermissionDenied, ValidationError):
            logger.exception("Could not start the checklist of %s %s.", self.record._meta.label, self.record.pk)

    def _record_unchecked(self, key: str, token: str) -> None:
        try:
            with actor_context(self.principal):
                self.record.checklist_record(key, ChecklistStatus.UNRESOLVED, UNCHECKED_DETAIL, revision=token)
        except StaleChecklistRevision:
            return
