"""Migration template: a roster seat's two review flags become its ``status``.

Copy this module into the host's ``runtime/spaces/migrations/`` under the host's next
migration name, then replace the placeholder dependency below with the host's own
explicit migration (never ``__latest__``); a host may instead subclass ``Migration``
here and declare its own ``dependencies``.

Before this release ``spaces.Membership`` carried ``is_confirmed`` and
``is_dismissed`` from parties' ``MembershipDecisionMixin``, which is deleted; a
seat's review is now one state, ``status`` (``Membership.MembershipStatus``). The
migration adds ``status`` to the membership table and its history table, writes
each row's state from its flags, and removes both flags from both tables. A
dismissed row stays dismissed, whatever its other flag says, since the access
rules never read it as confirmed; a confirmed row stays confirmed and every other
row is a suggestion. ``confidence`` is unchanged. The drop guard refuses a
removal of a column that holds flags, autodetected or pending, unless its
migration declares it: these four are declared (``IntendedRemoveField``). Run
``makemigrations`` afterwards for the release's other changes.

The reverse adds the flags back and writes them from each row's state, then
removes ``status``; a confirmed and dismissed row comes back dismissed only.
"""

from __future__ import annotations

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django_compose.operations import IntendedRemoveField

from angee.base.fields.state import StateField

_TABLES = ("membership", "historicalmembership")
_FLAGS = ("is_confirmed", "is_dismissed")
_STATUSES = (("suggested", "Suggested"), ("confirmed", "Confirmed"), ("dismissed", "Dismissed"))


def status_field() -> StateField:
    """The ``status`` column as ``Membership`` declares it."""

    return StateField(choices=_STATUSES, default="suggested", db_index=True)


def _rows(apps: Apps, schema_editor: BaseDatabaseSchemaEditor, model: str) -> models.QuerySet:
    """``model``'s rows on the migrated database, read as system work, unordered for their updates."""

    return apps.get_model("spaces", model)._base_manager.using(schema_editor.connection.alias).order_by()


def _immediate_constraints(schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Check foreign keys as rows change, so the removals that follow find no pending trigger events."""

    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")


def flags_to_status(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Write each seat's and each version's status from its flags; a suggestion keeps the default."""

    _immediate_constraints(schema_editor)
    for table in _TABLES:
        rows = _rows(apps, schema_editor, table)
        rows.filter(is_dismissed=True).update(status="dismissed")
        rows.filter(is_confirmed=True, is_dismissed=False).update(status="confirmed")


def status_to_flags(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Write each seat's and each version's flags back from its status."""

    _immediate_constraints(schema_editor)
    for table in _TABLES:
        rows = _rows(apps, schema_editor, table)
        rows.filter(status="confirmed").update(is_confirmed=True, is_dismissed=False)
        rows.filter(status="dismissed").update(is_confirmed=False, is_dismissed=True)


class Migration(migrations.Migration):
    # Placeholder: the host's latest ``spaces`` migration, whose membership still has the two flags.
    dependencies = [("spaces", "HOST_MIGRATION_WITH_THE_MEMBERSHIP_FLAGS")]
    operations = [
        *(migrations.AddField(table, "status", status_field()) for table in _TABLES),
        migrations.RunPython(flags_to_status, status_to_flags),
        *(IntendedRemoveField(table, flag) for table in _TABLES for flag in _FLAGS),
    ]
