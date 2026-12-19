"""Enabled addons' conventional modules, such as ``asgi`` or ``urls``."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from importlib import import_module
from types import ModuleType
from typing import Any

from django.apps import AppConfig, apps
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import module_has_submodule
from django_compose.components import installed_components


def addon_modules(module_name: str) -> Iterator[tuple[AppConfig, ModuleType]]:
    """Yield each enabled Angee addon's ``module_name`` module, in installed-app order.

    Ordinary Django apps never opt in by shipping a module of that name.
    """
    addons = installed_components("angee.addons").providers
    for config in apps.get_app_configs():
        if config.name in addons and module_has_submodule(config.module, module_name):
            yield config, import_module(f"{config.name}.{module_name}")


def addon_contribution(module: ModuleType, name: str) -> list[Any]:
    """Read an addon module's optional ordered export: a value, or a factory returning one."""
    contribution = getattr(module, name, None)
    if contribution is None:
        return []
    value = contribution() if callable(contribution) else contribution
    if not isinstance(value, Iterable) or isinstance(value, str | bytes | Mapping | set | frozenset):
        raise ImproperlyConfigured(f"{module.__name__}.{name} must be an ordered iterable, or a factory returning one")
    return list(value)
