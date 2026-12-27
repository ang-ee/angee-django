"""System checks for permission declarations, the single database and stored implementation keys."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from django.apps import AppConfig, apps
from django.conf import settings
from django.core import checks
from django.db import connections, models
from django.db.migrations.executor import MigrationExecutor
from django.db.models.functions import Cast
from rebac.resources import model_resource_type
from rebac.schema import (
    Definition,
    FieldBinding,
    PermArrow,
    PermBinOp,
    PermExpr,
    PermNil,
    PermRef,
    Relation,
    Schema,
)
from rebac.schema.introspection import permission_sources
from rebac.schema.sources import InstalledSources
from rebac.schema.walker import find_permission, find_relation

from angee.base.fields import ImplClassField
from angee.base.models import OwnerMixin, ParentAccessMixin
from angee.base.rebac import declared_rebac_schema


def _expressions(schema: Schema | None, seals: Mapping[str, Collection[str]]) -> dict[str, Any]:
    """Return the expression of each sealed permission the schema states, keyed ``type#name``."""

    return {
        f"{resource_type}#{permission.name}": permission.expression
        for resource_type, names in seals.items()
        if schema is not None and (definition := schema.get_definition(resource_type)) is not None
        for permission in definition.permissions
        if permission.name in names
    }


def check_sealed_permissions(
    app_label: str,
    seals: Mapping[str, Collection[str]],
    check_id: str,
    hint: str,
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: Any,
) -> list[checks.CheckMessage]:
    """Report any app that states a sealed permission differently from its owner.

    ``seals`` maps resource types of ``app_label``'s ``permissions.zed`` to the
    permissions no other addon may change. An owner binds its seals with
    ``functools.partial`` and registers the result under the security tag.
    """

    try:
        owner = apps.get_app_config(app_label)
    except LookupError:
        return [checks.Error(f"Permission owner {app_label!r} is not installed.", hint=hint, id=check_id)]
    declared = _expressions(declared_rebac_schema(owner), seals)
    sealed = sorted(f"{resource_type}#{name}" for resource_type, names in seals.items() for name in names)
    if undeclared := [name for name in sealed if name not in declared]:
        return [checks.Error(
            f"{owner.name} seals {', '.join(undeclared)}, which its permissions.zed does not declare.",
            hint="Seal only permissions the owner's own permissions.zed states.",
            obj=owner,
            id=check_id,
        )]
    errors: list[checks.CheckMessage] = []
    configs = apps.get_app_configs() if app_configs is None else app_configs
    for config in sorted(configs, key=lambda config: config.name):
        stated = _expressions(declared_rebac_schema(config), seals)
        if changed := sorted(name for name, expression in stated.items() if expression != declared[name]):
            errors.append(checks.Error(
                f"{config.name}: {', '.join(changed)} differ from {owner.name}'s declaration.",
                hint=hint,
                obj=config,
                id=check_id,
            ))
    return errors


_CLOSED_VERBS = frozenset({"read", "comment", "write", "manage", "create", "delete", "share"})


def check_permission_declarations(
    app_configs: Sequence[AppConfig] | None = None, **kwargs: object,
) -> list[checks.CheckMessage]:
    """Check app declarations against all installed parent types before the first sync."""
    installed = InstalledSources()
    errors: list[checks.CheckMessage] = []
    try:
        for refusal in installed.refusals():
            detail = refusal.cause or ", ".join(refusal.errors) or f"Duplicate {refusal.name} from {refusal.previous}"
            errors.append(checks.Error(f"{refusal.package or 'Combined schema'}: {detail}", id="rebac.E029"))
    except (OSError, UnicodeError) as error:
        errors.append(checks.Error(f"Cannot read schema source: {error}", id="rebac.E029"))
    if errors:
        return errors
    definitions = [(src.app_config, definition) for src in installed.sources for definition in src.schema.definitions]
    schema = Schema(definitions=[definition for _, definition in definitions])
    models = {resource: model for model in apps.get_models() if (resource := model_resource_type(model))}
    for config, definition in definitions:
        if app_configs is not None and config not in app_configs:
            continue
        resource = definition.resource_type
        model = models.get(resource)
        for relation in definition.relations:
            if any(subject.with_caveat for subject in relation.allowed_subjects):
                errors.append(checks.Error(
                    f"{resource}#{relation.name} declares a caveated subject.",
                    hint="Actor-scoped querysets have no caveat context. Use live field-backed relations.",
                    obj=config, id="angee.E024",
                ))
        owner = find_relation(definition, "owner")
        if model and owner and owner.backing == FieldBinding(path="owner") and not issubclass(model, OwnerMixin):
            errors.append(checks.Error(
                f"{resource}#owner uses the transferable owner column without OwnerMixin.", obj=model, id="angee.E045",
            ))
        for permission in definition.permissions:
            if model and issubclass(model, ParentAccessMixin):
                verb, separator, qualifier = permission.name.partition("__")
                if verb not in _CLOSED_VERBS or (separator and not qualifier):
                    errors.append(checks.Error(
                        f"{resource}#{permission.name} is not a closed permission name.", obj=model, id="angee.E055",
                    ))
            else:
                arrows = permission_sources(schema, resource, permission.name).arrows
                if sum(via.startswith("parent__") for via, _ in arrows) > 6:
                    errors.append(checks.Error(
                        f"{resource}#{permission.name} requires ParentAccessMixin.",
                        obj=model or config, id="angee.E054",
                    ))
    for resource, model in models.items():
        if issubclass(model, ParentAccessMixin) and (app_configs is None or model._meta.app_config in app_configs):
            errors.extend(_check_parent_policy(model, schema, schema.get_definition(resource)))
    return errors


def _expanded_permission(definition: Definition, expression: PermExpr, seen: frozenset[str] = frozenset()) -> PermExpr:
    """Preserve operators that native permission_sources intentionally flattens.

    Dependency reachability alone cannot prove union-arm equivalence: a relation
    inside an intersection or on an exclusion's right side is not a granting arm.
    """

    if isinstance(expression, PermRef) and (permission := find_permission(definition, expression.name)) is not None:
        if expression.name in seen:
            raise ValueError(f"recursive permission {definition.resource_type}#{expression.name}")
        return _expanded_permission(definition, permission.expression, seen | {expression.name})
    if isinstance(expression, PermBinOp):
        return PermBinOp(
            expression.op,
            _expanded_permission(definition, expression.left, seen),
            _expanded_permission(definition, expression.right, seen),
        )
    return expression


def _union_leaves(expression: PermExpr) -> frozenset[PermExpr]:
    """Expand unions through exclusions without dropping their denying operand."""

    if isinstance(expression, PermNil):
        return frozenset()
    if isinstance(expression, PermBinOp) and expression.op == "+":
        return _union_leaves(expression.left) | _union_leaves(expression.right)
    if isinstance(expression, PermBinOp) and expression.op == "-":
        # (A + B) - C = (A - C) + (B - C); (A - C) - C = A - C.
        return frozenset(
            arm
            if isinstance(arm, PermBinOp) and arm.op == "-" and arm.right == expression.right
            else PermBinOp("-", arm, expression.right)
            for arm in _union_leaves(expression.left)
        )
    return frozenset({expression})


def _parent_covers_arrow(
    parent_relations: Mapping[str, Relation],
    schema: Schema,
    expression: PermExpr,
    permission: str | None,
    *,
    seen: frozenset[tuple[str, str, str]] = frozenset(),
) -> bool:
    """Prove the arrow implies the mapped parent permission, never the reverse."""

    if not isinstance(expression, PermArrow) or permission is None:
        return False
    relation = parent_relations.get(expression.via)
    if relation is None:
        return False
    if expression.target == permission:
        return True
    for subject in relation.allowed_subjects:
        target = schema.get_definition(subject.type)
        implication = (subject.type, expression.target, permission)
        if target is None or implication in seen:
            return False
        target_relations = {relation.name: relation for relation in target.relations}
        admitting = _union_leaves(_expanded_permission(target, PermRef(permission)))
        if not all(
            _parent_arm_covered(target_relations, schema, arm, admitting, seen=seen | {implication})
            for arm in _union_leaves(_expanded_permission(target, PermRef(expression.target)))
        ):
            return False
    return bool(relation.allowed_subjects)


def _parent_arm_covered(
    parent_relations: Mapping[str, Relation],
    schema: Schema,
    expression: PermExpr,
    arms: Collection[PermExpr],
    *,
    seen: frozenset[tuple[str, str, str]] = frozenset(),
) -> bool:
    """Prove this union arm implies one of the other admission's arms."""

    if expression in arms or isinstance(expression, PermNil):
        return True
    if isinstance(expression, PermArrow):
        return any(
            isinstance(arm, PermArrow)
            and arm.via == expression.via
            and _parent_covers_arrow(parent_relations, schema, expression, arm.target, seen=seen)
            for arm in arms
        )
    if isinstance(expression, PermBinOp) and expression.op == "&":
        return PermBinOp("&", expression.right, expression.left) in arms or any(
            _parent_arm_covered(parent_relations, schema, operand, arms, seen=seen)
            for operand in (expression.left, expression.right)
        )
    return False


def _check_parent_policy(
    model: type[ParentAccessMixin], schema: Schema, definition: Definition | None,
) -> list[checks.CheckMessage]:
    """Require the mapped parent, direct and conditional grants to match the declared policy."""
    errors: list[checks.CheckMessage] = []
    parent_relations = {
        relation.name: relation
        for relation in (definition.relations if definition is not None else ())
        if isinstance(relation.backing, FieldBinding) and relation.backing.path == model.parent_field
    }
    verbs = set(model.parent_permissions) | set(model.direct_permissions) | set(model.conditional_permissions)
    for verb in sorted(verbs):
        if definition is None or find_permission(definition, verb) is None:
            errors.append(
                checks.Error(
                    f"{model_resource_type(model)}#{verb}: "
                    "mapped parent verb is not declared in the composed policy.",
                    hint="Remove the mapping or declare the permission to match the intended policy.",
                    obj=model,
                    id="angee.E056",
                )
            )
            continue
        direct_name = model.direct_permissions.get(verb)
        try:
            parent_permission = model.parent_permissions.get(verb)
            conditional = model.conditional_permissions.get(verb)
            if parent_permission or conditional:
                for relation in parent_relations.values():
                    if isinstance(relation.backing, FieldBinding) and relation.backing.filters:
                        raise ValueError(f"filtered parent relation {relation.name} is checked without its filters")
            full = _union_leaves(_expanded_permission(definition, PermRef(verb)))
            direct = (
                _union_leaves(_expanded_permission(definition, PermRef(direct_name)))
                if direct_name
                else frozenset()
            )
            parent = (
                frozenset(PermArrow(via, parent_permission) for via in parent_relations)
                if parent_permission
                else frozenset()
            )
            conditional_arms = (
                frozenset(
                    PermBinOp(
                        "&",
                        _expanded_permission(definition, PermRef(conditional[1])),
                        PermArrow(via, conditional[0]),
                    )
                    for via in parent_relations
                )
                if conditional
                else frozenset()
            )
            decomposition = direct | parent | conditional_arms
            missing = {arm for arm in full if not _parent_arm_covered(parent_relations, schema, arm, decomposition)}
            extra = {arm for arm in decomposition if not _parent_arm_covered(parent_relations, schema, arm, full)}
        except ValueError as error:
            errors.append(
                checks.Error(
                    f"{definition.resource_type}#{verb}: cannot prove parent decomposition: {error}.",
                    obj=model,
                    id="angee.E056",
                )
            )
            continue
        if missing or extra:
            errors.append(checks.Error(
                f"{definition.resource_type}#{verb} disagrees with the mapped grants "
                f"({len(missing)} missing, {len(extra)} extra).",
                hint="Align parent_permissions, direct_permissions and conditional_permissions with the policy.",
                obj=model, id="angee.E056",
            ))
    return errors


def check_database_routers(
    app_configs: Sequence[AppConfig] | None = None, **kwargs: object,
) -> list[checks.CheckMessage]:
    """Refuse routers and aliases beyond ``default``: owners open transactions and commit hooks there only."""

    if not settings.DATABASE_ROUTERS and set(settings.DATABASES) == {"default"}:
        return []
    return [checks.Error(
        "Angee requires only DATABASES['default'] and empty DATABASE_ROUTERS; "
        f"found aliases {sorted(settings.DATABASES)!r} and routers {settings.DATABASE_ROUTERS!r}.",
        hint="Remove additional database aliases and routers; Angee uses Django's default database.",
        id="angee.E050",
    )]


def stored_rows_current(alias: str, *read: type[models.Model]) -> bool:
    """Whether every table and column these models read already exists.

    Database checks also run at the start of ``migrate``, against the previous
    release's schema; a check reading rows skips models whose migrations are pending.
    """

    connection = connections[alias]
    needed = {(field.model._meta.db_table, field.column) for model in read for field in model._meta.concrete_fields}
    tables = {table for table, _ in needed}
    with connection.cursor() as cursor:
        if not tables <= set(connection.introspection.table_names(cursor)):
            return False
        stored = {
            (table, column.name)
            for table in tables
            for column in connection.introspection.get_table_description(cursor, table)
        }
    return needed <= stored


def check_stored_impl_keys(
    app_configs: Sequence[AppConfig] | None = None, databases: Sequence[str] | None = None, **kwargs: object,
) -> list[checks.CheckMessage]:
    """Name stored rows whose ``ImplClassField`` key no installed addon registers.

    Registered under ``Tags.database``: it runs with ``check --database`` and at the
    start of ``migrate``. A database with migrations still to apply reports nothing,
    so a migration that repairs stored keys can run; ``provision`` checks again
    after migrating. ``ANGEE_IMPL_KEY_REMEDIES`` maps a registry setting and a key to the
    operator's fix.
    """

    remedies: Mapping[str, Mapping[str, str]] = getattr(settings, "ANGEE_IMPL_KEY_REMEDIES", {})
    selected = apps.get_models() if app_configs is None else [
        model for config in app_configs for model in config.get_models()
    ]
    targets = [
        (model, keyed)
        for model in sorted(selected, key=lambda candidate: candidate._meta.label)
        if model._meta.managed and (keyed := [
            field for field in model._meta.local_concrete_fields
            if isinstance(field, ImplClassField) and field.base_class is not None
        ])
    ]
    if not targets:
        return []
    errors: list[checks.CheckMessage] = []
    for alias in databases or ():
        connection = connections[alias]
        with connection.cursor() as cursor:
            tables = set(connection.introspection.table_names(cursor))
            columns = {
                table: {column.name for column in connection.introspection.get_table_description(cursor, table)}
                for table in {model._meta.db_table for model, _ in targets} & tables
            }
        found = []
        for model, keyed in targets:
            # At the start of migrate, a column the pending migrations have yet to add stores nothing.
            for field in (field for field in keyed if field.column in columns.get(model._meta.db_table, ())):
                # Read the stored text: the field reads an empty key as none.
                stranded = (
                    model._base_manager.using(alias)
                    .annotate(stored_key=Cast(field.attname, models.CharField()))
                    .exclude(stored_key__isnull=True)
                    .exclude(stored_key__in=("", *field.registered_keys()))
                    .values_list("stored_key")
                    .annotate(rows=models.Count("pk"))
                    .order_by("stored_key")
                )
                found.extend((model, field, key, rows) for key, rows in stranded)
        if found:
            executor = MigrationExecutor(connection)
            if executor.migration_plan(executor.loader.graph.leaf_nodes()):
                continue
        errors.extend(
            checks.Error(
                f"{model._meta.label}.{field.name}: {rows} row(s) store the implementation key {key!r}, "
                f"which {field.registry_setting} does not register.",
                hint=remedies.get(field.registry_setting, {}).get(key)
                or "Install the addon that registers this key, or move these rows to a registered one.",
                obj=model,
                id="angee.E052",
            )
            for model, field, key, rows in found
        )
    return errors
