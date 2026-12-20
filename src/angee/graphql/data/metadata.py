"""Project the installed Hasura resources into the web client's resource contract."""

from __future__ import annotations

from typing import Any

from rebac.resources import model_resource_type
from strawberry.types import get_object_definition
from strawberry_django.utils.typing import get_django_definition
from strawberry_django_hasura.resource import HasuraResource

from angee.base.models.trash import ArchiveMixin, TrashMixin
from graphql import (
    GraphQLEnumType,
    GraphQLInputObjectType,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLSchema,
    get_named_type,
    get_nullable_type,
    is_required_input_field,
)

# Public filter vocabulary from @angee/metadata. Offer only comparisons present in this schema.
_OPERATORS = {
    "_eq": ("exact",),
    "_neq": ("ne",),
    "_gt": ("gt",),
    "_gte": ("gte",),
    "_lt": ("lt",),
    "_lte": ("lte",),
    "_in": ("inList",),
    "_nin": ("notInList",),
    "_is_null": ("isNull",),
    "_like": ("contains", "startsWith", "endsWith", "like"),
    "_ilike": ("iContains", "iStartsWith", "iEndsWith", "iLike"),
    "_nlike": ("notLike",),
    "_nilike": ("notILike",),
    "_similar": ("similar",),
    "_nsimilar": ("notSimilar",),
    "_regex": ("regex",),
    "_iregex": ("iRegex",),
    "_nregex": ("notRegex",),
    "_niregex": ("notIRegex",),
    "_contains": ("jsonContains",),
    "_contained_in": ("jsonContainedIn",),
    "_has_key": ("hasKey",),
    "_has_keys_any": ("hasKeysAny",),
    "_has_keys_all": ("hasKeysAll",),
}


def resource_metadata(name: str, schema: GraphQLSchema, resource: HasuraResource) -> dict[str, Any]:
    """Read wire names and nullability from the final schema, keeping Django identities on the model."""
    node = resource.node_type
    if node is None:
        raise ValueError(f"{resource.name} must declare a node type.")
    model = get_django_definition(node, strict=True).model
    roots = {
        "list": resource.list_root,
        "detail": resource.detail_root,
        "aggregate": resource.aggregate_root,
        "groups": resource.groups_root,
        "groupsCount": resource.groups_count_root,
        "create": resource.insert_one_root,
        "update": resource.update_by_pk_root,
        "delete": resource.delete_by_pk_root,
    }
    types = {
        "node": node,
        "filter": resource.filter_type,
        "order": resource.order_by_type,
        "createInput": resource.insert_input_type,
        "updateInput": resource.set_input_type,
        "aggregate": resource.aggregate_type,
        "grouped": resource.group_type,
        "groupKey": resource.group_key_type,
        "groupBySpec": resource.group_by_spec_type,
        "groupOrder": resource.group_order_type,
        "having": resource.having_type,
    }
    names = {key: get_object_definition(t, strict=True).name for key, t in types.items() if t is not None}

    def fields(key: str) -> dict[str, Any]:
        declared = schema.get_type(names[key]) if key in names else None
        return declared.fields if isinstance(declared, GraphQLObjectType | GraphQLInputObjectType) else {}

    insert, update = fields("createInput"), fields("updateInput")
    required = [key for key, field in insert.items() if is_required_input_field(field)]
    measures = [
        {"op": op, "field": key}
        for op, field in fields("aggregate").items()
        if op in {"sum", "avg", "min", "max"}
        for key in get_named_type(field.type).fields
    ]
    aggregate_fields = sorted({measure["field"] for measure in measures})
    filters, orders = fields("filter"), fields("order")
    columns = []
    query_fields = {}
    for key, field in fields("node").items():
        scalar = get_named_type(field.type)
        kind = "scalar"
        if isinstance(get_nullable_type(field.type), GraphQLList):
            kind = "list"
        elif isinstance(scalar, GraphQLEnumType):
            kind = "enum"
        elif isinstance(scalar, GraphQLObjectType):
            kind = "object"
        facts: dict[str, Any] = {
            "kind": kind,
            "scalar": scalar.name,
            "nullable": not isinstance(field.type, GraphQLNonNull),
        }
        if kind == "enum":
            facts["values"] = [{"value": value} for value in scalar.values]
        columns.append(
            {
                "name": key,
                **facts,
                "readable": True,
                "aggregatable": key in aggregate_fields,
                "creatable": key in insert,
                "updatable": key in update,
                "requiredOnCreate": key in required,
                "trashable": key == "is_trashed" and issubclass(model, TrashMixin),
                "archivable": key == "is_archived" and issubclass(model, ArchiveMixin),
            }
        )
        if not isinstance(scalar, GraphQLObjectType):
            facts["row"] = {"path": key, "paths": [key]}
        if key in orders:
            facts["sort"] = {"field": key}
        if key in filters:
            comparison = get_named_type(filters[key].type)
            if isinstance(comparison, GraphQLInputObjectType) and "_eq" in comparison.fields:
                facts["filter"] = {
                    "field": key,
                    "scalar": get_named_type(comparison.fields["_eq"].type).name,
                    "operators": [op for lookup in comparison.fields for op in _OPERATORS.get(lookup, ())],
                }
        query_fields[key] = facts
    group_by = fields("groupBySpec").get("field")
    group_enum = get_named_type(group_by.type) if group_by else None
    group_inputs = (
        {getattr(item.value, "value", item.value): wire for wire, item in group_enum.values.items()}
        if isinstance(group_enum, GraphQLEnumType)
        else {}
    )
    axes = {
        key: {"field": key, "kind": "column", "paths": [key], "server": {"input": group_inputs[key], "key": key}}
        for key in fields("groupKey")
        if key in group_inputs
    }
    return {
        "schemaName": name,
        "modelLabel": model._meta.label,
        "resourceType": model_resource_type(model),
        "appLabel": model._meta.app_label,
        "modelName": model._meta.model_name,
        "roots": roots,
        "typeNames": names,
        "capabilities": [key for key, root in roots.items() if root],
        "fields": columns,
        "aggregateFields": aggregate_fields,
        "aggregateMeasures": measures,
        "createFields": list(insert),
        "updateFields": list(update),
        "requiredCreateFields": required,
        "query": {"identity": {"field": "id"}, "fields": query_fields, "axes": axes, "sort": {"default": []}},
    }
