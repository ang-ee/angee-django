"""Django checks for foundation persistence and permission declarations."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence

from django.apps import AppConfig, apps
from django.conf import settings
from django.core import checks
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured, ValidationError
from django.db import connections, models
from rebac.schema import FieldBinding, PermExpr, Schema, parse_zed

from angee.base.hooks import check_hooks
from angee.base.models.base import AngeeModel
from angee.base.models.ownership import OwnerMixin
from angee.base.models.parent_access import ParentAccessMixin
from angee.base.models.refs import RecordRefMixin
from angee.base.origins import public_origin
from angee.base.permissions import (
    composed_rebac_schema,
    declared_rebac_definition,
    declared_rebac_schema,
    declared_schema_path,
)
from angee.base.refs import generic_pointer_model


def _configs(app_configs: Sequence[AppConfig] | None) -> Iterable[AppConfig]:
    return apps.get_app_configs() if app_configs is None else app_configs


@checks.register(checks.Tags.models)
def check_settings(app_configs: Sequence[AppConfig] | None = None, **kwargs: object) -> list[checks.CheckMessage]:
    return check_hooks(("ANGEE_MERGE_GUARDS",), app_configs, **kwargs)


@checks.register(checks.Tags.models)
def check_reference_permissions(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Check each canonical record's reference allow-list against installed Zed."""

    schema = composed_rebac_schema()
    errors: list[checks.CheckMessage] = []
    for config in _configs(app_configs):
        for model in config.get_models():
            if issubclass(model, AngeeModel) and generic_pointer_model(model) is model:
                try:
                    model.validate_reference_permissions(schema=schema)
                except ValidationError as error:
                    errors.append(checks.Error(str(error), id="angee.E058", obj=model))
    return errors


@checks.register(checks.Tags.models)
def check_parent_record_refs(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Require a lifecycle declaration for a generic parent pointer."""

    errors: list[checks.CheckMessage] = []
    for config in _configs(app_configs):
        for model in config.get_models():
            if not issubclass(model, ParentAccessMixin):
                continue
            if model.parent_copy_source():
                continue
            try:
                parent = model.parent_pointer()
                if issubclass(model, RecordRefMixin) and model.record_ref_field() is parent:
                    continue
            except (FieldDoesNotExist, ImproperlyConfigured) as error:
                errors.append(checks.Error(str(error), obj=model, id="angee.E057"))
                continue
            errors.append(checks.Error(
                f"{model._meta.label}.{parent.name} has no declared record-reference lifecycle.",
                hint="Declare RecordRefMixin.record_ref_name on this pointer, or name its bound copy source.",
                obj=model,
                id="angee.E057",
            ))
    return errors


@checks.register(checks.Tags.models)
def check_database_routers(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Check that application transactions and permission reads share one database."""

    if set(settings.DATABASES) == {"default"} and not settings.DATABASE_ROUTERS:
        return []
    return [checks.Error(
        "Angee requires only DATABASES['default'] and empty DATABASE_ROUTERS; "
        f"found aliases {sorted(settings.DATABASES)!r} and routers {settings.DATABASE_ROUTERS!r}.",
        hint="Remove additional database aliases and routers; Angee uses Django's default database.",
        id="angee.E050",
    )]


@checks.register(checks.Tags.security)
def check_public_origin(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Validate the deployment's optional origin for generated links and CSRF."""

    origin = getattr(settings, "ANGEE_PUBLIC_ORIGIN", "")
    if not origin or public_origin(origin, debug=settings.DEBUG) is not None:
        return []
    return [checks.Error(
        f"ANGEE_PUBLIC_ORIGIN {origin!r} is not a valid public origin.",
        hint="Use https://host[:port] (http only with DEBUG), without user info, a wildcard or a path.",
        id="angee.E051",
    )]


def stored_rows_current(alias: str, *read: type[models.Model]) -> bool:
    """Whether the database is ready for a check that reads these model rows."""

    expected: dict[str, set[str]] = {}
    for model in read:
        for field in model._meta.concrete_fields:
            expected.setdefault(field.model._meta.db_table, set()).add(field.column)
    connection = connections[alias]
    introspection = connection.introspection
    with connection.cursor() as cursor:
        if expected.keys() - set(introspection.table_names(cursor)):
            return False
        return all(
            required <= {column.name for column in introspection.get_table_description(cursor, table)}
            for table, required in expected.items()
        )


@checks.register(checks.Tags.models)
def check_rebac_caveats(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Reject declarations that require request caveat context to scope rows."""

    errors: list[checks.CheckMessage] = []
    for config in sorted(_configs(app_configs), key=lambda config: config.name):
        schema = declared_rebac_schema(config)
        if schema is None:
            continue
        caveated = sorted(
            f"{definition.resource_type}#{relation.name}"
            for definition in schema.definitions
            for relation in definition.relations
            if any(subject.with_caveat for subject in relation.allowed_subjects)
        )
        errors.extend(
            checks.Error(
                f"{config.name}: {name} declares a caveated subject.",
                hint="Use live field-backed relations; actor-scoped querysets have no caveat context.",
                obj=config,
                id="angee.E024",
            )
            for name in caveated
        )
    return errors


def _sealed(schema: Schema, seals: Mapping[str, Collection[str]]) -> dict[str, PermExpr]:
    return {
        f"{definition.resource_type}#{permission.name}": permission.expression
        for definition in schema.definitions
        for permission in definition.permissions
        if permission.name in seals.get(definition.resource_type, ())
    }


def check_sealed_permissions(
    app_label: str,
    seals: Mapping[str, Collection[str]],
    check_id: str,
    hint: str,
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Compare an addon's sealed permissions with its unextended Zed declaration."""

    expected = {f"{resource}#{name}" for resource, names in seals.items() for name in names}
    try:
        owner = apps.get_app_config(app_label)
    except LookupError:
        owner = None
    path = declared_schema_path(owner) if owner is not None else None
    if owner is None or path is None:
        return [checks.Error(
            f"{app_label} declares no permissions schema, so {', '.join(sorted(expected))} have no declaration to compare.",
            hint=f"Restore {app_label}'s permissions.zed.",
            obj=owner,
            id=check_id,
        )]

    declared = _sealed(parse_zed(path.read_text(encoding="utf-8")), seals)
    if missing := sorted(expected - declared.keys()):
        return [checks.Error(
            f"{owner.name} seals {', '.join(missing)}, which its permissions.zed does not declare.",
            hint="Seal only permissions the owner's own declaration states.",
            obj=owner,
            id=check_id,
        )]

    errors: list[checks.CheckMessage] = []
    for config in sorted(_configs(app_configs), key=lambda config: config.name):
        effective = declared_rebac_schema(config)
        if effective is None:
            continue
        changed = sorted(name for name, expression in _sealed(effective, seals).items() if expression != declared[name])
        if changed:
            donors = effective.headers.get("rebac_extended_by") or "no fragment"
            errors.append(checks.Error(
                f"{config.name}: {', '.join(changed)} differ from {owner.name}'s declaration (extended by {donors}).",
                hint=hint,
                obj=config,
                id=check_id,
            ))
    return errors


@checks.register(checks.Tags.models)
def check_ownership(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Require the lifecycle owner when Zed binds the transferable owner column."""

    errors: list[checks.CheckMessage] = []
    for config in _configs(app_configs):
        for model in config.get_models():
            if issubclass(model, OwnerMixin):
                continue
            definition = declared_rebac_definition(model)
            if definition is not None and any(
                relation.name == "owner" and relation.backing == FieldBinding(path="owner")
                for relation in definition.relations
            ):
                errors.append(checks.Error(
                    f"{model._meta.label}: definition {definition.resource_type!r} names a relation owner "
                    "that is not the OwnerMixin owner column.",
                    hint="Compose OwnerMixin for transferable ownership. For attribution use creator (created_by).",
                    obj=model,
                    id="angee.E045",
                ))
    return errors
