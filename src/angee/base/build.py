"""Additive REBAC-schema extension seam — domain vocabulary stays in its addon.

``django-zed-rebac`` owns permission sync: it reads one ``permissions.zed`` per
installed app, parses it, and hard-errors on a definition declared twice. The
SpiceDB schema language it accepts has no ``extend`` — a definition is owned,
whole, by exactly one file. That makes the owning file the only place a relation
can be declared, so a consumer addon that needs its own role vocabulary on
another addon's resource would otherwise have to edit that addon's zed. That
leaks domain vocabulary across ownership boundaries — the target addon should
own the *seam*, each extending addon its own vocabulary.

This module is that seam. A consumer addon contributes to a definition owned by
another addon through a sibling **``permissions.extends.zed``** fragment. Each
``definition <target> { … }`` block in the fragment names an existing definition
and lists the relations it contributes and the permission arms it unions in.
``django-zed-rebac`` never reads the fragment (it only reads ``permissions.zed``),
so there is no duplicate-definition collision. Instead the composer merges every
fragment into its target's owning package at build time, emits the merged
effective zed into the runtime tree, and repoints that package's
``AppConfig.rebac_schema`` at it — so native ``rebac sync --prune-stale``
and ``rebac check`` read the same merged superset.

Merge semantics (deterministic; composition order is ``sorted`` by contributor
package name):

- Contributed **relations** are appended to the target definition. A relation
  name already present on the base — or contributed by two fragments — is a
  hard collision (fail fast).
- Contributed **permission arms** are unioned (``+``) into the base permission
  of the same name, contributors in sorted order. A bare ``nil`` is the empty
  union operand; an unextended ``nil`` permission still denies everyone.
  A fragment may introduce a new capability permission; exactly one contributing
  package owns that name.
  New field gates additionally require a concrete column contributed by that
  same package's donor, using canonical Django field names rather than attnames
  or many-to-many fields. A second package cannot extend a contributed
  declaration; base-declared permissions keep the ordinary union-arm behavior.
  Missing field ownership and all declaration-name collisions fail closed.
- Extending a definition no installed package declares is a hard error.

The merged definition's identity changes whenever any contribution changes: the
relation/arm lines move the file's bytes (so ``compose --check`` reports drift) and
the per-relation/permission payload hash moves (so ``rebac sync`` re-applies).
The emitted header additionally records each contributor and its fragment
revision in ``@rebac_extended_by`` for provenance. The base package does **not**
bump its own ``@rebac_schema_revision`` for an additive extension — the
contribution is owned, and revisioned, by the contributing addon.

With no extension fragments or model-owned record identity gates, merging emits nothing. Phase-2 binding still
connects manifest-declared permission files to the upstream AppConfig seam.
The runtime's ``angee.E024`` check reads those effective files and rejects
caveated relation subjects because framework actor-scoped querysets have no
request caveat context, even though the local backend supports point checks.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from django.apps import AppConfig
from django.apps.registry import Apps
from django.core.exceptions import ImproperlyConfigured
from django.db import models
from django_compose.declarations import DeclarationValue, ModelDeclaration, ModelsView
from django_compose.serving import GENERATED_SENTINEL
from rebac.resources import model_resource_type
from rebac.schema import Definition, Permission, Schema, parse_zed, validate_schema
from rebac.schema import render_zed as render_schema
from rebac.schema.ast import AllowedSubject, FieldBinding, PermArrow, PermBinOp, PermExpr, PermNil, Relation

from angee.base.permissions import RecordGrant, declared_grants, declared_schema_path, merged_schema_relpath

if TYPE_CHECKING:
    from django_compose.model_composition import ModelComposition

__all__ = [
    "EXTENSION_FILENAME",
    "PermissionIntegration",
    "composed_grants",
    "field_gate_owners",
    "SchemaExtensionError",
    "extension_source_map",
    "merged_schemas",
]

# A consumer addon contributes to another addon's definitions through this
# sibling of the library-owned ``permissions.zed``. Its presence is the marker;
# the library never reads it.
EXTENSION_FILENAME = "permissions.extends.zed"

# Merged effective zed lives under this runtime subtree, one file per owning
# package: ``runtime/permissions/<package>.zed``.


class SchemaExtensionError(RuntimeError):
    """Raised when a ``permissions.extends.zed`` fragment cannot be merged."""


# ---------- discovery ----------


def _schema_path(app_config: AppConfig, filename: str) -> Path | None:
    """Return an app's schema file path if it exists, matching ``rebac sync``."""

    path = Path(app_config.path) / filename
    return path if path.exists() else None




def _parse(path: Path, package: str) -> Schema:
    """Parse one zed file, wrapping any failure with its owning package."""

    try:
        return parse_zed(path.read_text(encoding="utf-8"))
    except Exception as error:  # noqa: BLE001 — re-raised with provenance
        raise SchemaExtensionError(f"{package}: {error}") from error


def _base_index(
    app_configs: Iterable[AppConfig],
) -> tuple[dict[str, Schema], dict[str, str]]:
    """Return ``package -> base Schema`` and ``resource_type -> owning package``.

    The owner index is the one source of truth for which package a definition
    belongs to; a definition declared by two packages is the library's own
    duplicate-definition error, surfaced here so the merge fails the same way.
    """

    bases: dict[str, Schema] = {}
    owner_of: dict[str, str] = {}
    for app_config in app_configs:
        path = declared_schema_path(app_config)
        if path is None:
            continue
        package = app_config.name
        schema = _parse(path, package)
        bases[package] = schema
        for definition in schema.definitions:
            previous = owner_of.get(definition.resource_type)
            if previous is not None:
                raise SchemaExtensionError(
                    f"Duplicate definition {definition.resource_type!r} found in {previous} and {package}"
                )
            owner_of[definition.resource_type] = package
    return bases, owner_of


def _extension_fragments(app_configs: Iterable[AppConfig]) -> list[tuple[str, Schema]]:
    """Return ``(contributor package, fragment Schema)`` in composition order."""

    fragments: list[tuple[str, Schema]] = []
    for app_config in app_configs:
        path = _schema_path(app_config, EXTENSION_FILENAME)
        if path is None:
            continue
        fragments.append((app_config.name, _parse(path, app_config.name)))
    fragments.sort(key=lambda item: item[0])
    return fragments


# ---------- merge ----------


def merged_schemas(
    app_configs: Iterable[AppConfig],
    *,
    field_owners: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, Schema]:
    """Return ``{owning package -> merged full Schema}`` for extended packages.

    Only packages whose base definitions receive a contribution or a model-owned
    record identity gate appear. The merged Schema is the package's whole
    ``permissions.zed`` with each extended
    definition replaced by ``base + contributions``; unextended definitions and
    caveats pass through so the emitted file is a faithful superset the library
    can sync (and prune against) as that package's schema.

    Empty when no extension or record identity gate is declared.
    """

    app_configs = list(app_configs)
    for app_config in app_configs:
        declared_schema_path(app_config)
    fragments = _extension_fragments(app_configs)
    bases, owner_of = _base_index(app_configs)

    # target resource_type -> ordered list of (contributor package, extension def)
    contributions: dict[str, list[tuple[str, Definition]]] = {}
    for package, fragment in fragments:
        for extension in fragment.definitions:
            owner = owner_of.get(extension.resource_type)
            if owner is None:
                raise SchemaExtensionError(
                    f"{package}: permissions.extends.zed extends "
                    f"{extension.resource_type!r}, which no installed addon declares"
                )
            contributions.setdefault(extension.resource_type, []).append((package, extension))

    fragment_revision = {package: fragment.headers.get("rebac_schema_revision", "0") for package, fragment in fragments}

    merged: dict[str, Schema] = {}
    for resource_type, contributed in contributions.items():
        owner = owner_of[resource_type]
        base_schema = bases[owner]
        base_def = base_schema.get_definition(resource_type)
        assert base_def is not None  # owner_of guarantees it
        merged_def = _merge_definition(base_def, contributed, field_owners=field_owners)

        owner_schema = merged.get(owner)
        if owner_schema is None:
            owner_schema = _clone_schema(base_schema)
            _record_provenance(owner_schema, contributed, fragment_revision)
            merged[owner] = owner_schema
        else:
            _record_provenance(owner_schema, contributed, fragment_revision)
        owner_schema.definitions = [
            merged_def if d.resource_type == resource_type else d for d in owner_schema.definitions
        ]

    _record_identity_gates(app_configs, bases, owner_of, merged)
    for owner, schema in merged.items():
        # A package's merged fragment may name types another installed app
        # declares; the composed whole is validated strictly at sync (E029).
        errors = validate_schema(schema, allow_undefined_types=True)
        if errors:
            raise SchemaExtensionError(f"{owner}: merged schema invalid: {'; '.join(errors)}")
    return merged


def _record_identity_gates(
    configs: Iterable[AppConfig], bases: Mapping[str, Schema], owner_of: Mapping[str, str],
    merged: dict[str, Schema],
) -> None:
    """Compile opted-in generic identity fields into native batched source-read gates."""
    from angee.base.models.refs import RecordRefMixin

    # Phase 2 has populated AppConfig.models; the registry is not models_ready yet.
    model_types = tuple(model for config in configs for model in (config.models or {}).values())

    def definition_for(model: type[models.Model]) -> Definition | None:
        resource_type = model_resource_type(model)
        if resource_type is None:
            return None
        owner = owner_of.get(resource_type)
        return merged.get(owner, bases[owner]).get_definition(resource_type) if owner is not None else None

    for model in sorted(model_types, key=lambda model: model._meta.label_lower):
        if not issubclass(model, RecordRefMixin) or not model.record_identity_read:
            continue
        if not model.accepts_any_record_target:
            raise SchemaExtensionError(
                f"{model._meta.label}: record identity gates require an open record edge; "
                "closed edges declare their field gates with their target relations"
            )
        definition = definition_for(model)
        if definition is None:
            raise SchemaExtensionError(f"{model._meta.label}: record identity gates require a REBAC definition")
        pointer = model.record_ref_field()
        relations = []
        expression: PermExpr = PermNil()
        for target in sorted(model_types, key=lambda model: model._meta.label_lower):
            target_type = model_resource_type(target)
            target_definition = definition_for(target)
            if target_type is None or target_definition is None:
                continue
            # Generic bindings name the PK-sharing typed ancestor. At phase 2
            # REBAC's canonical_model cannot use related_model yet; Django's
            # resolved ancestry supplies that same exclusion without loading it.
            if target._meta.proxy or any(
                model_resource_type(parent) and target._meta.get_ancestor_link(parent) is target._meta.pk
                for parent in target._meta.get_parent_list()
            ):
                continue
            if not any(p.name == "read" for p in target_definition.permissions):
                continue  # A type without read authority cannot disclose an identity.
            relation = f"{pointer.name}__{target._meta.app_label}_{target._meta.model_name}"
            relations.append(Relation(relation, (AllowedSubject(target_type),), backing=FieldBinding(pointer.name)))
            arrow = PermArrow(relation, "read")
            expression = arrow if isinstance(expression, PermNil) else PermBinOp("+", expression, arrow)
        permissions = tuple(Permission(f"read__{name}", expression) for name in (pointer.ct_field, pointer.fk_field))
        names = {r.name for r in definition.relations} | {p.name for p in definition.permissions}
        collisions = names & ({r.name for r in relations} | {p.name for p in permissions})
        if collisions:
            raise SchemaExtensionError(f"{model._meta.label}: record identity gate collision: {sorted(collisions)}")
        guarded = replace(definition, relations=(*definition.relations, *relations),
                          permissions=(*definition.permissions, *permissions))
        owner = owner_of[definition.resource_type]
        schema = merged.setdefault(owner, _clone_schema(bases[owner]))
        schema.definitions = [guarded if d.resource_type == definition.resource_type else d for d in schema.definitions]


def _merge_definition(
    base: Definition,
    contributed: list[tuple[str, Definition]],
    *,
    field_owners: Mapping[str, Mapping[str, str]] | None,
) -> Definition:
    """Extend base arms natively and append each addon's uniquely owned declarations."""

    merged = base
    base_permissions = {permission.name for permission in base.permissions}
    owners = (field_owners or {}).get(base.resource_type, {})
    declarations: dict[str, Permission] = {}
    for package, extension in contributed:
        arms: list[Permission] = []
        for permission in extension.permissions:
            verb, separator, field = permission.name.partition("__")
            if permission.name in base_permissions:
                arms.append(permission)
                continue
            owner = owners.get(field)
            if separator and verb in {"read", "write"} and owner != package:
                canonical = field.removesuffix("_id")
                detail = (
                    "no field ownership map supplied" if field_owners is None
                    else f"use the canonical field name {canonical!r}, owned by {owners[canonical]!r}"
                    if field.endswith("_id") and canonical in owners
                    else f"donor owner is {owner!r}" if owner is not None
                    else "no concrete donor column is declared (base, many-to-many, or unknown field)"
                )
                raise SchemaExtensionError(
                    f"{package}: {base.resource_type} field gate {permission.name!r} on {field!r} "
                    f"must belong to this package; {detail}"
                )
            if permission.name in declarations:
                raise SchemaExtensionError(
                    f"{package}: permission {base.resource_type}#{permission.name} already declared by a contributor"
                )
            declarations[permission.name] = permission
        try:
            merged = merged.extend(
                relations=extension.relations,
                permission_arms=arms,
            )
        except ValueError as error:
            raise SchemaExtensionError(f"{package}: {error}") from error
        # Native extend preserves the empty operand. Drop it at this merge
        # boundary before the next contributor adds another union around it.
        permissions = []
        for permission in merged.permissions:
            expression = permission.expression
            if isinstance(expression, PermBinOp) and expression.op == "+":
                if isinstance(expression.left, PermNil):
                    permission = Permission(permission.name, expression.right)
                elif isinstance(expression.right, PermNil):
                    permission = Permission(permission.name, expression.left)
            permissions.append(permission)
        merged = replace(merged, permissions=tuple(permissions))
    collisions = declarations.keys() & {relation.name for relation in merged.relations}
    if collisions:
        raise SchemaExtensionError(
            f"{base.resource_type}: permission declarations collide with relations: {sorted(collisions)}"
        )
    if not declarations:
        return merged
    return replace(merged, permissions=tuple(sorted(
        (*merged.permissions, *declarations.values()), key=lambda permission: permission.name,
    )))


def _clone_schema(schema: Schema) -> Schema:
    """Return a shallow, independently-mutable copy (frozen AST nodes shared)."""

    return Schema(
        definitions=list(schema.definitions),
        caveats=list(schema.caveats),
        directives=list(schema.directives),
        headers=dict(schema.headers),
    )


def _record_provenance(
    schema: Schema,
    contributed: list[tuple[str, Definition]],
    fragment_revision: dict[str, str],
) -> None:
    """Fold contributors into the merged schema's ``@rebac_extended_by`` header."""

    existing = schema.headers.get("rebac_extended_by", "")
    entries = {item for item in (chunk.strip() for chunk in existing.split(",")) if item}
    for package, _extension in contributed:
        entries.add(f"{package}@{fragment_revision.get(package, '0')}")
    schema.headers["rebac_extended_by"] = ", ".join(sorted(entries))


# ---------- render ----------


def render_zed(package: str, schema: Schema) -> str:
    """Render a merged Schema to deterministic zed text the library round-trips.

    Byte-stable: definitions, relations, permissions, caveats and subject unions
    are sorted; compound permission expressions are fully parenthesised. The
    ``GENERATED_SENTINEL`` marks the file as build output.
    """

    emitted = _clone_schema(schema)
    emitted.headers.setdefault("rebac_package", package)
    emitted.headers.setdefault("rebac_schema_revision", "0")
    return (
        "// Merged REBAC schema — authored base plus additive extensions.\n"
        f"// {GENERATED_SENTINEL}\n" + render_schema(emitted)
    )


# ---------- build-time wiring ----------




def extension_source_map(
    app_configs: Iterable[AppConfig],
    *,
    field_owners: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[Path, str]:
    """Return ``{runtime-relative path -> merged zed text}`` for emission.

    Consumed by PermissionIntegration in the compiler models phase.
    Empty when no addon contributes an extension or a record identity gate.
    """

    return {
        merged_schema_relpath(package): render_zed(package, schema)
        for package, schema in merged_schemas(app_configs, field_owners=field_owners).items()
    }


class PermissionIntegration:
    """Project Angee's REBAC contracts without making the compiler own them."""

    external_root = "permissions"
    phase = "models"

    def model_declaration(self, composition: ModelComposition, source: type[models.Model]) -> ModelDeclaration:
        """Preserve per-model Meta declarations and additive same-record grants."""

        # The native owner also defines Django model mixins. Model projection
        # runs in phase 2; schema-source/test-fixture imports may run before setup.
        from rebac.mixins import REBAC_META_OPTIONS

        meta_options = {
            option: value for option in REBAC_META_OPTIONS
            if (value := getattr(source._meta, option, None)) is not None
        }
        grants = composed_grants(composition, source)
        attributes: dict[str, DeclarationValue] = {}
        if grants or "rebac_grantable" in source.__dict__ or composition.parent(source) is not None:
            # A concrete parent must never donate authority to its MTI child. A label renders as its
            # source-language message, as declared.
            attributes["rebac_grantable"] = {
                relation: grant.permission if grant.label is None else (grant.permission, grant.label)
                for relation, grant in grants.items()
            }
        return ModelDeclaration(attributes=attributes, meta_options=meta_options)

    def render(self, composition: ModelComposition, models: ModelsView | Apps) -> Mapping[Path, bytes]:
        """Render sync inputs after native concrete models exist, before ready()."""

        from django.apps import apps

        del models
        configs = tuple(apps.get_app_configs())
        sources = {
            merged_schema_relpath(config.name): path.read_bytes()
            for config in configs if (path := declared_schema_path(config)) is not None
        }
        sources.update({
            path: source.encode("utf-8")
            for path, source in extension_source_map(
                configs, field_owners=field_gate_owners(composition),
            ).items()
        })
        return dict(sorted(sources.items()))



def composed_grants(composition: ModelComposition, source: type[models.Model]) -> dict[str, RecordGrant]:
    """Merge explicit same-record grants, labels included, without inheriting parent authority."""

    grants: dict[str, RecordGrant] = {}
    for owner in (source, *composition.donors(source)):
        for relation, grant in declared_grants(owner).items():
            previous = grants.setdefault(relation, grant)
            if previous != grant:
                raise ImproperlyConfigured(
                    f"{source._meta.label_lower} composes conflicting rebac_grantable "
                    f"declarations for {relation!r}: {tuple(previous)!r} and {tuple(grant)!r}."
                )
    return grants


def field_gate_owners(composition: ModelComposition) -> dict[str, dict[str, str]]:
    """Attribute concrete donor columns to their permission-schema owners."""

    owners: dict[str, dict[str, str]] = {}
    for source in composition.ordered_models:
        resource_type = model_resource_type(source)
        if not resource_type:
            continue
        columns = {field.name for field in composition.contributed_fields(source) if field.concrete}
        owners[resource_type] = {
            name: package for name, package in sorted(composition.contributed_field_origins(source))
            if name in columns
        }
    return dict(sorted(owners.items()))
