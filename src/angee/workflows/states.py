"""Workflow lifecycle choices for Django fields and GraphQL projections."""

from django.db import models

from angee.workflows.values import CANCELED_OUTCOME as CANCELED_OUTCOME
from angee.workflows.values import DONE_OUTCOME as DONE_OUTCOME
from angee.workflows.values import ERROR_OUTCOME as ERROR_OUTCOME
from angee.workflows.values import INPUT_SOURCE as INPUT_SOURCE
from angee.workflows.values import INTERRUPTED_OUTCOME as INTERRUPTED_OUTCOME
from angee.workflows.values import ITEM_SOURCE as ITEM_SOURCE
from angee.workflows.values import MAP_WAIT_KIND, StepStatus
from angee.workflows.values import NAME_MAX_LENGTH as NAME_MAX_LENGTH
from angee.workflows.values import NAME_PATTERN as NAME_PATTERN
from angee.workflows.values import Name as Name
from angee.workflows.values import NodeKey as NodeKey
from angee.workflows.values import Outcome as Outcome


class RunOrigin(models.TextChoices):
    """Admission source fixed with its cause when a run starts."""

    MANUAL = "manual", "Manual"
    WORKFLOW = "workflow", "Workflow"
    REPROCESS = "reprocess", "Reprocess"
    TRIGGER = "trigger", "Trigger"
    RECORD = "record", "Record"
    """Started by its subject record's own owner, for that record, with no person asking."""


class RunStatus(models.TextChoices):
    """Lifecycle of one workflow run."""

    RUNNING = "running", "Running"
    WAITING = "waiting", "Waiting"
    SUCCEEDED = "succeeded", "Succeeded"
    FAILED = "failed", "Failed"
    CANCELED = "canceled", "Canceled"
    INTERRUPTED = "interrupted", "Interrupted"

    @classmethod
    def terminal_values(cls) -> tuple[str, ...]:
        return tuple(str(member) for member in (cls.SUCCEEDED, cls.FAILED, cls.CANCELED, cls.INTERRUPTED))


class RunRelation(models.TextChoices):
    """Whether a child belongs to its parent's lifecycle or continues independently."""

    OWNED = "owned", "Owned"
    CONTINUATION = "continuation", "Continuation"


class StepRunStatus(models.TextChoices):
    """Lifecycle of one graph node's execution."""

    READY = StepStatus.READY.value, "Ready"
    RUNNING = StepStatus.RUNNING.value, "Running"
    WAITING = StepStatus.WAITING.value, "Waiting"
    SUCCEEDED = StepStatus.SUCCEEDED.value, "Succeeded"
    FAILED = StepStatus.FAILED.value, "Failed"
    SKIPPED = StepStatus.SKIPPED.value, "Skipped"
    CANCELED = StepStatus.CANCELED.value, "Canceled"

    @classmethod
    def terminal_values(cls) -> tuple[str, ...]:
        return StepStatus.terminal_values()

    @property
    def has_outcome(self) -> bool:
        """Whether this state records a completed success or failure outcome."""
        return StepStatus(self).has_outcome


class WaitingKind(models.TextChoices):
    """Implemented durable wait kinds."""

    TIME = "time", "Time"
    RECORD = "record", "Record"
    DECISION = "decision", "Decision"
    MAP = MAP_WAIT_KIND, "Map"
    RUN = "run", "Run"
    ERROR = "error", "Error"


class AttemptResult(models.TextChoices):
    """Recorded outcome of a finished attempt."""

    SUCCEEDED = "succeeded", "Succeeded"
    FAILED = "failed", "Failed"
    TIMED_OUT = "timed_out", "Timed out"
    SUPERSEDED = "superseded", "Superseded"
    INTERRUPTED = "interrupted", "Interrupted"


class RecordOperation(models.TextChoices):
    """The operations retained on step record links."""

    READ = "read", "Read"
    CREATED = "created", "Created"
    CHANGED = "changed", "Changed"
    DELETED = "deleted", "Deleted"
    CALLED = "called", "Called"


class NoteTone(models.TextChoices):
    """The presentation tones retained with a step note."""

    INFO = "info", "Info"
    SUCCESS = "success", "Success"
    WARNING = "warning", "Warning"
    DANGER = "danger", "Danger"
