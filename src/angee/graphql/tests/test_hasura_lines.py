"""F6 — editable lines + transactional nested write, backend half.

Exercises ``hasura_model_resource(lines=...)`` over the ``linesdemo`` demo
document/line pair: the Hasura-native nested insert writes a parent and its
children atomically (rolling back on a child failure), the authored
``<res>_save`` mutation diff-applies children (create/update/delete by public
id) plus patches the parent in one transaction, the parent write is the REBAC
gate (an actor without write is denied wholesale), and the ``position`` column
round-trips.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
import strawberry
import strawberry_django
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import connection, models
from django.test.utils import CaptureQueriesContext, isolate_apps, override_settings
from rebac import (
    PermissionDenied,
    RelationshipTuple,
    actor_context,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from strawberry import auto
from tests.linesdemo.models import Document, DocumentLine, LineReceipt, PinnedLine, Product, Tag

from angee.base.fields import ImplClassField
from angee.base.models.identity import SqidMixin
from angee.base.models.implementations import ImplDefaultsMixin
from angee.base.testing.implementations import BaseImplementation as _BaseImpl
from angee.base.testing.queries import statement_startswith
from angee.base.testing.tables import model_tables, store_column
from angee.graphql.data.hasura import AngeeHasuraWriteBackend, HasuraLines, hasura_model_resource
from angee.graphql.impl import IMPL_CHOICES_REFUSED
from angee.graphql.node import AngeeNode
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, graphql_request, measure_graphql_document, result_data
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.testing import create_platform_admin, create_user


@strawberry_django.type(DocumentLine)
class DocumentLineType(AngeeNode):
    """GraphQL projection of one document line.

    ``kind`` reads as the UPPERCASE enum wire member (the choices column projects
    a Strawberry enum on the node) and ``tags`` reads as a list of public sqids —
    the two shapes the F6 line-metadata reconstruction must project (an enum + an
    M2M) so the frontend renders a select cell and a relation multi-select cell.
    """

    label: auto
    quantity: auto
    position: auto
    kind: auto

    @strawberry_django.field
    def tags(self) -> list[strawberry.ID]:
        return [strawberry.ID(tag.public_id) for tag in self.tags.all()]


@strawberry_django.type(Document)
class DocumentType(AngeeNode):
    """GraphQL projection of a document with its ordered lines."""

    title: auto
    note: auto

    @strawberry_django.field
    def lines(self) -> list[DocumentLineType]:
        return list(self.lines.order_by("position", "pk"))


_LINES = HasuraLines(
    field="lines",
    model=DocumentLine,
    node=DocumentLineType,
    writable=("label", "quantity", "position"),
    defaults={"quantity": "1"},
)

_RESOURCE = hasura_model_resource(
    DocumentType,
    model=Document,
    name="documents",
    filterable=["id", "title"],
    sortable=["title"],
    aggregatable=["id"],
    writable=["title", "note"],
    lines=_LINES,
    id_column="sqid",
)


def _resource_schema(
    resource: Any, nodes: tuple[type, ...] = (DocumentType, DocumentLineType),
) -> strawberry.Schema:
    return GraphQLSchemas(
        [
            SchemaAddon(
                {
                    "public": {
                        "query": [resource.query],
                        "mutation": [resource.mutation],
                        "types": [*nodes, *resource.types],
                    }
                }
            )
        ]
    ).build("public")


@pytest.fixture
def document_schema() -> strawberry.Schema:
    return _resource_schema(_RESOURCE)

# A second resource whose lines expose the ``product`` relation as a public id, so
# the write must decode it under the caller's actor (the finding #5 handle).
_LINES_WITH_PRODUCT = HasuraLines(
    field="lines",
    model=DocumentLine,
    node=DocumentLineType,
    writable=("label", "quantity", "position", "product"),
    public_id_fields=("product",),
)

_RESOURCE_WITH_PRODUCT = hasura_model_resource(
    DocumentType,
    model=Document,
    name="documents_prod",
    filterable=["id", "title"],
    sortable=["title"],
    aggregatable=["id"],
    writable=["title", "note"],
    lines=_LINES_WITH_PRODUCT,
    id_column="sqid",
)

@pytest.fixture
def product_schema() -> strawberry.Schema:
    return _resource_schema(_RESOURCE_WITH_PRODUCT)

# A third resource whose lines expose an enum child (``kind``) and an M2M child
# (``tags``): the F6 line-metadata reconstruction must project both (an enum's
# values, the M2M relation target) instead of raising, and the write must persist
# them — the enum as its lowercase model value through the String line input, the
# M2M as decoded public sqids inside the ``<res>_save`` transaction (F-b).
_LINES_RICH = HasuraLines(
    field="lines",
    model=DocumentLine,
    node=DocumentLineType,
    writable=("label", "quantity", "position", "kind", "tags"),
    public_id_fields=("tags",),
)

_RESOURCE_RICH = hasura_model_resource(
    DocumentType,
    model=Document,
    name="documents_rich",
    filterable=["id", "title"],
    sortable=["title"],
    aggregatable=["id"],
    writable=["title", "note"],
    lines=_LINES_RICH,
    id_column="sqid",
)

@pytest.fixture
def rich_schema() -> strawberry.Schema:
    return _resource_schema(_RESOURCE_RICH)


def _grant(document: Document, relation: str, user: Any) -> None:
    """Write one direct relationship tuple for ``user`` on ``document``."""

    write_relationships(
        [
            RelationshipTuple(
                resource=to_object_ref(document),
                relation=relation,
                subject=to_subject_ref(user),
            )
        ]
    )


def _grant_manager(document: Document, user: Any) -> None:
    """Write the ``manager`` relationship that grants write on a document."""

    _grant(document, "manager", user)


_INSERT = """
mutation($object: documents_insert_input!) {
  insert_documents_one(object: $object) {
    id
    lines { id label quantity position }
  }
}
"""

_SAVE = """
mutation($pk: ID!, $patch: documents_set_input, $lines: [documents_lines_insert_input!]) {
  documents_save(pk: $pk, patch: $patch, lines: $lines) {
    id
    title
    lines { id label quantity position }
  }
}
"""


def test_nested_insert_writes_parent_and_lines_atomically(db, document_schema):
    """One insert mutation persists the document and its child lines."""

    actor = create_platform_admin("author")
    result = execute_schema(
        document_schema,
        _INSERT,
        {
            "object": {
                "title": "Draft document",
                "lines": {
                    "data": [
                        {"label": "Widget", "quantity": 2, "position": 0},
                        {"label": "Gadget", "quantity": 5, "position": 1},
                    ]
                },
            }
        },
        user=actor,
    )
    data = result_data(result)
    assert len(data["insert_documents_one"]["lines"]) == 2
    with system_context(reason="test read"):
        doc = Document.objects.get(title="Draft document")
        rows = list(doc.lines.order_by("position").values_list("label", "quantity", "position"))
    assert rows == [("Widget", 2, 0), ("Gadget", 5, 1)]


def test_nested_insert_does_not_return_an_unreadable_created_row(db, document_schema):
    """Create authority grants neither read nor write, yet the creation admits its nested lines."""

    actor = create_user("unreadable-author")
    result = execute_schema(
        document_schema,
        _INSERT,
        {
            "object": {
                "title": "Unreadable document",
                "lines": {
                    "data": [
                        {"label": "Private line", "quantity": 1, "position": 0},
                    ]
                },
            }
        },
        user=actor,
    )
    assert result.errors is not None
    assert result.data is None or result.data.get("insert_documents_one") is None
    with system_context(reason="test.lines.unreadable_create.verify"):
        document = Document.objects.get(title="Unreadable document")
        assert list(document.lines.values_list("label", flat=True)) == ["Private line"]
    document.with_actor(actor)
    assert not document.has_access("write")


def test_nested_insert_rolls_back_parent_on_line_failure(db, document_schema):
    """A child validation failure rolls the whole nested insert back."""

    actor = create_user("author")
    result = execute_schema(
        document_schema,
        _INSERT,
        {
            "object": {
                "title": "Doomed",
                "lines": {
                    "data": [
                        {"label": "ok", "quantity": 1, "position": 0},
                        {"label": "x" * 400, "quantity": 1, "position": 1},
                    ]
                },
            }
        },
        user=actor,
    )
    assert result.errors is not None
    with system_context(reason="test read"):
        assert not Document.objects.filter(title="Doomed").exists()
        assert not DocumentLine.objects.filter(label="ok").exists()


def test_save_diffs_lines_create_update_delete_in_one_transaction(db, document_schema):
    """``_save`` creates/updates/deletes children and patches the parent atomically."""

    owner = create_user("owner")
    with system_context(reason="seed"):
        doc = Document.objects.create(title="Document", note="draft")
        keep = DocumentLine.objects.create(document=doc, label="Keep", quantity=1, position=0)
        drop = DocumentLine.objects.create(document=doc, label="Drop", quantity=9, position=1)
    _grant_manager(doc, owner)

    result = execute_schema(
        document_schema,
        _SAVE,
        {
            "pk": doc.public_id,
            "patch": {"note": "confirmed"},
            "lines": [
                {"id": keep.public_id, "label": "Keep", "quantity": 3, "position": 0},
                {"label": "New", "quantity": 7, "position": 1},
            ],
        },
        user=owner,
    )
    data = result_data(result)
    assert data["documents_save"]["title"] == "Document"

    with system_context(reason="test read"):
        doc.refresh_from_db()
        assert doc.note == "confirmed"
        rows = list(doc.lines.order_by("position").values_list("label", "quantity", "position"))
    # ``keep`` updated to quantity 3, ``drop`` removed, ``New`` created.
    assert rows == [("Keep", 3, 0), ("New", 7, 1)]
    with system_context(reason="test read"):
        assert not DocumentLine.objects.filter(pk=drop.pk).exists()


def test_removing_a_line_other_records_use_is_a_public_refusal(db, document_schema):
    """A protected line is kept and the caller learns why, never an internal error."""

    owner = create_user("owner")
    with system_context(reason="seed"):
        doc = Document.objects.create(title="Document", note="draft")
        keep = DocumentLine.objects.create(document=doc, label="Keep", quantity=1, position=0)
        used = DocumentLine.objects.create(document=doc, label="Used", quantity=2, position=1)
        LineReceipt.objects.create(line=used)
    _grant_manager(doc, owner)

    result = execute_schema(
        document_schema,
        _SAVE,
        {"pk": doc.public_id, "patch": {"note": "confirmed"},
         "lines": [{"id": keep.public_id, "label": "Keep", "quantity": 1, "position": 0}]},
        user=owner,
    )
    assert result.errors is not None
    message = result.errors[0].message
    assert "cannot be removed: other records use them (1 line receipts)" in message
    assert used.public_id not in message
    with system_context(reason="test read"):
        doc.refresh_from_db()
        assert doc.note == "draft"
        assert DocumentLine.objects.filter(pk=used.pk).exists()


def test_save_without_lines_leaves_children_untouched(db, document_schema):
    """Omitting ``lines`` is a parent-only save; the children are left alone."""

    owner = create_user("owner")
    with system_context(reason="seed"):
        doc = Document.objects.create(title="Document", note="draft")
        DocumentLine.objects.create(document=doc, label="Line", quantity=1, position=0)
    _grant_manager(doc, owner)

    result = execute_schema(
        document_schema,
        _SAVE,
        {"pk": doc.public_id, "patch": {"note": "confirmed"}},
        user=owner,
    )
    result_data(result)
    with system_context(reason="test read"):
        doc.refresh_from_db()
        assert doc.note == "confirmed"
        assert doc.lines.count() == 1


def test_save_denies_actor_without_write_on_parent(db, document_schema):
    """An actor with no write on the parent is denied — the row is never found."""

    owner = create_user("owner")
    intruder = create_user("intruder")
    with system_context(reason="seed"):
        doc = Document.objects.create(title="Document")
        line = DocumentLine.objects.create(document=doc, label="Line", quantity=1, position=0)
    _grant_manager(doc, owner)

    result = execute_schema(
        document_schema,
        _SAVE,
        {
            "pk": doc.public_id,
            "patch": {"title": "Hijacked"},
            "lines": [{"id": line.public_id, "label": "Tampered", "quantity": 99, "position": 0}],
        },
        user=intruder,
    )
    assert result.errors is not None
    with system_context(reason="test read"):
        doc.refresh_from_db()
        line.refresh_from_db()
    assert doc.title == "Document"
    assert line.label == "Line" and line.quantity == 1


def test_save_denies_reader_without_write_even_with_empty_patch(db, document_schema):
    """A reader (read, no write) is denied a lines-only save — the write-gate hole.

    The ``reader`` grant makes ``read`` and ``write`` diverge, so the parent row
    loads (read scope passes) yet the actor lacks write. An empty patch skips the
    update resolver's write signal, so only the unconditional ``has_access`` gate
    stops the child elevation; without it a read-only actor could rewrite lines.
    """

    owner = create_user("owner")
    reader = create_user("reader")
    with system_context(reason="seed"):
        doc = Document.objects.create(title="Document")
        line = DocumentLine.objects.create(document=doc, label="Line", quantity=1, position=0)
    _grant_manager(doc, owner)
    _grant(doc, "reader", reader)

    # The reader can load the parent — proving the denial is the write gate, not
    # the read scope failing to find the row.
    with actor_context(reader):
        assert Document.objects.filter(pk=doc.pk).exists()

    result = execute_schema(
        document_schema,
        _SAVE,
        {
            "pk": doc.public_id,
            "lines": [
                {"id": line.public_id, "label": "Tampered", "quantity": 99, "position": 0},
                {"label": "Injected", "quantity": 1, "position": 1},
            ],
        },
        user=reader,
    )
    assert result.errors is not None
    with system_context(reason="test read"):
        line.refresh_from_db()
        assert line.label == "Line" and line.quantity == 1
        assert doc.lines.count() == 1


def test_save_rejects_line_ids_not_on_the_parent(db, document_schema):
    """A line id absent from the parent's stored set is rejected wholesale.

    Enforces the completeness contract server-side: a stale/foreign/truncated
    baseline (here a line belonging to another document) fails with a clear error
    instead of being silently mis-applied.
    """

    owner = create_user("owner")
    with system_context(reason="seed"):
        doc = Document.objects.create(title="Document")
        mine = DocumentLine.objects.create(document=doc, label="Mine", quantity=1, position=0)
        other_doc = Document.objects.create(title="Other")
        foreign = DocumentLine.objects.create(document=other_doc, label="Foreign", quantity=1, position=0)
    _grant_manager(doc, owner)

    result = execute_schema(
        document_schema,
        _SAVE,
        {
            "pk": doc.public_id,
            "lines": [
                {"id": mine.public_id, "label": "Mine", "quantity": 2, "position": 0},
                {"id": foreign.public_id, "label": "Hijack", "quantity": 9, "position": 1},
            ],
        },
        user=owner,
    )
    assert result.errors is not None
    with system_context(reason="test read"):
        mine.refresh_from_db()
        foreign.refresh_from_db()
    # The whole diff rolled back: the legitimate update did not apply either.
    assert mine.quantity == 1
    assert foreign.label == "Foreign"


def test_save_fetches_kept_lines_without_per_row_growth(db, document_schema):
    """The kept-child fetch is batched: its query cost does not grow per row (no N+1)."""

    owner = create_user("owner")
    table = connection.ops.quote_name(DocumentLine._meta.db_table)

    def child_selects_for(line_count: int) -> int:
        with system_context(reason="seed"):
            doc = Document.objects.create(title="Document")
            kept = [
                DocumentLine.objects.create(document=doc, label=f"L{index}", quantity=1, position=index)
                for index in range(line_count)
            ]
        _grant_manager(doc, owner)
        lines = [
            {"id": line.public_id, "label": line.label, "quantity": 2, "position": index}
            for index, line in enumerate(kept)
        ]
        with CaptureQueriesContext(connection) as captured:
            result = execute_schema(document_schema, _SAVE, {"pk": doc.public_id, "lines": lines}, user=owner)
        result_data(result)
        return sum(
            1
            for query in captured.captured_queries
            if statement_startswith(query["sql"].lstrip().upper(), "SELECT") and table in query["sql"]
        )

    # A per-row fetch (the old N+1) would make the 5-line save cost strictly more
    # child SELECTs than the 2-line save; the batched fetch keeps them equal.
    assert child_selects_for(2) == child_selects_for(5)


def test_save_locks_the_parent_row_before_diffing_lines(db, monkeypatch, document_schema):
    """The child diff runs under a parent-row lock (serializes concurrent saves).

    A true cross-delete race needs two Postgres connections; Django emits no
    row-lock SQL on SQLite. The request must name the owning parent row explicitly
    so a manager's unrelated eager joins never become lock targets.
    """

    locked_models: list[tuple[type, tuple[str, ...]]] = []
    original = models.QuerySet.select_for_update

    def spy(
        self: Any, nowait: bool = False, skip_locked: bool = False, of: tuple[str, ...] = (), no_key: bool = False,
    ) -> Any:
        locked_models.append((self.model, of))
        return original(self, nowait, skip_locked, of, no_key)

    monkeypatch.setattr(models.QuerySet, "select_for_update", spy)

    owner = create_user("owner")
    with system_context(reason="seed"):
        doc = Document.objects.create(title="Document")
        line = DocumentLine.objects.create(document=doc, label="Line", quantity=1, position=0)
    _grant_manager(doc, owner)

    result = execute_schema(
        document_schema,
        _SAVE,
        {"pk": doc.public_id, "lines": [{"id": line.public_id, "label": "Line", "quantity": 2, "position": 0}]},
        user=owner,
    )
    result_data(result)
    document_locks = [paths for model, paths in locked_models if model is Document]
    assert document_locks
    assert all(paths == ("self",) for paths in document_locks)


def test_save_decodes_line_relation_under_the_callers_actor(db, product_schema):
    """A line referencing a product the caller cannot read is rejected before elevation.

    The relation decode runs under the caller's actor (phase 1), so an invisible
    product is not resolved by the §3.4 child elevation; a visible one goes through.
    """

    owner = create_user("owner")
    with system_context(reason="seed"):
        doc = Document.objects.create(title="Document")
        visible = Product.objects.create(name="Visible")
        hidden = Product.objects.create(name="Hidden")
    _grant_manager(doc, owner)
    _grant(visible, "manager", owner)  # the caller may read `visible`, not `hidden`

    _SAVE_PROD = """
    mutation($pk: ID!, $lines: [documents_prod_lines_insert_input!]) {
      documents_prod_save(pk: $pk, lines: $lines) {
        id
        lines { id label quantity position }
      }
    }
    """

    denied = execute_schema(
        product_schema,
        _SAVE_PROD,
        {
            "pk": doc.public_id,
            "lines": [{"label": "L", "quantity": 1, "position": 0, "product": hidden.public_id}],
        },
        user=owner,
    )
    assert denied.errors is not None
    with system_context(reason="test read"):
        assert doc.lines.count() == 0

    ok = execute_schema(
        product_schema,
        _SAVE_PROD,
        {
            "pk": doc.public_id,
            "lines": [{"label": "L", "quantity": 1, "position": 0, "product": visible.public_id}],
        },
        user=owner,
    )
    result_data(ok)
    with system_context(reason="test read"):
        assert doc.lines.get().product_id == visible.pk


def test_lines_require_the_parent_update_surface():
    """Declaring lines with ``update=False`` fails fast at build, not at first save."""

    with pytest.raises(ImproperlyConfigured, match="update=False"):
        hasura_model_resource(
            DocumentType,
            model=Document,
            name="documents_readonly",
            filterable=["id", "title"],
            sortable=["title"],
            aggregatable=["id"],
            writable=["title", "note"],
            lines=_LINES,
            update=False,
            id_column="sqid",
        )


def test_lines_require_a_lines_aware_write_backend():
    """A custom write backend without ``save`` is rejected at build, not at mutation."""

    class BareBackend:
        """A WriteBackend that never learned the authored ``save`` verb."""

        def create(self, info: Any, data: dict[str, Any]) -> Any: ...
        def update(self, info: Any, pk: str, data: dict[str, Any]) -> Any: ...
        def delete(self, info: Any, pk: str) -> Any: ...

    with pytest.raises(ImproperlyConfigured, match="lines-aware"):
        hasura_model_resource(
            DocumentType,
            model=Document,
            name="documents_bare",
            filterable=["id", "title"],
            sortable=["title"],
            aggregatable=["id"],
            writable=["title", "note"],
            lines=_LINES,
            write_backend=BareBackend(),
            id_column="sqid",
        )


def test_lines_writable_relation_requires_a_public_id_decode():
    """A writable child relation with no ``public_id_fields`` fails fast at build.

    Without a declared decode the ``product`` FK would be written raw, bypassing the
    actor-scoped write owner — the caller-invisible-target escalation the two-phase
    diff closes. The build rejects it rather than shipping the hole.
    """

    unguarded = HasuraLines(
        field="lines",
        model=DocumentLine,
        node=DocumentLineType,
        writable=("label", "quantity", "position", "product"),
        # public_id_fields omits "product" — the missing decode the guard catches.
    )
    with pytest.raises(ImproperlyConfigured, match="product"):
        hasura_model_resource(
            DocumentType,
            model=Document,
            name="documents_unguarded",
            filterable=["id", "title"],
            sortable=["title"],
            aggregatable=["id"],
            writable=["title", "note"],
            lines=unguarded,
            id_column="sqid",
        )


def test_lines_writable_non_column_fails_the_build():
    """A declared line field the parent cannot write (no concrete column) fails at build, not at first write."""

    computed = HasuraLines(
        field="lines",
        model=DocumentLine,
        node=DocumentLineType,
        writable=("label", "quantity", "position", "sqid"),
    )
    with pytest.raises(ImproperlyConfigured, match="DocumentLine.sqid is not a writable line column"):
        hasura_model_resource(
            DocumentType,
            model=Document,
            name="documents_computed",
            filterable=["id", "title"],
            sortable=["title"],
            aggregatable=["id"],
            writable=["title", "note"],
            lines=computed,
            id_column="sqid",
        )


def test_lines_resource_metadata_is_emitted(document_schema):
    """The resource advertises the editable-lines contract + the save root."""

    (resource,) = [m for m in document_schema.angee_resources if m.model_label == "linesdemo.Document"]
    assert "save" in resource.capabilities
    assert resource.roots.save_name == "documents_save"
    assert resource.lines is not None
    assert resource.lines.field == "lines"
    assert resource.lines.model_label == "linesdemo.DocumentLine"
    assert resource.lines.position_field == "position"
    assert resource.lines.defaults == {"quantity": "1"}
    line_field_names = {field.name for field in resource.lines.fields}
    assert {"label", "quantity", "position"} <= line_field_names
    # The parent create fields must not leak the nested lines envelope.
    assert "lines" not in resource.create_fields


_INSERT_RICH = """
mutation($object: documents_rich_insert_input!) {
  insert_documents_rich_one(object: $object) {
    id
    lines { id label kind tags }
  }
}
"""

_SAVE_RICH = """
mutation($pk: ID!, $lines: [documents_rich_lines_insert_input!]) {
  documents_rich_save(pk: $pk, lines: $lines) {
    id
    lines { id label kind tags }
  }
}
"""


def test_rich_lines_metadata_projects_enum_and_m2m_child_fields(rich_schema):
    """The lines contract carries an enum child's values and an M2M's relation target (F-b).

    The reconstruction routes through the child node surface, so a choices column
    projects its wire enum values and an M2M projects a ``kind="list"`` relation
    target — instead of the old model reconstruction raising on either.
    """

    (resource,) = [m for m in rich_schema.angee_resources if m.model_label == "linesdemo.Document"]
    assert resource.lines is not None
    by_name = {field.name: field for field in resource.lines.fields}
    kind = by_name["kind"]
    assert kind.kind == "enum"
    assert {value.value for value in kind.values} == {"GOODS", "SERVICE"}
    tags = by_name["tags"]
    assert tags.kind == "list"
    assert tags.relation_model_label == "linesdemo.Tag"


def test_rich_nested_insert_persists_enum_and_m2m(db, rich_schema):
    """A nested insert writes the enum child (lowercase model value) and its M2M tags."""

    actor = create_platform_admin("author")
    with system_context(reason="seed"):
        red = Tag.objects.create(name="Red")
        blue = Tag.objects.create(name="Blue")
    result = execute_schema(
        rich_schema,
        _INSERT_RICH,
        {
            "object": {
                "title": "Draft document",
                "lines": {
                    "data": [
                        {
                            "label": "Widget",
                            "quantity": 2,
                            "position": 0,
                            "kind": "service",
                            "tags": [red.public_id, blue.public_id],
                        }
                    ]
                },
            }
        },
        user=actor,
    )
    data = result_data(result)
    (line,) = data["insert_documents_rich_one"]["lines"]
    # The wire reads the UPPERCASE enum member and the M2M as public sqids.
    assert line["kind"] == "SERVICE"
    assert set(line["tags"]) == {red.public_id, blue.public_id}
    with system_context(reason="test read"):
        row = DocumentLine.objects.get(label="Widget")
        # Stored as the lowercase model value.
        assert row.kind == "service"
        assert set(row.tags.values_list("name", flat=True)) == {"Red", "Blue"}


def test_rich_save_round_trips_enum_and_m2m_diff(db, rich_schema):
    """``_save`` diff-applies an enum change (lowercase) and an M2M set (sqids) atomically."""

    owner = create_user("owner")
    with system_context(reason="seed"):
        doc = Document.objects.create(title="Document")
        red = Tag.objects.create(name="Red")
        blue = Tag.objects.create(name="Blue")
        green = Tag.objects.create(name="Green")
        line = DocumentLine.objects.create(
            document=doc, label="Line", quantity=1, position=0, kind=DocumentLine.Kind.GOODS
        )
        line.tags.set([red])
    _grant_manager(doc, owner)

    result = execute_schema(
        rich_schema,
        _SAVE_RICH,
        {
            "pk": doc.public_id,
            "lines": [
                {
                    "id": line.public_id,
                    "label": "Line",
                    "quantity": 1,
                    "position": 0,
                    "kind": "service",
                    "tags": [blue.public_id, green.public_id],
                }
            ],
        },
        user=owner,
    )
    data = result_data(result)
    (saved,) = data["documents_rich_save"]["lines"]
    assert saved["kind"] == "SERVICE"
    assert set(saved["tags"]) == {blue.public_id, green.public_id}
    with system_context(reason="test read"):
        line.refresh_from_db()
        # The enum stored its lowercase model value; the M2M swapped red → blue+green.
        assert line.kind == "service"
        assert set(line.tags.values_list("name", flat=True)) == {"Blue", "Green"}


@strawberry_django.type(PinnedLine)
class PinnedLineType(AngeeNode):
    """GraphQL projection of a row-locked document part, with its lock."""

    label: auto
    quantity: auto
    position: auto

    @strawberry_django.field(only=["pinned"])
    def locked_fields(self) -> list[str]:
        return list(self.locked_fields())


@strawberry_django.type(Document, name="PinnedDocumentType")
class PinnedDocumentType(AngeeNode):
    """GraphQL projection of a document with its ordered, row-locked parts."""

    title: auto

    @strawberry_django.field
    def pinned_lines(self) -> list[PinnedLineType]:
        return list(self.pinned_lines.order_by("position", "pk"))


_PINNED_LINES = HasuraLines(
    field="pinned_lines",
    model=PinnedLine,
    node=PinnedLineType,
    writable=("label", "quantity", "position"),
)

@pytest.fixture
def pinned_schema() -> strawberry.Schema:
    pinned = hasura_model_resource(
        PinnedDocumentType,
        model=Document,
        name="pinned_documents",
        filterable=["id", "title"],
        sortable=["title"],
        aggregatable=["id"],
        writable=["title"],
        lines=_PINNED_LINES,
        id_column="sqid",
    )
    return _resource_schema(pinned, (PinnedDocumentType, PinnedLineType))

_SAVE_PINNED = """
mutation($pk: ID!, $lines: [pinned_documents_pinned_lines_insert_input!]) {
  pinned_documents_save(pk: $pk, lines: $lines) {
    id
    pinned_lines { id label quantity position locked_fields }
  }
}
"""


def _pinned_document(owner: Any) -> tuple[Document, PinnedLine, PinnedLine]:
    """Seed a document with one system (pinned) part and one ordinary part."""

    with system_context(reason="seed"):
        doc = Document.objects.create(title="Document")
        pinned = PinnedLine.objects.create(document=doc, label="Base", quantity=1, position=0, pinned=True)
        free = PinnedLine.objects.create(document=doc, label="Extra", quantity=1, position=1)
    _grant_manager(doc, owner)
    return doc, pinned, free


def _pinned_rows(doc: Document) -> list[tuple[str, int, int, bool]]:
    with system_context(reason="test read"):
        return list(doc.pinned_lines.order_by("position", "pk").values_list("label", "quantity", "position", "pinned"))


def test_lines_save_edits_unlocked_cells_of_a_locked_row(db, pinned_schema):
    """A locked row keeps its locked cell but its other cells and its order stay editable."""

    owner = create_user("owner")
    doc, pinned, free = _pinned_document(owner)
    data = result_data(execute_schema(
        pinned_schema,
        _SAVE_PINNED,
        {
            "pk": doc.public_id,
            "lines": [
                {"id": free.public_id, "label": "Extra", "quantity": 1, "position": 0},
                {"id": pinned.public_id, "label": "Base", "quantity": 5, "position": 1},
            ],
        },
        user=owner,
    ))
    assert [row["locked_fields"] for row in data["pinned_documents_save"]["pinned_lines"]] == [[], ["label"]]
    assert _pinned_rows(doc) == [("Extra", 1, 0, False), ("Base", 5, 1, True)]


@pytest.mark.parametrize(
    ("lines", "message"),
    [
        # Changing a locked cell of a system row.
        (lambda pinned, free: [
            {"id": pinned.public_id, "label": "Renamed", "quantity": 1, "position": 0},
            {"id": free.public_id, "label": "Extra", "quantity": 1, "position": 1},
        ], "cannot change"),
        # Removing a system row by omission.
        (lambda pinned, free: [
            {"id": free.public_id, "label": "Extra", "quantity": 1, "position": 0},
        ], "cannot be deleted"),
    ],
    ids=["change-locked-cell", "remove-locked-row"],
)
def test_lines_save_refuses_to_bypass_a_row_lock(db, lines, message, pinned_schema):
    """The parent-authorized elevation never lets a line alter or remove a system row."""

    owner = create_user("owner")
    doc, pinned, free = _pinned_document(owner)
    before = _pinned_rows(doc)
    variables = {"pk": doc.public_id, "lines": lines(pinned, free)}
    result = execute_schema(pinned_schema, _SAVE_PINNED, variables, user=owner)
    assert result.errors is not None
    assert message in result.errors[0].message
    assert _pinned_rows(doc) == before


def test_lines_cannot_create_a_system_row(db, pinned_schema):
    """A new line is a user write, so it can never become a system row."""

    owner = create_user("owner")
    with system_context(reason="seed"):
        doc = Document.objects.create(title="Document")
    _grant_manager(doc, owner)
    candidate = PinnedLine(document=doc, label="Forged", pinned=True)
    with pytest.raises(ValidationError, match="system-provisioned"):
        candidate.validate_row_lock(None)
    # ``pinned`` is not a writable line column, so the wire cannot even ask for it.
    result = execute_schema(
        pinned_schema,
        _SAVE_PINNED,
        {"pk": doc.public_id, "lines": [{"label": "Forged", "quantity": 1, "position": 0, "pinned": True}]},
        user=owner,
    )
    assert result.errors is not None
    assert _pinned_rows(doc) == []


def test_system_writers_keep_owning_locked_rows(db):
    """Outside lines the model guard still distinguishes users from system writers."""

    owner = create_user("owner")
    doc, pinned, _free = _pinned_document(owner)
    with actor_context(owner):
        row = PinnedLine._base_manager.get(pk=pinned.pk)
        row.label = "Renamed"
        with pytest.raises(ValidationError, match="cannot change"):
            row.save()
        with pytest.raises(ValidationError, match="cannot be deleted"):
            PinnedLine._base_manager.get(pk=pinned.pk).delete()
    with system_context(reason="provision"):
        row = PinnedLine._base_manager.get(pk=pinned.pk)
        row.label = "Reprovisioned"
        row.save()
    assert _pinned_rows(doc)[0][0] == "Reprovisioned"


def test_row_locked_lines_advertise_their_lock_field(document_schema, pinned_schema):
    """The lines contract names the node's lock projection for the composer."""

    (resource,) = [m for m in pinned_schema.angee_resources if m.model_label == "linesdemo.Document"]
    assert resource.lines is not None
    assert resource.lines.lock_field == "locked_fields"
    assert "locked_fields" not in {field.name for field in resource.lines.fields}
    (plain,) = [m for m in document_schema.angee_resources if m.model_label == "linesdemo.Document"]
    assert plain.lines is not None and plain.lines.lock_field is None


def test_row_locked_lines_require_the_node_lock_projection():
    """A row-locked child whose node omits ``locked_fields`` fails at schema build."""

    @strawberry_django.type(PinnedLine, name="UnlockedPinnedLineType")
    class UnlockedPinnedLineType(AngeeNode):
        label: auto
        quantity: auto
        position: auto

    resource = hasura_model_resource(
        PinnedDocumentType,
        model=Document,
        name="unlocked_documents",
        filterable=["id", "title"],
        sortable=["title"],
        aggregatable=["id"],
        writable=["title"],
        lines=HasuraLines(
            field="pinned_lines",
            model=PinnedLine,
            node=UnlockedPinnedLineType,
            writable=("label", "quantity", "position"),
        ),
        id_column="sqid",
    )
    with pytest.raises(ImproperlyConfigured, match="locked_fields"):
        GraphQLSchemas([
            SchemaAddon({"public": {
                "query": [resource.query],
                "mutation": [resource.mutation],
                "types": [PinnedDocumentType, UnlockedPinnedLineType, *resource.types],
            }})
        ]).build("public")


@pytest.mark.parametrize("operation", ["update", "save"])
def test_writes_delegate_prepared_values_and_reload_after_owner_lock(db, monkeypatch, operation):
    """Owner locks see pending scope; unrelated data committed while waiting survives."""
    owner = create_user("prepared-lock-owner")
    with system_context(reason="seed prepared lock target"):
        doc = Document.objects.create(title="Before", note="Before wait")
    _grant_manager(doc, owner)
    original = Document.lock_subject
    observed = []

    def lock(instance, members=None):
        observed.append(instance.title)
        locked = original(instance, members)
        with system_context(reason="simulate current data after owner wait"):
            Document.objects.filter(pk=instance.pk).update(note="Current after wait")
        return locked

    monkeypatch.setattr(Document, "lock_subject", lock)
    backend = AngeeHasuraWriteBackend(Document, lines=_LINES)
    with actor_context(owner):
        if operation == "update":
            backend.update(None, doc.public_id, {"title": "After"})
        else:
            backend.save(None, doc.public_id, {"title": "After"}, None)
    doc.refresh_from_db()
    assert observed == ["After"]
    assert (doc.title, doc.note) == ("After", "Current after wait")


def test_owner_lock_does_not_bypass_narrowed_write_surface(db, monkeypatch):
    owner = create_user("scoped-lock-owner")
    with system_context(reason="seed scoped lock target"):
        doc = Document.objects.create(title="In scope")
    _grant_manager(doc, owner)
    original = Document.lock_subject

    def lock(instance, members=None):
        locked = original(instance, members)
        with system_context(reason="simulate scope change while waiting"):
            Document.objects.filter(pk=instance.pk).update(title="Outside scope")
        return locked

    class ScopedBackend(AngeeHasuraWriteBackend):
        def write_target_queryset(self):
            return super().write_target_queryset().filter(title="In scope")

    monkeypatch.setattr(Document, "lock_subject", lock)
    with actor_context(owner), pytest.raises(ValidationError):
        ScopedBackend(Document).update(None, doc.public_id, {"note": "Must not write"})
    doc.refresh_from_db()
    assert doc.note == ""


def test_owner_lock_rechecks_write_permission_for_lines_only_save(db, monkeypatch, document_schema):
    owner = create_user("revoked-lock-owner")
    with system_context(reason="seed revoked lock target"):
        doc = Document.objects.create(title="Document")
    _grant_manager(doc, owner)
    original_lock = Document.lock_subject
    original_access = Document.has_access
    waited = False

    def lock(instance, members=None):
        nonlocal waited
        locked = original_lock(instance, members)
        waited = True
        return locked

    def access(instance, action, *args, **kwargs):
        return False if waited and action == "write" else original_access(instance, action, *args, **kwargs)

    monkeypatch.setattr(Document, "lock_subject", lock)
    monkeypatch.setattr(Document, "has_access", access)
    result = execute_schema(document_schema, _SAVE, {"pk": doc.public_id, "lines": [
        {"label": "Must not create", "quantity": 1, "position": 0},
    ]}, user=owner)
    assert result.errors and waited
    assert not DocumentLine.system_queryset().filter(document=doc).exists()


# The measured cost of one admitted document insert with one product line. Decoding
# the product (and the document's ids) a second time added five statements, each
# a repeat; a keyed insert also reads, first, whether its key holds an earlier
# creation. A lower measure lowers these, a higher one is a regression.
STATEMENTS_KEYLESS, REPEATED_KEYLESS = 54, 12
STATEMENTS_KEYED, REPEATED_KEYED = 84, 17

_INSERT_WITH_PRODUCT_LINE = """
mutation($product: ID!, $key: String) {
  insert_documents_prod_one(
    object: {title: "With a line", lines: {data: [{label: "L", quantity: 1, position: 0, product: $product}]}},
    idempotency_key: $key
  ) { id }
}
"""


def test_insert_decides_the_document_before_its_lines(db: None, product_schema: strawberry.Schema) -> None:
    """A refused caller gets the document's refusal before a line's product is resolved.

    Only an anonymous caller may not create a document, and an anonymous key is
    refused ahead of the backend; a keyed insert's claim waits for the same
    decision (``test_a_defaulting_insert_is_decided_before_its_key_is_claimed``).
    """

    with system_context(reason="seed"):
        hidden = Product.objects.create(name="Hidden")

    result = execute_schema(product_schema, _INSERT_WITH_PRODUCT_LINE, {"product": hidden.public_id, "key": None})

    assert result.errors is not None
    assert isinstance(result.errors[0].original_error, PermissionDenied), result.errors[0].original_error
    with system_context(reason="test read"):
        assert not Document.objects.exists()


@pytest.mark.parametrize(
    ("key", "statements", "repeated"),
    ((None, STATEMENTS_KEYLESS, REPEATED_KEYLESS), ("admitted-request", STATEMENTS_KEYED, REPEATED_KEYED)),
    ids=("keyless", "keyed"),
)
def test_insert_decodes_each_public_id_once(
    db: None, key: str | None, statements: int, repeated: int, product_schema: strawberry.Schema,
) -> None:
    """An admitted insert resolves its line's product once, with or without an idempotency key."""

    author = create_platform_admin("decode-once-author")
    with system_context(reason="seed"):
        product = Product.objects.create(name="Visible")
    _grant(product, "manager", author)

    # Measured after one warm execution, as document budgets are (docs/checks.md).
    warm = None if key is None else f"warm-{key}"
    result_data(execute_schema(
        product_schema, _INSERT_WITH_PRODUCT_LINE, {"product": product.public_id, "key": warm}, user=author,
    ))

    read = measure_graphql_document(
        product_schema, _INSERT_WITH_PRODUCT_LINE, {"product": product.public_id, "key": key}, actor=author,
    )

    read.assert_ceiling(statements=statements, repeated=repeated)
    with system_context(reason="test read"):
        created = Document.objects.get(sqid=read.data["insert_documents_prod_one"]["id"])
        assert created.lines.get().product_id == product.pk


@pytest.mark.django_db(transaction=True)
@override_settings(ANGEE_TEST_IMPLS={"typed": "angee.base.testing.implementations.TypedImplementation"})
@isolate_apps()
def test_a_lines_save_naming_a_create_only_selector_asks_the_choices_admission() -> None:
    """The lines save patches its parent as the update does, so a patch naming a create-only selector asks the
    same admission first (``require_selectors_admitted``): the actor it refuses changes nothing, in its words;
    the one it admits repairs a retired key.

    No shipped resource declares lines over a model with a create-only selector, so the gate is pinned on the
    write backend's ``save``, which the ``<res>_save`` root calls with its decoded patch.
    """

    class SelectorDocument(SqidMixin, ImplDefaultsMixin):
        sqid_prefix = "sdc_"
        adapter = ImplClassField(_BaseImpl, create_only=True)
        config = models.JSONField(default=dict)

        class Meta:
            app_label = "tests"

    class SelectorDocumentLine(models.Model):
        document = models.ForeignKey(SelectorDocument, on_delete=models.CASCADE, related_name="lines")
        position = models.PositiveIntegerField(default=0)

        class Meta:
            app_label = "tests"

    backend = AngeeHasuraWriteBackend(SelectorDocument, lines=HasuraLines(field="lines", model=SelectorDocumentLine))

    def request(user: Any) -> Any:
        return SimpleNamespace(context=SimpleNamespace(request=graphql_request(user)))

    with model_tables((SelectorDocument, SelectorDocumentLine)):
        row = SelectorDocument.objects.create(adapter="typed", config={"retries": 1})
        store_column(SelectorDocument, row.pk, "adapter", "retired")

        with pytest.raises(PermissionDenied, match=IMPL_CHOICES_REFUSED):
            backend.save(request(create_user("lines-selector-refused")), row.sqid, {"adapter": "typed"}, None)
        assert SelectorDocument.objects.filter(pk=row.pk).values_list("adapter", flat=True).get() == "retired"

        backend.save(request(create_platform_admin("lines-selector-admitted")), row.sqid, {"adapter": "typed"}, None)
        repaired = SelectorDocument.objects.get(pk=row.pk)
        assert (repaired.adapter, repaired.config) == ("typed", {"endpoint": "https://example.test", "retries": 1})
