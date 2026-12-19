"""System checks addons register for their own permission declarations."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from django.apps import AppConfig, apps
from django.core import checks
from rebac.schema import Schema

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

    owner = apps.get_app_config(app_label)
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
    for config in sorted(app_configs or apps.get_app_configs(), key=lambda config: config.name):
        stated = _expressions(declared_rebac_schema(config), seals)
        if changed := sorted(name for name, expression in stated.items() if expression != declared[name]):
            errors.append(checks.Error(
                f"{config.name}: {', '.join(changed)} differ from {owner.name}'s declaration.",
                hint=hint,
                obj=config,
                id=check_id,
            ))
    return errors
