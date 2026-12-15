"""Live GraphQL schema assembly from discovered addon parts."""

from __future__ import annotations

import copy
import logging
import threading
import traceback
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
from importlib import import_module
from typing import Any, ClassVar, cast

import strawberry
from django.apps import AppConfig, apps
from django.conf import settings
from django.core.exceptions import NON_FIELD_ERRORS, FieldDoesNotExist, ImproperlyConfigured, ValidationError
from django.db import models
from django.utils.functional import cached_property
from django.utils.module_loading import import_string
from django_compose.components import InstalledComponents, installed_components
from rebac import MissingActorError, PermissionDenied
from rebac.graphql.strawberry import RebacExtension
from rebac.graphql.strawberry_django import RebacDjangoOptimizerExtension
from rebac.resources import model_resource_type
from strawberry.extensions import SchemaExtension
from strawberry.scalars import JSON
from strawberry.schema.schema_converter import GraphQLCoreConverter
from strawberry.schema.types.scalar import DEFAULT_SCALAR_REGISTRY
from strawberry.tools import merge_types
from strawberry.types.arguments import convert_argument
from strawberry.types.base import StrawberryObjectDefinition, get_object_definition
from strawberry.types.enum import StrawberryEnumDefinition
from strawberry.types.execution import ExecutionContext
from strawberry.types.field import StrawberryField
from strawberry.types.scalar import ScalarDefinition
from strawberry.types.union import StrawberryUnion
from strawberry_django.utils.typing import get_django_definition
from strawberry_django_aggregates import ChoicesValueNotInEnumError
from strawberry_django_hasura import hasura_config

from angee.base.addons import addon_contribution, addon_facts, is_angee_addon, optional_addon_module
from angee.base.exceptions import DomainError
from angee.base.fields.implementation import ImplClassField
from angee.base.models.locks import StaleRevisionError
from angee.base.permissions import require_rebac_queryset
from angee.base.serialization import json_bound_violation
from angee.graphql.data.contracts import DataResourceMetadata
from angee.graphql.data.metadata import (
    data_resource_contributions,
    finalize_data_resources,
    readable_model_field_names,
)
from angee.graphql.errors import classify_error, validation_error
from angee.graphql.field_types import ReferenceDisplayRead, read_implementation_key
from angee.graphql.ids import assert_unique_sqid_prefixes
from angee.graphql.introspection import (
    django_model,
    surface_field_names,
    surface_name,
)
from angee.graphql.view_as import ViewAsReadOnlyExtension
from graphql import (
    FieldNode,
    GraphQLError,
    GraphQLObjectType,
    GraphQLSchema,
    ListValueNode,
    ObjectValueNode,
    Undefined,
    ValueNode,
    VariableNode,
    assert_input_type,
    coerce_input_value,
    get_named_type,
    get_nullable_type,
    validate_input_value,
    value_from_ast,
    value_from_ast_untyped,
)

DEFAULT_SCHEMA_NAME = "public"
"""Default GraphQL schema name served by Angee hosts."""

logger = logging.getLogger(__name__)
_EXPECTED_ERROR_CODES = frozenset(
    {
        "VALIDATION",
        "BAD_USER_INPUT",
        "UNAUTHENTICATED",
        "PERMISSION_DENIED",
        "FORBIDDEN",
    }
)

SCHEMA_PART_KEYS: tuple[str, ...] = (
    "query",
    "mutation",
    "subscription",
    "types",
    "extensions",
    "type_extensions",
    "input_extensions",
)
"""GraphQL merge buckets accepted from addon schema declarations."""

_NON_ROOT_KEYS = {"types", "extensions", "type_extensions", "input_extensions"}
_ROOT_TYPE_NAMES = {key: key.title() for key in SCHEMA_PART_KEYS if key not in _NON_ROOT_KEYS}


def _bounded_json(value: Any, node: ValueNode | None = None) -> Any:
    """Return a ``JSON`` input value unchanged once it is within Angee's JSON bounds."""

    violation = json_bound_violation(value)
    if violation:
        raise GraphQLError(f"JSON input {violation}.", node, extensions={"code": "BAD_USER_INPUT"})
    return value


def _parse_json_literal(node: ValueNode, variables: dict[str, Any] | None = None) -> Any:
    """Bound a ``JSON`` literal; one that embeds a variable is refused, located at that variable.

    A literal is coerced once for each field that carries it, so a variable it
    embeds would be measured, and expanded downstream, once per aliased field;
    a whole variable is coerced once per operation. The parser bounds a
    literal's nesting, and this walk keeps an explicit stack all the same.
    """

    del variables
    pending = [node]
    while pending:
        item = pending.pop()
        if isinstance(item, VariableNode):
            raise GraphQLError(
                "A JSON literal cannot embed a variable: pass the whole value as a variable.",
                item, extensions={"code": "BAD_USER_INPUT"},
            )
        if isinstance(item, ListValueNode):
            pending.extend(item.values)
        elif isinstance(item, ObjectValueNode):
            pending.extend(field.value for field in item.fields)
    return _bounded_json(value_from_ast_untyped(node), node)


JSON_SCALAR: ScalarDefinition = replace(
    DEFAULT_SCALAR_REGISTRY[JSON], parse_value=_bounded_json, parse_literal=_parse_json_literal,
)
"""Strawberry's ``JSON`` scalar, its input held to ``MAX_JSON_DEPTH`` and ``MAX_JSON_MEMBERS``.

Every schema ``GraphQLSchemas`` builds maps ``strawberry.scalars.JSON`` to it.
A variable or literal past either bound (``angee.base.serialization``), and a
literal that embeds a variable, are refused as ``BAD_USER_INPUT`` while the
request is validated or coerced, so no resolver, permission check or query runs
for them; a literal's refusal names its location. Output serialization and the
printed SDL stay Strawberry's own.
"""


class AngeeSchema(strawberry.Schema):
    """Strawberry schema that exposes stable REBAC denial codes."""

    angee_resources: tuple[DataResourceMetadata, ...] = ()
    """Model resource metadata carried by this built schema."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Redacting relation fields declare this native metadata marker. Only
        # their target types need nullable details; root-only projections keep
        # their required-field contract. Native field definitions and inputs
        # remain unchanged, including the printer's field identity backrefs.
        targets = {
            get_named_type(field.type)
            for node in self._schema.type_map.values() if isinstance(node, GraphQLObjectType)
            for field in node.fields.values()
            if (declaration := field.extensions.get(GraphQLCoreConverter.DEFINITION_BACKREF)) is not None
            and declaration.metadata.get(ReferenceDisplayRead)
        }
        for node in targets:
            if not isinstance(node, GraphQLObjectType):
                continue
            definition = node.extensions.get(GraphQLCoreConverter.DEFINITION_BACKREF)
            if (
                not isinstance(definition, StrawberryObjectDefinition)
                or get_django_definition(definition.origin) is None
            ):
                continue
            for field in node.fields.values():
                projection = field.extensions[GraphQLCoreConverter.DEFINITION_BACKREF]
                if projection.python_name not in {"id", "display_name", "redacted_fields"}:
                    field.type = get_nullable_type(field.type)

    def get_extensions(self, sync: bool = False) -> list[SchemaExtension]:
        """Add configured native extension factories to every named schema.

        ``ANGEE_GRAPHQL_EXTENSION_FACTORIES`` contains dotted callables accepting
        Strawberry's ``sync`` flag and returning a native SchemaExtension class.
        Native construction keeps one extension instance per execution, including
        schemas whose addon bucket contributes its own extensions.
        """

        return [
            *super().get_extensions(sync=sync),
            ReferenceDisplayRead(),
            *(import_string(path)(sync=sync)() for path in settings.ANGEE_GRAPHQL_EXTENSION_FACTORIES),
        ]

    def get_fields(self, type_definition: StrawberryObjectDefinition) -> list[StrawberryField]:
        """Read each output field projecting an implementation key nullable (``read_implementation_key``).

        Strawberry asks every object type's fields, its extensions' included,
        through this hook before converting them, so every such column of every
        type an Angee schema exposes reads alike, with no declaration naming it.
        """

        fields = super().get_fields(type_definition)
        if not type_definition.is_input:
            for field in fields:
                read_implementation_key(field)
        return fields

    @lru_cache
    def get_type_by_name(
        self,
        name: str,
    ) -> StrawberryObjectDefinition | ScalarDefinition | StrawberryEnumDefinition | StrawberryUnion | None:
        """Expose final extension fields to native schema/optimizer consumers.

        Strawberry merges extensions in graphql-core, while its type map keeps
        the primary declaration. Project the executable fields (including their
        native optimizer stores) onto a schema-local definition. Shared addon
        declarations remain untouched when another named schema is built.
        """

        definition = super().get_type_by_name(name)
        graphql_type = self._schema.get_type(name)
        if (
            isinstance(definition, StrawberryObjectDefinition)
            and isinstance(graphql_type, GraphQLObjectType)
            and graphql_type.extensions.get(GraphQLCoreConverter.OBJECT_EXTENSIONS_BACKREF)
        ):
            return replace(
                definition,
                fields=[
                    field.extensions[GraphQLCoreConverter.DEFINITION_BACKREF] for field in graphql_type.fields.values()
                ],
            )
        return definition

    def process_errors(
        self,
        errors: list[GraphQLError],
        execution_context: ExecutionContext | None = None,
    ) -> None:
        """Attach GraphQL error codes; the sanitizer logs each unexpected error once.

        Strawberry's own ``process_errors`` is replaced, not extended: it logs the
        ``GraphQLError`` itself, and printing one quotes the request's text at the
        error's location, so a value written inline in the document (a token, a
        password) would reach the log. No record quotes the request or its
        variables; refusals are not logged. The request's variables are read only
        to name the column of a refused grouped read (:meth:`_grouped_choice_columns`).
        """

        variables = execution_context.variables if execution_context is not None else None
        for error in errors:
            if error.path is None and (error.original_error is None or isinstance(error.original_error, GraphQLError)):
                # graphql-core's document validation and request coercion errors
                # can echo submitted values, including inline literals.
                # They reach the client as they are and are not logged.
                if isinstance(error.original_error, GraphQLError):
                    error.extensions = {"code": (error.extensions or {}).get("code", "BAD_USER_INPUT")}
                continue
            self._apply_rebac_code(error)
            self._apply_validation_error(error)
            self._sanitize_unexpected_error(error, variables)

    def _sanitize_unexpected_error(self, error: GraphQLError, variables: Mapping[str, Any] | None = None) -> None:
        """Keep resolver implementation details out of public GraphQL errors.

        An error that is no refusal is logged here, once, as its class, response
        path and frames; an error raised already located is its own original.
        A grouped read the grouping library refuses because a row holds a value
        outside a column's choices (``ChoicesValueNotInEnumError``) is a refusal:
        answered publicly in Angee's words, naming the column from the request
        (:meth:`_grouped_choice_columns`), and not logged. The library's message,
        which names the stored value, reaches neither the client nor a record;
        an operator finds such rows with ``check --database`` (``angee.E052``) and
        sees them marked "Not registered" in the console.
        """

        # graphql-core passes a raised error that carries a path through unwrapped.
        original = error if error.original_error is None else error.original_error
        if isinstance(original, MissingActorError | PermissionDenied):
            return
        if isinstance(original, ChoicesValueNotInEnumError):
            error.message = self._group_key_refusal(self._grouped_choice_columns(error, variables))
            error.extensions = {"code": "BAD_USER_INPUT"}
            error.original_error = None
            return
        if isinstance(original, DomainError):
            error.message = original.code
            error.extensions = {"code": original.code}
            if isinstance(original, StaleRevisionError):
                error.extensions["current_revision"] = original.current
            error.original_error = None
            return
        if validation_error(original) is not None:
            return
        classification = classify_error(original)
        if classification.expected:
            error.message = classification.message
            error.extensions = {"code": classification.code}
            return
        if isinstance(original, GraphQLError) and (error.extensions or {}).get("code") in _EXPECTED_ERROR_CODES:
            extensions = error.extensions or {}
            code = extensions["code"]
            error.extensions = {"code": code}
            if code == "VALIDATION":
                error.extensions.update(
                    {key: extensions[key] for key in ("validationErrors", "formErrors") if key in extensions}
                )
            return
        logger.error(
            "Unexpected GraphQL resolver error (%s) at path %s.\n%s",
            type(original).__name__,
            error.path,
            "".join(traceback.format_tb(original.__traceback__)),
        )
        error.message = classification.message
        error.extensions = {"code": "INTERNAL"}
        # The error travels on in the execution result to views, extensions and
        # whatever they log. Detach the original after recording its class, path
        # and frames so secrets in exception values do not travel with it.
        error.original_error = None

    @staticmethod
    def _group_key_refusal(columns: Sequence[models.Field[Any, Any]]) -> str:
        """Say why a list cannot be grouped by ``columns``: one holds a value its choices no longer name."""

        implementations: list[models.Field[Any, Any]] = [
            field for field in columns if isinstance(field, ImplClassField)
        ]
        named = implementations or list(columns)
        label = " or ".join(str(field.verbose_name) for field in named) or "this field"
        if implementations:
            return (
                "A record holds an implementation that is not registered, "
                f"so this list cannot be grouped by {label} until that is resolved."
            )
        return (
            f"A record holds a {label} that is no longer offered, "
            "so this list cannot be grouped by it until that is resolved."
        )

    def _grouped_choice_columns(
        self, error: GraphQLError, variables: Mapping[str, Any] | None,
    ) -> list[models.Field[Any, Any]]:
        """The choices columns a refused groups read groups by, read from the request.

        The read's root names its resource (``roots.group_name``) and so its model; its
        ``group_by`` argument, a literal or a variable, coerced through this schema, names the
        columns.
        """

        node = error.nodes[0] if error.nodes else None
        query = self._schema.query_type
        if not isinstance(node, FieldNode) or query is None:
            return []
        resource = next((
            candidate for candidate in self.angee_resources
            if candidate.roots.group_name == node.name.value and candidate.model is not None
        ), None)
        root = query.fields.get(node.name.value)
        argument = next((candidate for candidate in node.arguments or () if candidate.name.value == "group_by"), None)
        if resource is None or resource.model is None or root is None or argument is None:
            return []
        if "group_by" not in root.args:
            return []
        argument_type = root.args["group_by"].type
        try:
            specs = (
                coerce_input_value((variables or {}).get(argument.value.name.value), argument_type)
                if isinstance(argument.value, VariableNode)
                else value_from_ast(argument.value, argument_type, dict(variables or {}))
            )
        except GraphQLError:
            return []
        columns: list[models.Field[Any, Any]] = []
        for spec in specs if isinstance(specs, list) else ():
            path = spec.get("field") if isinstance(spec, Mapping) else None
            try:
                field = resource.model._meta.get_field(str(getattr(path, "value", path)))
            except FieldDoesNotExist:
                continue
            if isinstance(field, models.Field) and field.choices:
                columns.append(field)
        return columns

    def _apply_rebac_code(self, error: GraphQLError) -> None:
        """Attach the code owned by a REBAC denial exception."""

        classification = classify_error(error.original_error)
        if classification.code not in ("UNAUTHENTICATED", "PERMISSION_DENIED"):
            return
        error.extensions = {**(error.extensions or {}), "code": classification.code}

    def _apply_validation_error(self, error: GraphQLError) -> None:
        """Expose a Django ``ValidationError`` as a per-field error extension.

        Model validation (``full_clean``) raises a ``ValidationError`` whose
        ``message_dict`` keys are model field names. Surface them as
        ``validationErrors`` using this schema's naming convention for the
        field a form binds to, plus a ``formErrors`` list for non-field errors,
        so the client renders each message under its field instead of one
        opaque banner.
        """

        validation = validation_error(error.original_error)
        if validation is None:
            return
        error.message = classify_error(validation).message
        field_errors: dict[str, list[str]] = {}
        form_errors: list[str] = []
        # Django ValidationError has error_dict only for field-keyed errors.
        if hasattr(validation, "error_dict"):
            for field, messages in validation.message_dict.items():
                if field == NON_FIELD_ERRORS:
                    form_errors.extend(messages)
                else:
                    head, separator, nested = field.partition(".")
                    wire_name = self.config.name_converter.get_graphql_name(StrawberryField(python_name=head))
                    path = f"{wire_name}.{nested}" if separator else wire_name
                    field_errors[path] = list(messages)
        else:
            form_errors.extend(validation.messages)
        error.extensions = {
            **(error.extensions or {}),
            "code": "VALIDATION",
            "validationErrors": field_errors,
            "formErrors": form_errors,
        }


@dataclass(frozen=True, slots=True)
class SchemaParts:
    """Normalized GraphQL merge buckets for one schema name."""

    query: tuple[object, ...] = ()
    """Root query surfaces."""

    mutation: tuple[object, ...] = ()
    """Root mutation surfaces."""

    subscription: tuple[object, ...] = ()
    """Root subscription surfaces."""

    types: tuple[object, ...] = ()
    """Additional Strawberry types included in the schema."""

    extensions: tuple[object, ...] = ()
    """Additional Strawberry schema extensions."""

    type_extensions: tuple[object, ...] = ()
    """Native Strawberry extension types registered after addon bucket merging."""

    input_extensions: tuple[object, ...] = ()
    """Native Strawberry input extension types registered after addon bucket merging."""

    @classmethod
    def from_mapping(
        cls,
        app_config: AppConfig,
        name: str,
        raw_entry: Mapping[object, object],
    ) -> SchemaParts:
        """Return normalized schema parts declared by one addon."""

        unknown = set(raw_entry) - set(SCHEMA_PART_KEYS)
        if unknown:
            listed = ", ".join(sorted(str(key) for key in unknown))
            raise ImproperlyConfigured(f"{app_config.name}.schemas[{name!r}] has unknown keys: {listed}")
        return cls(**{key: _schema_part_values(app_config, name, key, raw_entry.get(key)) for key in SCHEMA_PART_KEYS})

    def merge(self, other: SchemaParts) -> SchemaParts:
        """Return these parts folded with ``other`` and deduped by identity."""

        return type(self)(
            query=self._dedupe_by_identity(self.query + other.query),
            mutation=self._dedupe_by_identity(self.mutation + other.mutation),
            subscription=self._dedupe_by_identity(self.subscription + other.subscription),
            types=self._dedupe_by_identity(self.types + other.types),
            extensions=self._dedupe_by_identity(self.extensions + other.extensions),
            type_extensions=self._dedupe_by_identity(self.type_extensions + other.type_extensions),
            input_extensions=self._dedupe_by_identity(self.input_extensions + other.input_extensions),
        )

    @staticmethod
    def _dedupe_by_identity(
        values: tuple[object, ...],
    ) -> tuple[object, ...]:
        """Return values with duplicate identities removed."""

        seen: set[int] = set()
        deduped: list[object] = []
        for value in values:
            marker = id(value)
            if marker in seen:
                continue
            seen.add(marker)
            deduped.append(value)
        return tuple(deduped)


class GraphQLSchemas:
    """Collection owner for named GraphQL schema parts and builds."""

    _discovered: ClassVar[GraphQLSchemas | None] = None

    def __init__(self, addons: Iterable[AppConfig]) -> None:
        """Store addon configs in deterministic discovery order."""

        self.addons = tuple(addons)
        self._builds: dict[str, strawberry.Schema] = {}
        self._build_lock = threading.RLock()

    @classmethod
    def from_discovery(cls) -> GraphQLSchemas:
        """Return schemas built from installed addon discovery."""

        if cls._discovered is None:
            cls._discovered = cls(apps.get_app_configs())
        return cls._discovered

    @cached_property
    def parts(self) -> dict[str, SchemaParts]:
        """Return deduplicated schema parts folded in addon order."""

        collected: dict[str, SchemaParts] = {}
        index = installed_components("angee.addons")
        for addon in self.addons:
            for name, parts in schema_parts_for(addon, index=index).items():
                collected[name] = collected.get(name, SchemaParts()).merge(parts)
        return collected

    def names(self) -> tuple[str, ...]:
        """Return contributed schema names in deterministic order."""

        return tuple(sorted(self.parts))

    def build(
        self,
        name: str = DEFAULT_SCHEMA_NAME,
    ) -> strawberry.Schema:
        """Return the merged live Strawberry schema named ``name``."""

        cached = self._builds.get(name)
        if cached is not None:
            return cached
        with self._build_lock:
            cached = self._builds.get(name)
            if cached is None:
                cached = self._build(name)
                self._builds[name] = cached
            return cached

    def graphql_schema(self, name: str = DEFAULT_SCHEMA_NAME) -> GraphQLSchema:
        """Return the introspectable graphql-core schema for the named bucket.

        The public accessor for callers (e.g. the MCP tool layer) that walk the schema's
        types/fields/args. Owns the one reach into Strawberry's underlying graphql-core
        schema so siblings don't couple to that private attribute.
        """

        return self.build(name)._schema

    def resources(self, name: str = DEFAULT_SCHEMA_NAME) -> tuple[DataResourceMetadata, ...]:
        """Return the named schema's finalized model resource descriptions."""

        return cast(AngeeSchema, self.build(name)).angee_resources

    def resource_filter(self, model: type[models.Model], value: Any, *, max_depth: int = 12) -> Any:
        """Coerce a stored resource condition and return its native queryset filter.

        The console resource is the authoring contract when present. Final input
        extensions, scalar coercion, public IDs and expression aliases are the
        same ones used by its GraphQL list field; callers supply their own scope.
        """
        if json_bound_violation(value, depth=max_depth, members=None):
            raise ValidationError(f"Resource conditions exceed nesting depth {max_depth}.")
        for name in sorted(self.names(), key=lambda name: (name != "console", name)):
            for surface in self.parts[name].query:
                for contribution in data_resource_contributions(surface):
                    resource = contribution.native_resource
                    if contribution.model is not model or resource is None or contribution.compile_filter is None:
                        continue
                    schema = self.build(name)
                    definition = get_object_definition(resource.filter_type, strict=True)
                    graphql_type = assert_input_type(self.graphql_schema(name).get_type(definition.name))
                    try:
                        coerced = coerce_input_value(value, graphql_type)
                        if coerced is Undefined:
                            errors: list[GraphQLError] = []
                            validate_input_value(value, graphql_type, lambda error, _path: errors.append(error))
                            raise ValidationError([error.message for error in errors])
                        where = convert_argument(
                            coerced,
                            definition.origin,
                            schema.schema_converter.scalar_registry,
                            schema.config,
                        )
                        return contribution.compile_filter(where)
                    except (GraphQLError, TypeError, ValueError) as error:
                        raise ValidationError(str(error)) from error
        raise ValidationError(f"{model._meta.label} has no filterable resource.")

    def render_publishers(self) -> dict[str, list[str]]:
        """Project server-only feeds and concrete readable fields across named schemas.

        Final resource metadata retains Django field aliases that public metadata
        deliberately omits. Build this projection at compose time, never on writes.
        """

        readable: dict[str, set[str]] = {}
        published: set[str] = set()
        for name in self.names():
            for resource in self.resources(name):
                if resource.model is None:
                    continue
                label = resource.model._meta.label_lower
                readable.setdefault(label, set()).update(readable_model_field_names(resource))
                if "changes" in resource.capabilities:
                    published.add(label)
        return {label: sorted(readable[label]) for label in sorted(published)}

    def _build(
        self,
        name: str,
    ) -> strawberry.Schema:
        """Build the merged live Strawberry schema named ``name``."""

        try:
            parts = self.parts[name]
        except KeyError as error:
            available = ", ".join(self.names()) or "none"
            raise ImproperlyConfigured(
                f"GraphQL schema {name!r} has no contributions; available schemas: {available}"
            ) from error

        types = self._schema_types(parts)
        query = self._merge_root(name, "query", parts.query)
        if query is None:
            raise ImproperlyConfigured(f"GraphQL schema {name!r} has no query root")
        self._assert_rebac_querysets(types)
        assert_unique_sqid_prefixes(types)
        self._describe_choice_enums(types)
        schema = AngeeSchema(
            query=query,
            mutation=self._merge_root(name, "mutation", parts.mutation),
            subscription=self._merge_root(
                name,
                "subscription",
                parts.subscription,
            ),
            types=cast(list[Any], list(types)),
            extensions=cast(
                list[Any],
                [
                    ViewAsReadOnlyExtension,
                    RebacExtension,
                    *parts.extensions,
                    RebacDjangoOptimizerExtension,
                ],
            ),
            config=replace(hasura_config(), scalar_map={JSON: JSON_SCALAR}),
        )
        resources = finalize_data_resources(
            schema._schema,
            (*parts.query, *parts.mutation, *parts.subscription),
        )
        self._attach_schema_metadata(schema, name=name, resources=resources)
        return schema

    def _attach_schema_metadata(
        self,
        schema: AngeeSchema,
        *,
        name: str,
        resources: tuple[DataResourceMetadata, ...],
    ) -> None:
        """Attach typed and serialized Angee metadata to a built schema."""

        schema.angee_resources = resources
        extensions = dict(schema._schema.extensions or {})
        angee_extensions = dict(cast(dict[str, object], extensions.get("angee") or {}))
        angee_extensions["resources"] = [item.as_wire(schema_name=name) for item in resources]
        extensions["angee"] = angee_extensions
        schema._schema.extensions = extensions

    def _schema_types(self, parts: SchemaParts) -> tuple[object, ...]:
        """Return concrete and native extension types registered with Strawberry."""

        return SchemaParts._dedupe_by_identity(parts.types + parts.type_extensions + parts.input_extensions)

    def render_sdl(self) -> dict[str, str]:
        """Return printed GraphQL SDL for every contributed schema."""

        return {name: self.build(name).as_str() for name in self.names()}

    def render_metadata(self) -> dict[str, dict[str, object]]:
        """Return JSON-safe schema metadata for every contributed schema."""

        rendered: dict[str, dict[str, object]] = {}
        for name in self.names():
            extensions = self.graphql_schema(name).extensions or {}
            rendered[name] = {
                "angee": cast(dict[str, object], extensions.get("angee") or {}),
            }
        return rendered

    def _merge_root(
        self,
        schema_name: str,
        key: str,
        surfaces: tuple[object, ...],
    ) -> Any | None:
        """Merge one root bucket after checking field collisions."""

        if not surfaces:
            return None

        owners: dict[str, object] = {}
        for surface in surfaces:
            for field_name in surface_field_names(surface):
                previous = owners.setdefault(field_name, surface)
                if previous is not surface:
                    raise ImproperlyConfigured(
                        f"GraphQL schema {schema_name!r} {key} field "
                        f"{field_name!r} is contributed by both "
                        f"{surface_name(previous)} and {surface_name(surface)}"
                    )
        root = merge_types(
            _ROOT_TYPE_NAMES[key],
            cast(tuple[type, ...], surfaces),
        )
        # Each named schema owns independent field objects: field extensions can
        # mutate fields in place during build, so a surface shared across schemas
        # must not hand the same field to two schema builds.
        definition = get_object_definition(root, strict=True)
        definition.fields = [copy.copy(field) for field in definition.fields]
        return root

    def _assert_rebac_querysets(
        self,
        types: tuple[object, ...],
    ) -> None:
        """Raise when a GraphQL-exposed REBAC model is not manager-scoped."""

        for surface in types:
            model = self._django_model_or_none(surface)
            if model is None or not model_resource_type(model):
                continue
            require_rebac_queryset(model)

    def _django_model_or_none(
        self,
        surface: object,
    ) -> type[models.Model] | None:
        """Return the strawberry-django model for ``surface`` when present."""

        try:
            return django_model(cast(type, surface))
        except ImproperlyConfigured:
            return None

    def _describe_choice_enums(
        self,
        types: tuple[object, ...],
    ) -> None:
        """Label Django choices from model fields and explicitly contributed enums."""

        for surface in types:
            if isinstance(surface, type) and issubclass(surface, models.Choices):
                self._describe_choice_enum(surface)
            model = self._django_model_or_none(surface)
            if model is None:
                continue
            for field in model._meta.get_fields():
                # django-choices-field declares choices_enum only on its enum-backed fields.
                choices_enum = getattr(field, "choices_enum", None)
                if choices_enum is None:
                    continue
                self._describe_choice_enum(cast(Any, choices_enum))

    def _describe_choice_enum(self, choices_enum: Any) -> None:
        """Attach Django choice member labels to the owned Strawberry enum values."""

        # Strawberry attaches definitions to decorated object/enum types only.
        definition = getattr(choices_enum, "__strawberry_definition__", None)
        if definition is None:
            strawberry.enum(choices_enum)
            definition = choices_enum.__strawberry_definition__
        labels = {member.value: str(member.label) for member in choices_enum}
        for value in definition.values:
            label = labels.get(value.value)
            if label is not None:
                value.description = label


def schema_parts_for(
    app_config: AppConfig,
    *,
    index: InstalledComponents | None = None,
) -> dict[str, SchemaParts]:
    """Return normalized GraphQL schema parts declared by one addon."""

    raw_schemas = _raw_schemas(app_config, index=installed_components("angee.addons") if index is None else index)
    if raw_schemas is None:
        return {}

    parts: dict[str, SchemaParts] = {}
    for raw_name, raw_entry in raw_schemas.items():
        name = str(raw_name)
        if not isinstance(raw_entry, Mapping):
            raise ImproperlyConfigured(f"{app_config.name}.schemas[{name!r}] must be a mapping")
        parts[name] = SchemaParts.from_mapping(app_config, name, raw_entry)
    return parts


def _raw_schemas(app_config: AppConfig, *, index: InstalledComponents) -> Mapping[str, Any] | None:
    """Return the raw schema declaration object for one addon, when present."""

    if not is_angee_addon(app_config, index=index):
        return None
    facts = addon_facts(app_config.name, "angee.graphql", index=index)
    if "schema" in facts:
        reference = facts["schema"]
        if not isinstance(reference, str):
            raise ImproperlyConfigured(f"{app_config.name}.graphql.schema must be a dotted reference")
        path = reference if reference.startswith(f"{app_config.name}.") else f"{app_config.name}.{reference}"
        try:
            module_path, name = path.rsplit(".", 1)
            module = import_module(module_path)
            if not hasattr(module, name):
                raise ImportError(f"{path} is not exported")
            return addon_contribution(module, name, kind="mapping", allow_callable=False)
        except ImportError as error:
            raise ImproperlyConfigured(f"{app_config.name}.graphql.schema references {path!r}") from error
    else:
        conventional = optional_addon_module(app_config, "schema", index=index)
        if conventional is None:
            return None
        return addon_contribution(conventional, "schemas", kind="mapping", allow_callable=False)


def _schema_part_values(
    app_config: AppConfig,
    name: str,
    key: str,
    value: object,
) -> tuple[object, ...]:
    """Return one schema part as a deterministic tuple."""

    if value is None:
        return ()
    if isinstance(value, set | frozenset):
        raise ImproperlyConfigured(f"{app_config.name}.schemas[{name!r}][{key!r}] must be a sequence, not a set")
    if isinstance(value, Sequence) and not isinstance(value, str | bytes):
        return tuple(value)
    return (value,)
