import strawberry
from django.apps import apps

from angee.graphql.actions import ActionResult
from angee.graphql.data.contracts import DataMutationArgument, DataResourceRoots, DataResourceTypeNames
from angee.graphql.data.final_schema import final_schema_references
from angee.graphql.data.metadata import _finalize_data_resource
from angee.graphql.data.resource_fields import final_input_policy_fields, final_resource_fields
from angee.graphql.schema import AngeeSchema
from graphql import build_schema

Organization = apps.get_model("parties", "Organization")
Party = apps.get_model("parties", "Party")
Person = apps.get_model("parties", "Person")



def test_multi_table_child_advertises_its_parents_trash_capability() -> None:
    """Shared trash verbs dispatch a child's type to the model storing its flag."""

    schema = build_schema("type ResourceNode { is_trashed: Boolean! } type Query { record: ResourceNode }")
    fields = {
        model: {
            field.name: field
            for field in final_resource_fields(
                schema, "ResourceNode", model,
                aggregate_fields=(), create_fields=(), update_fields=(), required_create_fields=(),
            )
        }
        for model in (Party, Person, Organization)
    }

    assert fields[Party]["is_trashed"].trashable is True
    for child in (Person, Organization):
        assert child._meta.get_field("is_trashed").model is Party
        assert fields[child]["is_trashed"].trashable is True


def test_input_policy_preserves_wire_aliases_and_complete_relation_paths() -> None:
    @strawberry.input
    class MetadataOrder:
        internal_relation: str | None = strawberry.field(name="relation", default=None)
        internal_path: str | None = strawberry.field(name="relation__name", default=None)
        renamed: str | None = strawberry.field(name="public_name", default=None)

    @strawberry.type
    class Query:
        @strawberry.field
        def result(self, order: MetadataOrder | None = None) -> bool:
            return order is not None

    schema = AngeeSchema(query=Query)
    assert final_input_policy_fields(
        schema._schema, "MetadataOrder", accepted=("relation", "relation__name", "renamed", "absent"),
    ) == ("relation", "relation__name", "public_name")


def test_action_result_sdl_exposes_nullable_code() -> None:
    @strawberry.type
    class Query:
        result: ActionResult

    schema = build_schema(AngeeSchema(query=Query).as_str())

    assert str(schema.get_type("ActionResult").fields["code"].type) == "String"


def test_final_schema_references_intersect_roots_types_and_capabilities() -> None:
    schema = build_schema(
        """
        type ResourceNode { id: ID! }
        input ResourceFilter { id: ID }
        type ResourceQuery { marker: Boolean }
        type Query {
          resources: [ResourceNode!]!
          resource(id: ID!): ResourceNode
          resource_groups: [String!]!
          resource_groups_count: Int!
          resource_query: ResourceQuery
        }
        type Mutation {
          create_resource(object: ResourceFilter!, idempotency_key: String, reason: String): ResourceNode!
          preview_resource_delete(id: ID!): Boolean!
        }
        type Subscription { resource_changes: ResourceNode! }
        """
    )
    roots, type_names, capabilities = final_schema_references(
        schema,
        DataResourceRoots(
            list_name="resources",
            detail_name="resource",
            aggregate_name="resources_aggregate",
            group_name="resource_groups",
            group_count_name="resource_groups_count",
            create_name="create_resource",
            update_name="update_resource",
            save_name="save_resource",
            delete_name="delete_resource",
            delete_preview_name="preview_resource_delete",
            changes_name="resource_changes",
        ),
        DataResourceTypeNames(
            query="ResourceQueryFragment",
            node="ResourceNode",
            filter="ResourceFilter",
            order="MissingOrder",
            update_input="MissingUpdateInput",
        ),
    )

    assert roots == DataResourceRoots(
        list_name="resources",
        detail_name="resource",
        group_name="resource_groups",
        group_count_name="resource_groups_count",
        create_name="create_resource",
        delete_preview_name="preview_resource_delete",
        changes_name="resource_changes",
    )
    assert type_names == DataResourceTypeNames(
        query="ResourceQueryFragment",
        node="ResourceNode",
        filter="ResourceFilter",
    )
    assert capabilities == (
        "list",
        "detail",
        "groups",
        "create",
        "deletePreview",
        "changes",
    )
    metadata = _finalize_data_resource(
        graphql_schema=schema,
        model_label="catalog.resource",
        public_id_field="id",
        roots=roots,
        type_names=type_names,
        capabilities=capabilities,
    )
    assert metadata.create_arguments == ()
    assert metadata.update_arguments == metadata.save_arguments == ()


def test_final_schema_references_use_each_root_operation_owner() -> None:
    schema = build_schema("type Query { shared: String }")

    roots, type_names, capabilities = final_schema_references(
        schema,
        DataResourceRoots(
            list_name="shared",
            create_name="shared",
            changes_name="shared",
        ),
        DataResourceTypeNames(query="MissingQueryFragment", node="MissingNode"),
    )

    assert roots == DataResourceRoots(list_name="shared")
    assert type_names == DataResourceTypeNames(query="MissingQueryFragment")
    assert capabilities == ("list",)


def test_mutation_argument_metadata_uses_final_exposed_root_arguments() -> None:
    schema = build_schema(
        """
        type ResourceNode { id: ID! }
        input ResourceInput { name: String }
        type Query { ready: Boolean! }
        type Mutation {
          create_resource(object: ResourceInput!, idempotency_key: String): ResourceNode!
          update_resource(pk_columns: ID!, _set: ResourceInput!, expected_revision: Int): ResourceNode!
          save_resource(pk: ID!, patch: ResourceInput, lines: [ResourceInput!], expected_revision: Int): ResourceNode!
        }
        """
    )
    metadata = _finalize_data_resource(
        graphql_schema=schema,
        model_label="catalog.resource",
        public_id_field="id",
        roots=DataResourceRoots(
            create_name="create_resource", update_name="update_resource", save_name="save_resource"
        ),
        type_names=DataResourceTypeNames(node="ResourceNode"),
        capabilities=("create", "update", "save"),
        create_argument_names=("idempotency_key", "removed_argument"),
        update_argument_names=("expected_revision",),
        save_argument_names=("expected_revision",),
    )

    assert metadata.create_arguments == (DataMutationArgument("idempotency_key", "String"),)
    assert metadata.update_arguments == metadata.save_arguments == (DataMutationArgument("expected_revision", "Int"),)
