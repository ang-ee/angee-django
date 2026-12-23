"""The membership-status template, applied as a host applies it to the previous release's rows.

The previous release's membership and history tables hold ``is_confirmed`` and
``is_dismissed`` and lack ``status``: the test gives both tables that shape under a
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
from django.core.management.base import CommandError
from django.db import connection, migrations, models
from django.db.migrations.state import ProjectState
from rebac import system_context

from angee.base.testing.migrations import INITIAL, project_history
from angee.spaces.compose_migrations.spaces import membership_status as template

Group = apps.get_model("spaces", "Group")
Membership = apps.get_model("spaces", "Membership")
Party = apps.get_model("parties", "Party")

pytestmark = pytest.mark.django_db(transaction=True)

_COPY = "0002_membership_status"
_PINS = {"HOST_MIGRATION_WITH_THE_MEMBERSHIP_FLAGS": INITIAL}
# Each seat's flags as the previous release stored them, and the status the template gives it.
_SEATS = {
    "suggested": ((False, False), "suggested"),
    "confirmed": ((True, False), "confirmed"),
    "dismissed": ((False, True), "dismissed"),
    "confirmed then dismissed": ((True, True), "dismissed"),
}


def _columns(model: str) -> set[str]:
    table = apps.get_model("spaces", model)._meta.db_table
    with connection.cursor() as cursor:
        return {column.name for column in connection.introspection.get_table_description(cursor, table)}


@contextmanager
def _previous_release() -> Iterator[tuple[ProjectState, dict[str, int]]]:
    """One seat per flag pair, as the previous release stored them; yield the state and each seat's id.

    The membership and history tables hold the two flags without ``status``, and the
    seats' rows, their versions included, hold the flags. Whatever the block leaves of
    that shape is put back as the installed models declare it.
    """

    with system_context(reason="fixtures.load"):
        group = Group.objects.create(name="Roster", slug="roster")
        seats = {
            name: Membership._base_manager.create(group=group, party=Party._base_manager.create(display_name=name)).pk
            for name in _SEATS
        }
    legacy = migrations.Migration("previous_release_membership_flags", "spaces")
    legacy.operations = [
        *(migrations.RemoveField(table, "status") for table in template._TABLES),
        *(
            migrations.AddField(table, flag, models.BooleanField(default=False))
            for table in template._TABLES
            for flag in template._FLAGS
        ),
    ]
    with connection.schema_editor() as editor:
        state = legacy.apply(ProjectState.from_apps(apps), editor)
    try:
        for table in template._TABLES:
            rows = state.apps.get_model("spaces", table)._base_manager.order_by()
            for name, ((confirmed, dismissed), _status) in _SEATS.items():
                assert rows.filter(id=seats[name]).update(is_confirmed=confirmed, is_dismissed=dismissed)
        yield state, seats
    finally:
        if "is_confirmed" in _columns("membership"):
            installed = migrations.Migration("installed_membership_status", "spaces")
            installed.operations = [
                operation for operation in template.Migration.operations
                if not isinstance(operation, migrations.RunPython)
            ]
            with connection.schema_editor() as editor:
                installed.apply(state.clone(), editor)


def test_migrate_applies_a_copy_of_the_template_whose_seats_hold_their_flags(tmp_path: Path) -> None:
    """Each seat and each of its versions keeps its review as a status; the drop guard lets the flags go."""

    with (
        system_context(reason="test membership status upgrade under the drop guard"),
        _previous_release() as (before, seats),
        project_history(tmp_path) as history,
    ):
        history.start(before, "spaces")
        history.copy("spaces", template, _COPY, _PINS)

        history.migrate("spaces", _COPY)

        assert history.applied("spaces", _COPY)
        for table in template._TABLES:
            assert _columns(table) & {"is_confirmed", "is_dismissed", "status"} == {"status"}
            rows = apps.get_model("spaces", table)._base_manager
            for name, (_flags, status) in _SEATS.items():
                assert set(rows.filter(id=seats[name]).values_list("status", flat=True)) == {status}, (table, name)
    with system_context(reason="test membership status upgrade"):
        assert set(Membership.objects.confirmed().values_list("pk", flat=True)) == {seats["confirmed"]}


def test_the_template_leaves_the_status_as_the_installed_model_declares_it() -> None:
    """After the template, ``makemigrations`` has nothing more to write for the status of either table."""

    state = ProjectState.from_apps(apps)
    for table in template._TABLES:
        installed = state.models["spaces", table].fields["status"]
        assert template.status_field().deconstruct()[1:] == installed.deconstruct()[1:], table


def test_the_drop_guard_refuses_a_copy_that_drops_the_flags_undeclared(tmp_path: Path) -> None:
    """A copy without the template's declarations is refused while the flags are stored; nothing changes."""

    with (
        system_context(reason="test membership status upgrade under the drop guard"),
        _previous_release() as (before, seats),
        project_history(tmp_path) as history,
    ):
        history.start(before, "spaces")
        history.copy("spaces", template, _COPY, _PINS, declarations=False)

        with pytest.raises(CommandError) as refused:
            history.migrate("spaces", _COPY)

        assert not history.applied("spaces", _COPY)
        assert all(_columns(table) & {"is_dismissed", "status"} == {"is_dismissed"} for table in template._TABLES)
        stored = before.apps.get_model("spaces", "membership")._base_manager.filter(pk=seats["dismissed"])
        assert stored.values_list("is_dismissed", flat=True).get() is True
    said = str(refused.value)
    assert said.startswith(f"unsafe migration drop: spaces.{_COPY} (Remove field is_confirmed from membership): ")
    assert "Nothing was migrated" in said and "IntendedRemoveField" in said
