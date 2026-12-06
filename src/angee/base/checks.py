"""Django system checks for Angee's runtime contracts."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence

from django.apps import AppConfig, apps
from django.conf import settings
from django.core import checks
from django.db import connections, models
from django.db.models.functions import Cast
from rebac.resources import model_resource_type
from rebac.schema import FieldBinding, PermExpr, Schema
from rebac.schema.introspection import permission_sources
from rebac.schema.parser import parse_zed

from angee.base.fields.implementation import ImplClassField
from angee.base.models.homed import HomedModelMixin
from angee.base.models.ownership import OwnerMixin
from angee.base.origins import public_origin
from angee.base.permissions import declared_rebac_definition, declared_rebac_schema, declared_schema_path

CLOSED_PERMISSIONS = frozenset({"read", "comment", "write", "manage", "create", "delete", "share"})


def closed_permission_name(name: str) -> bool:
    """Closed verbs allow their qualified subpermissions and field gates."""

    verb, separator, qualifier = name.partition("__")
    return verb in CLOSED_PERMISSIONS and (not separator or bool(qualifier))


def check_homed_permissions(
    app_configs: Sequence[AppConfig] | None = None, **kwargs: object,
) -> list[checks.CheckMessage]:
    """Wide polymorphic permissions require the shared home-read owner."""

    del kwargs
    models_by_type = {
        model_resource_type(model): model for model in apps.get_models() if model_resource_type(model)
    }
    errors: list[checks.CheckMessage] = []
    for config in app_configs or apps.get_app_configs():
        schema = declared_rebac_schema(config)
        if schema is None:
            continue
        for definition in schema.definitions:
            model = models_by_type.get(definition.resource_type)
            registered = model is not None and issubclass(model, HomedModelMixin)
            for permission in definition.permissions:
                arms = permission_sources(schema, definition.resource_type, permission.name).arrows
                width = sum(via.startswith(("home__", "root__")) for via, _target in arms)
                if width > 6 and not registered:
                    errors.append(checks.Error(
                        f"{definition.resource_type}#{permission.name} expands to {width} home arms.",
                        hint="Compose HomedModelMixin and route production reads through its home owner.",
                        obj=model or config, id="angee.E054",
                    ))
                if registered and not closed_permission_name(permission.name):
                    errors.append(checks.Error(
                        f"{definition.resource_type}#{permission.name} is not a closed permission name.",
                        hint="Use a closed verb or <closed verb>__<qualifier>.",
                        obj=model, id="angee.E055",
                    ))
    return errors


def check_database_routers(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Refuse routers and aliases beyond ``default``: Angee runs on one database.

    Owners open bare transactions and commit hooks on ``default``; a router
    would place rows outside them, or permission reads on a replica.
    """

    del app_configs, kwargs
    if not settings.DATABASE_ROUTERS and set(settings.DATABASES) == {"default"}:
        return []
    return [
        checks.Error(
            "Angee requires only DATABASES['default'] and empty DATABASE_ROUTERS; "
            f"found aliases {sorted(settings.DATABASES)!r} and routers {settings.DATABASE_ROUTERS!r}.",
            hint="Remove additional database aliases and routers; Angee uses Django's default database.",
            id="angee.E050",
        )
    ]


def check_public_origin(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Report an ``ANGEE_PUBLIC_ORIGIN`` that is set but is not a valid public origin.

    Such a value is neither trusted for CSRF nor used to build links.
    """

    del app_configs, kwargs
    value = getattr(settings, "ANGEE_PUBLIC_ORIGIN", "")
    if not value or public_origin(value, debug=settings.DEBUG) is not None:
        return []
    return [
        checks.Error(
            f"ANGEE_PUBLIC_ORIGIN {value!r} is not a valid public origin.",
            hint="Use https://host[:port] (http only with DEBUG), without user info, a wildcard or a path.",
            id="angee.E051",
        )
    ]


def check_stored_impl_keys(
    app_configs: Sequence[AppConfig] | None = None,
    databases: Sequence[str] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Name the stored rows whose implementation key nothing registers.

    A row stores the key of the implementation it selected, and the class behind
    a key comes from a setting that addons contribute to. When the addon that
    contributed a key is no longer installed, or the key moved to an addon the
    host has not installed, the rows that name it are stranded: nothing resolves
    them, and the first use of one fails. This reads the ``ImplClassField``
    columns of the selected apps' concrete models (every installed app's when
    none is selected), so it is registered under ``Tags.database``: it runs with
    ``check --database`` and at the start of ``migrate``, never in a plain
    ``check``. At the start of ``migrate`` the database is still the previous
    release's, so a table or a column the pending migrations have yet to add is
    passed over: nothing is stored there. ``ANGEE_IMPL_KEY_REMEDIES`` maps a
    registry setting and a key to what an operator does about it.
    """

    del kwargs
    remedies: Mapping[str, Mapping[str, str]] = getattr(settings, "ANGEE_IMPL_KEY_REMEDIES", {})
    selected = (
        apps.get_models() if app_configs is None
        else [model for config in app_configs for model in config.get_models()]
    )
    errors: list[checks.CheckMessage] = []
    for alias in databases or ():
        connection = connections[alias]
        tables = set(connection.introspection.table_names())
        for model in sorted(selected, key=lambda candidate: candidate._meta.label):
            options = model._meta
            if options.proxy or not options.managed or options.db_table not in tables:
                continue
            keyed = [
                field for field in options.local_concrete_fields
                if isinstance(field, ImplClassField) and field.base_class is not None
            ]
            if not keyed:
                continue
            with connection.cursor() as cursor:
                described = connection.introspection.get_table_description(cursor, options.db_table)
            columns = {column.name for column in described}
            for field in keyed:
                if field.column not in columns:
                    continue
                # Read the column as stored text: the field reads an empty key as none.
                stranded = (
                    model._base_manager.using(alias)
                    .annotate(stored_key=Cast(field.attname, models.CharField()))
                    .exclude(stored_key__isnull=True)
                    .exclude(stored_key__in=("", *field.registered_keys()))
                    .values_list("stored_key")
                    .annotate(rows=models.Count("pk"))
                    .order_by("stored_key")
                )
                for key, rows in stranded:
                    errors.append(
                        checks.Error(
                            f"{options.label}.{field.name}: {rows} row(s) store the implementation key {key!r}, "
                            f"which {field.registry_setting} does not register.",
                            hint=remedies.get(field.registry_setting, {}).get(key)
                            or "Install the addon that registers this key, or move these rows to a registered one.",
                            obj=model,
                            id="angee.E052",
                        )
                    )
    return errors


def check_rebac_caveats(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Keep framework read scopes independent of request caveat context."""

    del kwargs
    configs = apps.get_app_configs() if app_configs is None else app_configs
    errors: list[checks.CheckMessage] = []
    for config in sorted(configs, key=lambda config: config.name):
        schema = declared_rebac_schema(config)
        if schema is None:
            continue
        for definition in sorted(schema.definitions, key=lambda definition: definition.resource_type):
            for relation in sorted(definition.relations, key=lambda relation: relation.name):
                if any(subject.with_caveat for subject in relation.allowed_subjects):
                    errors.append(
                        checks.Error(
                            f"{config.name}: {definition.resource_type}#{relation.name} declares a caveated subject.",
                            hint="Use live field-backed relations; actor-scoped querysets have no caveat context.",
                            obj=config,
                            id="angee.E024",
                        )
                    )
    return errors


def _sealed_expressions(schema: Schema, seals: Mapping[str, Collection[str]]) -> dict[str, PermExpr]:
    return {
        f"{resource_type}#{permission.name}": permission.expression
        for resource_type, names in seals.items()
        if (definition := schema.get_definition(resource_type)) is not None
        for permission in definition.permissions
        if permission.name in names
    }


def check_sealed_permissions(
    app_label: str,
    seals: Mapping[str, Collection[str]],
    check_id: str,
    hint: str,
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Keep the permissions an owner seals exactly as its own declaration states them.

    ``seals`` maps resource types of ``app_label``'s ``permissions.zed`` to the
    permissions no fragment extends. A composed schema whose sealed expression
    differs from the declaration's was changed by a fragment, which then reaches
    that permission alone. ``hint`` is the seal's own remedy, which a refused
    fragment's error carries: the extension points its owner offers instead. An
    owner without its declaration, or a seal on a permission the declaration
    does not state, is reported as well; the check reports and never raises.
    Owners register it once, bound with ``functools.partial``, under the
    security tag.
    """

    del kwargs
    try:
        owner: AppConfig | None = apps.get_app_config(app_label)
    except LookupError:
        owner = None
    declaration = declared_schema_path(owner) if owner is not None else None
    sealed = sorted(f"{resource_type}#{name}" for resource_type, names in seals.items() for name in names)
    if owner is None or declaration is None:
        return [checks.Error(
            f"{app_label} declares no permissions schema, so {', '.join(sealed)} have no declaration to compare.",
            hint=f"Restore {app_label}'s permissions.zed.",
            obj=owner,
            id=check_id,
        )]
    declared = _sealed_expressions(parse_zed(declaration.read_text(encoding="utf-8")), seals)
    if undeclared := [name for name in sealed if name not in declared]:
        return [checks.Error(
            f"{owner.name} seals {', '.join(undeclared)}, which its permissions.zed does not declare.",
            hint="Seal only permissions the owner's own declaration states.",
            obj=owner,
            id=check_id,
        )]
    configs = apps.get_app_configs() if app_configs is None else app_configs
    errors: list[checks.CheckMessage] = []
    for config in sorted(configs, key=lambda config: config.name):
        schema = declared_rebac_schema(config)
        if schema is None:
            continue
        changed = sorted(
            name for name, expression in _sealed_expressions(schema, seals).items() if expression != declared[name]
        )
        if changed:
            extended_by = schema.headers.get("rebac_extended_by", "")
            errors.append(
                checks.Error(
                    f"{config.name}: {', '.join(changed)} differ from {owner.name}'s declaration "
                    f"(extended by {extended_by or 'no fragment'}).",
                    hint=hint,
                    obj=config,
                    id=check_id,
                )
            )
    return errors


def check_ownership(
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Require OwnerMixin for a policy backed by the transferable owner column.

    A policy may also call a live account fact or a domain user relation its
    owner. Native REBAC checks validate those attribute and field backings.
    """

    del kwargs
    models = (
        apps.get_models() if app_configs is None else (model for config in app_configs for model in config.get_models())
    )
    errors: list[checks.CheckMessage] = []
    for model in models:
        definition = declared_rebac_definition(model)
        owner_relation = (
            next((relation for relation in definition.relations if relation.name == "owner"), None)
            if definition is not None
            else None
        )
        if (
            owner_relation is not None
            and owner_relation.backing == FieldBinding(path="owner")
            and not issubclass(model, OwnerMixin)
        ):
            errors.append(
                checks.Error(
                    f"{model._meta.label}: definition {model_resource_type(model)!r} names a relation owner "
                    "that is not the OwnerMixin owner column.",
                    hint="Compose OwnerMixin and back owner with rebac:field=owner. Name attribution used as "
                    "access creator (rebac:field=created_by) and a domain role by its own word.",
                    obj=model,
                    id="angee.E045",
                )
            )
    return errors
