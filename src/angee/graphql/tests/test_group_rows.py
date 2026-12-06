"""A groups page carries every group's first page of rows from one windowed read."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest
import strawberry_django
from django.db import connection, models
from django.test.utils import CaptureQueriesContext
from rebac import RelationshipTuple, system_context, to_object_ref, write_relationships
from strawberry import auto

from angee.base.fields.state import StateField
from angee.base.models.base import AngeeDataModel
from angee.base.pagination import MAX_PAGE_SIZE
from angee.base.testing.tables import model_tables
from angee.graphql.data.hasura import _bucket_value, hasura_model_resource
from angee.graphql.node import AngeeNode
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.graphql.tests.test_aggregates import (
    HasuraJsonResourceThing,
    HasuraResourceThing,
    ResourceChild,
    ResourceParent,
)
from angee.graphql.tests.test_grouping_relation_permissions import GroupParent, relation_grouping_case  # noqa: F401


class DatedGroupThing(AngeeDataModel):
    """A row grouped by a date extraction, whose groups carry rows by their range drill."""

    sqid_prefix = "dgt_"

    name = models.CharField(max_length=32)
    happened_at = models.DateTimeField()

    class Meta:
        """Django model options for the test model."""

        app_label = "tests"

class DayGroupThing(AngeeDataModel):
    """A row grouped by a date-only column, whose week groups carry rows by their range drill."""

    sqid_prefix = "dyg_"

    name = models.CharField(max_length=32)
    happened_on = models.DateField()

    class Meta:
        """Django model options for the test model."""

        app_label = "tests"


class StatusGroupThing(AngeeDataModel):
    """A row with an enum column beside plain and relation axes, whose groups carry rows."""

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        CLOSED = "closed", "Closed"

    sqid_prefix = "sgt_"

    name = models.CharField(max_length=32)
    status = StateField(choices_enum=Status, default=Status.OPEN)
    parent = models.ForeignKey(ResourceParent, null=True, on_delete=models.CASCADE, related_name="+")

    class Meta:
        """Django model options for the test model."""

        app_label = "tests"


CHILD_GROUPS = """
query ChildGroups($where: group_children_bool_exp, $limit: Int!) {
  group_children_groups(
    group_by: [{field: PARENT}, {field: PARENT__NAME}]
    where: $where
    order_by: [{field: "parent__name"}]
  ) {
    key { parent_id parent__name }
    aggregate { count }
    rows(limit: $limit, order_by: [{name: desc}]) { name }
  }
}
"""


def _schema(resource: Any, node: type) -> Any:
    return GraphQLSchemas(
        [SchemaAddon({"public": {"query": [resource.query], "types": [node, *resource.types]}})],
    ).build("public")


def _child_schema() -> Any:
    @strawberry_django.type(ResourceChild)
    class GroupChildType(AngeeNode):
        name: auto

    resource = hasura_model_resource(
        GroupChildType,
        model=ResourceChild,
        name="group_children",
        filterable=["id", "name", "parent"],
        sortable=["name"],
        aggregatable=["id"],
        groupable=["parent"],
        get_queryset=lambda info: ResourceChild.objects.all(),
        insert=False,
        update=False,
        delete=False,
    )
    return _schema(resource, GroupChildType)


def _rows_by_parent(data: dict[str, Any]) -> dict[str, list[str]]:
    return {
        group["key"]["parent__name"]: [row["name"] for row in group["rows"]]
        for group in data["group_children_groups"]
    }


@pytest.mark.django_db(transaction=True)
def test_groups_carry_each_groups_first_page_from_one_read() -> None:
    schema = _child_schema()
    with model_tables((ResourceParent, ResourceChild)):
        with system_context(reason="test.group_rows.seed"):
            alpha, beta = (ResourceParent.objects.create(name=name) for name in ("alpha", "beta"))
            for name in ("a1", "a2", "a3"):
                ResourceChild.objects.create(name=name, parent=alpha)
            ResourceChild.objects.create(name="b1", parent=beta)

        with system_context(reason="test.group_rows.read"):
            data = result_data(execute_schema(schema, CHILD_GROUPS, {"limit": 2}))
            assert _rows_by_parent(data) == {"alpha": ["a3", "a2"], "beta": ["b1"]}
            assert [group["aggregate"]["count"] for group in data["group_children_groups"]] == [3, 1]

            # The rows read is one statement whatever the number of groups.
            with CaptureQueriesContext(connection) as one_group:
                execute_schema(schema, CHILD_GROUPS, {"limit": 2, "where": {"name": {"_neq": "b1"}}})
            with CaptureQueriesContext(connection) as two_groups:
                execute_schema(schema, CHILD_GROUPS, {"limit": 2})
            assert len(two_groups) == len(one_group)


@pytest.mark.django_db(transaction=True)
def test_group_rows_follow_the_where_and_respect_the_declared_limit() -> None:
    schema = _child_schema()
    with model_tables((ResourceParent, ResourceChild)):
        with system_context(reason="test.group_rows.seed"):
            alpha = ResourceParent.objects.create(name="alpha")
            for name in ("a1", "a2", "a3"):
                ResourceChild.objects.create(name=name, parent=alpha)

        with system_context(reason="test.group_rows.read"):
            data = result_data(execute_schema(schema, CHILD_GROUPS, {"limit": 5, "where": {"name": {"_neq": "a3"}}}))
            assert _rows_by_parent(data) == {"alpha": ["a2", "a1"]}
            for limit in (0, MAX_PAGE_SIZE + 1):
                result = execute_schema(schema, CHILD_GROUPS, {"limit": limit})
                assert result.errors is not None
                assert f"Page size must be between 1 and {MAX_PAGE_SIZE}" in str(result.errors[0])
                assert result.errors[0].extensions == {"code": "BAD_USER_INPUT"}


@pytest.mark.django_db(transaction=True)
def test_json_path_groups_carry_rows_including_the_missing_key_bucket() -> None:
    @strawberry_django.type(HasuraJsonResourceThing)
    class GroupJsonThingType(AngeeNode):
        name: auto

    resource = hasura_model_resource(
        GroupJsonThingType,
        model=HasuraJsonResourceThing,
        name="group_json_things",
        filterable=["id", "name", "metadata"],
        sortable=["name"],
        aggregatable=["id"],
        groupable=["metadata.mailbox"],
        json_paths={"metadata.mailbox": "str"},
        get_queryset=lambda info: HasuraJsonResourceThing.objects.all(),
        insert=False,
        update=False,
        delete=False,
    )
    schema = _schema(resource, GroupJsonThingType)
    with model_tables((HasuraJsonResourceThing,)):
        with system_context(reason="test.group_rows.json.seed"):
            HasuraJsonResourceThing.objects.create(name="one", metadata={"mailbox": "INBOX"})
            HasuraJsonResourceThing.objects.create(name="two", metadata={"mailbox": "Sent"})
            HasuraJsonResourceThing.objects.create(name="three", metadata={"mailbox": "INBOX"})
            HasuraJsonResourceThing.objects.create(name="four", metadata={})

        with system_context(reason="test.group_rows.json.read"):
            data = result_data(execute_schema(schema, """
                query {
                  group_json_things_groups(group_by: [{field: METADATA__MAILBOX}]) {
                    key { metadata__mailbox }
                    rows(limit: 5, order_by: [{name: asc}]) { name }
                  }
                }
            """))
    assert {
        group["key"]["metadata__mailbox"]: [row["name"] for row in group["rows"]]
        for group in data["group_json_things_groups"]
    } == {"INBOX": ["one", "three"], "Sent": ["two"], None: ["four"]}


@pytest.mark.django_db(transaction=True)
def test_group_rows_without_an_order_follow_the_models_meta_ordering() -> None:
    @strawberry_django.type(HasuraResourceThing)
    class GroupOrderedThingType(AngeeNode):
        word_count: auto

    resource = hasura_model_resource(
        GroupOrderedThingType,
        model=HasuraResourceThing,
        name="group_ordered_things",
        filterable=["id", "name"],
        sortable=["name"],
        aggregatable=["id"],
        groupable=["name"],
        get_queryset=lambda info: HasuraResourceThing.objects.all(),
        insert=False,
        update=False,
        delete=False,
    )
    schema = _schema(resource, GroupOrderedThingType)
    with model_tables((HasuraResourceThing,)):
        with system_context(reason="test.group_rows.ordered.seed"):
            for name, word_count in (("alpha", 1), ("alpha", 3), ("alpha", 2), ("beta", 5)):
                HasuraResourceThing.objects.create(name=name, word_count=word_count)

        with system_context(reason="test.group_rows.ordered.read"):
            data = result_data(execute_schema(schema, """
                query {
                  group_ordered_things_groups(group_by: [{field: NAME}]) {
                    key { name }
                    rows(limit: 2) { word_count }
                  }
                }
            """))
    # ``Meta.ordering`` is ``-word_count``: the carried page is the list root's, not insertion order.
    assert {
        group["key"]["name"]: [row["word_count"] for row in group["rows"]]
        for group in data["group_ordered_things_groups"]
    } == {"alpha": [3, 2], "beta": [5]}


@pytest.mark.django_db(transaction=True)
def test_a_groups_page_wider_than_the_page_bound_carries_no_rows() -> None:
    schema = _child_schema()
    with model_tables((ResourceParent, ResourceChild)):
        with system_context(reason="test.group_rows.wide.seed"):
            for index in range(MAX_PAGE_SIZE + 1):
                ResourceChild.objects.create(name=f"c{index}", parent=ResourceParent.objects.create(name=f"p{index}"))

        with system_context(reason="test.group_rows.wide.read"):
            counted = result_data(execute_schema(schema, """
                query { group_children_groups(group_by: [{field: PARENT}]) { aggregate { count } } }
            """))
            carried = execute_schema(schema, """
                query { group_children_groups(group_by: [{field: PARENT}]) { rows(limit: 1) { name } } }
            """)
    # Only a groups page that selects rows is bounded; the refusal comes before its rows statement.
    assert len(counted["group_children_groups"]) == MAX_PAGE_SIZE + 1
    assert carried.errors is not None
    assert f"Group rows carry at most {MAX_PAGE_SIZE} groups" in str(carried.errors[0])


def test_a_readers_group_rows_omit_hidden_rows_and_keep_reference_identities(
    relation_grouping_case: Any,  # noqa: F811 -- imported shared fixture
) -> None:
    case = relation_grouping_case
    with system_context(reason="test.group_rows.reader.seed"):
        hidden = GroupParent.objects.create(kind="target", target=case.alpha)
    write_relationships([RelationshipTuple(to_object_ref(hidden), "reader", case.bob)])
    data = result_data(execute_schema(case.schema, """
        query {
          group_parents_groups(group_by: [{field: TARGET}], where: {kind: {_eq: "target"}}) {
            key { target_id }
            rows(limit: 5, order_by: [{id: asc}]) { id }
          }
        }
    """, user=case.alice))
    rows = {group["key"]["target_id"]: [row["id"] for row in group["rows"]] for group in data["group_parents_groups"]}
    parents = [str(parent.sqid) for parent in case.parents]
    assert rows == {
        str(case.alpha.sqid): parents[0:2],
        str(case.duplicate_one.sqid): [parents[3]],
        str(case.duplicate_two.sqid): [parents[4]],
        # Beta's identity is known from the readable source, but no target row is revealed.
        str(case.beta.sqid): [parents[2]],
        None: [parents[5]],
    }
    assert str(hidden.sqid) not in {row for page in rows.values() for row in page}


@pytest.mark.django_db(transaction=True)
def test_date_extraction_groups_carry_rows_by_their_range_drill() -> None:
    @strawberry_django.type(DatedGroupThing)
    class DatedGroupThingType(AngeeNode):
        name: auto

    resource = hasura_model_resource(
        DatedGroupThingType,
        model=DatedGroupThing,
        name="dated_group_things",
        filterable=["id", "name", "happened_at"],
        sortable=["name"],
        aggregatable=["id"],
        groupable=["happened_at"],
        get_queryset=lambda info: DatedGroupThing.objects.all(),
        insert=False,
        update=False,
        delete=False,
    )
    schema = _schema(resource, DatedGroupThingType)
    with model_tables((DatedGroupThing,)):
        with system_context(reason="test.group_rows.range.seed"):
            for name, day in (("b", 1), ("a", 1), ("c", 2)):
                DatedGroupThing.objects.create(name=name, happened_at=datetime(2026, 3, day, 12, tzinfo=UTC))

        with system_context(reason="test.group_rows.range.read"):
            data = result_data(execute_schema(schema, """
                query {
                  dated_group_things_groups(group_by: [{field: HAPPENED_AT, granularity: DAY}]) {
                    key { happened_at_day_range { from to } }
                    rows(limit: 5, order_by: [{name: asc}]) { name }
                  }
                }
            """))
    assert sorted([row["name"] for row in group["rows"]] for group in data["dated_group_things_groups"]) == [
        ["a", "b"], ["c"],
    ]


@pytest.mark.django_db(transaction=True)
def test_date_only_week_groups_carry_rows_by_their_range_drill() -> None:
    """A DateField's week span arrives as dates; the drill compares it without converting."""

    @strawberry_django.type(DayGroupThing)
    class DayGroupThingType(AngeeNode):
        name: auto

    resource = hasura_model_resource(
        DayGroupThingType,
        model=DayGroupThing,
        name="day_group_things",
        filterable=["id", "name", "happened_on"],
        sortable=["name"],
        aggregatable=["id"],
        groupable=["happened_on"],
        get_queryset=lambda info: DayGroupThing.objects.all(),
        insert=False,
        update=False,
        delete=False,
    )
    schema = _schema(resource, DayGroupThingType)
    with model_tables((DayGroupThing,)):
        with system_context(reason="test.group_rows.date_week.seed"):
            for name, day in (("b", 2), ("a", 3), ("c", 10)):
                DayGroupThing.objects.create(name=name, happened_on=date(2026, 3, day))

        with system_context(reason="test.group_rows.date_week.read"):
            data = result_data(execute_schema(schema, """
                query {
                  day_group_things_groups(group_by: [{field: HAPPENED_ON, granularity: WEEK}]) {
                    key { happened_on_week_range { from to } }
                    rows(limit: 5, order_by: [{name: asc}]) { name }
                  }
                }
            """))
    assert sorted([row["name"] for row in group["rows"]] for group in data["day_group_things_groups"]) == [
        ["a", "b"], ["c"],
    ]


@pytest.mark.django_db(transaction=True)
def test_group_rows_over_two_axes_are_refused_before_any_rows_statement() -> None:
    """Two axes' drills would read their buckets' cross product; the request reads no rows at all."""

    @strawberry_django.type(ResourceChild)
    class TwoAxisChildType(AngeeNode):
        name: auto

    resource = hasura_model_resource(
        TwoAxisChildType,
        model=ResourceChild,
        name="two_axis_children",
        filterable=["id", "name", "parent"],
        sortable=["name"],
        aggregatable=["id"],
        groupable=["parent", "name"],
        get_queryset=lambda info: ResourceChild.objects.all(),
        insert=False,
        update=False,
        delete=False,
    )
    schema = _schema(resource, TwoAxisChildType)
    groups = "query { two_axis_children_groups(group_by: [{field: PARENT}, {field: NAME}]) { aggregate { count } %s } }"
    with model_tables((ResourceParent, ResourceChild)):
        with system_context(reason="test.group_rows.two_axes.seed"):
            for parent in ("alpha", "beta"):
                owner = ResourceParent.objects.create(name=parent)
                for name in ("x", "y"):
                    ResourceChild.objects.create(name=name, parent=owner)

        with system_context(reason="test.group_rows.two_axes.read"):
            with CaptureQueriesContext(connection) as counted:
                assert len(result_data(execute_schema(schema, groups % ""))["two_axis_children_groups"]) == 4
            with CaptureQueriesContext(connection) as carried:
                refused = execute_schema(schema, groups % "rows(limit: 1) { name }")
    assert refused.errors is not None
    assert refused.errors[0].extensions == {"code": "BAD_USER_INPUT"}
    assert "Group rows carry one group axis" in refused.errors[0].message
    # The refusal comes before the rows statement: no more statements than the groups read.
    assert len(carried) <= len(counted)
    assert not any("ROW_NUMBER" in query["sql"].upper() for query in carried)


def test_a_boolean_bucket_is_never_the_number_it_hashes_as() -> None:
    """JSON ``true`` and ``1`` are separate groups, as are ``false`` and ``0``."""

    assert len({_bucket_value(True), _bucket_value(1), _bucket_value(False), _bucket_value(0)}) == 4
    assert _bucket_value(1) == _bucket_value(1) and _bucket_value(True) == _bucket_value(True)
    assert _bucket_value({"b": 1, "a": 2}) == _bucket_value({"a": 2, "b": 1})


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("group_by", "key", "expected"),
    [
        # The enum drill: its partition key is the very column the rows also select.
        ("[{field: STATUS}]", "status", {"OPEN": [("a1", "OPEN"), ("b1", "OPEN")], "CLOSED": [("a2", "CLOSED")]}),
        # A plain drill beside the enum column the rows select.
        ("[{field: NAME}]", "name", {"a1": [("a1", "OPEN")], "a2": [("a2", "CLOSED")], "b1": [("b1", "OPEN")]}),
        # A relation drill with its riding label.
        (
            "[{field: PARENT}, {field: PARENT__NAME}]", "parent__name",
            {"alpha": [("a1", "OPEN"), ("a2", "CLOSED")], "beta": [("b1", "OPEN")]},
        ),
    ],
)
@pytest.mark.parametrize("ordering", ["name", "parent__name"])
def test_group_rows_read_every_column_through_its_own_field(
    group_by: str, key: str, expected: Any, ordering: str,
) -> None:
    """A partition key equal to a selected column never shifts the row's values onto another field's converter."""

    @strawberry_django.type(StatusGroupThing)
    class StatusGroupThingType(AngeeNode):
        name: auto
        status: auto

    resource = hasura_model_resource(
        StatusGroupThingType,
        model=StatusGroupThing,
        name="status_group_things",
        filterable=["id", "name", "status", "parent"],
        sortable=["name", "status"],
        aggregatable=["id"],
        groupable=["status", "name", "parent"],
        get_queryset=lambda info: StatusGroupThing.objects.order_by(ordering, "name"),
        insert=False,
        update=False,
        delete=False,
    )
    schema = _schema(resource, StatusGroupThingType)
    with model_tables((ResourceParent, StatusGroupThing)):
        with system_context(reason="test.group_rows.columns.seed"):
            alpha, beta = (ResourceParent.objects.create(name=name) for name in ("alpha", "beta"))
            StatusGroupThing.objects.create(name="a1", parent=alpha)
            StatusGroupThing.objects.create(name="a2", parent=alpha, status=StatusGroupThing.Status.CLOSED)
            StatusGroupThing.objects.create(name="b1", parent=beta)

        with system_context(reason="test.group_rows.columns.read"):
            data = result_data(execute_schema(schema, """
                query { status_group_things_groups(group_by: %s) {
                  key { %s }
                  rows(limit: 5) { name status }
                } }
            """ % (group_by, key)))
    assert {
        group["key"][key]: [(row["name"], row["status"]) for row in group["rows"]]
        for group in data["status_group_things_groups"]
    } == expected


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("direction", "expected"),
    [
        pytest.param("ASC", ["alpha", "beta", None], id="ascending"),
        pytest.param("DESC", ["beta", "alpha", None], id="descending"),
    ],
)
def test_groups_go_in_the_asked_direction_and_the_group_without_a_value_stays_last(
    direction: str, expected: list[str | None],
) -> None:
    """A relation's groups come by label, then identity, in the direction the read asks, the empty group last.

    It is the read a list grouped on the server sends (``GroupAxis.groupBy`` through
    ``ResourceQuery.toGroupRead`` in ``@angee/metadata``): every key in the list's direction with
    ``nulls: LAST``. strawberry-django-aggregates (``>= 0.15.0, < 0.16`` in ``docs/stack.md``) owns
    that order and its null placement. SQLite and PostgreSQL put nulls at opposite ends by default,
    so the file's place in ``.github/postgres-selection.txt`` runs it on both.
    """

    @strawberry_django.type(StatusGroupThing)
    class DirectedGroupThingType(AngeeNode):
        name: auto

    resource = hasura_model_resource(
        DirectedGroupThingType,
        model=StatusGroupThing,
        name="directed_group_things",
        filterable=["id", "name", "parent"],
        sortable=["name"],
        aggregatable=["id"],
        groupable=["parent"],
        get_queryset=lambda info: StatusGroupThing.objects.all(),
        insert=False,
        update=False,
        delete=False,
    )
    schema = _schema(resource, DirectedGroupThingType)
    with model_tables((ResourceParent, StatusGroupThing)):
        with system_context(reason="test.group_rows.direction.seed"):
            # Beta is created first: the identities' order is the reverse of the labels'.
            beta, alpha = (ResourceParent.objects.create(name=name) for name in ("beta", "alpha"))
            StatusGroupThing.objects.create(name="n1")
            StatusGroupThing.objects.create(name="a1", parent=alpha)
            StatusGroupThing.objects.create(name="b1", parent=beta)
            StatusGroupThing.objects.create(name="n2")

        with system_context(reason="test.group_rows.direction.read"):
            data = result_data(execute_schema(schema, """
                query {
                  directed_group_things_groups(
                    group_by: [{field: PARENT}, {field: PARENT__NAME}]
                    order_by: [
                      {field: "parent__name", direction: DIRECTION, nulls: LAST}
                      {field: "parent_id", direction: DIRECTION, nulls: LAST}
                    ]
                  ) {
                    key { parent_id parent__name }
                    aggregate { count }
                  }
                }
            """.replace("DIRECTION", direction)))
    groups = data["directed_group_things_groups"]
    assert [group["key"]["parent__name"] for group in groups] == expected
    assert groups[-1]["key"]["parent_id"] is None
    assert [group["aggregate"]["count"] for group in groups] == [1, 1, 2]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("direction", "expected"),
    [
        pytest.param("ASC", ["2026-01", "2026-03"], id="ascending"),
        pytest.param("DESC", ["2026-03", "2026-01"], id="descending"),
    ],
)
def test_month_buckets_go_in_the_asked_direction(direction: str, expected: list[str]) -> None:
    """A date's month buckets come in the direction the read asks, by the bucket's own key.

    A list grouped by month on the server asks for its months by the extraction's key in the
    direction its order holds for the date (``GroupAxis.direction`` in ``@angee/metadata``);
    strawberry-django-aggregates (``>= 0.15.0, < 0.16`` in ``docs/stack.md``) orders by that key.
    """

    @strawberry_django.type(DatedGroupThing)
    class MonthGroupThingType(AngeeNode):
        name: auto

    resource = hasura_model_resource(
        MonthGroupThingType,
        model=DatedGroupThing,
        name="month_group_things",
        filterable=["id", "name", "happened_at"],
        sortable=["name"],
        aggregatable=["id"],
        groupable=["happened_at"],
        get_queryset=lambda info: DatedGroupThing.objects.all(),
        insert=False,
        update=False,
        delete=False,
    )
    schema = _schema(resource, MonthGroupThingType)
    with model_tables((DatedGroupThing,)):
        with system_context(reason="test.group_rows.month_direction.seed"):
            for name, month, day in (("b", 3, 20), ("a", 1, 15), ("c", 3, 10)):
                DatedGroupThing.objects.create(name=name, happened_at=datetime(2026, month, day, 12, tzinfo=UTC))

        with system_context(reason="test.group_rows.month_direction.read"):
            data = result_data(execute_schema(schema, """
                query {
                  month_group_things_groups(
                    group_by: [{field: HAPPENED_AT, granularity: MONTH}]
                    order_by: [{field: "happened_at_month", direction: DIRECTION, nulls: LAST}]
                  ) {
                    key { happened_at_month_range { from } }
                    aggregate { count }
                  }
                }
            """.replace("DIRECTION", direction)))
    groups = data["month_group_things_groups"]
    assert [group["key"]["happened_at_month_range"]["from"][:7] for group in groups] == expected
    assert sorted(group["aggregate"]["count"] for group in groups) == [1, 2]
