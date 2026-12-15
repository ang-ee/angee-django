"""Project additive Zed fragments and model-owned permissions during composition."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from django.apps import AppConfig, apps
from django.apps.registry import Apps
from django.core.exceptions import ImproperlyConfigured
from django.db import models
from django_compose.declarations import DeclarationValue, ModelDeclaration, ModelsView
from django_compose.serving import GENERATED_SENTINEL
from rebac.resources import model_resource_type, stores_rows
from rebac.schema import Definition, Permission, Schema, parse_zed, validate_schema
from rebac.schema import render_zed as render_schema
from rebac.schema.ast import AllowedSubject, FieldBinding, PermArrow, PermBinOp, PermExpr, PermNil, Relation
from rebac.schema.parser import ParseError
from rebac.schema.walker import find_permission

from angee.base.permissions import RecordGrant, declared_grants, declared_schema_path, merged_schema_relpath

if TYPE_CHECKING:
    from django_compose.model_composition import ModelComposition

EXTENSION_FILENAME = "permissions.extends.zed"


class SchemaExtensionError(RuntimeError):
    """An addon supplied a permission extension the composition cannot admit."""


@dataclass(slots=True)
class _SchemaSource:
    schema: Schema
    original: bytes
    changed: bool = False

    @classmethod
    def read(cls, path: Path, package: str) -> _SchemaSource:
        try:
            source = path.read_bytes()
            text = source.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            return cls(parse_zed(text), source)
        except (OSError, ValueError, ParseError) as error:
            raise SchemaExtensionError(f"{package}: {path.name}: {error}") from error


def _compose(
    app_configs: Iterable[AppConfig],
    field_owners: Mapping[str, Mapping[str, str]],
) -> dict[str, _SchemaSource]:
    configs = sorted(app_configs, key=lambda config: config.name)
    sources: dict[str, _SchemaSource] = {}
    definitions: dict[str, tuple[str, int]] = {}
    for config in configs:
        path = declared_schema_path(config)
        if path is None:
            continue
        package = config.name
        source = sources[package] = _SchemaSource.read(path, package)
        for index, definition in enumerate(source.schema.definitions):
            name = definition.resource_type
            if name in definitions:
                raise SchemaExtensionError(f"Duplicate definition {name!r} found in {definitions[name][0]} and {package}")
            definitions[name] = package, index

    extensions: dict[str, list[tuple[str, Definition]]] = defaultdict(list)
    donors: dict[str, set[str]] = defaultdict(set)
    for config in configs:
        path = Path(config.path) / EXTENSION_FILENAME
        if not path.exists():
            continue
        fragment = _SchemaSource.read(path, config.name).schema
        revision = fragment.headers.get("rebac_schema_revision", "0")
        for definition in fragment.definitions:
            name = definition.resource_type
            if name not in definitions:
                raise SchemaExtensionError(
                    f"{config.name}: {EXTENSION_FILENAME} extends {name!r}, which no installed addon declares"
                )
            extensions[name].append((config.name, definition))
            donors[definitions[name][0]].add(f"{config.name}@{revision}")

    for name, contributions in sorted(extensions.items()):
        package, index = definitions[name]
        source = sources[package]
        source.schema.definitions[index] = _extend(
            source.schema.definitions[index], contributions, field_owners.get(name, {}),
        )
        source.changed = True
    for package, contributors in donors.items():
        headers = sources[package].schema.headers
        contributors.update(part.strip() for part in headers.get("rebac_extended_by", "").split(",") if part.strip())
        headers["rebac_extended_by"] = ", ".join(sorted(contributors))

    _add_record_read_gates(configs, sources, definitions)
    for package, source in sources.items():
        if source.changed and (errors := validate_schema(source.schema, allow_undefined_types=True)):
            raise SchemaExtensionError(f"{package}: merged schema invalid: {'; '.join(errors)}")
    return sources


def _extend(
    definition: Definition,
    contributions: list[tuple[str, Definition]],
    owners: Mapping[str, str],
) -> Definition:
    """Use native Zed arm composition, admitting each new permission once."""

    base_names = {permission.name for permission in definition.permissions}
    declarations: dict[str, Permission] = {}
    for package, fragment in contributions:
        arms: list[Permission] = []
        for permission in fragment.permissions:
            name = permission.name
            if name in base_names:
                arms.append(permission)
                continue
            verb, delimiter, field = name.partition("__")
            if delimiter and verb in {"read", "write"} and owners.get(field) != package:
                raise SchemaExtensionError(
                    f"{package}: {definition.resource_type} field gate {name!r} on {field!r} must belong to this package; "
                    f"effective donor is {owners.get(field)!r}. Use a concrete donor's canonical field name."
                )
            if name in declarations:
                raise SchemaExtensionError(
                    f"{package}: permission {definition.resource_type}#{name} already declared by a contributor"
                )
            declarations[name] = permission
        try:
            definition = definition.extend(relations=fragment.relations, permission_arms=arms)
        except ValueError as error:
            raise SchemaExtensionError(f"{package}: {error}") from error
        touched = {arm.name for arm in arms}
        definition = replace(definition, permissions=tuple(
            replace(permission, expression=_union_operand(permission.expression))
            if permission.name in touched else permission
            for permission in definition.permissions
        ))

    collisions = declarations.keys() & {relation.name for relation in definition.relations}
    if collisions:
        raise SchemaExtensionError(
            f"{definition.resource_type}: permission declarations collide with relations: {sorted(collisions)}"
        )
    return replace(
        definition, permissions=tuple(sorted((*definition.permissions, *declarations.values()), key=lambda item: item.name)),
    )


def _union_operand(expression: PermExpr) -> PermExpr:
    if isinstance(expression, PermBinOp) and expression.op == "+":
        if isinstance(expression.left, PermNil):
            return expression.right
        if isinstance(expression.right, PermNil):
            return expression.left
    return expression


def _add_record_read_gates(
    configs: Iterable[AppConfig],
    sources: Mapping[str, _SchemaSource],
    definitions: Mapping[str, tuple[str, int]],
) -> None:
    from angee.base.models.refs import RecordRefMixin

    # The compiler has imported models. Django's models-ready phase follows this hook.
    all_models = sorted(
        (model for config in configs for model in (config.models or {}).values()),
        key=lambda model: model._meta.label_lower,
    )
    gated = [model for model in all_models if issubclass(model, RecordRefMixin) and model.record_identity_read]
    if not gated:
        return

    targets: list[tuple[str, str]] = []
    for model in all_models:
        resource_type = model_resource_type(model)
        if resource_type not in definitions or model._meta.proxy or not stores_rows(model):
            continue
        # canonical_model() follows related_model, which Django guards until models_ready.
        if any(
            model_resource_type(parent) and model._meta.get_ancestor_link(parent) is model._meta.pk
            for parent in model._meta.get_parent_list()
        ):
            continue
        package, index = definitions[resource_type]
        if find_permission(sources[package].schema.definitions[index], "read") is not None:
            targets.append((resource_type, f"{model._meta.app_label}_{model._meta.model_name}"))

    for model in gated:
        if not model.accepts_any_record_target:
            raise SchemaExtensionError(
                f"{model._meta.label}: record identity gates require an open record edge; "
                "closed edges declare their field gates with their target relations"
            )
        resource = model_resource_type(model)
        if resource is None or resource not in definitions:
            raise SchemaExtensionError(f"{model._meta.label}: record identity gates require a REBAC definition")
        package, index = definitions[resource]
        source = sources[package]
        definition = source.schema.definitions[index]
        pointer = model.record_ref_field()
        relations: list[Relation] = []
        expression: PermExpr = PermNil()
        for target, suffix in targets:
            name = f"{pointer.name}__{suffix}"
            relations.append(Relation(name, (AllowedSubject(target),), backing=FieldBinding(pointer.name)))
            arrow = PermArrow(name, "read")
            expression = arrow if isinstance(expression, PermNil) else PermBinOp("+", expression, arrow)
        permissions = tuple(Permission(f"read__{name}", expression) for name in (pointer.ct_field, pointer.fk_field))
        existing = {item.name for item in (*definition.relations, *definition.permissions)}
        if collisions := existing.intersection(item.name for item in (*relations, *permissions)):
            raise SchemaExtensionError(f"{model._meta.label}: record identity gate collision: {sorted(collisions)}")
        source.schema.definitions[index] = replace(
            definition, relations=(*definition.relations, *relations), permissions=(*definition.permissions, *permissions),
        )
        source.changed = True


def merged_schemas(
    app_configs: Iterable[AppConfig],
    *,
    field_owners: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, Schema]:
    """Return the effective declarations changed by additive composition."""

    return {
        package: source.schema
        for package, source in _compose(app_configs, field_owners or {}).items()
        if source.changed
    }


def render_zed(package: str, schema: Schema) -> str:
    """Render a compiler-owned Zed file using the library's native renderer."""

    headers = {"rebac_package": package, "rebac_schema_revision": "0", **schema.headers}
    return f"// {GENERATED_SENTINEL}\n" + render_schema(replace(schema, headers=headers))


def extension_source_map(
    app_configs: Iterable[AppConfig],
    *,
    field_owners: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[Path, str]:
    return {
        merged_schema_relpath(package): render_zed(package, schema)
        for package, schema in merged_schemas(app_configs, field_owners=field_owners).items()
    }


def composed_grants(composition: ModelComposition, source: type[models.Model]) -> dict[str, RecordGrant]:
    """Combine only explicit grant declarations of this record and its donors."""

    grants: dict[str, RecordGrant] = {}
    for contributor in (source, *composition.donors(source)):
        for name, grant in declared_grants(contributor).items():
            if grants.setdefault(name, grant) != grant:
                raise ImproperlyConfigured(
                    f"{source._meta.label_lower} composes conflicting rebac_grantable declarations for {name!r}."
                )
    return grants


def field_gate_owners(composition: ModelComposition) -> dict[str, dict[str, str]]:
    """Read the composer's concrete field origins for each effective resource type."""

    owners = {}
    for source in composition.ordered_models:
        resource_type = model_resource_type(source)
        if resource_type is not None:
            concrete = {field.name for field in composition.contributed_fields(source) if field.concrete}
            owners[resource_type] = {
                name: package for name, package in sorted(composition.contributed_field_origins(source))
                if name in concrete
            }
    return owners


class PermissionIntegration:
    """Publish effective schema and structural model declarations through django-compose."""

    external_root = "permissions"
    phase = "models"

    def model_declaration(self, composition: ModelComposition, source: type[models.Model]) -> ModelDeclaration:
        from rebac.mixins import REBAC_META_OPTIONS

        meta = {
            name: value
            for name in REBAC_META_OPTIONS
            if (value := getattr(source._meta, name, None)) is not None
        }
        attrs: dict[str, DeclarationValue] = {}
        grants = composed_grants(composition, source)
        if grants or "rebac_grantable" in vars(source) or composition.parent(source) is not None:
            attrs["rebac_grantable"] = {
                relation: grant.permission if grant.label is None else (grant.permission, grant.label)
                for relation, grant in grants.items()
            }
        return ModelDeclaration(attributes=attrs, meta_options=meta)

    def render(self, composition: ModelComposition, models: ModelsView | Apps) -> Mapping[Path, bytes]:
        sources = _compose(apps.get_app_configs(), field_gate_owners(composition))
        return {
            merged_schema_relpath(package): render_zed(package, source.schema).encode("utf-8")
            if source.changed else source.original
            for package, source in sources.items()
        }
