"""W1. On bridge hosts copy into workflows and pin to both its leaf and the agents M3 copy.

Reconcile record watches missed by bulk classification and retain workflow delivery windows.
"""

from datetime import datetime

from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps
from django.db.models.functions import Now
from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_aware


def _parse_deadline(state: object) -> datetime | Now:
    """An unreadable window is already closed. Only the owning step can open another."""
    value = state.get("deadline") if isinstance(state, dict) else None
    if isinstance(value, str):
        try:
            deadline = parse_datetime(value)
        except ValueError:
            return Now()
        if deadline is not None and is_aware(deadline):
            return deadline
    return Now()


def latch_and_govern(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Latch settled records per watch and exclude legacy workflow turns from ordinary repair."""
    alias = schema_editor.connection.alias
    types = apps.get_model("contenttypes", "ContentType")._base_manager.using(alias)
    turn_type = types.filter(app_label="agents", model="agentturn").first()
    if turn_type is None:
        return
    turns = apps.get_model("agents", "AgentTurn")._base_manager.using(alias)
    records = apps.get_model("workflows", "StepRecord")._base_manager.using(alias)
    watches = apps.get_model("workflows", "StepWatch")._base_manager.using(alias)
    settled = turns.filter(pk=models.OuterRef("object_id"), status__in=("completed", "failed", "canceled"))
    watches.filter(
        models.Exists(settled),
        content_type=turn_type,
        pending=False,
        step_run__status="waiting",
        step_run__waiting_kind="record",
    ).update(pending=True)
    pending = turns.filter(status="pending", dispatch_expires__isnull=True)
    created = records.filter(content_type=turn_type, operation="created", object_id__in=pending.values("pk"))
    for turn_id, state in created.order_by("pk").values_list("object_id", "step_run__state").iterator():
        pending.filter(pk=turn_id).update(dispatch_expires=_parse_deadline(state))


def keep(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Keep latches and delivery bounds intact on reversal."""


class Migration(migrations.Migration):
    dependencies = [("agents", "0000_turn_stopping_constraints"), ("workflows", "0000_workflows_leaf")]
    operations = [migrations.RunPython(latch_and_govern, keep)]
