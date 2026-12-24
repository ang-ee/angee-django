"""GraphQL resource, query and wire-envelope contracts.

This module owns frozen description objects and declares their JSON-safe envelope
for Pydantic serialization. Projection layers supply the final facts; the contract
only stores and describes them.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any

from django.db import models
from pydantic import Field, TypeAdapter, with_config
from pydantic.alias_generators import to_camel

from angee.base.fields.state import StatusDisplay

# Angee names are contract vocabulary; executable lookup support belongs to the
# Hasura evaluator. Several text conveniences intentionally share native LIKE.
# Each entry is (canonical operator, Hasura comparison, executable lookup).
QUERY_OPERATORS = (
    ("exact", "_eq", "eq"),
    ("ne", "_neq", "neq"),
    ("gt", "_gt", "gt"),
    ("gte", "_gte", "gte"),
    ("lt", "_lt", "lt"),
    ("lte", "_lte", "lte"),
    ("inList", "_in", "in_"),
    ("notInList", "_nin", "nin"),
    ("isNull", "_is_null", "is_null"),
    ("contains", "_like", "like"),
    ("iContains", "_ilike", "ilike"),
    ("startsWith", "_like", "like"),
    ("iStartsWith", "_ilike", "ilike"),
    ("endsWith", "_like", "like"),
    ("iEndsWith", "_ilike", "ilike"),
    ("like", "_like", "like"),
    ("iLike", "_ilike", "ilike"),
    ("notLike", "_nlike", "nlike"),
    ("notILike", "_nilike", "nilike"),
    ("similar", "_similar", "similar"),
    ("notSimilar", "_nsimilar", "nsimilar"),
    ("regex", "_regex", "regex"),
    ("iRegex", "_iregex", "iregex"),
    ("notRegex", "_nregex", "nregex"),
    ("notIRegex", "_niregex", "niregex"),
    ("jsonContains", "_contains", "contains"),
    ("jsonContainedIn", "_contained_in", "contained_in"),
    ("hasKey", "_has_key", "has_key"),
    ("hasKeysAny", "_has_keys_any", "has_keys_any"),
    ("hasKeysAll", "_has_keys_all", "has_keys_all"),
)


def hasura_comparison_operator(name: str) -> str:
    """Return the Hasura comparison spelling of one canonical filter operator, such as ``inList`` → ``_in``."""

    for canonical, wire, _lookup in QUERY_OPERATORS:
        if canonical == name:
            return wire
    raise KeyError(f"Unknown canonical filter operator {name!r}.")


_LIST_OPERATORS = frozenset({"inList", "notInList"})
_OPERAND_OPERATORS = frozenset({"exact", "ne", "gt", "gte", "lt", "lte"})
"""Operators whose operand passes to Hasura as given, after the filter's value map."""


@dataclass(frozen=True, slots=True)
class DataResourceEnumValueMetadata:
    """One enum value exposed by a resource field."""

    value: str
    description: str | None = None


@dataclass(frozen=True, slots=True)
class DataResourceFieldMetadata:
    """Field capability metadata emitted for one model resource field."""

    name: str
    kind: str
    scalar: str | None = None
    values: tuple[DataResourceEnumValueMetadata, ...] = ()
    widget: str | None = None
    readable: bool = True
    aggregatable: bool = False
    creatable: bool = False
    """Whether a create through this resource offers the field."""
    updatable: bool = False
    """Whether this resource's update input accepts the field."""
    create_only: bool = False
    """Whether the model refuses a change once a registered value is stored (an implementation selector
    declared ``create_only``), published only where this resource writes the field (``creatable`` or
    ``updatable``); a read-only exposure says ``False``. It implies no create path: that is ``creatable``.
    The one change the model allows is a repair, while the stored key is not registered."""
    required_on_create: bool = False
    archivable: bool = False
    trashable: bool = False
    """Whether the field is the ``TrashMixin`` flag, marking the resource trashable."""
    currency_field: str | None = None
    status_display: StatusDisplay | None = None
    relation_model_label: str | None = None
    relation_object: bool = False
    """Whether a ``relation`` field is projected as a nested selectable object.

    A to-one FK can surface two ways with identical ``relation`` semantics
    (``many2one`` widget, relation filter/group axis): as a nested node
    (``product: ProductVariantType`` — its subfields are selectable) or as the
    related row's public id (``location: strawberry.ID`` — a leaf). Only the
    former may be read with a sub-selection; the frontend keys the row selection on
    this flag so a nested relation reads ``{ id <label> }`` and an id projection
    stays a leaf.
    """
    model_field_name: Annotated[str | None, Field(exclude=True)] = None
    """Owning Django field name when the final GraphQL field is aliased."""


@dataclass(frozen=True, slots=True)
class DataQueryValueMap:
    """One schema-owned enum rewrite into a row or filter value domain."""

    from_value: Annotated[Any, Field(serialization_alias="from")]
    to_value: Annotated[Any, Field(serialization_alias="to")]


@dataclass(frozen=True, slots=True)
class DataQueryDrill:
    """An executable bucket predicate; only an extraction part may have none.

    A declared server group axis without an executable drill fails the schema
    build (``ResourceQueryProjection.drill``).

    JSON path nulls are values, whereas SQL null buckets use ``isNull``. A
    range is half-open and its boundaries come from the aggregate owner.
    """

    kind: str
    field: str
    value_key: str
    range_key: str | None = None
    json_path: str | None = None
    value_transform: str | None = None
    value_map: tuple[DataQueryValueMap, ...] = ()
    null_mode: str = "isNull"


@dataclass(frozen=True, slots=True)
class DataQueryExtraction:
    """One aggregate-owned date extraction and its optional drill capability."""

    name: str
    input: str
    key: str
    range_key: str | None = None
    drill: DataQueryDrill | None = None


@dataclass(frozen=True, slots=True)
class DataQueryServerAxis:
    """Aggregate input and result names, independent of row selection paths."""

    input: str
    key: str
    label_input: str | None = None
    label_key: str | None = None
    value_map: tuple[DataQueryValueMap, ...] = ()
    """Translate emitted bucket symbols into the row's value domain."""


@dataclass(frozen=True, slots=True)
class DataQueryAxis:
    """One group identity shared by server and client row models.

    Row paths are final selectable fields, absent for aggregate-only axes.
    ``server`` is absent for bounded client row-model axes.
    """

    field: str
    kind: str = "column"
    identity_path: str | None = None
    label_path: str | None = None
    paths: tuple[str, ...] = ()
    server: DataQueryServerAxis | None = None
    extractions: tuple[DataQueryExtraction, ...] = ()
    drill: DataQueryDrill | None = None


@dataclass(frozen=True, slots=True)
class DataQueryIdentity:
    """The final selection field carrying public row identity."""

    field: str


@dataclass(frozen=True, slots=True)
class DataQueryFilter:
    """A final bool-exp field and its executable canonical operators."""

    field: str
    operators: tuple[str, ...]
    scalar: str
    values: tuple[DataResourceEnumValueMetadata, ...] = ()
    value_map: tuple[DataQueryValueMap, ...] = ()

    def comparison(self, operator: str, operand: Any) -> dict[str, Any]:
        """Return this field's Hasura comparison for one canonical operator and its operand.

        A returned enum symbol maps into the filter's domain through ``value_map``;
        ``inList``/``notInList`` take a list and ``isNull`` a boolean. Text-pattern
        operators need escaping the browser's ``ResourceQuery.toWhere`` owns, so
        only operators whose operand passes unchanged translate here. Raises
        ``ValueError`` for an operator this field does not execute or a mistyped operand.
        """

        if operator not in self.operators:
            raise ValueError(f"filter {self.field!r} accepts {', '.join(self.operators)}, not {operator!r}.")
        wire = hasura_comparison_operator(operator)
        if operator == "isNull":
            if not isinstance(operand, bool):
                raise ValueError(f"filter {self.field!r} isNull takes true or false.")
            return {wire: operand}
        domain = {item.from_value: item.to_value for item in self.value_map}

        def mapped(value: Any) -> Any:
            if isinstance(value, (dict, list)):
                raise ValueError(f"filter {self.field!r} {operator} takes a single value.")
            return domain.get(value, value)

        if operator in _LIST_OPERATORS:
            if not isinstance(operand, list):
                raise ValueError(f"filter {self.field!r} {operator} takes a list.")
            return {wire: [mapped(item) for item in operand]}
        if operator not in _OPERAND_OPERATORS:
            raise ValueError(f"filter {self.field!r} {operator} is a text pattern; translate it with ResourceQuery.")
        return {wire: mapped(operand)}


@dataclass(frozen=True, slots=True)
class DataQueryOrder:
    """A final order input field."""

    field: str


@dataclass(frozen=True, slots=True)
class DataQueryRelation:
    """Public relation identity and label selections on this resource."""

    model: str
    identity_path: str | None
    label_path: str | None = None


@dataclass(frozen=True, slots=True)
class DataQueryRow:
    """A semantic row accessor and the final GraphQL paths needed to read it."""

    path: str
    paths: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DataQueryField:
    """A final readable or queryable field and its executable capabilities."""

    kind: str
    scalar: str | None = None
    values: tuple[DataResourceEnumValueMetadata, ...] = ()
    nullable: bool = True
    filter: DataQueryFilter | None = None
    sort: DataQueryOrder | None = None
    relation: DataQueryRelation | None = None
    row: DataQueryRow | None = None


@dataclass(frozen=True, slots=True)
class DataQuerySort:
    """The resource's declared default ordering."""

    default: tuple[DataDefaultSortMetadata, ...] = ()


@dataclass(frozen=True, slots=True)
class DataResourceQuery:
    """Complete query vocabulary finalized once from the exposed schema.

    Consumers validate intent and project native transport and row-model state.
    Identity, capabilities and group predicates have no parallel wire owners.
    """

    identity: DataQueryIdentity
    fields: dict[str, DataQueryField] = dataclasses.field(default_factory=dict)
    axes: dict[str, DataQueryAxis] = dataclasses.field(default_factory=dict)
    sort: DataQuerySort = dataclasses.field(default_factory=DataQuerySort)

    def where(self, filters: Mapping[str, Any]) -> dict[str, Any]:
        """Translate a canonical filter, field to operator to operand, into this resource's Hasura ``where``.

        ``{"status": {"inList": ["OPEN"]}, "due_date": {"gte": "2026-03-01"}}`` becomes one
        conjunctive ``where`` over the fields' final bool-exp names (:meth:`DataQueryFilter.comparison`).
        A field with a closed domain (its enum values) takes only those symbols. Raises ``ValueError``
        for a field without a filter, an operator it does not execute or an operand outside its domain.
        """

        where: dict[str, Any] = {}
        for name, conditions in filters.items():
            query_field = self.fields.get(name)
            if query_field is None or (declared := query_field.filter) is None:
                raise ValueError(f"Cannot filter by {name!r}. Filterable fields: {', '.join(self.filter_names())}.")
            if not isinstance(conditions, Mapping) or not conditions:
                raise ValueError(f"filter {name!r} needs one or more of: {', '.join(declared.operators)}.")
            domain = tuple(item.value for item in query_field.values or declared.values)
            comparison: dict[str, Any] = {}
            for operator, operand in conditions.items():
                if domain and operator != "isNull" and any(
                    item not in domain for item in (operand if isinstance(operand, list) else [operand])
                ):
                    raise ValueError(f"filter {name!r} takes one of: {', '.join(domain)}.")
                comparison.update(declared.comparison(operator, operand))
            where[declared.field] = comparison
        return where

    def filter_names(self) -> tuple[str, ...]:
        """Return the canonical names of the fields this resource filters, in declaration order."""

        return tuple(name for name, query_field in self.fields.items() if query_field.filter is not None)


@dataclass(frozen=True, slots=True)
class DataAggregateMeasureMetadata:
    """Aggregate measure selectable for one resource."""

    op: str
    field: str | None = None
    input: str | None = None


@dataclass(frozen=True, slots=True)
class DataDefaultSortMetadata:
    """One model default ordering term exposed through the resource order input."""

    field: str
    direction: str


@dataclass(frozen=True, slots=True)
class DataLinesMetadata:
    """Editable child-lines contract for one document resource.

    Emitted when a resource declares ``lines=`` (F6): the frontend reads it to
    drive the ``EditableLines`` composer and the authored ``<res>_save``
    diff-apply mutation. ``field`` is the parent's child accessor, ``model_label``
    the child model, ``input_type`` the shared GraphQL line input (an optional
    public ``id`` plus the editable child columns), and ``fields`` the per-column
    metadata (scalar/widget) the line cells render. ``position_field`` names the
    integer order column when the child carries one. ``defaults`` contains
    backend-authored scalar values for a newly added row. ``lock_field`` names
    the child node's read-only list of the fields a row's own state locks; a row
    with any is a system row the composer keeps in place.
    """

    field: str
    model_label: str
    input_type: str | None = None
    fields: tuple[DataResourceFieldMetadata, ...] = ()
    position_field: str | None = None
    defaults: dict[str, str | int | float | bool | None] = dataclasses.field(default_factory=dict)
    lock_field: str | None = None


@dataclass(frozen=True, slots=True)
class DataResourceRoots:
    """GraphQL wire root names emitted for one model data resource."""

    list_name: Annotated[str | None, Field(serialization_alias="list")] = None
    detail_name: Annotated[str | None, Field(serialization_alias="detail")] = None
    aggregate_name: Annotated[str | None, Field(serialization_alias="aggregate")] = None
    group_name: Annotated[str | None, Field(serialization_alias="groups")] = None
    group_count_name: Annotated[str | None, Field(serialization_alias="groupsCount")] = None
    create_name: Annotated[str | None, Field(serialization_alias="create")] = None
    update_name: Annotated[str | None, Field(serialization_alias="update")] = None
    save_name: Annotated[str | None, Field(serialization_alias="save")] = None
    delete_name: Annotated[str | None, Field(serialization_alias="delete")] = None
    delete_preview_name: Annotated[str | None, Field(serialization_alias="deletePreview")] = None
    changes_name: Annotated[str | None, Field(serialization_alias="changes")] = None
    repair_choices_name: Annotated[str | None, Field(serialization_alias="repairChoices")] = None


@dataclass(frozen=True, slots=True)
class DataResourceTypeNames:
    """GraphQL type names owned or referenced by one data resource."""

    query: str | None = None
    node: str | None = None
    filter: str | None = None
    order: str | None = None
    aggregate: str | None = None
    grouped: str | None = None
    group_key: str | None = None
    group_by_spec: str | None = None
    group_order: str | None = None
    having: str | None = None
    create_input: str | None = None
    update_input: str | None = None
    delete_payload: str | None = None


@dataclass(frozen=True, slots=True)
class DataResourceSubtitleMetadata:
    """Declared dotted selection paths for a resource record's subtitle facts.

    The closed ``created``/``updated``/``word_count`` fact set is the renderer's
    vocabulary; adding a fact extends this declaration and its presentation
    together at the same seam.
    """

    created: str | None = None
    updated: str | None = None
    word_count: str | None = None


@dataclass(frozen=True, slots=True)
class RecordAccessSubjectMetadata:
    """An accepted subject type and relation, with its matching picker resource."""

    type: str
    relation: str | None
    resource: str | None


@dataclass(frozen=True, slots=True)
class GrantableRelationMetadata:
    """One model-declared direct relation exposed through record access, with the label people see."""

    relation: str
    label: str
    permission: str
    subjects: tuple[RecordAccessSubjectMetadata, ...]


@dataclass(frozen=True, slots=True)
class DataMutationArgument:
    """One declared mutation argument with its final GraphQL wire type."""

    name: str
    type: str


@with_config(alias_generator=to_camel)
@dataclass(frozen=True, slots=True)
class DataResourceMetadata:
    """Final resource facts with camelCase envelope keys, including nested descriptions."""

    model: Annotated[type[models.Model] | None, Field(exclude=True)]
    model_label: str
    resource_type: str | None
    app_label: str
    model_name: str
    query: DataResourceQuery
    roots: DataResourceRoots
    type_names: DataResourceTypeNames
    contributors: Annotated[tuple[str, ...], Field(exclude=True)] = dataclasses.field(
        default=(),
        compare=False,
        repr=False,
    )
    canonical_label: str | None = None
    concrete_kinds: tuple[str, ...] = ()
    record_edges: tuple[str, ...] = ()
    mergeable: bool = False
    """Whether the model composes ``MergeableMixin``, so the shared ``merge_records`` verb serves it."""
    history: bool = False
    """Whether the model keeps native history, so the provenance ``history`` surface serves its records."""
    row_model: str = "server"
    record_representation: str | None = None
    record_search_fields: tuple[str, ...] = ()
    context_fields: tuple[str, ...] = ()
    """Readable fields rendered as the record header's compact facts line."""
    summary_fields: Annotated[tuple[str, ...], Field(exclude=True)] = ()
    """Readable fields a bounded list read returns per row, as declared; empty takes the reader's default.

    Server-side only: the generated MCP readers consume it, so the browser artifact omits it.
    """
    subject_field: str | None = None
    subtitle: DataResourceSubtitleMetadata | None = None
    grantable: tuple[GrantableRelationMetadata, ...] = ()
    impl_fields: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    fields: tuple[DataResourceFieldMetadata, ...] = ()
    aggregate_fields: tuple[str, ...] = ()
    aggregate_measures: tuple[DataAggregateMeasureMetadata, ...] = ()
    default_measures: tuple[DataAggregateMeasureMetadata, ...] = ()
    create_fields: tuple[str, ...] = ()
    update_fields: tuple[str, ...] = ()
    create_arguments: tuple[DataMutationArgument, ...] = ()
    update_arguments: tuple[DataMutationArgument, ...] = ()
    save_arguments: tuple[DataMutationArgument, ...] = ()
    required_create_fields: tuple[str, ...] = ()
    revision_fields: tuple[str, ...] = ()
    lines: Annotated[DataLinesMetadata | None, Field(serialization_alias="linesResource")] = None

    def as_wire(self, *, schema_name: str) -> dict[str, object]:
        """Return this resource metadata in JSON-safe frontend wire shape."""

        return {"schemaName": schema_name, **_RESOURCE_ADAPTER.dump_python(self, mode="json", by_alias=True)}


_RESOURCE_ADAPTER = TypeAdapter(DataResourceMetadata)
"""Serialize nested descriptions through the root adapter to inherit its envelope aliases."""
