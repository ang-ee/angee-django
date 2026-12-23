"""Rehearse the coordinated parent upgrade on populated native project histories."""

from copy import deepcopy
from importlib import import_module
from io import StringIO

import pytest
from django.apps import apps
from django.core.management import call_command
from django.db import connection
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.graph import MigrationGraph
from django.db.migrations.operations import AddIndex
from django.db.migrations.questioner import NonInteractiveMigrationQuestioner
from django.db.migrations.state import ProjectState
from django.test.utils import CaptureQueriesContext
from rebac import generic_target, system_context

from angee.base.testing.migrations import project_history
from angee.base.testing.permissions import grant_test_relation
from angee.extraction.acquisition import PageCarrier
from angee.extraction.testing.fixtures import evidence as evidence
from angee.projects.testing.fixtures import activity_catalog as activity_catalog
from angee.storage.testing import drive as drive
from tests.native_chatter_kind_migrations import legacy_state
from tests.parent_link_snapshot import FIELDS, OPTIONS

pytest_plugins = ["angee.provenance.testing.fixtures"]

LABELS = ("checklists", "extraction", "messaging", "portfolio", "posts", "projects", "storage", "tags")
# Indexes the live models gained after the frozen baseline. A host's own makemigrations authors
# them; no upgrade template carries them, so the upgraded state takes them before the drift check.
POST_BASELINE_INDEXES = (
    ("messaging", "message", "ix_message_admission_subject"),
    ("messaging", "part", "messaging_part_header_idx"),
)


def post_baseline_indexes():
    """Each post-baseline index with its live model, as the host's makemigrations will author it."""

    for label, model_name, name in POST_BASELINE_INDEXES:
        model = apps.get_model(label, model_name)
        yield label, model, next(index for index in model._meta.indexes if index.name == name)


def pre_rename_state():
    """Overlay the frozen source snapshot, independently of the upgrade operations."""

    state = legacy_state()
    for key, fields in FIELDS.items():
        model = state.models[key].clone()
        for old, (new, field) in fields.items():
            del model.fields[new]
            model.fields[old] = field.clone()
        model.options.update(deepcopy(OPTIONS[key]))
        state.add_model(model)
    return state


def postgres_storage(tables):
    """Physical identities of the renamed tables and all their indexes, including unique indexes."""

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT oid, relfilenode FROM pg_class WHERE relname = ANY(%s) "
            "OR oid IN (SELECT indexrelid FROM pg_index "
            "WHERE indrelid IN (SELECT oid FROM pg_class WHERE relname = ANY(%s)))",
            [tables, tables],
        )
        return set(cursor.fetchall())


@pytest.fixture
def linked_rows(evidence, activity_catalog):
    """Give every renamed table real links, including both structural messaging pointers."""

    retain, values = evidence
    retained = retain(pages=(PageCarrier(source_position=0, page_position=0, width=10, height=10, dpi=72),))
    get = apps.get_model
    with system_context(reason="fixtures.load"):
        parent = get("projects", "Project").objects.create(title="Migration parent", owner=values["actor"])
        thread = get("messaging", "Thread").objects.create(parent=parent)
        message = get("messaging", "Message").objects.create(thread=thread)
        reply = get("messaging", "Message").objects.create(thread=thread, reply_to=message)
        part = get("messaging", "Part").objects.create(message=reply)
        get("messaging", "Part").objects.create(message=reply, parent_part=part)
        handle = get("parties", "Handle").objects.create(platform="email", value="migration@example.test")
        party = get("parties", "Party").objects.for_user(values["actor"])
        get("messaging", "Recipient").objects.create(message=message, handle=handle)
        get("messaging", "Reaction").objects.create(message=message, handle=handle, reaction="ok")
        get("messaging", "MessageEdge").objects.create(src=message, dst=reply)
        get("messaging", "ThreadFollower").objects.create(thread=thread, party=party)
        attachment = get("messaging", "ThreadAttachment")
        attachment.objects.create(thread=thread, role="source", **generic_target(parent).lookups(attachment, "target"))
        get("posts", "PostMetrics").objects.create(message=message)
        tag = get("tags", "Tag").objects.create(name="Migration")
        assignment = get("tags", "TagAssignment")
        assignment.objects.create(tag=tag, **generic_target(parent).lookups(assignment, "target"))
        get("projects", "Activity").objects.schedule(parent, title="Review", assignee=values["actor"])
        get("projects", "Link").objects.create(parent=parent, url="https://example.test/migration")
        get("portfolio", "Update").objects.report(parent=parent, health="on_track")
        checked = get("checklistdemo", "Inspection").objects.create(name="Migration inspection")
        source = get("checklistdemo", "Report").objects.create(name="Migration evidence")
        grant_test_relation(checked, "writer", values["actor"])
        grant_test_relation(source, "reader", values["actor"])
        checked.checklist_record("owner", "passed", evidence=(source,))
    assert retained.sources.exists() and retained.pages.exists() and retained.parts.exists()


@pytest.mark.django_db(transaction=True)
def test_parent_templates_preserve_links_and_leave_no_migration_drift(tmp_path, linked_rows):
    """Copy and pin all eight templates, migrate populated old columns, and check the full host."""

    templates = {label: import_module(f"angee.{label}.compose_migrations.{label}.parent_link") for label in LABELS}
    upgrades = {label: template.Migration("0002_parent_link", label) for label, template in templates.items()}
    chatter_template = import_module("angee.messaging.compose_migrations.messaging.chatter_kind")
    chatter_upgrade = chatter_template.Migration("0003_chatter_kind", "messaging")
    chatter_schema_template = import_module("angee.messaging.compose_migrations.messaging.chatter_kind_schema")
    chatter_schema_upgrade = chatter_schema_template.Migration("0004_chatter_kind_schema", "messaging")
    post_parent = legacy_state()
    post_chatter = post_parent.clone()
    for operation in chatter_upgrade.operations:
        operation.state_forwards("messaging", post_chatter)
    before = pre_rename_state()
    fields = {key: [(old, new) for old, (new, _field) in fields.items()] for key, fields in FIELDS.items()}
    upgraded = before.clone()
    for label, upgrade in upgrades.items():
        for operation in upgrade.operations:
            operation.state_forwards(label, upgraded)
    for migration in (chatter_upgrade, chatter_schema_upgrade):
        for operation in migration.operations:
            operation.state_forwards("messaging", upgraded)
    for label, model, index in post_baseline_indexes():
        AddIndex(model._meta.model_name, index).state_forwards(label, upgraded)
    changes = MigrationAutodetector(
        upgraded,
        ProjectState.from_apps(apps),
        # Without ask_initial, an empty graph drops every app's changes and this could never fail.
        NonInteractiveMigrationQuestioner(defaults={"ask_initial": True}, dry_run=True, verbosity=0),
    ).changes(graph=MigrationGraph())
    assert changes == {}, {
        label: [op.describe() for m in items for op in m.operations] for label, items in changes.items()
    }
    legacy = set()
    chatter_legacy = False
    chatter_schema_legacy = False
    executor = MigrationExecutor(connection)
    later = {(label, model._meta.model_name, index.name) for label, model, index in post_baseline_indexes()}
    try:
        # A pre-parent host has none of the indexes added after the baseline.
        with connection.schema_editor() as editor:
            for _label, model, index in post_baseline_indexes():
                editor.remove_index(model, index)
        executor.unapply_migration(post_chatter.clone(), chatter_schema_upgrade)
        chatter_schema_legacy = True
        executor.unapply_migration(post_parent.clone(), chatter_upgrade)
        chatter_legacy = True
        expected = {}
        for (label, name), renamed in fields.items():
            model = apps.get_model(label, name)
            columns = [model._meta.get_field(new).attname for _, new in renamed]
            expected[label, name] = list(model._base_manager.order_by("pk").values_list("pk", *columns))
            assert expected[label, name], f"No populated-row proof for {label}.{name}"
            for index, column in enumerate(columns, start=1):
                assert any(row[index] is not None for row in expected[label, name]), (
                    f"No non-null proof for {label}.{name}.{column}"
                )
        for label, upgrade in reversed(upgrades.items()):
            executor.unapply_migration(before.clone(), upgrade)
            legacy.add(label)
        for (label, name), renamed in fields.items():
            model = before.apps.get_model(label, name)
            columns = [model._meta.get_field(old).attname for old, _ in renamed]
            assert list(model._base_manager.order_by("pk").values_list("pk", *columns)) == expected[label, name]
        with project_history(tmp_path) as history:
            history.start(before, *sorted({label for label, _ in before.models}))
            for label, template in templates.items():
                history.copy(label, template, "0002_parent_link", {f"0000_{label}_leaf": "0001_initial"})
            tables = [apps.get_model(*key)._meta.db_table for key in fields]
            storage = postgres_storage(tables) if connection.vendor == "postgresql" else None
            with CaptureQueriesContext(connection) as queries:
                for label in LABELS:
                    history.migrate(label, "0002_parent_link")
                    legacy.remove(label)
            if storage is not None:
                assert postgres_storage(tables) == storage, "The upgrade rebuilt a PostgreSQL table or index"
            assert not any(
                query["sql"].upper().startswith(("CREATE TABLE", "DROP TABLE"))
                and any(f'{name}"' in query["sql"] for name in ("messaging_message", "messaging_part"))
                for query in queries
            ), "The upgrade rebuilt a large messaging table"
            for (label, name), renamed in fields.items():
                model = apps.get_model(label, name)
                columns = [model._meta.get_field(new).attname for _, new in renamed]
                assert list(model._base_manager.order_by("pk").values_list("pk", *columns)) == expected[label, name]
                with connection.cursor() as cursor:
                    stored_columns = {
                        column.name
                        for column in connection.introspection.get_table_description(
                            cursor,
                            model._meta.db_table,
                        )
                    }
                    indexes = connection.introspection.get_constraints(cursor, model._meta.db_table)
                assert set(columns) <= stored_columns
                old_model = before.apps.get_model(label, name)
                assert not {old_model._meta.get_field(old).column for old, _new in renamed} & stored_columns
                assert all(
                    index.name in indexes for index in model._meta.indexes if (label, name, index.name) not in later
                )
                assert all(
                    constraint.name in indexes
                    for constraint in post_parent.apps.get_model(label, name)._meta.constraints
                )
            history.copy(
                "messaging", chatter_template, "0003_chatter_kind",
                {"0000_messaging_parent_link_leaf": "0002_parent_link"},
            )
            history.copy(
                "messaging", chatter_schema_template, "0004_chatter_kind_schema",
                {"0000_messaging_chatter_kind": "0003_chatter_kind"},
            )
            history.migrate("messaging", "0004_chatter_kind_schema")
            # The host's own makemigrations then authors the post-baseline indexes.
            call_command("makemigrations", "messaging", name="post_baseline_indexes", interactive=False, verbosity=0)
            history.migrate("messaging", "0005_post_baseline_indexes")
            with connection.cursor() as cursor:
                for _label, model, index in post_baseline_indexes():
                    assert index.name in connection.introspection.get_constraints(cursor, model._meta.db_table)
            chatter_legacy = False
            chatter_schema_legacy = False
            output = StringIO()
            call_command("makemigrations", check=True, dry_run=True, interactive=False, stdout=output)
            assert "No changes detected" in output.getvalue()
            call_command("rebac", "lineage", check=True)
            policies = [tmp_path / f"effective-{index}.zed" for index in range(2)]
            for path in policies:
                call_command("rebac", "build-zed", out=path)
            assert policies[0].read_bytes() == policies[1].read_bytes()
    finally:
        with connection.cursor() as cursor:
            missing = [
                (model, index) for _label, model, index in post_baseline_indexes()
                if index.name not in connection.introspection.get_constraints(cursor, model._meta.db_table)
            ]
        with connection.schema_editor() as editor:
            for model, index in missing:
                editor.add_index(model, index)
        for label in LABELS:
            if label in legacy:
                executor.apply_migration(before.clone(), upgrades[label])
        if chatter_legacy:
            executor.apply_migration(post_parent.clone(), chatter_upgrade)
        if chatter_schema_legacy:
            executor.apply_migration(post_chatter.clone(), chatter_schema_upgrade)
