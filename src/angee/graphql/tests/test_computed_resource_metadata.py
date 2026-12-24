"""Stage 0: ``_finalize_data_resource`` supports computed (non-model) resources.

A computed resource has no Django model — it passes ``model=None`` and a dotted
``app.model`` label. Pydantic excludes the internal model handle from
serialization, so the payload is identical to a model-backed resource.
"""

from __future__ import annotations

import dataclasses
import re
from datetime import date
from decimal import Decimal

import pytest
import strawberry
from django.core.exceptions import ImproperlyConfigured
from strawberry_django_hasura import hasura_config
from strawberry_django_hasura.comparisons import IntComparison, StringComparison

from angee.graphql.data.contracts import (
    DataResourceMetadata,
    DataResourceRoots,
    DataResourceSubtitleMetadata,
    DataResourceTypeNames,
)
from angee.graphql.data.metadata import (
    DataResourceContribution,
    DataResourcePolicy,
    attach_data_resource_contribution,
)
from angee.graphql.data.metadata import (
    _finalize_data_resource as _project_final_data_resource,
)
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.schemas import schema_addon as SchemaAddon


@strawberry.type
class SubtitleBodyType:
    """Nested projection used by subtitle selection-path tests."""

    word_count: int


@strawberry.type
class SearchLabelType:
    friendly_name: str = strawberry.field(name="friendly_label")


@strawberry.type
class SubtitlePageType:
    """Computed projection used by subtitle selection-path tests."""

    created_at: str
    published_at: str
    title: str
    markdown: SubtitleBodyType


@strawberry.type
class ComputedMetadataProbeQuery:
    """Query root anchoring final-schema computed metadata fixtures."""

    ready: bool = True


def _finalize_data_resource(
    *,
    node_type: type | None = None,
    extra_types: tuple[type, ...] = (),
    type_names: DataResourceTypeNames,
    **kwargs: object,
) -> DataResourceMetadata:
    """Project a focused fixture through a real graphql-core schema."""

    active_type_names = type_names
    if node_type is not None and type_names.node is None:
        from angee.graphql.data.metadata import resource_type_name

        active_type_names = dataclasses.replace(
            type_names,
            node=resource_type_name(node_type),
        )
    schema = strawberry.Schema(
        query=ComputedMetadataProbeQuery,
        types=[*([] if node_type is None else [node_type]), *extra_types],
        config=hasura_config(),
    )
    return _project_final_data_resource(
        graphql_schema=schema._schema,
        type_names=active_type_names,
        **kwargs,
    )


def test_computed_resource_metadata_is_model_optional() -> None:
    """A computed resource builds metadata with ``model=None`` and a dotted label."""

    @strawberry.type(name="PlatformAddon")
    class PlatformAddonType:
        id: strawberry.ID
        label: str
        model_count: int

    metadata = _finalize_data_resource(
        model=None,
        model_label="platform.addon",
        node_type=PlatformAddonType,
        roots=DataResourceRoots(
            list_name="platform_addons",
            aggregate_name="platform_addons_aggregate",
        ),
        type_names=DataResourceTypeNames(
            query="platform_addons_Query",
            node="PlatformAddon",
            filter="platform_addons_bool_exp",
            order="platform_addons_order_by",
        ),
        capabilities=("list", "aggregate"),
        public_id_field="id",
        filter_fields=("id", "label"),
        order_fields=("label",),
    )

    assert metadata.model is None
    assert metadata.model_label == "platform.addon"
    assert (metadata.app_label, metadata.model_name) == ("platform", "addon")
    assert metadata.roots.list_name == "platform_addons"
    assert metadata.record_representation == "label"
    # Fields derive from the node surface even with no Django model behind it.
    field_names = {field.name for field in metadata.fields}
    assert {"id", "label", "model_count"} <= field_names

    [wire] = [item.as_wire(schema_name="console") for item in (metadata,)]
    assert "model" not in wire  # the Python model handle never reaches the wire
    assert wire["modelLabel"] == "platform.addon"
    assert wire["recordRepresentation"] == "label"
    assert wire["roots"]["list"] == "platform_addons"


def test_resource_metadata_accepts_validated_authored_record_representation() -> None:
    """A resource owner may override display-field heuristics through the final schema."""

    @strawberry.type(name="RepresentationProbe")
    class RepresentationProbeType:
        id: strawberry.ID
        display_name: str
        friendly_name: str = strawberry.field(name="friendly_label")

    metadata = _finalize_data_resource(
        model=None,
        model_label="platform.representation_probe",
        node_type=RepresentationProbeType,
        roots=DataResourceRoots(list_name="representation_probes"),
        type_names=DataResourceTypeNames(query="representation_probes_Query"),
        capabilities=("list",),
        public_id_field="id",
        record_representation="friendly_name",
    )

    assert metadata.record_representation == "friendly_label"


def test_resource_metadata_projects_validated_record_search_fields() -> None:
    """Search fields retain final aliases and executable text-filter support."""

    @strawberry.type(name="SearchProbe")
    class SearchProbeType:
        id: strawberry.ID
        friendly_name: str = strawberry.field(name="friendly_label")

    @strawberry.input(name="search_probes_bool_exp")
    class SearchProbeWhere:
        friendly_name: StringComparison | None = strawberry.field(
            name="friendly_label",
            default=None,
        )

    metadata = _finalize_data_resource(
        model=None,
        model_label="platform.search_probe",
        node_type=SearchProbeType,
        extra_types=(SearchProbeWhere,),
        roots=DataResourceRoots(list_name="search_probes"),
        type_names=DataResourceTypeNames(
            query="search_probes_Query",
            filter="search_probes_bool_exp",
        ),
        capabilities=("list",),
        public_id_field="id",
        filter_fields=("friendly_name",),
        record_search_fields=("friendly_name",),
    )

    search_filter = metadata.query.fields["friendly_label"].filter
    assert metadata.record_search_fields == ("friendly_label",)
    assert search_filter is not None
    assert "iContains" in search_filter.operators


def test_resource_search_uses_the_query_owners_nested_aliases() -> None:
    """A readable nested filter is searchable under its canonical output path."""

    @strawberry.type
    class NestedSearchProbe:
        id: strawberry.ID
        owner: SearchLabelType

    @strawberry.input
    class NestedSearchWhere:
        owner__friendly_name: StringComparison | None = None
        hidden: StringComparison | None = None

    def metadata(search_fields: tuple[str, ...]) -> DataResourceMetadata:
        return _finalize_data_resource(
            model=None,
            model_label="platform.nested_search",
            node_type=NestedSearchProbe,
            extra_types=(NestedSearchWhere,),
            roots=DataResourceRoots(list_name="nested_search"),
            type_names=DataResourceTypeNames(query="NestedSearchQuery", filter="NestedSearchWhere"),
            capabilities=("list",),
            public_id_field="id",
            filter_fields=("owner__friendly_name", "hidden"),
            record_search_fields=search_fields,
        )

    resource = metadata(("owner__friendly_name",))
    assert resource.record_search_fields == ("owner.friendly_label",)
    field = resource.query.fields["owner.friendly_label"]
    assert field.row.path == "owner.friendly_label"
    assert field.filter.field == "owner__friendly_name"
    assert "iContains" in field.filter.operators
    with pytest.raises(ImproperlyConfigured, match="hidden.*not a readable, filterable String"):
        metadata(("hidden",))


def test_resource_metadata_projects_validated_context_fields() -> None:
    """Header facts retain final GraphQL aliases and declaration order."""

    @strawberry.type(name="ContextProbe")
    class ContextProbeType:
        id: strawberry.ID
        amount: Decimal
        due_on: date = strawberry.field(name="dueOn")

    metadata = _finalize_data_resource(
        model=None,
        model_label="platform.context_probe",
        node_type=ContextProbeType,
        roots=DataResourceRoots(list_name="context_probes"),
        type_names=DataResourceTypeNames(query="context_probes_Query"),
        capabilities=("list",),
        public_id_field="id",
        context_fields=("amount", "due_on"),
    )

    assert metadata.context_fields == ("amount", "dueOn")


def test_resource_metadata_resolves_summary_fields_for_the_server_only() -> None:
    """A row summary keeps final aliases and order, refuses an unreadable field, and stays off the artifact."""

    @strawberry.type(name="SummaryProbe")
    class SummaryProbeType:
        id: strawberry.ID
        title: str
        due_on: date = strawberry.field(name="dueOn")

    def metadata(summary_fields: tuple[str, ...]) -> DataResourceMetadata:
        return _finalize_data_resource(
            model=None,
            model_label="platform.summary_probe",
            node_type=SummaryProbeType,
            roots=DataResourceRoots(list_name="summary_probes"),
            type_names=DataResourceTypeNames(query="summary_probes_Query"),
            capabilities=("list",),
            public_id_field="id",
            summary_fields=summary_fields,
        )

    resource = metadata(("title", "due_on"))
    assert resource.summary_fields == ("title", "dueOn")
    wire = resource.as_wire(schema_name="console")
    assert "summaryFields" not in wire and "summary_fields" not in wire
    with pytest.raises(ImproperlyConfigured, match="unreadable summary_fields.*missing"):
        metadata(("title", "missing"))


def test_resource_metadata_rejects_unknown_context_fields() -> None:
    """A header fact must be readable from the final node projection."""

    @strawberry.type(name="InvalidContextProbe")
    class InvalidContextProbeType:
        id: strawberry.ID

    with pytest.raises(ImproperlyConfigured, match="unreadable context_fields.*missing"):
        _finalize_data_resource(
            model=None,
            model_label="platform.invalid_context_probe",
            node_type=InvalidContextProbeType,
            roots=DataResourceRoots(list_name="invalid_context_probes"),
            type_names=DataResourceTypeNames(query="invalid_context_probes_Query"),
            capabilities=("list",),
            public_id_field="id",
            context_fields=("missing",),
        )


def test_resource_metadata_rejects_invalid_record_search_fields() -> None:
    """A search declaration cannot target absent or non-text comparison fields."""

    @strawberry.type(name="InvalidSearchProbe")
    class InvalidSearchProbeType:
        id: strawberry.ID
        count: int

    @strawberry.input(name="invalid_search_probes_bool_exp")
    class InvalidSearchProbeWhere:
        count: IntComparison | None = None

    with pytest.raises(
        ImproperlyConfigured,
        match="search field 'count'.*not a readable, filterable String with iContains",
    ):
        _finalize_data_resource(
            model=None,
            model_label="platform.invalid_search_probe",
            node_type=InvalidSearchProbeType,
            extra_types=(InvalidSearchProbeWhere,),
            roots=DataResourceRoots(list_name="invalid_search_probes"),
            type_names=DataResourceTypeNames(
                query="invalid_search_probes_Query",
                filter="invalid_search_probes_bool_exp",
            ),
            capabilities=("list",),
            public_id_field="id",
            filter_fields=("count",),
            record_search_fields=("count",),
        )

    with pytest.raises(
        ImproperlyConfigured,
        match="declares record_search_fields outside its filter input",
    ):
        _finalize_data_resource(
            model=None,
            model_label="platform.invalid_search_probe",
            node_type=InvalidSearchProbeType,
            extra_types=(InvalidSearchProbeWhere,),
            roots=DataResourceRoots(list_name="invalid_search_probes"),
            type_names=DataResourceTypeNames(
                query="invalid_search_probes_Query",
                filter="invalid_search_probes_bool_exp",
            ),
            capabilities=("list",),
            public_id_field="id",
            record_search_fields=("missing",),
        )


def test_resource_metadata_rejects_non_string_record_representation() -> None:
    """An authored record label must resolve to one readable String scalar."""

    @strawberry.type(name="InvalidRepresentationProbe")
    class InvalidRepresentationProbeType:
        id: strawberry.ID
        count: int

    with pytest.raises(
        ImproperlyConfigured,
        match="record_representation 'count', which is not a readable String field",
    ):
        _finalize_data_resource(
            model=None,
            model_label="platform.invalid_representation_probe",
            node_type=InvalidRepresentationProbeType,
            roots=DataResourceRoots(list_name="invalid_representation_probes"),
            type_names=DataResourceTypeNames(query="invalid_representation_probes_Query"),
            capabilities=("list",),
            public_id_field="id",
            record_representation="count",
        )

    with pytest.raises(
        ImproperlyConfigured,
        match="record_representation 'missing', which is not a readable String field",
    ):
        _finalize_data_resource(
            model=None,
            model_label="platform.invalid_representation_probe",
            node_type=InvalidRepresentationProbeType,
            roots=DataResourceRoots(list_name="invalid_representation_probes"),
            type_names=DataResourceTypeNames(query="invalid_representation_probes_Query"),
            capabilities=("list",),
            public_id_field="id",
            record_representation="missing",
        )


def test_resource_metadata_row_model_defaults_to_server() -> None:
    """A resource defaults to the server row model and emits it as ``rowModel``."""

    metadata = _finalize_data_resource(
        model=None,
        model_label="platform.addon",
        roots=DataResourceRoots(list_name="platform_addons"),
        type_names=DataResourceTypeNames(),
        capabilities=("list",),
    )

    assert metadata.row_model == "server"
    [wire] = [item.as_wire(schema_name="console") for item in (metadata,)]
    assert wire["rowModel"] == "server"


def test_resource_metadata_row_model_client_reaches_wire() -> None:
    """A computed resource marks itself ``client`` on the wire."""

    metadata = _finalize_data_resource(
        model=None,
        model_label="platform.addon",
        roots=DataResourceRoots(list_name="platform_addons"),
        type_names=DataResourceTypeNames(),
        capabilities=("list",),
        row_model="client",
    )

    assert metadata.row_model == "client"
    [wire] = [item.as_wire(schema_name="console") for item in (metadata,)]
    assert wire["rowModel"] == "client"


def test_computed_resource_metadata_requires_label_without_model() -> None:
    """Without a model, the dotted ``model_label`` is mandatory."""

    with pytest.raises(ImproperlyConfigured):
        _finalize_data_resource(
            model=None,
            roots=DataResourceRoots(list_name="x"),
            type_names=DataResourceTypeNames(),
            capabilities=("list",),
        )


def test_resource_subtitle_contributions_compose_by_semantic_fact() -> None:
    """Distinct subtitle facts compose while each semantic slot remains singular."""

    @strawberry.type
    class CreatedQuery:
        created_marker: str

    @strawberry.type
    class WordsQuery:
        words_marker: str

    attach_data_resource_contribution(
        CreatedQuery,
        DataResourceContribution(
            model=None,
            model_label="knowledge.page",
            roots=DataResourceRoots(list_name="pages"),
            type_names=DataResourceTypeNames(node="SubtitlePageType"),
            capabilities=("list",),
            policy=DataResourcePolicy(
                subtitle=DataResourceSubtitleMetadata(created="created_at")
            ),
        ),
    )
    attach_data_resource_contribution(
        WordsQuery,
        DataResourceContribution(
            model=None,
            model_label="knowledge.page",
            roots=DataResourceRoots(detail_name="pages_by_pk"),
            type_names=DataResourceTypeNames(node="SubtitlePageType"),
            capabilities=("detail",),
            policy=DataResourcePolicy(
                subtitle=DataResourceSubtitleMetadata(word_count="markdown.word_count")
            ),
        ),
    )
    [merged] = GraphQLSchemas(
        [
            SchemaAddon(
                {
                    "public": {
                        "query": [CreatedQuery, WordsQuery],
                        "types": [SubtitlePageType],
                    }
                }
            )
        ]
    ).build("public").angee_resources

    assert merged.subtitle == DataResourceSubtitleMetadata(
        created="created_at",
        word_count="markdown.word_count",
    )


def test_resource_subtitle_collision_fails_fast() -> None:
    """Conflicting owners of one semantic subtitle fact cannot silently win."""

    @strawberry.type(name="CreatedSubtitleContribution")
    class CreatedSubtitleContribution:
        created_marker: str

    @strawberry.type(name="PublishedSubtitleContribution")
    class PublishedSubtitleContribution:
        published_marker: str

    def contribution(path: str, surface: type) -> None:
        attach_data_resource_contribution(
            surface,
            DataResourceContribution(
                model=None,
                model_label="knowledge.page",
                roots=DataResourceRoots(),
                type_names=DataResourceTypeNames(node="SubtitlePageType"),
                capabilities=(),
                policy=DataResourcePolicy(
                    subtitle=DataResourceSubtitleMetadata(created=path)
                ),
            ),
        )

    with pytest.raises(
        ImproperlyConfigured,
        match=(
            "conflicting subtitle.created: 'created_at' from CreatedSubtitleContribution "
            "and 'published_at' from PublishedSubtitleContribution"
        ),
    ):
        contribution("created_at", CreatedSubtitleContribution)
        contribution("published_at", PublishedSubtitleContribution)
        GraphQLSchemas(
            [
                SchemaAddon(
                    {
                        "public": {
                            "query": [CreatedSubtitleContribution, PublishedSubtitleContribution],
                            "types": [SubtitlePageType],
                        }
                    }
                )
            ]
        ).build("public")


def test_resource_row_model_collision_names_both_contributors() -> None:
    """The row-model singleton reports both contributing schema surfaces."""

    @strawberry.type(name="ServerRowsContribution")
    class ServerRowsContribution:
        server_marker: str

    @strawberry.type(name="ClientRowsContribution")
    class ClientRowsContribution:
        client_marker: str

    def contribution(row_model: str, surface: type) -> None:
        attach_data_resource_contribution(
            surface,
            DataResourceContribution(
                model=None,
                model_label="platform.addon",
                roots=DataResourceRoots(),
                type_names=DataResourceTypeNames(node="SubtitlePageType"),
                capabilities=(),
                policy=DataResourcePolicy(row_model=row_model),
            ),
        )

    with pytest.raises(
        ImproperlyConfigured,
        match=(
            "conflicting row_model: 'server' from ServerRowsContribution "
            "and 'client' from ClientRowsContribution"
        ),
    ):
        contribution("server", ServerRowsContribution)
        contribution("client", ClientRowsContribution)
        GraphQLSchemas(
            [
                SchemaAddon(
                    {
                        "public": {
                            "query": [ServerRowsContribution, ClientRowsContribution],
                            "types": [SubtitlePageType],
                        }
                    }
                )
            ]
        ).build("public")


def test_resource_policy_empty_allowlist_conflicts_with_nonempty_owner() -> None:
    """An explicit empty policy is a real declaration, not an abstention."""

    @strawberry.type
    class EmptyPolicyQuery:
        empty_marker: str

    @strawberry.type
    class NamedPolicyQuery:
        named_marker: str

    for surface, fields in (
        (EmptyPolicyQuery, ()),
        (NamedPolicyQuery, ("title",)),
    ):
        attach_data_resource_contribution(
            surface,
            DataResourceContribution(
                model=None,
                model_label="knowledge.page",
                type_names=DataResourceTypeNames(node="SubtitlePageType"),
                policy=DataResourcePolicy(filter_fields=fields),
            ),
        )

    with pytest.raises(
        ImproperlyConfigured,
        match="conflicting filter_fields from EmptyPolicyQuery and NamedPolicyQuery",
    ):
        GraphQLSchemas(
            [
                SchemaAddon(
                    {
                        "public": {
                            "query": [EmptyPolicyQuery, NamedPolicyQuery],
                            "types": [SubtitlePageType],
                        }
                    }
                )
            ]
        ).build("public")


def test_resource_subtitle_rejects_malformed_selection_path() -> None:
    """Subtitle declarations use GraphQL dotted selection-path grammar."""

    with pytest.raises(ImproperlyConfigured, match="invalid subtitle.word_count selection path"):
        _finalize_data_resource(
            model=None,
            model_label="knowledge.page",
            node_type=SubtitlePageType,
            roots=DataResourceRoots(),
            type_names=DataResourceTypeNames(),
            capabilities=(),
            subtitle=DataResourceSubtitleMetadata(word_count="markdown..word_count"),
        )


@pytest.mark.parametrize(
    "path",
    ("missing", "markdown.missing"),
)
def test_resource_subtitle_rejects_unknown_selection_path(path: str) -> None:
    """Flat and nested subtitle paths must resolve against the node projection."""

    with pytest.raises(
        ImproperlyConfigured,
        match=rf"knowledge\.page.*{re.escape(path)}",
    ):
        _finalize_data_resource(
            model=None,
            model_label="knowledge.page",
            node_type=SubtitlePageType,
            roots=DataResourceRoots(),
            type_names=DataResourceTypeNames(),
            capabilities=(),
            subtitle=DataResourceSubtitleMetadata(word_count=path),
        )


def test_resource_subtitle_rejects_scalar_mid_path() -> None:
    """A dotted subtitle path cannot descend through a projected scalar."""

    with pytest.raises(
        ImproperlyConfigured,
        match=r"knowledge\.page.*title\.word_count.*non-object",
    ):
        _finalize_data_resource(
            model=None,
            model_label="knowledge.page",
            node_type=SubtitlePageType,
            roots=DataResourceRoots(),
            type_names=DataResourceTypeNames(),
            capabilities=(),
            subtitle=DataResourceSubtitleMetadata(word_count="title.word_count"),
        )
