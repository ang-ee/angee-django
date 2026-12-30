"""Native regressions for actor-scoped related grouping axes.

These tests exercise only the public ``hasura_model_resource`` contract.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest
import strawberry_django
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import connection, models
from django.db.models.functions import Coalesce, NullIf
from django.test.utils import CaptureQueriesContext, override_settings
from rebac import (
    LocalBackend,
    MissingActorError,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    backend,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.backends import reset_backend
from rebac.resources import model_resource_type
from rebac.schema import parse_zed
from rebac.testing import count_scopes, install_schema
from strawberry import auto

from angee.base.models.base import AngeeDataModel
from angee.base.testing.queries import statement_body, statement_startswith
from angee.base.testing.tables import model_tables
from angee.graphql.capabilities import permissions_field
from angee.graphql.data.hasura import (
    _declared_aliases,
    aggregate_queryset,
    declared_hasura_resource_fields,
    hasura_model_resource,
)
from angee.graphql.node import AngeeNode
from angee.graphql.relations import actor_scoped_public_ids, actor_scoped_to_many, actor_scoped_to_one
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.testing import create_user


@pytest.fixture(autouse=True)
def clear_declared_aliases():
    """Declaration mutation tests must not reuse another schema's validated aliases."""

    _declared_aliases.cache_clear()
    yield
    _declared_aliases.cache_clear()


class GroupLabel(AngeeDataModel):
    """Protected target whose scalar fields must follow its own read scope."""

    sqid_prefix = "grl_"
    external_key = models.CharField(max_length=32, unique=True)
    display_name = models.CharField(max_length=64)
    rank = models.IntegerField()

    class Meta(AngeeDataModel.Meta):
        abstract = False
        app_label = "scopedemo"
        rebac_resource_type = "tests/group_label"


class GroupMiddle(AngeeDataModel):
    """Readable first hop whose protected target can still be unreadable."""

    sqid_prefix = "grm_"
    target = models.ForeignKey(
        GroupLabel,
        to_field="external_key",
        on_delete=models.CASCADE,
    )

    class Meta(AngeeDataModel.Meta):
        abstract = False
        app_label = "scopedemo"
        rebac_resource_type = "tests/group_middle"


class PlainGroupLabel(models.Model):
    """Permission-naive Django target retained as a negative control."""

    display_name = models.CharField(max_length=64)

    class Meta:
        app_label = "scopedemo"


def test_plain_django_aggregate_source_retains_native_grouping(db):
    """Permission-naive resources use ordinary Django aggregates without a REBAC API."""

    with model_tables((PlainGroupLabel,)):
        PlainGroupLabel.objects.bulk_create([
            PlainGroupLabel(display_name="Shared"),
            PlainGroupLabel(display_name="Shared"),
            PlainGroupLabel(display_name="Distinct"),
        ])
        source = PlainGroupLabel.objects.all()
        grouped = aggregate_queryset(source).values("display_name").annotate(count=models.Count("pk"))
        assert list(grouped.order_by("display_name")) == [
            {"display_name": "Distinct", "count": 1},
            {"display_name": "Shared", "count": 2},
        ]


class GroupParent(AngeeDataModel):
    """Readable parent spanning direct, scalar, nested, and plain axes."""

    sqid_prefix = "grp_"
    hasura_sortable_fields = ("metric_target__rank",)
    hasura_aliases = {
        "label_name": NullIf(models.F("target__display_name"), models.Value(""), output_field=models.TextField()),
        "nested_name": Coalesce(models.F("middle__target__display_name"), models.Value("fallback")),
    }
    kind = models.CharField(max_length=16)
    amount = models.IntegerField(default=1)
    target = models.ForeignKey(
        GroupLabel,
        null=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    metric_target = models.ForeignKey(
        GroupLabel,
        null=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    middle = models.ForeignKey(
        GroupMiddle,
        null=True,
        on_delete=models.SET_NULL,
        related_name="parents",
    )
    plain = models.ForeignKey(
        PlainGroupLabel,
        null=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta(AngeeDataModel.Meta):
        abstract = False
        app_label = "scopedemo"
        rebac_resource_type = "tests/group_parent"


@strawberry_django.type(GroupLabel)
class GroupLabelType(AngeeNode):
    display_name: auto
    permissions = permissions_field(("read",))


@strawberry_django.type(GroupMiddle)
class GroupMiddleType(AngeeNode):
    target: GroupLabelType | None = actor_scoped_to_one("target")
    parents: list["GroupParentType"] = actor_scoped_to_many("parents")
    permissions = permissions_field(("read",))


@strawberry_django.type(GroupParent)
class GroupParentType(AngeeNode):
    kind: auto
    amount: auto
    label_name: str | None = strawberry_django.field(annotate=models.F("label_name"))
    nested_name: str | None = strawberry_django.field(annotate=models.F("nested_name"))
    target: GroupLabelType | None = actor_scoped_to_one("target")
    middle: GroupMiddleType | None = actor_scoped_to_one("middle")
    permissions = permissions_field(("read",))


@pytest.fixture
def relation_grouping_case(db: None):
    """Build one schema and two actors over stable parent group identities."""

    del db
    reset_backend()
    active = backend()
    assert isinstance(active, LocalBackend)
    alice = to_subject_ref(create_user("grouping-alice"))
    bob = to_subject_ref(create_user("grouping-bob"))
    definition = parse_zed(
        """
        definition auth/user {}
        definition tests/group_label {
            relation reader: auth/user
            permission read = reader
        }
        definition tests/group_middle {
            relation reader: auth/user
            permission read = reader
        }
        definition tests/group_parent {
            relation reader: auth/user
            permission read = reader
        }
        """
    )
    models_in_order = (GroupLabel, GroupMiddle, PlainGroupLabel, GroupParent)
    with (
        model_tables(models_in_order),
        patch(
            "angee.graphql.capabilities.declared_rebac_definition",
            side_effect=lambda model: definition.get_definition(cast(str, model_resource_type(model))),
        ),
    ):
        install_schema(definition, backend=active)
        try:
            resource = hasura_model_resource(
                GroupParentType,
                model=GroupParent,
                name="group_parents",
                filterable=[
                    "kind", "target", "metric_target", "metric_target__rank", "middle", "plain",
                    "target__display_name", "target__external_key", "middle__target__display_name",
                ],
                sortable=[
                    "kind", "id", "target", "middle__target", "plain",
                    *declared_hasura_resource_fields(GroupParent, "hasura_sortable_fields"),
                ],
                aggregatable=["amount"],
                groupable=[
                    "target",
                    "target__display_name",
                    "target__external_key",
                    "metric_target",
                    "metric_target__rank",
                    "middle",
                    "middle__target__display_name",
                    "plain",
                ],
                insert=False,
                update=False,
                delete=False,
            )
            owner = GraphQLSchemas(
                [
                    SchemaAddon(
                        {
                            "public": {
                                "query": (resource.query,),
                                "types": (GroupParentType, *resource.types),
                            }
                        }
                    )
                ]
            )
            schema = owner.build("public")
            pinned_resource = hasura_model_resource(
                GroupParentType,
                model=GroupParent,
                name="pinned_group_parents",
                filterable=["kind", "target", "target__display_name"],
                sortable=[
                    "kind", "id", "target", "middle__target", "plain",
                    *declared_hasura_resource_fields(GroupParent, "hasura_sortable_fields"),
                ],
                aggregatable=["amount"],
                groupable=["target"],
                get_queryset=lambda info: GroupParent.objects.with_actor(alice),
                insert=False,
                update=False,
                delete=False,
            )
            pinned_schema = GraphQLSchemas(
                [
                    SchemaAddon(
                        {
                            "public": {
                                "query": (pinned_resource.query,),
                                "types": (
                                    GroupParentType,
                                    *pinned_resource.types,
                                ),
                            }
                        }
                    )
                ]
            ).build("public")
            with system_context(reason="test.grouping.relation_permissions.seed"):
                alpha = GroupLabel.objects.create(
                    external_key="alpha-key",
                    display_name="Alpha",
                    rank=10,
                )
                beta = GroupLabel.objects.create(
                    external_key="beta-key",
                    display_name="Beta",
                    rank=20,
                )
                duplicate_one = GroupLabel.objects.create(
                    external_key="duplicate-one-key",
                    display_name="Duplicate",
                    rank=30,
                )
                duplicate_two = GroupLabel.objects.create(
                    external_key="duplicate-two-key",
                    display_name="Duplicate",
                    rank=40,
                )
                alpha_middle = GroupMiddle.objects.create(target=alpha)
                beta_middle = GroupMiddle.objects.create(target=beta)
                hidden_middle = GroupMiddle.objects.create(target=duplicate_one)
                plain = PlainGroupLabel.objects.create(display_name="Plain")
                parents = [
                    GroupParent.objects.create(
                        kind="target",
                        target=alpha,
                        metric_target=alpha,
                    ),
                    GroupParent.objects.create(
                        kind="target",
                        target=alpha,
                        metric_target=alpha,
                    ),
                    GroupParent.objects.create(
                        kind="target",
                        target=beta,
                        metric_target=beta,
                    ),
                    GroupParent.objects.create(
                        kind="target",
                        target=duplicate_one,
                        metric_target=duplicate_one,
                    ),
                    GroupParent.objects.create(
                        kind="target",
                        target=duplicate_two,
                        metric_target=duplicate_two,
                    ),
                    GroupParent.objects.create(kind="target"),
                    GroupParent.objects.create(kind="nested", middle=alpha_middle),
                    GroupParent.objects.create(kind="nested", middle=beta_middle),
                    GroupParent.objects.create(kind="nested", middle=hidden_middle),
                    GroupParent.objects.create(kind="plain", plain=plain),
                ]
            write_relationships(
                [
                    *(
                        RelationshipTuple(to_object_ref(parent), "reader", actor)
                        for parent in parents
                        for actor in (alice, bob)
                    ),
                    RelationshipTuple(to_object_ref(alpha), "reader", alice),
                    RelationshipTuple(to_object_ref(beta), "reader", bob),
                    *(
                        RelationshipTuple(to_object_ref(label), "reader", actor)
                        for label in (duplicate_one, duplicate_two)
                        for actor in (alice, bob)
                    ),
                    *(
                        RelationshipTuple(to_object_ref(middle), "reader", actor)
                        for middle in (alpha_middle, beta_middle)
                        for actor in (alice, bob)
                    ),
                    RelationshipTuple(to_object_ref(hidden_middle), "reader", bob),
                ]
            )
            yield SimpleNamespace(
                owner=owner,
                schema=schema,
                pinned_schema=pinned_schema,
                alice=alice,
                bob=bob,
                alpha=alpha,
                beta=beta,
                duplicate_one=duplicate_one,
                duplicate_two=duplicate_two,
                alpha_middle=alpha_middle,
                beta_middle=beta_middle,
                hidden_middle=hidden_middle,
                plain=plain,
                parents=parents,
            )
        finally:
            reset_backend()


def _query(case: Any, actor: SubjectRef, document: str) -> dict[str, Any]:
    return result_data(execute_schema(case.schema, document, user=actor))


@override_settings(REBAC_STRICT_MODE=True)
@pytest.mark.parametrize("prefetch", [False, True])
def test_guarded_relation_resolvers_use_ambient_scope(relation_grouping_case: Any, prefetch: bool) -> None:
    """System reads work; a materialized relation cannot authorize a later actorless read."""

    case = relation_grouping_case
    one = actor_scoped_to_one("target").base_resolver.wrapped_func
    many = actor_scoped_to_many("parents").base_resolver.wrapped_func
    with system_context(reason="tests.relations.ambient"):
        rows = GroupMiddle.objects.all()
        if prefetch:
            rows = rows.prefetch_related("parents")
        middle = rows.get(pk=case.alpha_middle.pk)
        assert one(middle).pk == case.alpha.pk
        assert {row.pk for row in many(middle)} == {case.parents[6].pk}
    with pytest.raises(MissingActorError):
        one(middle)
    with pytest.raises(MissingActorError):
        list(many(middle))


def test_related_axes_retain_unreadable_identity_without_names(
    relation_grouping_case: Any,
) -> None:
    """Unreadable keys retain identity while their labels contain only type and id."""

    case = relation_grouping_case
    document = """
        query {
          groups: group_parents_groups(
            group_by: [{field: TARGET}, {field: TARGET__DISPLAY_NAME}],
            where: {kind: {_eq: "target"}}, limit: 20
          ) {
            key { target_id target__display_name }
            aggregate { count }
          }
          exact: group_parents_groups_count(
            group_by: [{field: TARGET}, {field: TARGET__DISPLAY_NAME}],
            where: {kind: {_eq: "target"}}
          )
          having: group_parents_groups(
            group_by: [{field: TARGET}, {field: TARGET__DISPLAY_NAME}],
            where: {kind: {_eq: "target"}}, having: {count_gt: 1}
          ) {
            key { target_id target__display_name }
            aggregate { count }
          }
          having_exact: group_parents_groups_count(
            group_by: [{field: TARGET}, {field: TARGET__DISPLAY_NAME}],
            where: {kind: {_eq: "target"}}, having: {count_gt: 1}
          )
          ranks: group_parents_groups(
            group_by: [
              {field: METRIC_TARGET},
              {field: METRIC_TARGET__RANK}
            ],
            where: {kind: {_eq: "target"}}, limit: 20
          ) {
            key { metric_target_id metric_target__rank }
          }
        }
    """
    alice = _query(case, case.alice, document)
    bob = _query(case, case.bob, document)

    assert alice["exact"] == bob["exact"] == 5
    assert alice["having_exact"] == 1
    assert bob["having_exact"] == 1

    alice_groups = {
        row["key"]["target_id"]: (
            row["key"]["target__display_name"],
            row["aggregate"]["count"],
        )
        for row in alice["groups"]
    }
    bob_groups = {
        row["key"]["target_id"]: (
            row["key"]["target__display_name"],
            row["aggregate"]["count"],
        )
        for row in bob["groups"]
    }
    assert alice_groups == {
        case.alpha.sqid: ("Alpha", 2),
        case.duplicate_one.sqid: ("Duplicate", 1),
        case.duplicate_two.sqid: ("Duplicate", 1),
        case.beta.sqid: (f"scopedemo.GroupLabel {case.beta.sqid}", 1),
        None: (None, 1),
    }
    assert bob_groups == {
        case.beta.sqid: ("Beta", 1),
        case.duplicate_one.sqid: ("Duplicate", 1),
        case.duplicate_two.sqid: ("Duplicate", 1),
        case.alpha.sqid: (f"scopedemo.GroupLabel {case.alpha.sqid}", 2),
        None: (None, 1),
    }
    expected_having: list[dict[str, Any]] = [
        {
            "key": {
                "target_id": case.alpha.sqid,
                "target__display_name": "Alpha",
            },
            "aggregate": {"count": 2},
        },
    ]
    assert sorted(alice["having"], key=lambda row: str(row["key"]["target_id"])) == sorted(
        expected_having, key=lambda row: str(row["key"]["target_id"]),
    )
    assert bob["having"] == [{
        "key": {"target_id": case.alpha.sqid, "target__display_name": f"scopedemo.GroupLabel {case.alpha.sqid}"},
        "aggregate": {"count": 2},
    }]
    alice_ranks = {row["key"]["metric_target_id"]: row["key"]["metric_target__rank"] for row in alice["ranks"]}
    bob_ranks = {row["key"]["metric_target_id"]: row["key"]["metric_target__rank"] for row in bob["ranks"]}
    assert alice_ranks[case.alpha.sqid] == 10
    assert alice_ranks[case.beta.sqid] is None and alice_ranks[None] is None
    assert bob_ranks[case.alpha.sqid] is None and bob_ranks[None] is None
    assert bob_ranks[case.beta.sqid] == 20


def test_related_text_axis_groups_carry_rows_and_hide_unreadable_values(relation_grouping_case: Any) -> None:
    """A related text beside the label groups its own rows; an unreadable target's text is null, never its identity."""

    case = relation_grouping_case
    document = """
        query {
          groups: group_parents_groups(
            group_by: [{field: TARGET__EXTERNAL_KEY}], where: {kind: {_eq: "target"}}, limit: 20
          ) {
            key { target__external_key }
            aggregate { count }
            rows(limit: 5) { id }
          }
        }
    """
    ids = [parent.sqid for parent in case.parents]
    groups = {
        group["key"]["target__external_key"]: (group["aggregate"]["count"], {row["id"] for row in group["rows"]})
        for group in _query(case, case.alice, document)["groups"]
    }
    assert groups == {
        "alpha-key": (2, {ids[0], ids[1]}),
        "duplicate-one-key": (1, {ids[3]}),
        "duplicate-two-key": (1, {ids[4]}),
        None: (2, {ids[2], ids[5]}),
    }


@pytest.mark.parametrize("filterable", (True, False))
def test_a_label_grouped_alone_never_places_a_row_by_its_hidden_value(
    relation_grouping_case: Any, filterable: bool,
) -> None:
    """An unreadable target sharing a readable one's name groups its row under null, filterable or not."""

    case = relation_grouping_case
    with system_context(reason="test.grouping.shared_hidden_name"):
        GroupLabel.objects.filter(pk=case.beta.pk).update(display_name="Duplicate")
    resource = hasura_model_resource(
        GroupParentType,
        model=GroupParent,
        name="label_parents",
        filterable=["kind", "target", *(["target__display_name"] if filterable else [])],
        sortable=["kind"],
        aggregatable=["amount"],
        groupable=["target"],
        insert=False,
        update=False,
        delete=False,
    )
    schema = GraphQLSchemas(
        [SchemaAddon({"public": {"query": (resource.query,), "types": (GroupParentType, *resource.types)}})]
    ).build("public")
    document = """
        query {
          label_parents_groups(
            group_by: [{field: TARGET__DISPLAY_NAME}], where: {kind: {_eq: "target"}}, limit: 20
          ) {
            key { target__display_name }
            aggregate { count }
            rows(limit: 5) { id }
          }
        }
    """
    ids = [parent.sqid for parent in case.parents]
    data = result_data(execute_schema(schema, document, user=case.alice))["label_parents_groups"]
    assert len(data) == 3
    assert {
        group["key"]["target__display_name"]: (group["aggregate"]["count"], {row["id"] for row in group["rows"]})
        for group in data
    } == {
        "Alpha": (2, {ids[0], ids[1]}),
        "Duplicate": (2, {ids[3], ids[4]}),
        None: (2, {ids[2], ids[5]}),
    }


def test_nested_protected_hop_and_plain_django_target(
    relation_grouping_case: Any,
) -> None:
    """Every protected hop redacts; a permission-naive target stays native."""

    case = relation_grouping_case
    document = """
        query {
          nested: group_parents_groups(
            group_by: [
              {field: MIDDLE},
              {field: MIDDLE__TARGET__DISPLAY_NAME}
            ],
            where: {kind: {_eq: "nested"}}, limit: 20
          ) {
            key { middle_id middle__target__display_name }
          }
          plain: group_parents_groups(
            group_by: [{field: PLAIN}, {field: PLAIN__DISPLAY_NAME}],
            where: {kind: {_eq: "plain"}}, limit: 20
          ) {
            key { plain_id plain__display_name }
          }
        }
    """
    alice = _query(case, case.alice, document)
    bob = _query(case, case.bob, document)

    assert {row["key"]["middle_id"]: row["key"]["middle__target__display_name"] for row in alice["nested"]} == {
        case.alpha_middle.sqid: "Alpha",
        case.beta_middle.sqid: None,
        # The first reference identity is known; its hidden hop supplies no further data.
        case.hidden_middle.sqid: None,
    }
    assert {row["key"]["middle_id"]: row["key"]["middle__target__display_name"] for row in bob["nested"]} == {
        case.alpha_middle.sqid: None,
        case.beta_middle.sqid: "Beta",
        case.hidden_middle.sqid: "Duplicate",
    }
    expected_plain = [
        {
            "key": {
                "plain_id": str(case.plain.pk),
                "plain__display_name": "Plain",
            }
        }
    ]
    assert alice["plain"] == bob["plain"] == expected_plain


def test_explicit_queryset_actor_owns_related_axis_scope(
    relation_grouping_case: Any,
) -> None:
    """A queryset-pinned actor wins over a different ambient request actor."""

    case = relation_grouping_case
    result = result_data(
        execute_schema(
            case.pinned_schema,
            """
            query {
              pinned_group_parents_groups(
                group_by: [
                  {field: TARGET},
                  {field: TARGET__DISPLAY_NAME}
                ],
                where: {kind: {_eq: "target"}}, limit: 20
              ) {
                key { target_id target__display_name }
              }
            }
            """,
            # Bob is ambient, while the source queryset is explicitly Alice.
            user=case.bob,
        )
    )["pinned_group_parents_groups"]
    labels = {row["key"]["target_id"]: row["key"]["target__display_name"] for row in result}
    assert labels[case.alpha.sqid] == "Alpha"
    assert labels[case.beta.sqid] == f"scopedemo.GroupLabel {case.beta.sqid}"
    assert labels[None] is None


@pytest.mark.parametrize(
    ("path", "kind", "null_indexes"),
    [("target__display_name", "target", (2, 5)), ("middle__target__display_name", "nested", (7, 8))],
)
def test_scalar_relation_filters_redact_every_protected_hop(
    relation_grouping_case: Any, path: str, kind: str, null_indexes: tuple[int, int],
) -> None:
    case = relation_grouping_case
    document = """
        query {
          hidden: group_parents(where: {PATH: {_eq: "Beta"}}) { id }
          unknown: group_parents(where: {PATH: {_eq: "Absent"}}) { id }
          range: group_parents(where: {metric_target__rank: {_gte: 20, _lt: 30}}) { id }
          nulls: group_parents(where: {kind: {_eq: "KIND"}, PATH: {_is_null: true}}) { id }
          groups: group_parents_groups_count(group_by: [{field: TARGET}], where: {PATH: {_eq: "Beta"}})
        }
    """.replace("PATH", path).replace('"KIND"', f'"{kind}"')
    alice = _query(case, case.alice, document)
    assert alice["hidden"] == alice["unknown"] == alice["range"] == []
    assert alice["groups"] == 0
    assert {row["id"] for row in alice["nulls"]} == {str(case.parents[index].sqid) for index in null_indexes}
    bob = _query(case, case.bob, document)
    assert len(bob["hidden"]) == bob["groups"] == len(bob["range"]) == 1


@pytest.mark.parametrize("direction", ["asc", "desc"])
@pytest.mark.parametrize("path,kind,null_indexes", [
    ("target", "target", (2, 5)),
    ("middle__target", "nested", (7, 8)),
])
def test_relation_key_sort_preserves_wire_names_and_redacts_keys(
    relation_grouping_case: Any, direction: str, path: str, kind: str, null_indexes: tuple[int, int],
) -> None:
    case = relation_grouping_case
    document = (
        '{ group_parents(where: {kind: {_eq: "KIND"}}, order_by: [{PATH: DIRECTION}]) { id } }'
        .replace("KIND", kind).replace("PATH", path).replace("DIRECTION", direction)
    )
    rows = _query(case, case.alice, document)["group_parents"]
    ids = [row["id"] for row in rows]
    null_ids = [str(case.parents[index].sqid) for index in null_indexes]
    assert ids[ids.index(null_ids[0]):ids.index(null_ids[0]) + 2] == null_ids
    if path == "target":
        readable = (0, 1, 3, 4) if direction == "asc" else (4, 3, 0, 1)
        assert [value for value in ids if value not in null_ids] == [
            str(case.parents[index].sqid) for index in readable
        ]
    assert _query(case, case.bob, document)["group_parents"] != rows
    pinned = result_data(execute_schema(
        case.pinned_schema, document.replace("group_parents(", "pinned_group_parents("), user=case.bob,
    ))
    assert pinned["pinned_group_parents"] == rows
    plain_query = '{ group_parents(where: {kind: {_eq: "plain"}}, order_by: [{plain: asc}]) { id } }'
    assert _query(case, case.alice, plain_query) == {
        "group_parents": [{"id": str(case.parents[9].sqid)}],
    }


@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_scalar_relation_sort_cannot_order_by_hidden_values(relation_grouping_case: Any, direction: str) -> None:
    case = relation_grouping_case
    document = """
        query {
          group_parents(where: {kind: {_eq: "target"}}, order_by: [{metric_target__rank: DIRECTION}, {id: asc}]) { id }
        }
    """.replace("DIRECTION", direction)
    before = _query(case, case.alice, document)
    assert len(before["group_parents"]) == 6
    ids = [row["id"] for row in before["group_parents"]]
    readable_indexes = [0, 1, 3, 4] if direction == "asc" else [4, 3, 0, 1]
    null_ids = [str(case.parents[index].sqid) for index in (2, 5)]
    assert [value for value in ids if value not in null_ids] == [
        str(case.parents[index].sqid) for index in readable_indexes
    ]
    assert ids[ids.index(null_ids[0]):ids.index(null_ids[0]) + 2] == null_ids
    with system_context(reason="test.related.hidden_sort_value"):
        GroupLabel.objects.filter(pk=case.beta.pk).update(rank=-100)
    assert _query(case, case.alice, document) == before
    pinned = result_data(execute_schema(
        case.pinned_schema,
        '{ pinned_group_parents(where: {target__display_name: {_eq: "Beta"}}) { id } }',
        user=case.bob,
    ))
    assert pinned["pinned_group_parents"] == []
    pinned_order = result_data(execute_schema(
        case.pinned_schema, document.replace("group_parents(", "pinned_group_parents("), user=case.bob,
    ))
    assert pinned_order["pinned_group_parents"] == before["group_parents"]


@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_declared_sort_alias_redacts_hidden_parents_and_preserves_empty_names(
    relation_grouping_case: Any, direction: str,
) -> None:
    """Declared expressions order lazily and hidden/empty/missing labels tie."""

    case = relation_grouping_case
    with system_context(reason="test.sort_alias.empty_name"):
        GroupLabel.objects.filter(pk=case.duplicate_one.pk).update(display_name="")
    document = """
        { group_parents(where: {kind: {_eq: "target"}}, order_by: [{label_name: DIRECTION}]) { id } }
    """.replace("DIRECTION", direction)
    before = _query(case, case.alice, document)["group_parents"]
    ids = [row["id"] for row in before]
    null_ids = [str(case.parents[index].sqid) for index in (2, 3, 5)]
    readable_indexes = [0, 1, 4] if direction == "asc" else [4, 0, 1]
    assert [value for value in ids if value not in null_ids] == [
        str(case.parents[index].sqid) for index in readable_indexes
    ]
    assert ids[ids.index(null_ids[0]):ids.index(null_ids[0]) + 3] == null_ids
    with system_context(reason="test.sort_alias.hidden_name"):
        GroupLabel.objects.filter(pk=case.beta.pk).update(display_name="ZZZ")
    assert _query(case, case.alice, document)["group_parents"] == before
    bob = _query(case, case.bob, document)["group_parents"]
    assert bob != before
    pinned = result_data(execute_schema(
        case.pinned_schema, document.replace("group_parents(", "pinned_group_parents("), user=case.bob,
    ))
    assert pinned["pinned_group_parents"] == before


def test_declared_sort_alias_guards_every_hop_and_its_fallback(relation_grouping_case: Any) -> None:
    case = relation_grouping_case
    document = """
        { group_parents(where: {kind: {_eq: "nested"}}, order_by: [{nested_name: desc}]) { id } }
    """
    before = _query(case, case.alice, document)
    null_ids = [str(case.parents[index].sqid) for index in (7, 8)]
    ids = [row["id"] for row in before["group_parents"]]
    assert ids[ids.index(null_ids[0]):ids.index(null_ids[0]) + 2] == null_ids
    with system_context(reason="test.sort_alias.hidden_hops"):
        GroupLabel.objects.filter(pk__in=[case.beta.pk, case.duplicate_one.pk]).update(display_name="ZZZ")
    assert _query(case, case.alice, document) == before


@pytest.mark.parametrize("path", ["middle__parents__kind", "target__absent", "kind__value"])
def test_declared_sort_paths_reject_to_many_and_unknown_fields(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    monkeypatch.setattr(GroupParent, "hasura_sortable_fields", (path,))
    with pytest.raises(ImproperlyConfigured, match="invalid field"):
        declared_hasura_resource_fields(GroupParent, "hasura_sortable_fields")


@pytest.mark.parametrize(
    "expression",
    [
        models.F("middle__parents__kind"), models.F("target__absent"), models.expressions.RawSQL("1", ()),
        models.OuterRef("kind"), models.OuterRef(models.OuterRef("kind")),
    ],
)
def test_declared_sort_alias_rejects_unverifiable_expressions(
    monkeypatch: pytest.MonkeyPatch, expression: Any,
) -> None:
    monkeypatch.setattr(GroupParent, "hasura_aliases", {"bad_alias": expression})
    with pytest.raises(ImproperlyConfigured, match="sortable alias"):
        hasura_model_resource(
            GroupParentType, model=GroupParent, filterable=[], sortable=[], aggregatable=[],
            insert=False, update=False, delete=False,
        )


def test_declared_sort_alias_rejects_field_gated_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    definition = parse_zed("""
        definition auth/user {}
        definition tests/group_label {
            relation reader: auth/user
            permission read = reader
            permission read__display_name = reader
        }
    """)
    monkeypatch.setattr(
        "angee.graphql.data.hasura.declared_rebac_definition",
        lambda model: definition.get_definition(cast(str, model_resource_type(model))),
    )
    with pytest.raises(ImproperlyConfigured, match="field-gated reads"):
        hasura_model_resource(
            GroupParentType, model=GroupParent, filterable=[], sortable=[], aggregatable=[],
            insert=False, update=False, delete=False,
        )


def test_declared_sort_alias_rejects_resource_collision() -> None:
    with pytest.raises(ImproperlyConfigured, match="duplicate sortable aliases"):
        hasura_model_resource(
            GroupParentType, model=GroupParent, filterable=[], sortable=[], aggregatable=[],
            sortable_aliases={"label_name": "_other_label"}, insert=False, update=False, delete=False,
        )


def test_permissions_remain_batched_through_guarded_relations(relation_grouping_case: Any) -> None:
    """Selected to-one and reverse to-many permissions never fall back per row."""

    case = relation_grouping_case
    with system_context(reason="test.permissions.nested_rows"):
        for _index in range(50):
            middle = GroupMiddle.objects.create(target=case.alpha)
            parent = GroupParent.objects.create(kind="batch", middle=middle)
            write_relationships([
                RelationshipTuple(to_object_ref(row), "reader", case.alice) for row in (middle, parent)
            ])
    document = """
        query Permissions($limit: Int!) {
          group_parents(where: {kind: {_eq: "batch"}}, order_by: [{id: asc}], limit: $limit) {
            permissions
            middle {
              permissions
              target { permissions }
              parents { permissions }
            }
          }
        }
    """
    result_data(execute_schema(case.schema, document, {"limit": 1}, user=case.alice))
    counts = []
    for limit in (1, 10, 50):
        with (
            patch(
                "angee.graphql.capabilities.permission_annotations",
                side_effect=AssertionError("Unbatched permission check"),
            ),
            CaptureQueriesContext(connection) as queries,
        ):
            result = execute_schema(case.schema, document, {"limit": limit}, user=case.alice)
            rows = result_data(result)["group_parents"]
        assert len(rows) == limit
        assert all(row["permissions"] == ["read"] for row in rows)
        for row in rows:
            if middle := row["middle"]:
                assert middle["permissions"] == ["read"]
                assert middle["parents"] == [{"permissions": ["read"]}]
                assert middle["target"] is None or middle["target"]["permissions"] == ["read"]
        counts.append(len(queries))
    assert counts[0] == counts[1] == counts[2], counts
    print(f"Nested permission queries at 1/10/50 rows: {counts}")


def test_relation_filter_lists_keep_readable_targets_and_hide_unknowns(relation_grouping_case: Any) -> None:
    case = relation_grouping_case
    document = """
      query($readable: String!, $hidden: String!, $unknown: String!) {
        mixed: group_parents(where: {target: {_in: [$readable, $hidden, $unknown]}}) { id }
        excluded: group_parents(where: {target: {_nin: [$readable, $hidden, $unknown]}}) { id }
        hidden: group_parents(where: {target: {_eq: $hidden}}) { id }
        unknown: group_parents(where: {target: {_eq: $unknown}}) { id }
      }
    """
    data = result_data(execute_schema(case.schema, document, {
        "readable": case.alpha.sqid, "hidden": case.beta.sqid, "unknown": "unknown",
    }, user=case.alice))
    assert {row["id"] for row in data["mixed"]} == {str(row.sqid) for row in case.parents[:2]}
    assert {row["id"] for row in data["excluded"]} == {str(row.sqid) for row in case.parents[3:5]}
    assert data["hidden"] == data["unknown"] == []


@pytest.mark.parametrize("operator", ["_eq", "_neq", "_in", "_nin", "_is_null"])
def test_relation_id_predicates_use_redacted_values(relation_grouping_case: Any, operator: str) -> None:
    case = relation_grouping_case
    readable = {str(case.parents[index].sqid) for index in (0, 1, 3, 4)}
    alpha = {str(row.sqid) for row in case.parents[:2]}
    nulls = {str(row.sqid) for row in case.parents} - readable
    values = (True, False) if operator == "_is_null" else (
        str(case.alpha.sqid), str(case.beta.sqid), GroupLabel.public_id_from_pk(999999),
        "malformed", str(case.parents[0].sqid),
    )
    for value in values:
        operand = [value] if operator in {"_in", "_nin"} else value
        document = """query($where: group_parents_bool_exp!) {
            group_parents(where: $where) { id }
            group_parents_aggregate(where: $where) { aggregate { count } }
        }"""
        variables = {"where": {"target": {operator: operand}}}
        result = result_data(execute_schema(case.schema, document, variables, user=case.alice))
        if operator == "_is_null":
            expected = nulls if value else readable
        else:
            matches = alpha if value == str(case.alpha.sqid) else set()
            expected = readable - matches if operator in {"_neq", "_nin"} else matches
        assert {row["id"] for row in result["group_parents"]} == expected, (operator, value)
        assert result["group_parents_aggregate"]["aggregate"]["count"] == len(expected)
        condition = case.owner.resource_filter(GroupParent, variables["where"])
        stored = condition(GroupParent.objects.with_actor(case.alice))
        assert set(stored.values_list("sqid", flat=True)) == expected, (operator, value)
        pinned = result_data(execute_schema(
            case.pinned_schema, document.replace("group_parents", "pinned_group_parents"), variables, user=case.bob,
        ))
        assert {row["id"] for row in pinned["pinned_group_parents"]} == expected
        assert pinned["pinned_group_parents_aggregate"]["aggregate"]["count"] == len(expected)


def test_stored_relation_filters_recheck_the_executing_actor_without_mutating_operands(
    relation_grouping_case: Any,
) -> None:
    """One saved rule retains native boolean/redaction semantics across principals."""
    case = relation_grouping_case
    alpha, beta = str(case.alpha.sqid), str(case.beta.sqid)
    conditions = [
        ({"_and": [{"kind": {"_eq": "target"}}, {"_or": [
            {"target": {"_in": [alpha, beta, "malformed"]}},
            {"target": {"_eq": str(case.parents[0].sqid)}},
        ]}]}, (0, 1), (2,)),
        ({"_not": {"target": {"_eq": alpha}}}, (3, 4), (2, 3, 4)),
        ({"middle__target__display_name": {"_eq": "Alpha"}}, (6,), ()),
        ({"_and": [{"kind": {"_eq": "nested"}}, {
            "_not": {"middle__target__display_name": {"_eq": "Alpha"}},
        }]}, (), (7, 8)),
    ]
    document = "query($where: group_parents_bool_exp!) { group_parents(where: $where) { id } }"
    for where, alice_rows, bob_rows in conditions:
        condition = case.owner.resource_filter(GroupParent, where)
        for actor, indices in ((case.alice, alice_rows), (case.bob, bob_rows), (case.alice, alice_rows)):
            expected = {str(case.parents[index].sqid) for index in indices}
            native = result_data(execute_schema(case.schema, document, {"where": where}, user=actor))
            assert {row["id"] for row in native["group_parents"]} == expected
            # The explicit queryset actor takes precedence over an ambient actor.
            with actor_context(case.bob):
                stored = condition(GroupParent.objects.with_actor(actor))
                assert set(stored.values_list("sqid", flat=True)) == expected
                narrowed = condition(GroupParent.objects.with_actor(actor).exclude(pk=case.parents[0].pk))
                assert set(narrowed.values_list("sqid", flat=True)) == expected - {str(case.parents[0].sqid)}


@pytest.mark.parametrize("operator", ["_eq", "_in", "_is_null"])
def test_stored_relation_filters_reject_null_operands_before_execution(
    relation_grouping_case: Any, operator: str,
) -> None:
    """Deferring permission-aware ID resolution must retain authoring validation."""
    with pytest.raises(ValidationError, match="does not accept null"):
        relation_grouping_case.owner.resource_filter(GroupParent, {"target": {operator: None}})


@pytest.mark.parametrize("consumer", ["request", "stored"])
def test_relation_in_resolves_all_operands_with_one_read(relation_grouping_case: Any, consumer: str) -> None:
    case = relation_grouping_case
    ids = [str(row.sqid) for row in (case.alpha, case.beta, case.duplicate_one, case.duplicate_two)]
    document = "query($ids: [String!]!) { group_parents(where: {target: {_in: $ids}}) { id } }"
    # Warm schema/permission caches before measuring database reads.
    result_data(execute_schema(case.schema, document, {"ids": ids[:1]}, user=case.alice))
    condition = case.owner.resource_filter(GroupParent, {"target": {"_in": ids + ["malformed"]}})
    with CaptureQueriesContext(connection) as queries:
        if consumer == "request":
            data = result_data(execute_schema(case.schema, document, {"ids": ids + ["malformed"]}, user=case.alice))
            count = len(data["group_parents"])
        else:
            count = len(condition(GroupParent.objects.with_actor(case.alice)))
    assert count == 4
    reads = [sql for query in queries for sql in (statement_body(query["sql"]),)
             if statement_startswith(sql, "SELECT") and f'FROM "{GroupLabel._meta.db_table}"' in sql
             and f'FROM "{GroupParent._meta.db_table}"' not in sql]
    assert len(reads) == 1
    assert " IN (" in reads[0]


def test_positive_relation_matches_seek_the_raw_key(relation_grouping_case: Any) -> None:
    """Outside ``_not``, a relation match constrains the indexed key column.

    The redacted alias is the key or NULL, so the raw-key predicate changes no
    result; for a direct relation whose operands resolved through the target's
    read scope it replaces the alias. Under ``_not`` it would turn a hidden
    target's UNKNOWN into a match, so a negated comparison keeps only the alias.
    """

    case = relation_grouping_case
    key = f'"{GroupParent._meta.db_table}"."target_id"'
    redacted = '"_angee_scalar"'  # the redacted alias's own projection
    alpha, hidden = str(case.alpha.sqid), str(case.beta.sqid)
    # Group on the twin key so the grouping expression never reads ``target_id``.
    document = """query($where: group_parents_bool_exp!) {
        group_parents_groups(group_by: [{field: METRIC_TARGET}], where: $where) {
          key { metric_target_id } aggregate { count }
        }
    }"""

    def grouped(where: dict[str, Any]) -> tuple[dict[str | None, int], list[str]]:
        with CaptureQueriesContext(connection) as queries:
            data = result_data(execute_schema(case.schema, document, {"where": where}, user=case.alice))
        counts = {row["key"]["metric_target_id"]: row["aggregate"]["count"] for row in data["group_parents_groups"]}
        # The document's own grouping statement: django-zed-rebac 0.35.2 counts an actor's grant
        # profile by key, so its statement groups too, over no table of this test.
        table = f'"{GroupParent._meta.db_table}"'
        return counts, [query["sql"] for query in queries if "GROUP BY" in query["sql"] and table in query["sql"]]

    counts, sql = grouped({"target": {"_eq": alpha}})
    assert counts == {alpha: 2}
    assert len(sql) == 1 and f"{key} = {case.alpha.pk}" in sql[0] and redacted not in sql[0]
    counts, sql = grouped({"target": {"_in": [alpha, hidden, "unknown"]}})
    assert counts == {alpha: 2}
    assert len(sql) == 1 and f"{key} IN ({case.alpha.pk})" in sql[0] and redacted not in sql[0]
    counts, sql = grouped({"target": {"_eq": hidden}})
    assert counts == {} and sql == []
    counts, sql = grouped({"target": {"_in": [alpha], "_neq": hidden}})
    assert counts == {alpha: 2}
    assert len(sql) == 1 and f"{key} IN ({case.alpha.pk})" in sql[0] and redacted in sql[0]
    counts, sql = grouped({"_not": {"target": {"_eq": alpha}}})
    assert counts == {str(case.duplicate_one.sqid): 1, str(case.duplicate_two.sqid): 1}
    assert len(sql) == 1 and key not in sql[0] and redacted in sql[0]


@pytest.mark.parametrize("limit", (1, 6))
def test_unused_relation_axes_do_not_compile_permission_scopes(relation_grouping_case: Any, limit: int) -> None:
    """A scalar-only read must not build any declared relation's permission tree."""

    case = relation_grouping_case
    document = '{ group_parents(where: {kind: {_eq: "target"}}, limit: LIMIT) { id } }'.replace("LIMIT", str(limit))
    with count_scopes() as initial:
        _query(case, case.alice, document)
    with count_scopes() as scopes, CaptureQueriesContext(connection) as queries:
        data = _query(case, case.alice, document)
    assert len(data["group_parents"]) == limit
    assert initial.dispatched == scopes.dispatched == {
        (model_resource_type(GroupParent), "read", "root", "compiled:mode"): 1,
    }
    assert not initial.rendered_not_sent and not scopes.rendered_not_sent
    # A scope can use several statement templates. The repeat must reuse all of them.
    assert scopes.statements["builds"] == 0
    assert scopes.statements["hits"] == initial.statements["builds"] + initial.statements["hits"] > 0
    for model in (GroupLabel, GroupMiddle):
        assert all(f'JOIN "{model._meta.db_table}"' not in query["sql"] for query in queries)


def test_selected_alias_compiles_only_its_related_permission_scope(relation_grouping_case: Any) -> None:
    """Native annotate hints project one requested alias and preserve target redaction."""

    case = relation_grouping_case
    with count_scopes() as scopes:
        data = _query(case, case.alice, """{
          group_parents(where: {kind: {_eq: "target"}}, order_by: {id: asc}) { id label_name }
        }""")
    values = {row["id"]: row["label_name"] for row in data["group_parents"]}
    assert values[str(case.parents[0].sqid)] == case.alpha.display_name
    assert values[str(case.parents[2].sqid)] is None
    assert scopes.dispatched == {
        (model_resource_type(GroupParent), "read", "root", "compiled:mode"): 1,
        (model_resource_type(GroupLabel), "read", "embedded", "compiled:mode"): 1,
    }
    assert not scopes.rendered_not_sent


@override_settings(REBAC_STRICT_MODE=True)
@pytest.mark.parametrize("prefetch", [False, True])
def test_public_ids_project_only_the_readers_rows(relation_grouping_case: Any, prefetch: bool) -> None:
    """The to-many id projection keeps the reader's rows, prefetched or read through the actor."""

    case = relation_grouping_case
    ids = actor_scoped_public_ids("parents").base_resolver.wrapped_func
    with system_context(reason="tests.relations.public_ids"):
        hidden = GroupParent.objects.create(kind="nested", middle=case.alpha_middle)
        assert set(ids(GroupMiddle.objects.get(pk=case.alpha_middle.pk))) == {
            case.parents[6].sqid, hidden.sqid,
        }
    with actor_context(case.alice):
        rows = GroupMiddle.objects.with_actor(case.alice)
        if prefetch:
            rows = rows.prefetch_related("parents")
        assert ids(rows.get(pk=case.alpha_middle.pk)) == [case.parents[6].sqid]
