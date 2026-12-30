"""GraphQL projection and attachment of neutral data-surface descriptions."""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, TypeVar, cast

from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured
from django.db import models
from rebac.resources import model_for_resource_type, model_resource_type
from strawberry_django_hasura import HasuraResource

from angee.base.fields import ImplClassField
from angee.base.lineage import concrete_child_models, nearest_lineage_model
from angee.base.models.base import AngeeModel
from angee.base.models.merge import MergeableMixin
from angee.base.models.refs import RecordRefMixin, record_edges_by_target
from angee.base.permissions import declared_rebac_definition
from angee.base.refs import generic_pointer_model
from angee.graphql.access import is_gated_read_axis
from angee.graphql.constants import PUBLIC_ID_FIELD_NAME
from angee.graphql.data import contracts as data_contract
from angee.graphql.data.final_schema import final_schema_references
from angee.graphql.data.query import ResourceQueryProjection
from angee.graphql.data.resource_fields import (
    PREFERRED_DISPLAY_FIELDS,
    final_aggregate_wire_fields,
    final_input_extension_fields,
    final_input_only_resource_fields,
    final_input_policy_fields,
    final_input_wire_fields,
    final_required_input_wire_fields,
    final_resource_fields,
    final_wire_field_names,
    require_final_selection_path,
    require_unique_resource_fields,
    resource_relation_surface,
    resource_string_field_names,
    resource_type_name,
    resource_wire_field_name,
    resource_wire_field_names,
)
from angee.graphql.introspection import (
    FieldPathError,
    is_to_one_relation,
    require_field_for_path,
)
from graphql import GraphQLSchema, get_named_type

__all__ = [
    "attach_data_resource_contribution",
    "data_resource_contributions",
    "DataResourceContribution",
    "DataResourcePolicy",
    "finalize_data_resources",
    "readable_model_field_names",
    "relation_group_by_fields",
    "relation_label_axes",
    "resource_type_name",
    "resource_wire_field_name",
    "resource_wire_field_names",
]

DATA_RESOURCE_CONTRIBUTIONS_ATTR = "__angee_data_resource_contributions__"


@dataclass(frozen=True, slots=True)
class DataResourcePolicy:
    """Angee-only resource policy not recoverable from a composed schema."""

    filter_fields: tuple[str, ...] | None = None
    order_fields: tuple[str, ...] | None = None
    aggregate_fields: tuple[str, ...] | None = None
    group_by_fields: tuple[str, ...] | None = None
    query_axes: tuple[data_contract.DataQueryAxis, ...] | None = None
    filter_operators: tuple[str, ...] | None = None
    non_null_filter_fields: tuple[str, ...] | None = None
    aggregate_measures: tuple[data_contract.DataAggregateMeasureMetadata, ...] | None = None
    default_measures: tuple[data_contract.DataAggregateMeasureMetadata, ...] | None = None
    revision_fields: tuple[str, ...] | None = None
    lines_declaration: object | None = None
    save_argument_names: tuple[str, ...] | None = None
    subtitle: data_contract.DataResourceSubtitleMetadata | None = None
    record_representation: str | None = None
    record_search_fields: tuple[str, ...] | None = None
    context_fields: tuple[str, ...] | None = None
    summary_fields: tuple[str, ...] | None = None
    public_id_field: str | None = None
    subject_field: str | None = None
    row_model: str | None = None
    history: bool | None = None
    """Whether the contributing schema exposes readable history for this model."""


@dataclass(frozen=True, slots=True)
class DataResourceContribution:
    """Native/authored GraphQL references plus a small Angee policy delta."""

    model: type[models.Model] | None
    model_label: str
    origin: str = ""
    native_resource: HasuraResource | None = None
    roots: data_contract.DataResourceRoots = field(default_factory=data_contract.DataResourceRoots)
    type_names: data_contract.DataResourceTypeNames = field(default_factory=data_contract.DataResourceTypeNames)
    capabilities: tuple[str, ...] = ()
    policy: DataResourcePolicy = field(default_factory=DataResourcePolicy)
    compile_filter: Callable[[Any], Callable[[Any], Any]] | None = None


def data_resource_contributions(surface: object) -> tuple[DataResourceContribution, ...]:
    """Return deferred resource contributions attached to ``surface``."""

    value = getattr(surface, DATA_RESOURCE_CONTRIBUTIONS_ATTR, ())
    return value if isinstance(value, tuple) else ()


def attach_data_resource_contribution(
    surface: type[_SurfaceT], contribution: DataResourceContribution
) -> type[_SurfaceT]:
    """Attach one deferred contribution with its declaring origin."""

    origin = resource_type_name(surface) or surface.__name__
    existing = data_resource_contributions(surface)
    setattr(
        surface,
        DATA_RESOURCE_CONTRIBUTIONS_ATTR,
        existing + (dataclasses.replace(contribution, origin=origin),),
    )
    return surface


def finalize_data_resources(
    schema: GraphQLSchema,
    surfaces: tuple[object, ...],
) -> tuple[data_contract.DataResourceMetadata, ...]:
    """Create one neutral description per model label from the composed schema."""

    by_label: dict[str, list[DataResourceContribution]] = {}
    for surface in surfaces:
        for contribution in data_resource_contributions(surface):
            by_label.setdefault(contribution.model_label, []).append(contribution)

    identity_policies: dict[str, str] = {}
    for model_label, contributions in by_label.items():
        declared = _single_policy_value(model_label, contributions, "public_id_field") or PUBLIC_ID_FIELD_NAME
        for contribution in contributions:
            node_name = (
                resource_type_name(contribution.native_resource.node_type)
                if contribution.native_resource is not None
                else contribution.type_names.node
            )
            if node_name:
                identity_policies[node_name] = str(declared)
    finalized: list[data_contract.DataResourceMetadata] = []
    for model_label, contributions in by_label.items():
        if not any(
            item.native_resource is not None
            or any(dataclasses.asdict(item.roots).values())
            or any(dataclasses.asdict(item.type_names).values())
            for item in contributions
        ):
            # Capability declarations augment a resource; they never expose one.
            continue
        first = contributions[0]
        for contribution in contributions[1:]:
            if contribution.model is not first.model:
                raise ImproperlyConfigured(
                    f"resource metadata model label {model_label!r} is contributed by "
                    f"different model owners ({first.origin}, {contribution.origin})."
                )
        native_items = [item for item in contributions if item.native_resource is not None]
        native_resource = native_items[0].native_resource if native_items else None
        if any(item.native_resource is not native_resource for item in native_items[1:]):
            raise ImproperlyConfigured(f"resource metadata for {model_label} has multiple native resource owners.")
        native_roots = data_contract.DataResourceRoots()
        native_type_names = data_contract.DataResourceTypeNames()
        create_fields: tuple[str, ...] = ()
        update_fields: tuple[str, ...] = ()
        lines: data_contract.DataLinesMetadata | None = None
        if native_resource is not None:
            query = native_resource.query
            mutation = native_resource.mutation
            query_fields = schema.query_type.fields if schema.query_type is not None else {}
            mutation_fields = schema.mutation_type.fields if schema.mutation_type is not None else {}

            def exposed(surface: type, python_name: str | None, fields: dict[str, Any]) -> str | None:
                wire_name = resource_wire_field_name(surface, python_name)
                return wire_name if wire_name in fields else None

            list_name = exposed(query, native_resource.list_root, query_fields)
            detail_name = exposed(query, native_resource.detail_root, query_fields)
            aggregate_name = exposed(query, native_resource.aggregate_root, query_fields)
            group_name = exposed(query, native_resource.groups_root, query_fields)
            group_count_name = exposed(query, native_resource.groups_count_root, query_fields)
            create_name = exposed(mutation, native_resource.insert_one_root, mutation_fields)
            update_name = exposed(mutation, native_resource.update_by_pk_root, mutation_fields)
            delete_name = exposed(mutation, native_resource.delete_by_pk_root, mutation_fields)
            # The resource's repair read rides its query type; it reads only beside the update it guards.
            repair_choices_name = exposed(query, f"{native_resource.name}_repair_choices", query_fields)
            if repair_choices_name is not None and update_name is None:
                raise ImproperlyConfigured(
                    f"{model_label}: this schema exposes {repair_choices_name} without the resource's update root; "
                    "a repair read is only where its update is (take the resource's mutation into the same schema)."
                )
            save_name = _merge_description_values(
                model_label, contributions, "roots", data_contract.DataResourceRoots
            ).save_name
            if save_name not in mutation_fields:
                save_name = None
            native_roots = data_contract.DataResourceRoots(
                list_name=list_name,
                detail_name=detail_name,
                aggregate_name=aggregate_name,
                group_name=group_name,
                group_count_name=group_count_name,
                create_name=create_name,
                update_name=update_name,
                save_name=save_name,
                delete_name=delete_name,
                repair_choices_name=repair_choices_name,
            )
            native_type_names = data_contract.DataResourceTypeNames(
                query=resource_type_name(query),
                node=resource_type_name(native_resource.node_type),
                filter=resource_type_name(native_resource.filter_type),
                order=resource_type_name(native_resource.order_by_type),
                aggregate=resource_type_name(native_resource.aggregate_container_type),
                grouped=resource_type_name(native_resource.group_type),
                group_key=resource_type_name(native_resource.group_key_type),
                group_by_spec=resource_type_name(native_resource.group_by_spec_type),
                group_order=resource_type_name(native_resource.group_order_type),
                having=resource_type_name(native_resource.having_type),
                create_input=(resource_type_name(native_resource.insert_input_type) if create_name else None),
                update_input=(resource_type_name(native_resource.set_input_type) if update_name or save_name else None),
            )
            if create_name:
                create_fields = (
                    *native_resource.insertable_fields,
                    *final_input_extension_fields(schema, native_resource.insert_input_type),
                )
            if update_name or save_name:
                update_fields = (
                    *native_resource.updatable_fields,
                    *final_input_extension_fields(schema, native_resource.set_input_type),
                )
            lines_declaration = _single_policy_value(model_label, contributions, "lines_declaration")
            if lines_declaration is not None:
                from angee.graphql.data.hasura import HasuraLines, line_metadata

                lines = line_metadata(cast(HasuraLines, lines_declaration), native_resource, schema)
        roots = _merge_description_values(
            model_label,
            contributions,
            "roots",
            data_contract.DataResourceRoots,
            initial=native_roots,
        )
        type_names = _merge_description_values(
            model_label,
            contributions,
            "type_names",
            data_contract.DataResourceTypeNames,
            initial=native_type_names,
        )
        roots, type_names, final_capabilities = final_schema_references(schema, roots, type_names)
        subtitle = _merge_subtitle_contributions(model_label, contributions)
        metadata = _finalize_data_resource(
            model=first.model,
            model_label=model_label,
            roots=roots,
            type_names=type_names,
            capabilities=final_capabilities,
            filter_fields=_single_sequence(model_label, contributions, "filter_fields"),
            order_fields=_single_sequence(model_label, contributions, "order_fields"),
            aggregate_fields=_single_sequence(model_label, contributions, "aggregate_fields"),
            group_by_fields=_single_sequence(model_label, contributions, "group_by_fields"),
            query_axes=_single_sequence(model_label, contributions, "query_axes"),
            filter_operators=_single_sequence(model_label, contributions, "filter_operators"),
            non_null_filter_fields=_single_sequence(model_label, contributions, "non_null_filter_fields"),
            aggregate_measures=_single_sequence(model_label, contributions, "aggregate_measures"),
            default_measures=_single_sequence(model_label, contributions, "default_measures"),
            create_argument_names=native_resource.insert_argument_names if native_resource is not None else (),
            update_argument_names=native_resource.update_argument_names if native_resource is not None else (),
            save_argument_names=_single_sequence(model_label, contributions, "save_argument_names"),
            create_fields=create_fields,
            update_fields=update_fields,
            revision_fields=_single_sequence(model_label, contributions, "revision_fields"),
            lines=lines,
            subtitle=subtitle,
            record_representation=cast(
                str | None,
                _single_policy_value(model_label, contributions, "record_representation"),
            ),
            record_search_fields=_single_sequence(model_label, contributions, "record_search_fields"),
            context_fields=_single_sequence(model_label, contributions, "context_fields"),
            summary_fields=_single_sequence(model_label, contributions, "summary_fields"),
            public_id_field=cast(
                str,
                _single_policy_value(model_label, contributions, "public_id_field") or PUBLIC_ID_FIELD_NAME,
            ),
            subject_field=cast(str | None, _single_policy_value(model_label, contributions, "subject_field")),
            row_model=cast(str, _single_policy_value(model_label, contributions, "row_model") or "server"),
            graphql_schema=schema,
            identity_policies=identity_policies,
            contributors=tuple(dict.fromkeys(item.origin for item in contributions)),
        )
        finalized.append(metadata)
    resources_by_model = {item.model: item for item in finalized if item.model is not None}
    feeds = {model: item.roots.changes_name for model, item in resources_by_model.items() if item.roots.changes_name}
    edges_by_target = record_edges_by_target(definition_for=declared_rebac_definition)
    return tuple(
        dataclasses.replace(
            item,
            roots=_change_feed_roots(item, feeds),
            grantable=_grantable_relations(item.model, resources_by_model),
            concrete_kinds=_concrete_kinds(item.model, resources_by_model),
            record_edges=_record_edges(item.model, edges_by_target),
            mergeable=item.model is not None and issubclass(item.model, MergeableMixin),
            history=bool(_single_policy_value(item.model_label, by_label[item.model_label], "history")),
        )
        for item in finalized
    )


def _single_sequence(
    model_label: str,
    contributions: list[DataResourceContribution],
    name: str,
) -> tuple[Any, ...]:
    active = [item for item in contributions if getattr(item.policy, name) is not None]
    if not active:
        return ()
    value = getattr(active[0].policy, name)
    for item in active[1:]:
        if getattr(item.policy, name) != value:
            raise ImproperlyConfigured(
                f"resource metadata for {model_label} has conflicting {name} from {active[0].origin} and {item.origin}."
            )
    return cast(tuple[Any, ...], value)


def _single_policy_value(
    model_label: str,
    contributions: list[DataResourceContribution],
    name: str,
) -> object | None:
    values = [
        (getattr(item.policy, name), item.origin) for item in contributions if getattr(item.policy, name) is not None
    ]
    if not values:
        return None
    value, origin = values[0]
    for candidate, candidate_origin in values[1:]:
        if candidate != value:
            raise ImproperlyConfigured(
                f"resource metadata for {model_label} has conflicting {name}: "
                f"{value!r} from {origin} and {candidate!r} from {candidate_origin}."
            )
    return value


def _merge_description_values(
    model_label: str,
    contributions: list[DataResourceContribution],
    name: str,
    description_type: type[Any],
    *,
    initial: object | None = None,
) -> Any:
    values: dict[str, object] = {}
    origins: dict[str, str] = {}
    if initial is not None:
        for field_def in dataclasses.fields(description_type):
            candidate = getattr(initial, field_def.name)
            if candidate is not None:
                values[field_def.name] = candidate
                origins[field_def.name] = "native resource"
    for item in contributions:
        description = getattr(item, name)
        for field_def in dataclasses.fields(description_type):
            candidate = getattr(description, field_def.name)
            if candidate is None:
                continue
            existing = values.get(field_def.name)
            if existing is not None and existing != candidate:
                raise ImproperlyConfigured(
                    f"resource metadata for {model_label} has conflicting {name}.{field_def.name}: "
                    f"{existing!r} from {origins[field_def.name]} and {candidate!r} from {item.origin}."
                )
            values[field_def.name] = candidate
            origins[field_def.name] = item.origin
    return description_type(**values)


def _merge_subtitle_contributions(
    model_label: str,
    contributions: list[DataResourceContribution],
) -> data_contract.DataResourceSubtitleMetadata | None:
    active = [item for item in contributions if item.policy.subtitle is not None]
    if not active:
        return None
    values: dict[str, str] = {}
    origins: dict[str, str] = {}
    for item in active:
        assert item.policy.subtitle is not None
        for field_def in dataclasses.fields(data_contract.DataResourceSubtitleMetadata):
            candidate = getattr(item.policy.subtitle, field_def.name)
            if candidate is None:
                continue
            existing = values.get(field_def.name)
            if existing is not None and existing != candidate:
                raise ImproperlyConfigured(
                    f"resource metadata for {model_label} has conflicting subtitle.{field_def.name}: "
                    f"{existing!r} from {origins[field_def.name]} and {candidate!r} from {item.origin}."
                )
            values[field_def.name] = candidate
            origins[field_def.name] = item.origin
    return data_contract.DataResourceSubtitleMetadata(**values)


def readable_model_field_names(
    metadata: data_contract.DataResourceMetadata,
) -> frozenset[str]:
    """Return concrete model fields projected readably by the GraphQL node."""

    if metadata.model is None:
        return frozenset()
    names: set[str] = set()
    by_name = {field.name: field for field in metadata.model._meta.concrete_fields}
    for resource_field in metadata.fields:
        if not resource_field.readable or resource_field.model_field_name is None:
            continue
        model_field = by_name.get(resource_field.model_field_name)
        if model_field is None:
            continue
        names.add(model_field.name)
        names.add(model_field.attname)
    return frozenset(names)


def _finalize_data_resource(
    *,
    graphql_schema: GraphQLSchema,
    model: type[models.Model] | None = None,
    roots: data_contract.DataResourceRoots,
    type_names: data_contract.DataResourceTypeNames,
    capabilities: tuple[str, ...],
    filter_fields: tuple[str, ...] = (),
    order_fields: tuple[str, ...] = (),
    aggregate_fields: tuple[str, ...] = (),
    group_by_fields: tuple[str, ...] = (),
    query_axes: tuple[data_contract.DataQueryAxis, ...] = (),
    filter_operators: tuple[str, ...] = (),
    non_null_filter_fields: tuple[str, ...] = (),
    aggregate_measures: tuple[data_contract.DataAggregateMeasureMetadata, ...] = (),
    default_measures: tuple[data_contract.DataAggregateMeasureMetadata, ...] = (),
    default_sort: tuple[data_contract.DataDefaultSortMetadata, ...] = (),
    create_argument_names: tuple[str, ...] = (),
    update_argument_names: tuple[str, ...] = (),
    save_argument_names: tuple[str, ...] = (),
    create_fields: tuple[str, ...] = (),
    update_fields: tuple[str, ...] = (),
    revision_fields: tuple[str, ...] = (),
    lines: data_contract.DataLinesMetadata | None = None,
    subtitle: data_contract.DataResourceSubtitleMetadata | None = None,
    record_representation: str | None = None,
    record_search_fields: tuple[str, ...] = (),
    context_fields: tuple[str, ...] = (),
    summary_fields: tuple[str, ...] = (),
    model_label: str | None = None,
    public_id_field: str = PUBLIC_ID_FIELD_NAME,
    subject_field: str | None = None,
    row_model: str = "server",
    contributors: tuple[str, ...] = (),
    identity_policies: dict[str, str] | None = None,
) -> data_contract.DataResourceMetadata:
    """Build one final neutral resource description.

    ``model`` is the owning Django model for a model-backed resource. A computed
    (non-model) resource passes ``model=None`` and a dotted ``model_label`` (e.g.
    ``"platform.addon"``); Pydantic excludes the internal model handle from
    serialization, so the wire payload is identical either way.

    ``row_model`` is the client/server boundary signal the frontend reads
    (``"server"`` by default — Hasura ``where``/``order_by``/``limit`` + the
    ``_groups`` aggregate; ``"client"`` for a small computed set that fetches once
    and filters/sorts/paginates/groups in the browser).
    """

    if model_label is not None:
        exposed_model_label = model_label
    elif model is not None:
        exposed_model_label = model._meta.label
    else:
        raise ImproperlyConfigured("final resource metadata requires model_label when model is None.")
    app_label, model_name = _model_label_parts(exposed_model_label, model)
    filter_fields = _require_unique(exposed_model_label, "filter field", filter_fields)
    order_fields = _require_unique(exposed_model_label, "order field", order_fields)
    aggregate_fields = _require_unique(exposed_model_label, "aggregate field", aggregate_fields)
    group_by_fields = _require_unique(exposed_model_label, "group axis", group_by_fields)
    record_search_fields = _require_unique(exposed_model_label, "search field", record_search_fields)
    context_fields = _require_unique(exposed_model_label, "context field", context_fields)
    summary_fields = _require_unique(exposed_model_label, "summary field", summary_fields)
    label_axes = relation_label_axes(model, group_by_fields) if model is not None else {}
    if model is not None and order_fields and not default_sort:
        default_sort = _default_sort(model, order_fields)
    filter_fields = final_input_policy_fields(graphql_schema, type_names.filter, accepted=filter_fields)
    order_fields = final_input_policy_fields(graphql_schema, type_names.order, accepted=order_fields)
    aggregate_fields = final_aggregate_wire_fields(graphql_schema, type_names.aggregate, accepted=aggregate_fields)
    default_sort = tuple(
        dataclasses.replace(item, field=mapped[0])
        for item in default_sort
        if (
            mapped := final_input_policy_fields(
                graphql_schema,
                type_names.order,
                accepted=(item.field,),
            )
        )
    )
    active_create_fields = final_input_wire_fields(
        graphql_schema,
        type_names.create_input,
        accepted=create_fields,
        exclude=("id",),
    )
    active_update_fields = final_input_wire_fields(
        graphql_schema,
        type_names.update_input,
        accepted=update_fields,
        exclude=("id",),
    )
    active_required_create_fields = final_required_input_wire_fields(
        graphql_schema,
        type_names.create_input,
        accepted=active_create_fields,
    )
    active_create_fields = _require_unique(exposed_model_label, "create field", active_create_fields)
    active_update_fields = _require_unique(exposed_model_label, "update field", active_update_fields)
    active_required_create_fields = _require_unique(
        exposed_model_label, "required create field", active_required_create_fields
    )
    revision_fields = _require_unique(exposed_model_label, "revision field", revision_fields)
    generated_fields: tuple[data_contract.DataResourceFieldMetadata, ...] = ()
    if type_names.node is not None:
        generated_fields = final_resource_fields(
            graphql_schema,
            type_names.node,
            model,
            aggregate_fields=aggregate_fields,
            create_fields=active_create_fields,
            update_fields=active_update_fields,
            required_create_fields=active_required_create_fields,
        )
    generated_fields = (
        *generated_fields,
        *final_input_only_resource_fields(
            graphql_schema,
            create_input_name=type_names.create_input,
            update_input_name=type_names.update_input,
            model=model,
            aggregate_fields=aggregate_fields,
            create_fields=active_create_fields,
            update_fields=active_update_fields,
            required_create_fields=active_required_create_fields,
            readable_fields=generated_fields,
        ),
    )
    active_fields = require_unique_resource_fields(exposed_model_label, generated_fields)
    projected_public_id_field = _projected_public_id_field(
        graphql_schema=graphql_schema,
        node_name=type_names.node,
        resource_label=exposed_model_label,
        declared=public_id_field,
        fields=active_fields,
        required=bool({"list", "detail"} & set(capabilities)),
    )
    active_record_representation = _record_representation_field(active_fields)
    if record_representation is not None:
        if type_names.node is None:
            raise ImproperlyConfigured(
                f"resource metadata for {exposed_model_label} declares record_representation without a node type."
            )
        active_record_representation = final_wire_field_names(
            graphql_schema,
            type_names.node,
            (record_representation,),
        )[0]
        representation_field = next(
            (field for field in active_fields if field.name == active_record_representation),
            None,
        )
        if not _is_display_scalar(representation_field):
            raise ImproperlyConfigured(
                f"resource metadata for {exposed_model_label} declares record_representation "
                f"{active_record_representation!r}, which is not a readable String field."
            )
    active_subject_field = None
    if subject_field is not None:
        if type_names.node is None:
            raise ImproperlyConfigured(
                f"resource metadata for {exposed_model_label} declares subject_field without a node type."
            )
        active_subject_field = final_wire_field_names(graphql_schema, type_names.node, (subject_field,))[0]
    active_subtitle = _resource_subtitle(
        model=model,
        model_label=exposed_model_label,
        graphql_schema=graphql_schema,
        node_name=type_names.node,
        fields=active_fields,
        declared=subtitle,
    )
    query = ResourceQueryProjection(
        schema=graphql_schema,
        types=type_names,
        fields=active_fields,
        identity=projected_public_id_field,
        filter_fields=filter_fields,
        order_fields=order_fields,
        axes=tuple(axis for axis in query_axes if axis.field in group_by_fields),
        label_axes=label_axes,
        default_sort=default_sort,
        row_model=row_model,
        filter_operators=filter_operators,
        non_null_filter_fields=final_input_policy_fields(
            graphql_schema,
            type_names.filter,
            accepted=non_null_filter_fields,
        ),
        model=model,
        identity_policies=identity_policies,
    ).build()
    active_record_search_fields = _validated_record_search_fields(
        model_label=exposed_model_label,
        graphql_schema=graphql_schema,
        input_name=type_names.filter,
        declared=record_search_fields,
        query=query,
    )
    active_context_fields = _validated_readable_fields(
        model_label=exposed_model_label,
        fact="context_fields",
        graphql_schema=graphql_schema,
        node_name=type_names.node,
        declared=context_fields,
        fields=active_fields,
    )
    active_summary_fields = _validated_readable_fields(
        model_label=exposed_model_label,
        fact="summary_fields",
        graphql_schema=graphql_schema,
        node_name=type_names.node,
        declared=summary_fields,
        fields=active_fields,
    )
    return data_contract.DataResourceMetadata(
        model=model,
        model_label=exposed_model_label,
        resource_type=model_resource_type(model) if model is not None else None,
        app_label=app_label,
        model_name=model_name,
        query=query,
        roots=roots,
        type_names=type_names,
        contributors=contributors,
        canonical_label=generic_pointer_model(model)._meta.label if model is not None else None,
        row_model=row_model,
        record_representation=active_record_representation,
        record_search_fields=active_record_search_fields,
        context_fields=active_context_fields,
        summary_fields=active_summary_fields,
        subject_field=active_subject_field,
        subtitle=active_subtitle,
        impl_fields=_impl_fields(model, active_fields),
        capabilities=capabilities,
        fields=active_fields,
        aggregate_fields=aggregate_fields,
        aggregate_measures=aggregate_measures,
        default_measures=default_measures,
        create_fields=active_create_fields,
        update_fields=active_update_fields,
        create_arguments=_mutation_arguments(graphql_schema, roots.create_name, create_argument_names),
        update_arguments=_mutation_arguments(graphql_schema, roots.update_name, update_argument_names),
        save_arguments=_mutation_arguments(graphql_schema, roots.save_name, save_argument_names),
        required_create_fields=active_required_create_fields,
        revision_fields=revision_fields,
        lines=lines,
    )


def _validated_readable_fields(
    *,
    model_label: str,
    fact: str,
    graphql_schema: GraphQLSchema,
    node_name: str | None,
    declared: tuple[str, ...],
    fields: tuple[data_contract.DataResourceFieldMetadata, ...],
) -> tuple[str, ...]:
    """Resolve a declared field list (header facts, row summaries) against the final readable node surface."""

    if not declared:
        return ()
    if node_name is None:
        raise ImproperlyConfigured(
            f"resource metadata for {model_label} declares {fact} without a node type."
        )
    resolved = final_wire_field_names(graphql_schema, node_name, declared)
    readable = {field.name for field in fields if field.readable}
    unavailable = tuple(name for name in resolved if name not in readable)
    if unavailable:
        raise ImproperlyConfigured(
            f"resource metadata for {model_label} declares unreadable {fact} {unavailable!r}."
        )
    return resolved


def _mutation_arguments(
    schema: GraphQLSchema,
    root: str | None,
    declared: tuple[str, ...],
) -> tuple[data_contract.DataMutationArgument, ...]:
    """Intersect the owner's declared names with the final root's wire arguments."""

    mutation = schema.mutation_type
    if mutation is None or root is None or root not in mutation.fields:
        return ()
    return tuple(
        data_contract.DataMutationArgument(name=name, type=str(argument.type))
        for name, argument in mutation.fields[root].args.items()
        if name in declared
    )


def _change_feed_roots(
    item: data_contract.DataResourceMetadata,
    feeds: Mapping[type[models.Model], str],
) -> data_contract.DataResourceRoots:
    """Point a resource without a change feed of its own at its nearest MTI ancestor's.

    The child's rows share that ancestor's primary key and public id, and its
    writes publish there as the ancestor's rows (``angee.graphql.publishing``).
    """

    if item.model is None or item.roots.changes_name is not None:
        return item.roots
    feed = nearest_lineage_model(item.model, feeds)
    return item.roots if feed is None else dataclasses.replace(item.roots, changes_name=feeds[feed])


def _concrete_kinds(
    model: type[models.Model] | None,
    resources_by_model: dict[type[models.Model], data_contract.DataResourceMetadata],
) -> tuple[str, ...]:
    """Project the direct MTI children this schema exposes as resources, in model-label order.

    A child shares its parent's primary key and public id, so a row created as one
    of these kinds is also the parent row a relation to the parent selects.
    """

    if model is None:
        return ()
    return tuple(
        resources_by_model[child].model_label for child in concrete_child_models(model) if child in resources_by_model
    )


def _record_edges(
    model: type[models.Model] | None,
    edges_by_target: Mapping[type[models.Model], tuple[type[RecordRefMixin], ...]],
) -> tuple[str, ...]:
    """Project the edge models accepting this resource's canonical type as a target.

    A record carries only these edges, so a surface listing one (a record's files,
    pages or source conversations) applies to the record types that name it. An
    edge with roles adds ``<label>:<role>`` for each role the type carries
    (:meth:`~angee.base.models.refs.RecordRefMixin.record_edge_roles`), so a surface
    serving one role (Comments on the chatter role) gates on that entry.
    """

    if model is None:
        return ()
    entries: list[str] = []
    for edge in edges_by_target.get(generic_pointer_model(model), ()):
        entries.append(edge._meta.label)
        entries.extend(f"{edge._meta.label}:{role}" for role in edge.record_edge_roles(model))
    return tuple(entries)


def _grantable_relations(
    model: type[models.Model] | None,
    resources_by_model: dict[type[models.Model], data_contract.DataResourceMetadata],
) -> tuple[data_contract.GrantableRelationMetadata, ...]:
    """Project grants through resources exposing their model's subject relation."""

    if model is None or not issubclass(model, AngeeModel):
        return ()
    declaration = model.get_rebac_grantable()
    definition = declared_rebac_definition(model)
    if not declaration or definition is None:
        return ()
    relations = {relation.name: relation for relation in definition.relations}
    result: list[data_contract.GrantableRelationMetadata] = []
    for relation_name, permission in sorted(declaration.items()):
        relation = relations.get(relation_name)
        if relation is None:
            continue
        subjects: list[data_contract.RecordAccessSubjectMetadata] = []
        for allowed in relation.allowed_subjects:
            if allowed.wildcard or allowed.with_caveat or allowed.id:
                continue
            subject_model = model_for_resource_type(allowed.type)
            subject_resource = resources_by_model.get(subject_model) if subject_model is not None else None
            subjects.append(
                data_contract.RecordAccessSubjectMetadata(
                    type=allowed.type,
                    relation=allowed.relation or None,
                    resource=(
                        subject_resource.model_label
                        if subject_resource is not None
                        and subject_model is not None
                        and subject_resource.subject_field is not None
                        # django-zed-rebac extends Options with optional subject relation metadata.
                        and (getattr(subject_model._meta, "rebac_subject_relation", "") or "")
                        == (allowed.relation or "")
                        else None
                    ),
                )
            )
        result.append(
            data_contract.GrantableRelationMetadata(
                relation=relation_name,
                label=model.record_access_label(relation_name),
                permission=permission,
                subjects=tuple(subjects),
            )
        )
    return tuple(result)


def _projected_public_id_field(
    *,
    graphql_schema: GraphQLSchema,
    node_name: str | None,
    resource_label: str,
    declared: str,
    fields: tuple[data_contract.DataResourceFieldMetadata, ...],
    required: bool,
) -> str:
    """Resolve stored identity policy to the final node's public-ID selection field."""

    if node_name is None:
        return declared
    mapped = final_wire_field_names(graphql_schema, node_name, (declared,))[0]
    if any(field.name == mapped and field.readable for field in fields):
        return mapped

    node = graphql_schema.get_type(node_name)
    # graphql-core exposes interfaces on object/interface types, not every named type.
    interfaces = getattr(node, "interfaces", ())
    identity_fields = tuple(
        name
        for interface in interfaces
        if interface.name == "Node"
        for name, graphql_field in interface.fields.items()
        if get_named_type(graphql_field.type).name == "ID"
    )
    if len(identity_fields) == 1 and any(field.name == identity_fields[0] and field.readable for field in fields):
        return identity_fields[0]

    if not required:
        return declared
    raise ImproperlyConfigured(
        f"resource metadata for {resource_label} could not project public id field {declared!r} "
        f"onto final node {node_name!r}."
    )


_SurfaceT = TypeVar("_SurfaceT")


def _require_unique(
    model_label: str,
    purpose: str,
    values: tuple[str, ...],
) -> tuple[str, ...]:
    """Return ``values`` after rejecting duplicate declarations."""

    seen: set[str] = set()
    for value in values:
        if value in seen:
            raise ImproperlyConfigured(f"resource metadata for {model_label} declares duplicate {purpose} '{value}'.")
        seen.add(value)
    return values


_SELECTION_PATH = re.compile(r"^[_A-Za-z][_0-9A-Za-z]*(?:\.[_A-Za-z][_0-9A-Za-z]*)*$")


def _resource_subtitle(
    *,
    model: type[models.Model] | None,
    model_label: str,
    graphql_schema: GraphQLSchema,
    node_name: str | None,
    fields: tuple[data_contract.DataResourceFieldMetadata, ...],
    declared: data_contract.DataResourceSubtitleMetadata | None,
) -> data_contract.DataResourceSubtitleMetadata | None:
    """Return validated subtitle paths plus canonical timestamp defaults.

    Facts are GraphQL dotted selection paths, rather than model-field paths, so
    an addon may name a nested projection such as ``markdown.word_count``. Exact
    projected model fields carrying Django's ``auto_now_add``/``auto_now``
    flags supply the created/updated defaults; every other semantic fact is
    declared by its owning addon.
    """

    def timestamp_path(flag: str) -> str | None:
        if model is None:
            return None
        candidates = tuple(
            projected.name
            for projected in fields
            if projected.model_field_name is not None
            if getattr(model._meta.get_field(projected.model_field_name), flag, False)
        )
        if len(candidates) > 1:
            raise ImproperlyConfigured(
                f"resource metadata for {model_label} has multiple projected {flag} "
                f"subtitle fields: {', '.join(candidates)}."
            )
        return candidates[0] if candidates else None

    defaults = data_contract.DataResourceSubtitleMetadata(
        created=timestamp_path("auto_now_add"),
        updated=timestamp_path("auto_now"),
    )
    active = data_contract.DataResourceSubtitleMetadata(
        created=(declared.created if declared is not None and declared.created is not None else defaults.created),
        updated=(declared.updated if declared is not None and declared.updated is not None else defaults.updated),
        word_count=declared.word_count if declared is not None else None,
    )
    for field_def in dataclasses.fields(data_contract.DataResourceSubtitleMetadata):
        path = getattr(active, field_def.name)
        if path is not None and _SELECTION_PATH.fullmatch(path) is None:
            raise ImproperlyConfigured(
                f"resource metadata for {model_label} declares invalid subtitle.{field_def.name} "
                f"selection path {path!r}."
            )
        if path is not None:
            if node_name is not None:
                require_final_selection_path(
                    graphql_schema,
                    node_name,
                    path,
                    model_label=model_label,
                    fact=f"subtitle.{field_def.name}",
                )
    has_fact = any(getattr(active, field_def.name) is not None for field_def in dataclasses.fields(active))
    return active if has_fact else None


def _record_representation_field(fields: tuple[data_contract.DataResourceFieldMetadata, ...]) -> str | None:
    """Return the backend-owned display field for a resource record."""

    return next(iter(_record_representation_fields(fields)), None)


def _record_representation_fields(
    fields: tuple[data_contract.DataResourceFieldMetadata, ...],
) -> tuple[str, ...]:
    """Return display-scalar candidates in backend-owned precedence order."""

    preferred = PREFERRED_DISPLAY_FIELDS
    by_name = {field.name: field for field in fields}
    candidates = [candidate for candidate in preferred if _is_display_scalar(by_name.get(candidate))]
    candidates.extend(field.name for field in fields if field.name not in preferred and _is_display_scalar(field))
    return tuple(candidates)


def _is_display_scalar(field: data_contract.DataResourceFieldMetadata | None) -> bool:
    """Return whether ``field`` is suitable as a compact record label."""

    return field is not None and field.kind == "scalar" and field.scalar == "String"


def _validated_record_search_fields(
    *,
    model_label: str,
    graphql_schema: GraphQLSchema,
    input_name: str | None,
    declared: tuple[str, ...],
    query: data_contract.DataResourceQuery,
) -> tuple[str, ...]:
    """Return canonical readable String paths supporting case-insensitive search."""

    if not declared:
        return ()
    projected = final_input_policy_fields(graphql_schema, input_name, accepted=declared)
    if len(projected) != len(declared):
        raise ImproperlyConfigured(
            f"resource metadata for {model_label} declares record_search_fields outside its filter input."
        )
    by_input = {
        key: (name, field)
        for name, field in query.fields.items()
        if field.filter is not None
        for key in (name, field.filter.field)
    }
    canonical = []
    for name in projected:
        path, query_field = by_input.get(name, (name, None))
        filter_spec = query_field.filter if query_field is not None else None
        if (
            query_field is None
            or query_field.kind != "scalar"
            or query_field.scalar != "String"
            or query_field.row is None
            or filter_spec is None
            or "iContains" not in filter_spec.operators
        ):
            raise ImproperlyConfigured(
                f"resource metadata for {model_label} declares search field {name!r}, "
                "which is not a readable, filterable String with iContains."
            )
        canonical.append(path)
    return _require_unique(model_label, "final search field", tuple(canonical))


def relation_group_by_fields(
    node_type: type,
    model: type[models.Model],
    group_by_fields: tuple[str, ...],
) -> tuple[str, ...]:
    """Add one ORM-backed display axis for each direct relation group axis.

    The Hasura group-key type is built before resource metadata is attached, so
    relation labels must enter the group declaration at this seam. Explicit
    scalar relation-leaf axes keep ownership. Otherwise the related Strawberry
    object supplies the record-representation precedence, while Django confirms
    the selected label is a concrete string column that aggregation may group
    by. Computed labels therefore fall through to the next model-backed display
    field (for example, ``UserType.display_name`` falls back to ``username``).
    """

    expanded = list(group_by_fields)
    explicit_labels = relation_label_axes(model, group_by_fields)
    for path in group_by_fields:
        if "__" in path or path in explicit_labels:
            continue
        try:
            relation = model._meta.get_field(path)
        except FieldDoesNotExist:
            continue
        if not is_to_one_relation(relation):
            continue
        related_model = relation.related_model
        if not isinstance(related_model, type) or not issubclass(related_model, models.Model):
            continue
        related_model = cast(type[models.Model], related_model)
        related_surface = resource_relation_surface(node_type, path)
        if related_surface is not None:
            projected_names = resource_string_field_names(related_surface)
            candidates = tuple(
                candidate for candidate in PREFERRED_DISPLAY_FIELDS if candidate in projected_names
            ) + tuple(candidate for candidate in projected_names if candidate not in PREFERRED_DISPLAY_FIELDS)
        else:
            # Donor-contributed and scalar-id relation axes carry no node
            # surface; fall back to the preferred display names over the
            # related Django model. The concrete-String and gated-read checks
            # below still bound what may enter the group key.
            candidates = PREFERRED_DISPLAY_FIELDS
        for candidate in candidates:
            try:
                model_field = related_model._meta.get_field(candidate)
            except FieldDoesNotExist:
                continue
            if (
                isinstance(model_field, models.Field)
                and model_field.concrete
                and not model_field.is_relation
                and isinstance(model_field, (models.CharField, models.TextField, models.UUIDField))
            ):
                label_axis = f"{path}__{model_field.name}"
                if is_gated_read_axis(model, label_axis, definition_for=declared_rebac_definition):
                    continue
                expanded.append(label_axis)
                break
    return tuple(expanded)


def _impl_fields(
    model: type[models.Model] | None,
    fields: tuple[data_contract.DataResourceFieldMetadata, ...],
) -> tuple[str, ...]:
    """Return this resource's readable ``ImplClassField`` column names, sorted.

    The impl key a row stores is the declared fact a frontend contribution varies
    on per row, so naming the columns that carry one keeps the console from
    hardcoding a model's impl column. Only columns this resource projects are
    named — an impl column the node surface does not expose cannot be read off a
    row. A model may carry several (an MTI parent's and its child's), so this is
    a set, sorted for a deterministic artifact.
    """

    if model is None:
        return ()
    impl_names = {field.name for field in model._meta.get_fields() if isinstance(field, ImplClassField)}
    return tuple(sorted(field.name for field in fields if field.readable and field.model_field_name in impl_names))


def _default_sort(
    model: type[models.Model],
    order_fields: tuple[str, ...],
) -> tuple[data_contract.DataDefaultSortMetadata, ...]:
    """Return model default ordering terms exposed by the order input."""

    orderable = set(order_fields)
    sorts: list[data_contract.DataDefaultSortMetadata] = []
    for term in model._meta.ordering or ():
        if isinstance(term, models.expressions.OrderBy):
            # An expression ordering (F(...).desc(nulls_last=True), say) carries a
            # DB detail — NULL placement — the metadata does not need; expose the
            # axis name and direction it wraps.
            expression = term.expression
            # Django expressions such as F have names; other expression types do not.
            name = getattr(expression, "name", None)
            if not isinstance(name, str):
                raise ImproperlyConfigured(
                    f"resource metadata for {model._meta.label} cannot expose computed default ordering {term!r}."
                )
            term = f"-{name}" if term.descending else name
        if not isinstance(term, str):
            raise ImproperlyConfigured(
                f"resource metadata for {model._meta.label} cannot expose non-string default ordering {term!r}."
            )
        if term == "?":
            raise ImproperlyConfigured(
                f"resource metadata for {model._meta.label} cannot expose random default ordering."
            )
        field = term[1:] if term.startswith("-") else term
        if field not in orderable:
            continue
        _require_model_field_for_path(model, field, purpose="default ordering")
        sorts.append(
            data_contract.DataDefaultSortMetadata(
                field=field,
                direction="DESC" if term.startswith("-") else "ASC",
            )
        )
    return tuple(sorts)


def relation_label_axes(
    model: type[models.Model],
    group_by_fields: tuple[str, ...],
) -> dict[str, str]:
    """Return scalar label axes keyed by their longest grouped relation prefix.

    A relation's only grouped scalar is its label. Among several, the label is
    the first of ``PREFERRED_DISPLAY_FIELDS`` and the others group on their own.
    """

    relation_axes: set[str] = set()
    for path in group_by_fields:
        try:
            field = require_field_for_path(model, path)
        except FieldPathError:
            continue
        if is_to_one_relation(field):
            relation_axes.add(path)
    scalars: dict[str, list[str]] = {}
    for path in group_by_fields:
        if "__" not in path:
            continue
        try:
            terminal_field = require_field_for_path(model, path)
        except FieldPathError:
            continue
        if is_to_one_relation(terminal_field):
            # A nested relation is its own identity dimension, not a scalar
            # label for the first relation in the path. Advertising it as a
            # label axis makes clients select the object as a bare leaf.
            continue
        prefixes = tuple(axis for axis in relation_axes if path.startswith(f"{axis}__"))
        if not prefixes:
            relation = path.rsplit("__", 1)[0]
            raise ImproperlyConfigured(
                f"resource metadata for {model._meta.label} relation label axis '{path}' "
                f"requires matching relation group axis '{relation}'."
            )
        relation = max(prefixes, key=lambda item: item.count("__"))
        scalars.setdefault(relation, []).append(path)
    label_axes: dict[str, str] = {}
    for relation, paths in scalars.items():
        candidates = [f"{relation}__{name}" for name in PREFERRED_DISPLAY_FIELDS] if len(set(paths)) > 1 else paths
        label = next((path for path in candidates if path in paths), None)
        if label is None:
            raise ImproperlyConfigured(
                f"resource metadata for {model._meta.label} relation group axis '{relation}' "
                f"declares no display field to label it among {', '.join(map(repr, paths))}."
            )
        label_axes[relation] = label
    return label_axes


def _require_model_field_for_path(
    model: type[models.Model],
    path: str,
    *,
    purpose: str,
) -> models.Field[Any, Any] | models.ForeignObjectRel:
    """Return a concrete model field for ``path`` or fail at metadata emission."""

    try:
        return require_field_for_path(model, path)
    except FieldPathError as error:
        if error.to_many:
            raise ImproperlyConfigured(
                f"resource metadata for {model._meta.label} declares unsupported to-many {purpose} field path '{path}'."
            ) from None
        raise ImproperlyConfigured(
            f"resource metadata for {model._meta.label} declares unknown {purpose} field path '{path}'."
        ) from None


def _model_label_parts(
    model_label: str,
    model: type[models.Model] | None,
) -> tuple[str, str]:
    """Return metadata app/model names for a public model label.

    A computed resource has no model; its dotted ``app.model`` label is split
    directly. A model-backed resource whose label equals ``model._meta.label``
    reuses the model's own app/model names.
    """

    if model is not None and model_label == model._meta.label:
        model_name = model._meta.model_name
        assert model_name is not None
        return model._meta.app_label, model_name
    app_label, object_name = model_label.split(".", 1)
    return app_label, object_name.lower()
