"""Migration template: hand the ``vault_people`` seed's ledger row from ``knowledge`` to ``parties_knowledge``.

Copy this module into the host's ``runtime/resources/migrations/`` under the host's
next migration name, then replace the placeholder dependency below with the host's own
explicit migration (never ``__latest__``). Run it before the next ``resources load``.

The seed moved between the addons with its content unchanged; moving its ledger row
keeps the next load from making a second people vault, and keeps the vault's
``parties_knowledge.vault_people`` handle on the vault the deployment already has.
The reverse hands the row back. Either direction refuses, before changing anything,
when the receiving addon already ledgers the xref.
"""

from __future__ import annotations

from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

from angee.resources.models import move_seed_ledger

XREFS = ("vault_people",)
PREVIOUS_ADDON = "angee.knowledge"
ADDON = "angee.parties_knowledge"


def rehome_people_vault(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Hand the seed's ledger row to ``parties_knowledge``, which now ships it."""

    move_seed_ledger(apps, schema_editor, xrefs=XREFS, from_addon=PREVIOUS_ADDON, to_addon=ADDON)


def restore_people_vault(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Hand the seed's ledger row back to ``knowledge``."""

    move_seed_ledger(apps, schema_editor, xrefs=XREFS, from_addon=ADDON, to_addon=PREVIOUS_ADDON)


class Migration(migrations.Migration):
    # Placeholder: the host's migration that creates the ``resources.Resource`` ledger.
    dependencies = [("resources", "HOST_MIGRATION_CREATING_THE_RESOURCE_LEDGER")]
    operations = [migrations.RunPython(rehome_people_vault, restore_people_vault)]
