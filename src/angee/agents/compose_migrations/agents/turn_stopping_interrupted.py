"""M2. Copy into agents after M1 and pin the dependency to the project's turn_stopping_fields copy.

Apply only while all workers are stopped. No process can acknowledge a surviving claim.
"""

from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps
from django.db.models.functions import Now

INTERRUPTED = "The agent turn was interrupted."


def classify_interrupted_turns(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """End orphaned claims without fabricating results or closing unresolved tool calls."""
    alias = schema_editor.connection.alias
    turns = apps.get_model("agents", "AgentTurn")._base_manager.using(alias)
    sessions = apps.get_model("agents", "AgentSession")._base_manager.using(alias)
    running = turns.filter(status="running")
    while batch := list(running.order_by("pk").values_list("pk", flat=True)[:1000]):
        running.filter(pk__in=batch).update(status="failed", error=INTERRUPTED, updated_at=Now())
    active = turns.filter(session_id=models.OuterRef("pk"), status__in=("running", "stopping", "awaiting_approval"))
    sessions.filter(~models.Exists(active), status="running").update(
        status="error",
        last_error=INTERRUPTED,
        updated_at=Now(),
    )


def keep_classification(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """A schema reversal cannot restore the workers that owned the interrupted turns."""


class Migration(migrations.Migration):
    dependencies = [("agents", "0000_turn_stopping_fields")]
    operations = [migrations.RunPython(classify_interrupted_turns, keep_classification)]
