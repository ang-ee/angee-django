"""A2. Pin A1 and the bridge's W2. Set DISPOSITION to the empty string on agents-only hosts."""

from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps
from django_compose.operations import IntendedRemoveField

DISPOSITION = "0000_turn_admission_disposition"


def require_disposed_turns(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Refuse to drop the delivery marker while any pending turn is undisposed."""
    alias = schema_editor.connection.alias
    pending = apps.get_model("agents", "AgentTurn")._base_manager.using(alias).filter(status="pending")
    ordinary = models.Q(
        admission_content_type__isnull=True,
        admission_object_id__isnull=True,
        admission_generation__isnull=True,
        admission_deadline__isnull=True,
        admission_refusal="",
    )
    bound = models.Q(
        admission_content_type__isnull=False,
        admission_object_id__isnull=False,
        admission_generation__isnull=False,
        admission_deadline__isnull=False,
        admission_refusal="",
    )
    unbound = pending.filter(ordinary)
    violations = {
        "marked_unbound": unbound.filter(dispatch_expires__isnull=False).count(),
        "malformed": pending.exclude(ordinary | bound).count(),
    }
    try:
        records = apps.get_model("workflows", "StepRecord")
    except LookupError:
        pass
    else:
        created = records._base_manager.using(alias).filter(
            content_type__app_label="agents",
            content_type__model="agentturn",
            operation="created",
        )
        violations["recorded_unbound"] = unbound.filter(pk__in=created.values("object_id")).count()
    if any(violations.values()):
        raise RuntimeError(f"Undisposed pending turns {violations}. Install, pin and apply W2 before this migration.")


def keep(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Recreating an empty column cannot restore delivery windows."""


class Migration(migrations.Migration):
    dependencies = [("agents", "0000_turn_admission_fields")]
    if DISPOSITION:
        dependencies.append(("workflows", DISPOSITION))
    operations = [
        migrations.RunPython(require_disposed_turns, keep),
        IntendedRemoveField("agentturn", "dispatch_expires"),
    ]
