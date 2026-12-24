"""Atomic moves on the composed, lineage-backed hierarchy owners."""

from collections import Counter
from contextlib import nullcontext
from io import StringIO
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection, connections
from django.db.models.signals import post_save, pre_save
from django.test.utils import CaptureQueriesContext
from rebac import PermissionDenied, actor_context, system_context

from angee.base.querysets import query_batch_size
from angee.base.testing.permissions import grant_test_relation
from angee.base.testing.queries import statement_body
from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for
from angee.storage.testing import drive as drive

pytestmark = pytest.mark.django_db


@pytest.fixture(params=["storage.Folder", "knowledge.Page"])
def tree(request, drive):
    model = apps.get_model(request.param)
    owner = drive.alice
    scope_field = model.hierarchy_scope_fields[0]
    with actor_context(owner), system_context(reason="fixtures.load"):
        if scope_field == "drive":
            scope = drive
            other_scope = type(drive).objects.create(
                backend=drive.backend, slug="other", name="Other", prefix="other", owner=owner,
            )
        else:
            scope = vault_for(owner)
            other_scope = vault_for(owner, name="Other")

        def create(name, parent=None, *, scope=scope):
            label = {"name" if scope_field == "drive" else "title": name}
            return model.objects.create(**{scope_field: scope}, **label, parent=parent)

        root = create("Root")
        branch = create("Branch", root)
        child = create("Child", branch)
        leaf = create("Leaf", child)
        sibling = create("Sibling", root)
        destination = create("Destination")
        elsewhere = create("Elsewhere", scope=other_scope)
        other_child = create("Other child", elsewhere, scope=other_scope)
    return SimpleNamespace(
        model=model, owner=owner, scope=scope, create=create, root=root, branch=branch,
        child=child, leaf=leaf, sibling=sibling, destination=destination,
        elsewhere=elsewhere, other_child=other_child,
    )


def assert_tree(model, *, allow_empty=False):
    """Derive each expectation solely from persisted parent, key and declared scope."""
    rows = {row.pk: row for row in model._base_manager.all()}
    for row in rows.values():
        if allow_empty and row.path == "":
            continue
        parent = rows[row.parent_id] if row.parent_id is not None else None
        prefix = (parent.path or "/") if parent else "/"
        assert row.path == f"{prefix}{row.pk:0{model.path_segment_width}d}/"
        if parent:
            for name in model.hierarchy_scope_fields:
                attname = model._meta.get_field(name).attname
                assert getattr(row, attname) == getattr(parent, attname)


def hierarchy_updates(queries, model):
    table = connection.ops.quote_name(model._meta.db_table)
    updates = []
    for query in queries.captured_queries:
        sql = statement_body(query["sql"])
        if sql.startswith(f"UPDATE {table} SET "):
            assignments = sql.split(" SET ", 1)[1].split(" WHERE ", 1)[0]
            # SQLite's lock owner also writes pk = pk to reserve its writer.
            if '"path" =' in assignments or '"parent_id" =' in assignments:
                updates.append(sql)
    return updates


def test_key_batches_use_the_querysets_database(monkeypatch):
    alias = "limited"
    connections[alias] = connection.copy(alias=alias)
    try:
        monkeypatch.setattr(
            type(connection.features), "max_query_params",
            property(lambda features: 13 if features.connection.alias == alias else 100),
        )
        rows = apps.get_model("storage", "Folder")._base_manager.using(alias).filter(pk=1)
        assert query_batch_size(rows, width=3) == 4
    finally:
        connections[alias].close()
        del connections[alias]


def test_create_forest_rejects_excess_depth_before_any_path_update(tree):
    label = "name" if tree.model._meta.model_name == "folder" else "title"
    scope = tree.model.hierarchy_scope_fields[0]
    limit = tree.model._meta.get_field("path").max_length
    rows = []
    parent = None
    for index in range(limit // (tree.model.path_segment_width + 1) + 1):
        parent = tree.model(**{label: f"Level {index}", scope: tree.scope}, parent=parent)
        rows.append(parent)
    with (
        actor_context(tree.owner),
        system_context(reason="fixtures.load"),
        CaptureQueriesContext(connection) as queries,
        pytest.raises(ValidationError, match="Hierarchy depth"),
    ):
        tree.model.objects.create_forest(rows)
    assert not hierarchy_updates(queries, tree.model)


def test_create_forest_update_count_is_independent_of_depth(tree):
    label = "name" if tree.model._meta.model_name == "folder" else "title"
    scope = tree.model.hierarchy_scope_fields[0]
    counts = []
    for depth in (2, 19):
        rows = []
        for index in range(30):
            parent = rows[-1 if index < depth else 0] if rows else None
            rows.append(tree.model(**{label: f"Tree {depth} row {index}", scope: tree.scope}, parent=parent))
        with (
            actor_context(tree.owner),
            system_context(reason="fixtures.load"),
            CaptureQueriesContext(connection) as queries,
        ):
            tree.model.objects.create_forest(rows)
        counts.append(len(hierarchy_updates(queries, tree.model)))
    assert counts == [1, 1]
    assert_tree(tree.model)


def test_create_forest_preserves_lineage_after_each_update(tree, monkeypatch):
    """Children supplied before parents remain valid across initialization batches."""

    label = "name" if tree.model._meta.model_name == "folder" else "title"
    scope = tree.model.hierarchy_scope_fields[0]
    rows = []
    for parent in (None, tree.destination):
        for _ in range(8):
            parent = tree.model(**{label: f"Created {len(rows)}", scope: tree.scope}, parent=parent)
            rows.append(parent)
    rows.reverse()
    # Keep the parameter limit low enough to exercise bounded writes.
    monkeypatch.setattr(type(connection.features), "max_query_params", 64)
    table = connection.ops.quote_name(tree.model._meta.db_table)

    def check_after_update(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if statement_body(sql).startswith(f"UPDATE {table} SET "):
            assert_tree(tree.model, allow_empty=True)
        return result

    with actor_context(tree.owner), system_context(reason="fixtures.load"), (
        connection.execute_wrapper(check_after_update)
    ), CaptureQueriesContext(connection) as queries:
        created = tree.model.objects.create_forest(rows)
    assert created == rows
    assert len(hierarchy_updates(queries, tree.model)) > 1
    assert_tree(tree.model)


@pytest.mark.parametrize("authority", ["actor", "sudo", "unenforced"])
@pytest.mark.parametrize("to_root", [False, True])
def test_reparent_is_one_hierarchy_update(tree, settings, authority, to_root):
    if authority == "unenforced":
        settings.REBAC_ENABLED = False
    destination = None if to_root else tree.destination
    with actor_context(tree.owner), (
        system_context(reason="tests.hierarchy.move") if authority == "sudo" else nullcontext()
    ), CaptureQueriesContext(connection) as queries:
        tree.branch.with_actor(tree.owner).reparent(destination)
    updates = hierarchy_updates(queries, tree.model)
    assert len(updates) == 1, updates
    assignments, predicates = updates[0].split(" SET ", 1)[1].split(" WHERE ", 1)
    assert '"parent_id" = CASE' in assignments
    assert '"path" =' in assignments and "SUBSTR" in assignments.upper()
    assert "LIKE" in predicates
    for name in tree.model.hierarchy_scope_fields:
        assert connection.ops.quote_name(tree.model._meta.get_field(name).column) in predicates
    assert_tree(tree.model)


def test_reparent_preserves_lineage_after_each_move(tree):
    untouched = {
        row.pk: (row.parent_id, row.path)
        for row in (tree.root, tree.sibling, tree.elsewhere, tree.other_child)
    }
    with actor_context(tree.owner):
        for node, destination in (
            (tree.branch, tree.destination),
            (tree.branch, None),
            (tree.child, tree.sibling),
            (tree.branch, tree.leaf),
        ):
            node.with_actor(tree.owner).reparent(destination)
            assert_tree(tree.model)
            assert dict(
                (row.pk, (row.parent_id, row.path))
                for row in tree.model._base_manager.filter(pk__in=untouched)
            ) == untouched
            output = StringIO()
            resource = tree.model._meta.rebac_resource_type
            call_command("rebac", "lineage", resource, "--check", stdout=output)
            assert f"{resource}#" in output.getvalue()
            assert "0 row(s) disagree" in output.getvalue()


def test_reparent_keeps_save_signals_stamps_and_one_history_version_per_row(tree):
    moved = [tree.branch, tree.child, tree.leaf]
    counts = {row.pk: row.history.count() for row in moved}
    stamps = {row.pk: (row.updated_at, row.updated_by_id) for row in moved}
    signals = []

    def observe(sender, instance, **kwargs):
        signals.append(instance.pk)

    pre_save.connect(observe, sender=tree.model)
    post_save.connect(observe, sender=tree.model)
    try:
        with actor_context(tree.owner):
            tree.branch.with_actor(tree.owner).reparent(tree.destination)
    finally:
        pre_save.disconnect(observe, sender=tree.model)
        post_save.disconnect(observe, sender=tree.model)
    assert signals == [tree.branch.pk, tree.branch.pk]
    for row in moved:
        row.refresh_from_db()
        assert row.history.count() == counts[row.pk] + 1
        version = row.history.latest("history_id")
        assert version.history_type == "~"
        assert (version.parent_id, version.path, version.updated_at, version.updated_by_id) == (
            row.parent_id, row.path, row.updated_at, row.updated_by_id,
        )
        if row.pk == tree.branch.pk:
            assert row.updated_at > stamps[row.pk][0]
        else:
            assert (row.updated_at, row.updated_by_id) == stamps[row.pk]


def test_reparent_keeps_native_history_metadata(tree):
    with actor_context(tree.owner):
        row = tree.branch.sudo(reason="hierarchy.reparent")
        row.parent = tree.destination
        row._change_reason = "Move with native history metadata"
        row._history_user = tree.owner
        row.save(update_fields=["parent"])
    version = row.history.latest("history_id")
    assert version.history_change_reason == row._change_reason
    assert version.history_user_id == tree.owner.pk


@pytest.mark.parametrize("move", [False, True])
def test_post_save_receiver_update_on_saving_row_is_versioned(drive, move):
    """A receiver's write after native history capture records its own stored state."""

    model = apps.get_model("storage", "Folder")
    with actor_context(drive.alice), system_context(reason="fixtures.load"):
        folder = model.objects.create(drive=drive, name="A")
        destination = model.objects.create(drive=drive, name="Destination")

    def receiver(sender, instance, **kwargs):
        with system_context(reason="fixtures.load"):
            model.objects.filter(pk=instance.pk).update(description="from receiver")

    post_save.connect(receiver, sender=model, weak=False)
    try:
        with actor_context(drive.alice):
            folder.name = "B"
            if move:
                folder.sudo(reason="hierarchy.reparent")
                folder.parent = destination
            folder.save()
    finally:
        post_save.disconnect(receiver, sender=model)
    folder.refresh_from_db()
    assert folder.description == "from receiver"
    assert list(folder.history.order_by("history_id").values_list("name", "description")) == [
        ("A", ""), ("B", ""), ("B", "from receiver"),
    ]
    assert folder.history.latest("history_id").path == folder.path
    assert_tree(model)


def test_post_save_receiver_can_save_the_moved_instance_again(tree):
    """The completed move is consumed before post_save can issue another save."""

    label = "name" if tree.model._meta.model_name == "folder" else "title"
    counts = {row.pk: row.history.count() for row in (tree.branch, tree.child, tree.leaf)}
    saved = []

    def receiver(sender, instance, **kwargs):
        if saved:
            return
        saved.append(instance)
        setattr(instance, label, "From receiver")
        instance.save(update_fields=[label])

    post_save.connect(receiver, sender=tree.model, weak=False)
    try:
        with actor_context(tree.owner), CaptureQueriesContext(connection) as queries:
            branch = tree.branch.sudo(reason="hierarchy.reparent")
            branch.parent = tree.destination
            branch.save(update_fields=["parent"])
    finally:
        post_save.disconnect(receiver, sender=tree.model)
    assert saved == [branch]
    assert branch._hierarchy_move is None
    assert len(hierarchy_updates(queries, tree.model)) == 1
    branch.refresh_from_db()
    assert getattr(branch, label) == "From receiver"
    assert branch.history.count() == counts[branch.pk] + 2
    assert getattr(branch.history.latest("history_id"), label) == "From receiver"
    for row in (tree.child, tree.leaf):
        assert row.history.count() == counts[row.pk] + 1
    assert_tree(tree.model)


def test_failed_reparent_clears_move_before_retry(tree):
    """A failed UPDATE rolls back paths and capture, then leaves no pending move."""

    moved = (tree.branch, tree.child, tree.leaf)
    before = {row.pk: (row.parent_id, row.path, row.history.count()) for row in moved}
    table = connection.ops.quote_name(tree.model._meta.db_table)

    def fail_after_update(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        body = statement_body(sql)
        if body.startswith(f"UPDATE {table} SET ") and '"path" =' in body.split(" WHERE ", 1)[0]:
            raise RuntimeError("move write failed")
        return result

    with actor_context(tree.owner):
        branch = tree.branch.sudo(reason="hierarchy.reparent")
        branch.parent = tree.destination
        with connection.execute_wrapper(fail_after_update), pytest.raises(RuntimeError, match="move write failed"):
            branch.save(update_fields=["parent"])
        assert branch._hierarchy_move is None
        assert branch.path == before[branch.pk][1]
        for row in moved:
            row.refresh_from_db()
            assert (row.parent_id, row.path, row.history.count()) == before[row.pk]
        branch.parent = tree.destination
        branch.save(update_fields=["parent"])
    assert branch._hierarchy_move is None
    for row in moved:
        assert row.history.count() == before[row.pk][2] + 1
    assert_tree(tree.model)


def test_reparent_keeps_native_skip_history_local_to_the_saved_row(tree):
    before = tree.branch.history.count()
    child_before = tree.child.history.count()
    with actor_context(tree.owner):
        row = tree.branch.sudo(reason="hierarchy.reparent")
        row.parent = tree.destination
        row.save_without_historical_record(update_fields=["parent"])
    assert row.history.count() == before
    assert tree.child.history.count() == child_before + 1
    assert_tree(tree.model)


def test_reparent_retains_its_audited_sudo_reason(tree, settings):
    settings.REBAC_AUDIT_ENABLED = True
    settings.REBAC_AUDIT_BYPASSES = True
    with actor_context(tree.owner):
        tree.branch.with_actor(tree.owner).reparent(tree.destination)
    audit = apps.get_model("rebac", "PermissionAuditEvent")
    assert audit.objects.filter(kind="sudo.bypass", reason="hierarchy.reparent").exists()


@pytest.fixture
def large_branch(tree):
    with actor_context(tree.owner), system_context(reason="fixtures.load"):
        label = "name" if tree.model._meta.model_name == "folder" else "title"
        scope = tree.model.hierarchy_scope_fields[0]
        descendants = tree.model.objects.create_forest([
            tree.model(**{label: f"Descendant {index}", scope: tree.scope}, parent=tree.branch)
            for index in range(70)
        ])
    return [tree.branch, tree.child, tree.leaf, *descendants]


def test_reparent_is_not_split_at_history_capture_batch_boundary(tree, large_branch, monkeypatch):
    # Limit history capture alone. A database-wide parameter limit would
    # also require REBAC to split the move itself into key-bounded UPDATEs.
    monkeypatch.setattr("angee.base.querysets.KEY_CHUNK", 64)
    with actor_context(tree.owner), CaptureQueriesContext(connection) as queries:
        tree.branch.with_actor(tree.owner).reparent(tree.destination)
    updates = hierarchy_updates(queries, tree.model)
    assert len(updates) == 1, updates
    history = connection.ops.quote_name(tree.model.history.model._meta.db_table)
    # Two descendant batches and the moved node's own post_save version.
    assert sum(statement_body(q["sql"]).startswith(f"INSERT INTO {history} ") for q in queries) == 3
    assert_tree(tree.model)


def test_reparent_versions_each_row_once_when_database_batches_the_move(tree, large_branch, monkeypatch):
    def versions():
        return Counter(tree.model.history.values_list(tree.model._meta.pk.attname, flat=True))

    expected = versions()
    expected.update(row.pk for row in large_branch)
    monkeypatch.setattr(type(connection.features), "max_query_params", 64)
    with actor_context(tree.owner), CaptureQueriesContext(connection) as queries:
        tree.branch.with_actor(tree.owner).reparent(tree.destination)
    assert len(hierarchy_updates(queries, tree.model)) > 1
    tree.branch.refresh_from_db()
    assert tree.branch.parent_id == tree.destination.pk
    assert versions() == expected
    assert_tree(tree.model)


@pytest.mark.parametrize("invalid", ["self", "cycle", "cross-scope"])
def test_reparent_refuses_invalid_parent_without_changing_the_tree(tree, invalid):
    destination = {"self": tree.branch, "cycle": tree.leaf, "cross-scope": tree.elsewhere}[invalid]
    before = list(tree.model._base_manager.order_by("pk").values_list("pk", "parent_id", "path"))
    with actor_context(tree.owner), pytest.raises(ValidationError):
        tree.branch.with_actor(tree.owner).reparent(destination)
    assert list(tree.model._base_manager.order_by("pk").values_list("pk", "parent_id", "path")) == before
    assert_tree(tree.model)


@pytest.mark.parametrize("missing", ["share", "write"])
def test_reparent_requires_source_share_and_destination_write(tree, missing):
    mover = create_user("hierarchy-mover")
    with actor_context(tree.owner):
        grant_test_relation(tree.branch, "editor" if missing == "share" else "manager", mover)
        grant_test_relation(tree.destination, "editor" if missing == "share" else "viewer", mover)
    before = tree.branch.path
    with actor_context(mover), pytest.raises(PermissionDenied):
        tree.branch.with_actor(mover).reparent(tree.destination)
    tree.branch.refresh_from_db()
    assert tree.branch.path == before and tree.branch.parent_id == tree.root.pk
    with actor_context(tree.owner):
        grant_test_relation(tree.branch if missing == "share" else tree.destination,
                            "manager" if missing == "share" else "editor", mover)
    with actor_context(mover):
        tree.branch.with_actor(mover).reparent(tree.destination)
    assert_tree(tree.model)


@pytest.mark.parametrize("label", ["spaces.Group", "portfolio.Initiative", "projects.Task"])
@pytest.mark.parametrize("partial", [False, True])
def test_non_lineage_hierarchies_keep_native_saves(label, partial):
    model = apps.get_model(label)
    owner = create_user("hierarchy-owner")
    name = "title" if label == "projects.Task" else "name"
    with actor_context(owner), system_context(reason="tests.hierarchy.native_save"):
        root = model.objects.create(**{name: "Root"}, owner=owner)
        branch = model.objects.create(**{name: "Branch"}, owner=owner, parent=root)
        child = model.objects.create(**{name: "Child"}, owner=owner, parent=branch)
        destination = model.objects.create(**{name: "Destination"}, owner=owner)
        branch.parent = destination
        setattr(branch, name, "Renamed")
        with CaptureQueriesContext(connection) as queries:
            branch.save(update_fields=[name] if partial else None)
        assert len(hierarchy_updates(queries, model)) == 1
        branch.refresh_from_db()
        child.refresh_from_db()
        assert getattr(branch, name) == "Renamed"
        assert branch.parent_id == destination.pk
        assert child.parent_id == branch.pk
        assert_tree(model)


def test_markdown_move_records_history_after_the_child_table_is_saved(drive):
    page_model = apps.get_model("knowledge", "Page")
    with actor_context(drive.alice):
        vault = vault_for(drive.alice)
        destination = page_model.objects.create_in(vault, title="Destination", kind="folder")
        page = page_model.objects.create_in(vault, title="Moved note", body="Old body")
        child = page_model.objects.create_in(vault, title="Child folder", kind="folder", parent=page)
        grandchild = page_model.objects.create_in(vault, title="Child note", body="Kept body", parent=child)
        markdown = page.require_markdown().sudo(reason="hierarchy.reparent")
        versions = markdown.history.count()
        parent_versions = page.history.count()
        markdown.parent = destination
        markdown.body = "New body"
        with CaptureQueriesContext(connection) as queries:
            markdown.save(update_fields=["parent", "body"])
    assert len(hierarchy_updates(queries, page_model)) == 1
    assert_tree(page_model)
    assert markdown.history.count() == versions + 1
    assert page.history.count() == parent_versions
    version = markdown.history.latest("history_id")
    assert (version.path, version.parent_id, version.body) == (markdown.path, destination.pk, "New body")
    child.refresh_from_db()
    grandchild.refresh_from_db()
    assert child.history.latest("history_id").path == child.path
    assert grandchild.require_markdown().history.latest("history_id").path == grandchild.path


def test_portfolio_move_hook_rolls_back_paths_and_history():
    initiative = apps.get_model("portfolio", "Initiative")
    project_model = apps.get_model("projects", "Project")
    placement = apps.get_model("portfolio", "InitiativeProject")
    with system_context(reason="tests.hierarchy.portfolio"):
        branch = initiative.objects.create(name="Branch")
        child = initiative.objects.create(name="Child", parent=branch)
        destination = initiative.objects.create(name="Destination")
        project = project_model.objects.create(title="Placed project")
        placement.objects.create(project=project, initiative=child)
        placement.objects.create(project=project, initiative=destination)
        before = {row.pk: (row.parent_id, row.path, row.history.count()) for row in (branch, child)}
        branch.parent = destination
        with pytest.raises(ValidationError, match="descendant Initiative"):
            branch.save(update_fields=["parent"])
        assert branch.path == before[branch.pk][1]
        for row in (branch, child):
            row.refresh_from_db()
            assert (row.parent_id, row.path, row.history.count()) == before[row.pk]
        assert_tree(initiative)
