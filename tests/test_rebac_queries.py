"""Consumer query shape for the largest composed permission plans."""

from __future__ import annotations

import pytest
from django.apps import apps
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import schema_changes, system_context
from rebac.models import SchemaOverride, SchemaPermission
from rebac.resources import model_for_resource_type

from angee.base.testing.queries import is_rebac_revision_read, statement_startswith
from angee.extraction.testing.fixtures import evidence as evidence
from angee.storage.testing import drive as drive
from tests.conftest import Backend, Drive, Folder, Page, Vault, create_user
from tests.extraction_models import Extraction as _Extraction  # noqa: F401 -- register source model


@pytest.fixture
def parent_rows(evidence):
    """Exercise parent-scoped plans with real authorized rows, not empty-table short circuits."""

    retain, values = evidence
    extraction = retain(profile="none")
    with system_context(reason="fixtures.load"):
        thread = apps.get_model("messaging", "Thread").objects.create(owner=values["actor"])
        first = apps.get_model("messaging", "Message").objects.create(thread=thread)
        second = apps.get_model("messaging", "Message").objects.create(thread=thread)
        edge = apps.get_model("messaging", "MessageEdge").objects.create(src=first, dst=second, kind="mention")
    return values["actor"], {
        "extraction/extraction": extraction.pk, "storage/file": values["target"].pk,
        "messaging/thread": thread.pk, "messaging/message_edge": edge.pk,
    }


@pytest.mark.parametrize(
    ("resource_type", "permission", "revision_reads"),
    (
        ("messaging/message_edge", "read", 0),
        ("projects/task_relation", "read", 1),
        ("knowledge/record_binding", "read", 1),
        ("projects/task", "comment", 1),
        ("decisions/decision", "comment", 1),
        ("extraction/extraction", "read", 0),
        ("storage/file", "read", 0),
        ("projects/link", "read", 1),
        ("messaging/thread", "read", 0),
    ),
)
def test_large_permission_reads_keep_one_application_statement(
    parent_rows, resource_type: str, permission: str, revision_reads: int,
) -> None:
    """One revision-fenced application query, plus any native field-guard witness.

    Parent admission compiles before capture and delivers these PK projections
    without the field guard's separate schema read. Its SQL still checks the
    pinned revision, as the held-scope regression below proves.
    """

    model = model_for_resource_type(resource_type)
    assert model is not None, resource_type
    actor, expected = parent_rows
    queryset = model.objects.with_actor(actor).with_action(permission).scoped().order_by("pk")
    with CaptureQueriesContext(connection) as queries:
        result = list(queryset.values_list("pk", flat=True)[:1])
    assert result == ([expected[resource_type]] if resource_type in expected else [])
    assert len(queries) == 1 + revision_reads, (resource_type, permission, queries.captured_queries)
    assert sum(is_rebac_revision_read(item["sql"]) for item in queries) == revision_reads
    table = connection.ops.quote_name(model._meta.db_table)
    assert sum(statement_startswith(item["sql"], f"SELECT {table}.") for item in queries) == 1


@pytest.mark.parametrize(
    "resource_type",
    ("messaging/message_edge", "messaging/thread", "extraction/extraction", "storage/file"),
)
@schema_changes()
def test_compiled_parent_reads_fence_policy_changes(parent_rows, resource_type: str) -> None:
    """A held scope checks its revision in SQL even without a standalone witness."""

    model = model_for_resource_type(resource_type)
    assert model is not None, resource_type
    actor, expected = parent_rows
    rows = model.objects.with_actor(actor).with_action("read")
    compiled = rows.scoped().order_by("pk").values_list("pk", flat=True)[:1]
    assert list(compiled.all()) == [expected[resource_type]]

    target = SchemaPermission.objects.get(definition__resource_type=resource_type, name="read")
    override = SchemaOverride.objects.create(
        target=target, kind=SchemaOverride.KIND_TIGHTEN, expression="nil", reason="tests.rebac.query.revision",
    )
    try:
        with CaptureQueriesContext(connection) as queries:
            assert list(compiled.all()) == []
        assert len(queries) == 1, queries.captured_queries
        assert not any(is_rebac_revision_read(item["sql"]) for item in queries)
        assert not rows.exists()
    finally:
        override.delete()

    # Restoring the rule publishes another revision: only a new scope may admit it.
    # Clones avoid Django's result cache while preserving the already compiled policy.
    with CaptureQueriesContext(connection) as queries:
        assert list(compiled.all()) == []
    assert len(queries) == 1, queries.captured_queries
    assert list(rows.scoped().order_by("pk").values_list("pk", flat=True)[:1]) == [expected[resource_type]]


@pytest.mark.parametrize("resource_type", ("storage/folder", "knowledge/page"))
def test_recursive_reads_stay_bounded_across_nineteen_levels(db: None, resource_type: str) -> None:
    """Hierarchy reads stay correct, with a statement count independent of the rows."""

    del db
    actor = create_user(f"depth-{resource_type.replace('/', '-')}")
    model = model_for_resource_type(resource_type)
    assert model is not None
    rows = model.objects.all()
    if resource_type == "storage/folder":
        # Each user also owns a virtual Trash folder outside this hierarchy.
        rows = rows.filter(is_virtual=False)

    def scope_pks(viewer) -> set:
        with CaptureQueriesContext(connection) as queries:
            pks = set(rows.with_actor(viewer).with_action("read").scoped().values_list("pk", flat=True))
        # 0.31 (8/9 -> 3): the scope's and the fetch guard's revision witnesses, then one inline query.
        assert len(queries) == 3, queries.captured_queries
        return pks

    assert scope_pks(actor) == set()
    expected = set()
    with system_context(reason="tests.rebac.query.depth"):
        # HierarchyMixin.path holds at most 19 padded segments in varchar(255).
        if resource_type == "storage/folder":
            storage = Backend.objects.create(slug="depth", label="Depth", backend_class="local")
            drive = Drive.objects.create(slug="depth", name="Depth", prefix="depth", backend=storage, owner=actor)
            parent = None
            for level in range(19):
                parent = Folder.objects.create(drive=drive, parent=parent, name=f"level-{level}")
                expected.add(parent.pk)
        elif resource_type == "knowledge/page":
            vault = Vault.objects.create(name="Depth", owner=actor)
            parent = None
            for level in range(19):
                parent = Page.objects.create(vault=vault, parent=parent, title=f"level-{level}")
                expected.add(parent.pk)
    assert scope_pks(actor) == expected
    assert scope_pks(create_user(f"outsider-{resource_type.replace('/', '-')}")) == set()
