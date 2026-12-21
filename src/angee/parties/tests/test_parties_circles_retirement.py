"""The circle-retirement template, applied as a host applies it to the previous release's rows.

The previous release's parties history held the circle, its membership and the
membership's history: the test adds those three tables, holding rows, under a
migration state derived from the installed models, and a project's own history
(``angee.base.testing.migrations``) holds a copy of the template, which the drop
guard judges as ``migrate`` and ``provision`` judge it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from django.apps import apps
from django.conf import settings
from django.core.management.base import CommandError
from django.db import connection, migrations, models
from django.db.migrations.state import ProjectState
from rebac import system_context

from angee.base.testing.migrations import INITIAL, project_history
from angee.parties.compose_migrations.parties import retire_circles as template

Party = apps.get_model("parties", "Party")

pytestmark = pytest.mark.django_db(transaction=True)

_COPY = "0002_retire_circles"
_PINS = {"HOST_MIGRATION_WITH_THE_CIRCLES": INITIAL}
_TABLES = ("test_retired_circle", "test_retired_circle_member", "test_retired_historical_circle_member")


def _tables() -> set[str]:
    with connection.cursor() as cursor:
        return set(connection.introspection.table_names(cursor)) & set(_TABLES)


def _legacy_models() -> list[migrations.CreateModel]:
    """The three circle models, as far as their tables and relations go."""

    return [
        migrations.CreateModel("Circle", [
            ("id", models.BigAutoField(primary_key=True)),
            ("name", models.CharField(max_length=200)),
            ("parent", models.ForeignKey("parties.Circle", null=True, on_delete=models.CASCADE, related_name="+")),
            ("owner", models.ForeignKey(
                settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+",
            )),
        ], options={"db_table": "test_retired_circle"}),
        migrations.CreateModel("CircleMember", [
            ("id", models.BigAutoField(primary_key=True)),
            ("circle", models.ForeignKey("parties.Circle", on_delete=models.CASCADE, related_name="members")),
            ("party", models.ForeignKey("parties.Party", on_delete=models.CASCADE, related_name="+")),
            ("is_confirmed", models.BooleanField(default=False)),
        ], options={"db_table": "test_retired_circle_member"}),
        migrations.CreateModel("HistoricalCircleMember", [
            ("history_id", models.BigAutoField(primary_key=True)),
            ("id", models.BigIntegerField(db_index=True)),
            ("circle", models.ForeignKey(
                "parties.Circle", null=True, db_constraint=False, on_delete=models.DO_NOTHING, related_name="+",
            )),
            ("party", models.ForeignKey(
                "parties.Party", null=True, db_constraint=False, on_delete=models.DO_NOTHING, related_name="+",
            )),
        ], options={"db_table": "test_retired_historical_circle_member"}),
    ]


@contextmanager
def _previous_release() -> Iterator[ProjectState]:
    """A circle with one member and that membership's version, as the previous release stored them.

    Whatever the block leaves of the three tables is dropped after it.
    """

    legacy = migrations.Migration("previous_release_circles", "parties")
    legacy.operations = _legacy_models()
    with connection.schema_editor() as editor:
        state = legacy.apply(ProjectState.from_apps(apps), editor)
    try:
        with system_context(reason="fixtures.load"):
            party = Party._base_manager.create(display_name="Ada")
        circle = state.apps.get_model("parties", "Circle")._base_manager.create(name="Family")
        member = state.apps.get_model("parties", "CircleMember")._base_manager.create(circle=circle, party_id=party.pk)
        state.apps.get_model("parties", "HistoricalCircleMember")._base_manager.create(
            id=member.pk, circle_id=circle.pk, party_id=party.pk,
        )
        yield state
    finally:
        with connection.cursor() as cursor:
            for table in reversed(_TABLES):
                if table in _tables():
                    cursor.execute(f"DROP TABLE {connection.ops.quote_name(table)}")


def test_migrate_applies_a_copy_of_the_template_whose_circles_hold_rows(tmp_path: Path) -> None:
    """The template declares the three deletions: the drop guard lets the circle tables go with their rows."""

    with (
        system_context(reason="test circle retirement under the drop guard"),
        _previous_release() as before,
        project_history(tmp_path) as history,
    ):
        history.start(before, "parties")
        history.copy("parties", template, _COPY, _PINS)

        history.migrate("parties", _COPY)

        assert history.applied("parties", _COPY)
        assert _tables() == set()


def test_the_drop_guard_refuses_a_copy_that_deletes_the_circles_undeclared(tmp_path: Path) -> None:
    """A copy without the template's declarations is refused while the circles hold rows; nothing changes."""

    with (
        system_context(reason="test circle retirement under the drop guard"),
        _previous_release() as before,
        project_history(tmp_path) as history,
    ):
        history.start(before, "parties")
        history.copy("parties", template, _COPY, _PINS, declarations=False)

        with pytest.raises(CommandError) as refused:
            history.migrate("parties", _COPY)

        assert not history.applied("parties", _COPY)
        assert _tables() == set(_TABLES)
        assert before.apps.get_model("parties", "CircleMember")._base_manager.count() == 1
    said = str(refused.value)
    assert said.startswith(f"unsafe migration drop: parties.{_COPY} (Delete model HistoricalCircleMember): ")
    assert "Nothing was migrated" in said and "IntendedDeleteModel" in said
