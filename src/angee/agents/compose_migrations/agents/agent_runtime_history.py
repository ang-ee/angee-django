"""Translate the retired Pydantic caller key in retained agent snapshots.

For a host that already applied its agent-principals upgrade, copy this as a
new native migration and pin it to that applied leaf. The composed migration
state owns both stored runtime fields. Translating the key keeps existing
snapshots readable and leaves their audit stamps and record grants intact.
"""

from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps


def migrate_agent_runtime_keys(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Translate the persisted agent configuration key in live and historical rows."""

    alias = schema_editor.connection.alias
    for name in ("Agent", "HistoricalAgent"):
        rows = apps.get_model("agents", name)._base_manager.using(alias)
        rows.filter(runtime_class="pydantic_user").update(runtime_class="pydantic_restricted")


class Migration(migrations.Migration):
    dependencies = [("agents", "0000_agents_principals_leaf")]
    operations = [migrations.RunPython(migrate_agent_runtime_keys)]
