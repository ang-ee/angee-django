"""W2. Pin both field migrations and the name of the host's first stopping migration."""

from datetime import datetime
from typing import Any

from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.recorder import MigrationRecorder
from django.db.migrations.state import StateApps
from django.db.models.functions import Now
from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_aware

STOPPING_FIELDS = "0000_turn_stopping_fields"
ORDINARY = models.Q(
    admission_content_type__isnull=True,
    admission_object_id__isnull=True,
    admission_generation__isnull=True,
    admission_deadline__isnull=True,
    admission_refusal="",
)
BOUND = models.Q(
    admission_content_type__isnull=False,
    admission_object_id__isnull=False,
    admission_generation__isnull=False,
    admission_deadline__isnull=False,
    admission_refusal="",
)


def _original_window(state: object, retries: int, expires: datetime) -> bool:
    """Require the original checkpoint and the same aware deadline on the turn."""
    if not isinstance(state, dict):
        return False
    count = state.get("redispatches", 0)
    retry = state.get("retry")
    value = state.get("deadline")
    if (
        type(count) is not int
        or count != 0
        or type(retry) is not int
        or retry != retries
        or state.get("running_since") is not None
        or state.get("stopping_since") is not None
        or not isinstance(value, str)
    ):
        return False
    try:
        deadline = parse_datetime(value)
    except ValueError, OverflowError:
        return False
    return deadline is not None and is_aware(deadline) and deadline == expires


def _verified(apps: StateApps, alias: str, record: Any, session_id: int, expires: datetime) -> bool:
    """Prove a single record wait in a run with no evidence of failure or reopening."""
    run, step = record.run, record.step_run
    if (
        step is None
        or step.run_id != run.pk
        or step.status != "waiting"
        or step.waiting_kind != "record"
        or run.status not in ("running", "waiting")
        or run.stopped_at is not None
        or run.generation != 0
        or not _original_window(step.state, step.retries, expires)
    ):
        return False
    records = apps.get_model("workflows", "StepRecord")._base_manager.using(alias)
    if not records.filter(
        run_id=run.pk,
        step_run_id=step.pk,
        content_type__app_label="agents",
        content_type__model="agentsession",
        object_id=session_id,
    ).exists():
        return False
    watches = apps.get_model("workflows", "StepWatch")._base_manager.using(alias)
    observed = watches.filter(step_run_id=step.pk).values_list("content_type_id", "object_id")[:2]
    if list(observed) != [(record.content_type_id, record.object_id)]:
        return False
    steps = apps.get_model("workflows", "StepRun")._base_manager.using(alias)
    attempts = apps.get_model("workflows", "StepAttempt")._base_manager.using(alias)
    failures = models.Q(status="failed") | models.Q(status="waiting", waiting_kind="error") | models.Q(retries__gt=0)
    return (
        not steps.filter(failures, run_id=run.pk).exists()
        and not attempts.filter(
            step_run__run_id=run.pk,
            result__in=("failed", "timed_out", "interrupted"),
        ).exists()
    )


def classify_pending(
    apps: StateApps,
    alias: str,
    records: models.QuerySet[Any] | None,
    run_type_id: int,
    boundary: datetime,
    *,
    pk: int,
    session_id: int,
    created: datetime,
    expires: datetime | None,
    ordinary: bool,
) -> bool:
    """Bind one provable turn, leave a positively ordinary turn alone, or quarantine it and request a latch."""
    turns = apps.get_model("agents", "AgentTurn")._base_manager.using(alias).filter(pk=pk, status="pending")
    links = list(records.filter(object_id=pk).select_related("run", "step_run")[:2]) if records is not None else []
    if ordinary:
        if not links and expires is None and created >= boundary:
            return False
        if expires is not None and len(links) == 1 and _verified(apps, alias, links[0], session_id, expires):
            turns.update(
                admission_content_type_id=run_type_id,
                admission_object_id=links[0].run_id,
                admission_generation=0,
                admission_deadline=expires.replace(microsecond=0),
            )
            return False
    turns.update(status="canceled", admission_refusal="unverified", updated_at=Now())
    return True


def dispose_legacy_turns(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Bind uninterrupted workflow turns and cancel unprovable work before activation."""
    alias = schema_editor.connection.alias
    boundary = MigrationRecorder(schema_editor.connection).migration_qs.get(app="agents", name=STOPPING_FIELDS).applied
    types = apps.get_model("contenttypes", "ContentType")._base_manager.using(alias)
    turn_type = types.filter(app_label="agents", model="agentturn").first()
    run_type, _ = types.get_or_create(app_label="workflows", model="workflowrun")
    records = None
    if turn_type is not None:
        records = (
            apps.get_model("workflows", "StepRecord")
            ._base_manager.using(alias)
            .filter(
                content_type=turn_type,
                operation="created",
            )
        )
    watches = apps.get_model("workflows", "StepWatch")._base_manager.using(alias)
    pending = apps.get_model("agents", "AgentTurn")._base_manager.using(alias).filter(status="pending")
    candidates = pending.exclude(BOUND).annotate(ordinary=ORDINARY).order_by("pk")
    last = 0
    while batch := list(
        candidates.filter(pk__gt=last).values_list(
            "pk",
            "session_id",
            "created_at",
            "dispatch_expires",
            "ordinary",
        )[:1000]
    ):
        quarantined = []
        for pk, session_id, created, expires, ordinary in batch:
            if classify_pending(
                apps,
                alias,
                records,
                run_type.pk,
                boundary,
                pk=pk,
                session_id=session_id,
                created=created,
                expires=expires,
                ordinary=ordinary,
            ):
                quarantined.append(pk)
        if turn_type is not None and quarantined:
            watches.filter(
                content_type=turn_type,
                object_id__in=quarantined,
                pending=False,
                step_run__status="waiting",
                step_run__waiting_kind="record",
            ).update(pending=True)
        last = batch[-1][0]

    unbound = pending.filter(ORDINARY)
    violations = {
        "marked_unbound": unbound.filter(dispatch_expires__isnull=False).count(),
        "recorded_unbound": unbound.filter(pk__in=records.values("object_id")).count() if records is not None else 0,
        "legacy_unbound": unbound.filter(created_at__lt=boundary).count(),
        "malformed": pending.exclude(ORDINARY | BOUND).count(),
    }
    if any(violations.values()):
        raise RuntimeError(f"Undisposed pending turns {violations}. Check legacy evidence before retrying W2.")


def keep(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Preserve binding, cancellation and watch evidence on reversal."""


class Migration(migrations.Migration):
    dependencies = [("agents", "0000_turn_admission_fields"), ("workflows", "0000_run_generation")]
    operations = [migrations.RunPython(dispose_legacy_turns, keep)]
