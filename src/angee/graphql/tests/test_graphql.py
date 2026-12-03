"""Tests for parts-merge GraphQL schema composition."""

from __future__ import annotations

import asyncio
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import ModuleType, SimpleNamespace
from typing import Any, cast

import pytest
import strawberry
import strawberry_django
from django.apps import AppConfig
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured, ObjectDoesNotExist, ValidationError
from django.db import models
from django.db.models.functions import Upper
from django.test import RequestFactory
from django.test.utils import isolate_apps
from django_choices_field import IntegerChoicesField
from rebac import (
    MissingActorError,
    PermissionDenied,
    RebacMixin,
    RelationshipTuple,
    SubjectRef,
    actor_context,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.graphql.strawberry import RebacExtension
from rebac.graphql.strawberry_django import RebacDjangoOptimizerExtension
from rebac.managers import RebacManager
from rebac.middleware import ActorMiddleware
from strawberry.django.views import GraphQLView
from strawberry.extensions import SchemaExtension
from tests.core_persistence import OwnedRow
from tests.hierdemo.models import HierNode
from tests.scopedemo.models import FactoryDoc, Scope

from angee.base.exceptions import DomainError, TransitionNotAllowed
from angee.base.fields.state import StateField
from angee.base.models.base import AngeeModel
from angee.base.permissions import require_rebac_queryset
from angee.base.testing.packages import make_addon
from angee.graphql.actions import session_user
from angee.graphql.data import hasura as hasura_data
from angee.graphql.data.hasura import AngeeHasuraWriteBackend
from angee.graphql.node import AngeeNode
from angee.graphql.schema import (
    DEFAULT_SCHEMA_NAME,
    SCHEMA_PART_KEYS,
    AngeeSchema,
    GraphQLSchemas,
)
from angee.graphql.view_as import ViewAsReadOnlyExtension
from angee.iam.testing import create_platform_admin, create_user
from graphql import GraphQLEnumType, GraphQLError, GraphQLObjectType, get_named_type


@strawberry.type
class HelloQuery:
    @strawberry.field
    def hello(self) -> str:
        return "hi"


def test_generated_read_root_conceals_missing_and_hidden_ids(db: None) -> None:
    user_model = get_user_model()
    viewer = user_model.objects.create_user("read-root-viewer")
    visible = user_model.objects.create_user("read-root-visible")
    hidden = user_model.objects.create_user("read-root-hidden")
    write_relationships([
        RelationshipTuple(to_object_ref(visible), "directory_reader", to_subject_ref(viewer)),
    ])

    @strawberry_django.type(user_model)
    class PersonNode(AngeeNode):
        username: strawberry.auto

    # Every signed-in user reads a name; the directory is the row scope that hides people.
    resource = hasura_data.hasura_model_resource(
        PersonNode, model=user_model, name="people", filterable=[], sortable=["id"], aggregatable=[],
        insert=False, update=False, delete=False,
        get_queryset=lambda info: user_model.objects.directory(session_user(info)),
    )
    schema = GraphQLSchemas([addon(public={"query": [resource.query], "types": resource.types})]).build("public")
    endpoint = ActorMiddleware(GraphQLView.as_view(schema=schema))

    def read(public_id: str) -> dict[str, Any]:
        request = RequestFactory().post(
            "/graphql/public/", content_type="application/json",
            data={
                "query": "query($id: String!) { people_by_pk(id: $id) { username } }",
                "variables": {"id": public_id},
            },
        )
        request.user = viewer
        response = endpoint(request)
        assert response.status_code == 200
        return json.loads(response.content)

    assert read(str(visible.sqid)) == {"data": {"people_by_pk": {"username": visible.username}}}
    for identity in (str(hidden.sqid), user_model.public_id_from_pk(999999), "malformed", "wrong_123", ""):
        assert read(identity) == {"data": {"people_by_pk": None}}


class _DocumentRefused(DomainError):
    code = "DOCUMENT_REFUSED"


@pytest.mark.parametrize("refusal", [
    ValidationError("refusal-canary"), PermissionDenied("refusal-canary"),
    TransitionNotAllowed("refusal-canary"), ObjectDoesNotExist("refusal-canary"), _DocumentRefused(),
])
def test_resolver_refusals_do_not_log_errors_or_documents(
    refusal: Exception, caplog: pytest.LogCaptureFixture,
) -> None:
    @strawberry.type
    class Query:
        @strawberry.field
        def refuse(self, secret: str) -> str:
            raise refusal

    result = AngeeSchema(query=Query).execute_sync('{ refuse(secret: "document-canary") }')
    assert result.errors
    assert not caplog.records


@strawberry.type
class WorldQuery:
    @strawberry.field
    def world(self) -> str:
        return "world"


@strawberry.type
class PingMutation:
    @strawberry.mutation
    def ping(self) -> str:
        return "pong"


class CustomExtension(SchemaExtension):
    """Sentinel extension contributed by an addon."""


class ManagedThing(RebacMixin):
    """Concrete REBAC model with the library manager intact."""

    name = models.CharField(max_length=32)

    class Meta:
        """Django model options for the managed test model."""

        app_label = "tests"
        rebac_resource_type = "tests/managed"


class GatedWriteThing(AngeeModel):
    """Concrete Angee model used to exercise Hasura write authorization."""

    owner = models.ForeignKey(ManagedThing, on_delete=models.CASCADE)
    name = models.CharField(max_length=32, blank=True)

    class Meta:
        """Django model options for the gated write test model."""

        app_label = "tests"
        rebac_resource_type = "tests/gated-write"


class WorkflowItem(models.Model):
    """Model exposing a choice enum through strawberry-django."""

    class State(models.TextChoices):
        DRAFT = "draft", "Draft"
        IN_REVIEW = "in_review", "In Review"

    class Priority(models.IntegerChoices):
        LOW = 1, "Low"
        HIGH = 2, "High Priority"

    state = StateField(choices_enum=State)
    priority = IntegerChoicesField(choices_enum=Priority)

    class Meta:
        """Django model options for the enum-label test model."""

        app_label = "tests"


class OptionalWorkflowItem(models.Model):
    """Optional state with enum metadata supplied by its owning declaration."""

    @strawberry.enum(name="OptionalWorkflowState", description="An explicitly named state.")
    class State(models.TextChoices):
        ENABLED = "enabled", "Enabled"

    state = StateField(choices_enum=State, null=True, blank=True)
    nullable_state = StateField(choices_enum=State, null=True)

    class Meta:
        app_label = "tests"


@strawberry.type
class ThingType:
    """Plain surface reused across named schemas."""

    id: strawberry.ID


@strawberry.type
class NodeQuery:
    """Query exposing a field surface that two schemas share."""

    @strawberry.field
    def thing(self) -> ThingType | None:
        return None


@strawberry.type
class DenialQuery:
    @strawberry.field
    def missing_actor(self) -> str:
        raise MissingActorError("missing actor")

    @strawberry.field
    def permission_denied(self) -> str:
        raise PermissionDenied("denied")


@strawberry.type
class ValidationQuery:
    @strawberry.field
    def field_errors(self) -> str:
        raise ValidationError(
            {
                "display_name": ["This field cannot be blank."],
                "client_id": ["This field cannot be blank."],
                "provider_settings.client_id": ["A client ID is required."],
                "__all__": ["Provider is misconfigured."],
            }
        )

    @strawberry.field
    def plain_error(self) -> str:
        raise ValidationError("Something went wrong.")


@strawberry.type
class UnexpectedErrorQuery:
    @strawberry.field
    def failure(self) -> str:
        raise GraphQLError(
            "secret=top-secret request=https://example.test/?token=canary",
            extensions={"request": {"token": "extension-canary"}},
        )

    @strawberry.field
    def expected_failure(self) -> str:
        raise GraphQLError(
            "Choose another value.",
            extensions={"code": "BAD_USER_INPUT", "request": {"token": "extension-canary"}},
        )


def test_hasura_write_backend_decodes_public_relations_through_write_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Relation public IDs in writes resolve through the actor-scoped write owner."""

    sentinel_queryset = object()
    related = SimpleNamespace(pk=7)
    calls: dict[str, Any] = {}

    def fake_for_write() -> object:
        calls["write_model"] = ManagedThing
        return sentinel_queryset

    def fake_require_instance_for_id(
        model: type[models.Model],
        value: str,
        *,
        queryset: object | None = None,
    ) -> object:
        calls["decode"] = (model, value, queryset)
        return related

    monkeypatch.setattr(ManagedThing.objects, "for_write", fake_for_write)
    monkeypatch.setattr(hasura_data, "require_instance_for_id", fake_require_instance_for_id)

    backend = AngeeHasuraWriteBackend(GatedWriteThing, public_id_fields=("owner",))

    assert backend._decode_public_id_fields({"owner": "pub-owner", "name": "Row"}) == {
        "owner_id": related.pk,
        "name": "Row",
    }
    assert calls == {
        "write_model": ManagedThing,
        "decode": (ManagedThing, "pub-owner", sentinel_queryset),
    }


@pytest.mark.django_db
@pytest.mark.parametrize("admitted", (True, False), ids=("admitted", "refused"))
def test_hasura_write_backend_create_delegates_prepared_insertion(
    admitted: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hasura decodes public IDs once and REBAC decides the row before native validation and insertion."""

    actor = create_platform_admin("delegating-admin") if admitted else create_user("delegating-member")
    with system_context(reason="test.delegation.scope"):
        scope = Scope.objects.create(name="Delegated")
    write_relationships([RelationshipTuple(to_object_ref(scope), "direct_member", to_subject_ref(actor))])
    delegated: list[dict[str, Any]] = []

    def fake_create(info: Any, model: type[models.Model], data: dict[str, Any], **kwargs: Any) -> models.Model:
        del info
        assert model is FactoryDoc
        assert kwargs == {"key_attr": "sqid", "full_clean": True}
        delegated.append(data)
        return model(**data)

    monkeypatch.setattr(hasura_data.mutation_resolvers, "create", fake_create)
    backend = AngeeHasuraWriteBackend(FactoryDoc, public_id_fields=("scope",))
    data = {"scope": scope.public_id, "title": "Row"}

    with actor_context(actor):
        if not admitted:
            with pytest.raises(PermissionDenied):
                backend.create(cast(Any, SimpleNamespace()), data)
            assert delegated == []
            return
        result = backend.create(cast(Any, SimpleNamespace()), data)

    assert delegated == [{"scope_id": scope.pk, "title": "Row"}]
    assert not result.is_sudo()


@strawberry.type
class ManagedThingType:
    """GraphQL type exposing a safely managed REBAC model."""

    name: str
    __strawberry_django_definition__ = type(
        "DjangoDefinition",
        (),
        {"model": ManagedThing},
    )()


@strawberry_django.type(WorkflowItem)
class WorkflowItemType:
    """GraphQL type exposing workflow choice enums."""

    state: strawberry.auto
    priority: strawberry.auto


def _parts(**buckets: list) -> dict[str, tuple]:
    """Return a raw schema declaration with all known buckets."""

    return {key: tuple(buckets.get(key, ())) for key in SCHEMA_PART_KEYS}


def _module(name: str) -> ModuleType:
    """Return a synthetic module with a Django app filesystem path."""

    module = ModuleType(name)
    module.__file__ = __file__
    return module


def addon(**name_to_parts: dict[str, list]) -> AppConfig:
    """Build a fake addon contributing parts to one or more schema names."""

    schemas = {name: _parts(**parts) for name, parts in name_to_parts.items()}
    return make_addon(schemas=schemas)


def test_collect_folds_addons_in_order() -> None:
    """Parts for one name accumulate across addons, deterministically."""

    first = addon(public={"query": [HelloQuery]})
    second = addon(public={"query": [WorldQuery]}, console={"query": [HelloQuery]})

    schemas = GraphQLSchemas([first, second])
    collected = schemas.parts

    assert collected["public"].query == (HelloQuery, WorldQuery)
    assert set(collected) == {"public", "console"}
    assert schemas.names() == ("console", "public")


def test_collect_dedupes_by_identity() -> None:
    """A surface contributed twice is folded once."""

    collected = GraphQLSchemas(
        [
            addon(public={"query": [HelloQuery]}),
            addon(public={"query": [HelloQuery]}),
        ]
    ).parts

    assert collected["public"].query == (HelloQuery,)


@strawberry.type
class Widget:
    """Upstream type that a downstream addon extends (module-scope for resolution)."""

    name: str


@strawberry.type(name="Widget", extend=True)
class WidgetExtra:
    """Downstream donor contributing ``extra`` onto :class:`Widget`."""

    extra: int


@strawberry.type
class WidgetQuery:
    @strawberry.field
    def widget(self) -> Widget:
        return Widget(name="x")


@strawberry.input
class InputExtensionBaseInput:
    """Upstream input for additive input-extension tests."""

    name: str


@strawberry.input(name="InputExtensionBaseInput", extend=True)
class InputExtensionFirstInput:
    """First downstream input donor."""

    first: str = ""


@strawberry.input(name="InputExtensionBaseInput", extend=True)
class InputExtensionSecondInput:
    """Second downstream input donor."""

    second: str = ""


@strawberry.type
class InputExtensionMutation:
    """Mutation that receives the upstream input after donors are merged."""

    @strawberry.mutation
    def save_input(self, data: InputExtensionBaseInput) -> str:
        return f"{data.name}:{getattr(data, 'first', '')}:{getattr(data, 'second', '')}"


@strawberry.input
class InputExtensionCollisionBaseInput:
    """Upstream input for collision tests."""

    name: str


@strawberry.input(name="InputExtensionCollisionBaseInput", extend=True)
class InputExtensionCollisionFirstInput:
    """First donor defining the colliding field."""

    shared: str = ""


@strawberry.input(name="InputExtensionCollisionBaseInput", extend=True)
class InputExtensionCollisionSecondInput:
    """Second donor defining the colliding field."""

    shared: int = 0


@strawberry.type
class InputExtensionCollisionMutation:
    """Mutation that anchors the collision-test input in the schema."""

    @strawberry.mutation
    def save_input(self, data: InputExtensionCollisionBaseInput) -> str:
        return data.name


def test_type_extension_merges_downstream_fields_onto_upstream_type() -> None:
    """A downstream ``type_extensions`` donor adds its fields to the upstream type."""

    schema = GraphQLSchemas(
        [
            addon(public={"query": [WidgetQuery], "types": [Widget]}),
            addon(public={"type_extensions": [WidgetExtra]}),
        ]
    ).build("public")

    block = schema.as_str()
    assert "name: String!" in block
    assert "extra: Int!" in block


def test_type_extension_is_idempotent_across_collections() -> None:
    """The same donor applied by a second collection does not re-add or error."""

    for _ in range(2):
        schema = GraphQLSchemas(
            [
                addon(public={"query": [WidgetQuery], "types": [Widget]}),
                addon(public={"type_extensions": [WidgetExtra]}),
            ]
        ).build("public")
    sdl = schema.as_str()
    # Exactly one `extra` field — the second collection skipped re-adding it.
    assert sdl.count("extra: Int!") == 1


@strawberry_django.type(HierNode)
class OptimizedExtensionNode:
    id: strawberry.auto
    children: list["OptimizedExtensionNode"]


@strawberry_django.type(HierNode, name="OptimizedExtensionNode", extend=True)
class OptimizedExtensionFields:
    @strawberry_django.field(annotate={"_upper_name": lambda info: Upper("name")}, name="upper_name")
    def annotated(self) -> str:
        return cast(Any, self)._upper_name

    @strawberry_django.field(only=["name"])
    def label(self) -> str:
        return cast(Any, self).name

    @strawberry_django.field(only=["parent__name"], select_related=["parent"])
    def parent_label(self) -> str:
        return cast(Any, self).parent.name

    @strawberry_django.field(prefetch_related=["children"])
    def child_labels(self) -> list[str]:
        return [child.name for child in cast(Any, self).children.all()]


@strawberry.type
class OptimizedExtensionQuery:
    @strawberry_django.field
    def nodes(self) -> list[OptimizedExtensionNode]:
        return HierNode.objects.filter(name="branch")


@pytest.mark.django_db
@pytest.mark.parametrize("count", [1, 6])
def test_type_extension_optimizer_hints_are_selected_and_batched(count: int, django_assert_num_queries: Any) -> None:
    """All four native hint kinds survive extension composition and narrow reads."""

    schemas = GraphQLSchemas([addon(
        public={"query": [OptimizedExtensionQuery]},
        console={"query": [OptimizedExtensionQuery], "type_extensions": [OptimizedExtensionFields]},
    )])
    schema = schemas.build("console")
    public = schemas.build("public")
    assert "upper_name" not in public.as_str()
    assert len(OptimizedExtensionNode.__strawberry_definition__.fields) == 2
    with system_context(reason="test.graphql.extension_hints"):
        root = HierNode.objects.create(name="root")
        for _ in range(count):
            branch = HierNode.objects.create(name="branch", parent=root)
            HierNode.objects.create(name="leaf", parent=branch)
        # An unselected extension field must not install its prefetch.
        with django_assert_num_queries(1):
            result = schema.execute_sync("{ nodes { id } }")
        assert result.errors is None
        with django_assert_num_queries(2):
            result = schema.execute_sync("""{
              nodes { ...Hints }
            }
            fragment Hints on OptimizedExtensionNode {
              value: upper_name label parent_label child_labels
            }""")
        assert result.errors is None
        assert result.data == {"nodes": [
            {"value": "BRANCH", "label": "branch", "parent_label": "root", "child_labels": ["leaf"]}
        ] * count}


@pytest.mark.django_db
@pytest.mark.parametrize("count", [1, 6])
def test_nested_type_extension_optimizer_hints_are_batched(count: int, django_assert_num_queries: Any) -> None:
    schemas = GraphQLSchemas([addon(
        public={"query": [OptimizedExtensionQuery]},
        console={"query": [OptimizedExtensionQuery], "type_extensions": [OptimizedExtensionFields]},
    )])
    schema = schemas.build("console")
    assert "upper_name" not in schemas.build("public").as_str()
    assert len(OptimizedExtensionNode.__strawberry_definition__.fields) == 2
    with system_context(reason="test.graphql.nested_extension_hints"):
        for _ in range(count):
            branch = HierNode.objects.create(name="branch")
            HierNode.objects.create(name="leaf", parent=branch)
        with django_assert_num_queries(2):
            result = schema.execute_sync("{ nodes { children { value: upper_name label } } }")
        assert result.errors is None
        assert result.data == {"nodes": [{"children": [{"value": "LEAF", "label": "leaf"}]}] * count}


def test_type_extension_rejects_field_collision() -> None:
    """A donor field already declared on the target fails fast."""

    @strawberry.type
    class Conflict:
        shared: str

    @strawberry.type(name="Conflict", extend=True)
    class ConflictExtra:
        shared: int

    @strawberry.type
    class ConflictQuery:
        @strawberry.field
        def conflict(self) -> Conflict:
            return Conflict(shared="x")

    with pytest.raises(TypeError, match="duplicate extension field"):
        GraphQLSchemas(
            [
                addon(public={"query": [ConflictQuery], "types": [Conflict]}),
                addon(public={"type_extensions": [ConflictExtra]}),
            ]
        ).build("public")


def test_input_extension_merges_multiple_donors() -> None:
    """Several downstream input donors add fields to one upstream input."""

    schema = GraphQLSchemas(
        [
            addon(
                public={
                    "query": [HelloQuery],
                    "mutation": [InputExtensionMutation],
                    "input_extensions": [InputExtensionFirstInput],
                }
            ),
            addon(public={"input_extensions": [InputExtensionSecondInput]}),
        ]
    ).build("public")

    sdl = schema.as_str()
    assert "first: String!" in sdl
    assert "second: String!" in sdl
    result = schema.execute_sync(
        """
        mutation {
          save_input(data: {name: "base", first: "one", second: "two"})
        }
        """
    )
    assert result.errors is None
    assert result.data == {"save_input": "base:one:two"}


def test_input_extension_rejects_field_collision() -> None:
    """Two input donors adding the same field to one base fail fast."""

    with pytest.raises(TypeError, match="duplicate extension field"):
        GraphQLSchemas(
            [
                addon(
                    public={
                        "query": [HelloQuery],
                        "mutation": [InputExtensionCollisionMutation],
                        "input_extensions": [InputExtensionCollisionFirstInput],
                    }
                ),
                addon(public={"input_extensions": [InputExtensionCollisionSecondInput]}),
            ]
        ).build("public")


def test_build_schema_merges_query_surfaces() -> None:
    """Query surfaces from several addons merge into one root."""

    from angee.graphql.schema import AngeeSchema

    schema = GraphQLSchemas(
        [
            addon(public={"query": [HelloQuery]}),
            addon(public={"query": [WorldQuery]}),
        ]
    ).build("public")

    result = schema.execute_sync("{ hello world }")

    assert result.errors is None
    assert result.data == {"hello": "hi", "world": "world"}
    assert isinstance(schema, AngeeSchema)


def test_build_schema_installs_universal_rebac_extensions() -> None:
    """REBAC brackets every schema while addon extensions keep their slot."""

    schema = GraphQLSchemas(
        [
            addon(
                public={
                    "query": [HelloQuery],
                    "extensions": [CustomExtension],
                }
            )
        ]
    ).build("public")

    assert schema.extensions == (
        ViewAsReadOnlyExtension,
        RebacExtension,
        CustomExtension,
        RebacDjangoOptimizerExtension,
    )


def test_denial_errors_get_graphql_codes() -> None:
    """REBAC denials surface with stable GraphQL error codes."""

    schema = GraphQLSchemas([addon(public={"query": [DenialQuery]})]).build("public")

    missing_actor = schema.execute_sync("{ missing_actor }")
    denied = schema.execute_sync("{ permission_denied }")

    assert missing_actor.errors is not None
    assert denied.errors is not None
    missing_actor_extensions = missing_actor.errors[0].extensions
    denied_extensions = denied.errors[0].extensions
    assert missing_actor_extensions is not None
    assert denied_extensions is not None
    assert missing_actor_extensions["code"] == "UNAUTHENTICATED"
    assert denied_extensions["code"] == "PERMISSION_DENIED"


@pytest.mark.parametrize("composed", [True, False], ids=["hasura-snake-case", "strawberry-camel-case"])
def test_validation_errors_surface_per_field_extensions(composed: bool) -> None:
    """Validation follows schema naming while nested JSON keys stay verbatim."""

    from angee.graphql.schema import AngeeSchema

    if composed:
        schema = GraphQLSchemas([addon(public={"query": [ValidationQuery]})]).build("public")
        field_result = schema.execute_sync("{ field_errors }")
        plain_result = schema.execute_sync("{ plain_error }")
        names = ("display_name", "client_id", "provider_settings.client_id")
    else:
        schema = AngeeSchema(query=ValidationQuery)
        field_result = schema.execute_sync("{ fieldErrors }")
        plain_result = schema.execute_sync("{ plainError }")
        names = ("displayName", "clientId", "providerSettings.client_id")

    assert field_result.errors is not None
    extensions = field_result.errors[0].extensions
    assert extensions is not None
    assert extensions["code"] == "VALIDATION"
    assert extensions["validationErrors"] == {
        names[0]: ["This field cannot be blank."],
        names[1]: ["This field cannot be blank."],
        names[2]: ["A client ID is required."],
    }
    assert extensions["formErrors"] == ["Provider is misconfigured."]
    assert field_result.errors[0].message == (
        "This field cannot be blank. This field cannot be blank. "
        "A client ID is required. Provider is misconfigured."
    )

    # A non-dict ValidationError carries only a form-level message.
    assert plain_result.errors is not None
    plain_extensions = plain_result.errors[0].extensions
    assert plain_extensions is not None
    assert plain_extensions["validationErrors"] == {}
    assert plain_extensions["formErrors"] == ["Something went wrong."]
    assert plain_result.errors[0].message == "Something went wrong."


def test_unexpected_graphql_errors_hide_exception_details(caplog: pytest.LogCaptureFixture) -> None:
    """Unexpected resolver values do not cross either the response or ordinary logs."""

    schema = GraphQLSchemas([addon(public={"query": [UnexpectedErrorQuery]})]).build("public")

    result = schema.execute_sync("{ failure }")

    assert result.errors is not None
    assert result.errors[0].message == "An unexpected error occurred."
    assert result.errors[0].extensions == {"code": "INTERNAL"}
    assert "top-secret" not in caplog.text
    assert "token=canary" not in caplog.text
    assert "GraphQLError" in caplog.text
    assert "extension-canary" not in caplog.text

    expected = schema.execute_sync("{ expected_failure }")
    assert expected.errors is not None
    assert expected.errors[0].message == "Choose another value."
    assert expected.errors[0].extensions == {"code": "BAD_USER_INPUT"}


def test_request_validation_errors_preserve_client_details_without_logging(caplog: pytest.LogCaptureFixture) -> None:
    """Document validation and coercion keep client diagnostics without logging input values."""

    @strawberry.type
    class Query:
        @strawberry.field
        def echo(self, value: int) -> int:
            return value

    schema = GraphQLSchemas([addon(public={"query": [Query]})]).build("public")
    invalid_value = "not-an-int-secret"

    result = schema.execute_sync(
        "query Q($value: Int!) { echo(value: $value) }",
        variable_values={"value": invalid_value},
    )

    assert result.errors is not None
    assert result.errors[0].formatted == {
        "message": (
            "Variable '$value' has invalid value: "
            "Int cannot represent non-integer value: 'not-an-int-secret'"
        ),
        "locations": [{"line": 1, "column": 9}],
        "extensions": {"code": "BAD_USER_INPUT"},
    }
    assert "Unexpected" not in caplog.text
    assert invalid_value not in caplog.text

    literal_result = schema.execute_sync('{ echo(value: "inline-literal-secret") }')

    assert literal_result.data is None
    assert literal_result.errors is not None
    assert literal_result.errors[0].formatted == {
        "message": 'Int cannot represent non-integer value: "inline-literal-secret"',
        "locations": [{"line": 1, "column": 15}],
    }
    assert not caplog.records


def test_variable_coercion_preserves_custom_scalar_error_code(caplog: pytest.LogCaptureFixture) -> None:
    """The custom scalar owns its coercion error code, including during variable parsing."""

    from strawberry.schema.config import StrawberryConfig

    from angee.graphql.schema import AngeeSchema

    def parse_value(value: Any) -> int:
        raise GraphQLError("Choose another value.", extensions={"code": "CUSTOM_INPUT"})

    @strawberry.type
    class Query:
        @strawberry.field
        def echo(self, value: int) -> int:
            return value

    schema = AngeeSchema(
        query=Query,
        config=StrawberryConfig(
            scalar_map={int: strawberry.scalar(name="CodedInt", serialize=int, parse_value=parse_value)}
        ),
    )
    invalid_value = "custom-scalar-secret"

    result = schema.execute_sync(
        "query Q($value: CodedInt!) { echo(value: $value) }",
        variable_values={"value": invalid_value},
    )

    assert result.errors is not None
    assert result.errors[0].path is None
    assert result.errors[0].extensions == {"code": "CUSTOM_INPUT"}
    assert "Choose another value." in result.errors[0].message
    assert invalid_value not in caplog.text


@pytest.mark.parametrize("located", [False, True], ids=["raised", "located"])
def test_unexpected_graphql_errors_log_once_without_exception_or_request_values(
    located: bool, caplog: pytest.LogCaptureFixture,
) -> None:
    """A resolver failure is one record of its class, path and frames.

    The record carries neither the exception's value nor the request: printing a
    ``GraphQLError`` quotes the document at its location, so a token written inline
    would reach the log, and so would a variable. An error raised already located
    is logged the same way.
    """

    secret, inline, variable = "secret-token-xyz", "inline-token-canary", "variable-note-canary"

    def raise_provider_failure(info: strawberry.Info) -> bool:
        if located:
            raise GraphQLError(secret, path=info.path.as_list())
        raise RuntimeError(secret)

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def redeem(self, info: strawberry.Info, token: str, note: str) -> bool:
            return raise_provider_failure(info)

    schema = GraphQLSchemas([addon(public={"query": [HelloQuery], "mutation": [Mutation]})]).build("public")

    result = schema.execute_sync(
        f'mutation Redeem($note: String!) {{ redeem(token: "{inline}", note: $note) }}',
        variable_values={"note": variable},
    )

    assert result.errors is not None
    assert result.errors[0].message == "An unexpected error occurred."
    assert result.errors[0].extensions == {"code": "INTERNAL"}
    assert result.errors[0].original_error is None
    [record] = caplog.records
    assert (record.name, record.levelno, record.exc_info) == ("angee.graphql.schema", logging.ERROR, None)
    diagnostic = record.getMessage()
    assert ("GraphQLError" if located else "RuntimeError") in diagnostic
    assert "['redeem']" in diagnostic
    assert __file__ in diagnostic
    assert "in raise_provider_failure" in diagnostic
    assert ("raise GraphQLError(secret" if located else "raise RuntimeError(secret)") in diagnostic
    _assert_record_omits(record, caplog, secret, inline, variable)


def test_non_null_violations_log_once_without_request_values(caplog: pytest.LogCaptureFixture) -> None:
    """graphql-core's own field error is sanitized and logged once, like a resolver's.

    A resolver returning ``None`` for a non-null field fails in graphql-core, which
    raises a ``TypeError`` and wraps it with the field's path; the client gets
    ``INTERNAL`` and the record quotes nothing from the request.
    """

    inline, variable = "inline-token-canary", "variable-note-canary"

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def redeem(self, token: str, note: str) -> bool:
            return cast(bool, None)

    schema = GraphQLSchemas([addon(public={"query": [HelloQuery], "mutation": [Mutation]})]).build("public")

    result = schema.execute_sync(
        f'mutation Redeem($note: String!) {{ redeem(token: "{inline}", note: $note) }}',
        variable_values={"note": variable},
    )

    assert result.data is None
    assert result.errors is not None
    assert result.errors[0].message == "An unexpected error occurred."
    assert result.errors[0].extensions == {"code": "INTERNAL"}
    assert result.errors[0].original_error is None
    [record] = caplog.records
    assert (record.name, record.levelno, record.exc_info) == ("angee.graphql.schema", logging.ERROR, None)
    diagnostic = record.getMessage()
    assert "(TypeError) at path ['redeem']" in diagnostic
    assert "in complete_value" in diagnostic
    _assert_record_omits(record, caplog, inline, variable)


def _assert_record_omits(record: logging.LogRecord, caplog: pytest.LogCaptureFixture, *values: str) -> None:
    """No rendering of the record, nor the captured log text, carries any of ``values``."""

    texts = (record.getMessage(), str(record.msg), repr(record.args), logging.Formatter().format(record), caplog.text)
    for value in values:
        assert not [text for text in texts if value in text], value


def test_graphql_identity_exports_public_node() -> None:
    """The framework exposes one public node seam."""

    from angee.graphql.node import AngeeNode

    definition = strawberry.types.get_object_definition(AngeeNode)
    assert definition is not None
    assert definition.name == "Node"


@isolate_apps()
def test_rebac_graphql_types_require_rebac_default_manager() -> None:
    """GraphQL-exposed REBAC models fail fast without the native query contract."""

    class UnmanagedThing(RebacMixin):
        """Invalid model confined to this test's native app registry."""

        objects = models.Manager()
        name = models.CharField(max_length=32)

        class Meta:
            app_label = "tests"
            rebac_resource_type = "tests/unmanaged"

    @strawberry.type
    class UnmanagedThingType:
        """GraphQL type exposing the deliberately unsafe model."""

        name: str
        __strawberry_django_definition__ = type("DjangoDefinition", (), {"model": UnmanagedThing})()

    assert isinstance(ManagedThing._default_manager, RebacManager)
    GraphQLSchemas(
        [
            addon(
                public={
                    "query": [HelloQuery],
                    "types": [ManagedThingType],
                }
            )
        ]
    ).build("public")

    with pytest.raises(ImproperlyConfigured, match="RebacQuerySet"):
        GraphQLSchemas(
            [
                addon(
                    public={
                        "query": [HelloQuery],
                        "types": [UnmanagedThingType],
                    }
                )
            ]
        ).build("public")


def test_rebac_query_contract_accepts_django_as_manager() -> None:
    """A native queryset-generated manager retains its model and actor policy."""

    assert not isinstance(OwnedRow._default_manager, RebacManager)
    actor = SubjectRef("auth/user", "123")
    rows = require_rebac_queryset(OwnedRow).with_actor(actor)
    assert rows.model is OwnedRow
    assert rows.actor() == actor
    assert type(rows) is type(OwnedRow._default_manager.get_queryset())


def test_choice_enum_value_descriptions_come_from_django_labels() -> None:
    """Django choice labels are copied onto Strawberry enum values before build."""

    schema = GraphQLSchemas(
        [
            addon(
                public={
                    "query": [HelloQuery],
                    "types": [WorkflowItemType],
                }
            )
        ]
    ).build("public")

    item_type = schema._schema.get_type("WorkflowItemType")
    assert isinstance(item_type, GraphQLObjectType)
    state_enum = get_named_type(item_type.fields["state"].type)
    assert isinstance(state_enum, GraphQLEnumType)
    assert state_enum.values["DRAFT"].description == "Draft"
    assert state_enum.values["IN_REVIEW"].description == "In Review"
    priority_enum = get_named_type(item_type.fields["priority"].type)
    assert isinstance(priority_enum, GraphQLEnumType)
    assert priority_enum.values["LOW"].description == "Low"
    assert priority_enum.values["HIGH"].description == "High Priority"


def test_state_field_accepts_graphql_enum_member_names() -> None:
    """StateField owns enum-name to stored-value normalization."""

    field = WorkflowItem._meta.get_field("state")

    assert field.to_python("DRAFT") == WorkflowItem.State.DRAFT
    assert field.to_python("IN_REVIEW") == WorkflowItem.State.IN_REVIEW
    assert field.to_python("draft") == WorkflowItem.State.DRAFT
    with pytest.raises(ValidationError):
        field.to_python("MISSING")


@pytest.mark.parametrize(("state", "expected"), [(None, None), ("enabled", "ENABLED")])
def test_nullable_state_auto_preserves_native_enum_across_schema_builds(
    state: str | None,
    expected: str | None,
) -> None:
    """Native nullable enum projection preserves model metadata and values."""

    @strawberry_django.type(OptionalWorkflowItem)
    class OptionalWorkflowItemType:
        state: strawberry.auto
        nullable_state: strawberry.auto

    @strawberry.type
    class Query:
        @strawberry.field(graphql_type=OptionalWorkflowItemType)
        def item(self) -> Any:
            return OptionalWorkflowItem(state=state, nullable_state=state)

    for _ in range(2):
        schema = AngeeSchema(query=Query)
        enum = schema._schema.get_type("OptionalWorkflowState")
        assert isinstance(enum, GraphQLEnumType)
        assert enum.description == "An explicitly named state."
        item = schema._schema.get_type("OptionalWorkflowItemType")
        assert isinstance(item, GraphQLObjectType)
        assert all(field.type is enum for field in item.fields.values())
        query = "{ item { state nullableState } }"
        results = [asyncio.run(schema.execute(query)), schema.execute_sync(query)]
        for result in results:
            assert result.errors is None
            assert result.data == {"item": {"state": expected, "nullableState": expected}}


def test_build_schema_includes_mutation_root() -> None:
    """A mutation bucket becomes the schema mutation root."""

    schema = GraphQLSchemas([addon(public={"query": [HelloQuery], "mutation": [PingMutation]})]).build("public")

    result = schema.execute_sync("mutation { ping }")

    assert result.errors is None
    assert result.data == {"ping": "pong"}


def test_render_sdl_prints_each_schema() -> None:
    """Named schemas render to deterministic SDL strings."""

    rendered = GraphQLSchemas(
        [
            addon(public={"query": [HelloQuery]}),
            addon(console={"query": [WorldQuery]}),
        ]
    ).render_sdl()

    assert set(rendered) == {"public", "console"}
    assert "hello: String!" in rendered["public"]
    assert "world: String!" in rendered["console"]


def test_surface_shared_across_named_schemas_renders() -> None:
    """A query surface reused in two schemas keeps independent fields.

    Field extensions may mutate their field in place when a schema is built; a
    surface contributed to more than one named schema must not hand the same
    field object to two builds.
    """

    rendered = GraphQLSchemas([addon(public={"query": [NodeQuery]}, console={"query": [NodeQuery]})]).render_sdl()

    assert "thing: ThingType" in rendered["public"]
    assert "thing: ThingType" in rendered["console"]


def test_build_schema_unknown_name_lists_available() -> None:
    """An unknown schema name reports the names that do exist."""

    with pytest.raises(ImproperlyConfigured, match="available schemas"):
        GraphQLSchemas([addon(public={"query": [HelloQuery]})]).build("console")


def test_build_schema_requires_query_root() -> None:
    """A schema without any query contribution fails fast."""

    with pytest.raises(ImproperlyConfigured, match="no query root"):
        GraphQLSchemas([addon(public={"mutation": [PingMutation]})]).build("public")


def test_concurrent_first_build_is_shared() -> None:
    """Concurrent cold consumers receive one successfully cached schema build."""

    schemas = GraphQLSchemas([addon(public={"query": [HelloQuery]})])
    callers = Barrier(8)

    def concurrent_build(name: str) -> strawberry.Schema:
        callers.wait()
        return schemas.build(name)

    with ThreadPoolExecutor(max_workers=8) as executor:
        built = list(executor.map(concurrent_build, ["public"] * 8))

    assert all(schema is built[0] for schema in built)


def test_failed_build_is_retryable() -> None:
    """A failed cold build leaves no partial cache entry behind."""

    schemas = GraphQLSchemas([addon(public={"mutation": [PingMutation]})])
    with pytest.raises(ImproperlyConfigured, match="no query root"):
        schemas.build("public")

    schemas.parts["public"] = GraphQLSchemas([addon(public={"query": [HelloQuery]})]).parts["public"]
    assert schemas.build("public").execute_sync("{ hello }").data == {"hello": "hi"}


def test_publisher_projection_unions_finalized_named_resources() -> None:
    """Server metadata keeps aliases/FK attnames, even from a non-publishing bucket."""

    schemas = GraphQLSchemas([addon(public={"query": [HelloQuery]}, console={"query": [WorldQuery]})])
    public_resource = SimpleNamespace(
        model=GatedWriteThing,
        capabilities=("changes",),
        fields=(SimpleNamespace(readable=True, model_field_name="owner"),),
    )
    console_resource = SimpleNamespace(
        model=GatedWriteThing,
        capabilities=(),
        fields=(SimpleNamespace(readable=True, model_field_name="name"),
                SimpleNamespace(readable=False, model_field_name="secret")),
    )
    schemas._builds.update({
        "public": cast(strawberry.Schema, SimpleNamespace(angee_resources=(public_resource,))),
        "console": cast(strawberry.Schema, SimpleNamespace(angee_resources=(console_resource,))),
    })
    assert schemas.render_publishers() == {
        GatedWriteThing._meta.label_lower: ["name", "owner", "owner_id"],
    }
    assert schemas.render_publishers() == schemas.render_publishers()


def test_warm_schema_reads_do_not_wait_for_build_lock() -> None:
    """The live schema's existing warm-cache fast path stays independent of cold builds."""

    schemas = GraphQLSchemas([addon(public={"query": [HelloQuery]})])
    cached_schema = cast(strawberry.Schema, SimpleNamespace())
    schemas._builds["public"] = cached_schema
    lock_acquired = Event()
    release_lock = Event()

    def hold_build_lock() -> None:
        with schemas._build_lock:
            lock_acquired.set()
            release_lock.wait()

    with ThreadPoolExecutor(max_workers=2) as executor:
        holder = executor.submit(hold_build_lock)
        assert lock_acquired.wait(timeout=1)
        warm = executor.submit(schemas.build, "public")
        try:
            assert warm.result(timeout=1) is cached_schema
        finally:
            release_lock.set()
        holder.result(timeout=1)


def test_merge_root_field_collision() -> None:
    """Two surfaces claiming the same root field fail fast."""

    @strawberry.type
    class OtherHello:
        @strawberry.field
        def hello(self) -> str:
            return "shadow"

    with pytest.raises(ImproperlyConfigured, match="contributed by both"):
        GraphQLSchemas(
            [
                addon(public={"query": [HelloQuery]}),
                addon(public={"query": [OtherHello]}),
            ]
        ).build("public")


def test_default_schema_name_is_public() -> None:
    """The default live schema remains the public schema."""

    assert DEFAULT_SCHEMA_NAME == "public"


def test_empty_addons_contribute_no_schemas() -> None:
    """No contributions means no names and no parts."""

    empty: list[Any] = []
    schemas = GraphQLSchemas(empty)
    assert schemas.parts == {}
    assert schemas.names() == ()
