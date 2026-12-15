"""Read capability declarations from packages selected by django-compose."""

from __future__ import annotations

import json
import tomllib
from collections.abc import Callable, Iterable, Iterator, Mapping
from importlib import import_module, metadata
from pathlib import Path
from types import ModuleType
from typing import Any, Literal, overload
from urllib.parse import urlsplit
from urllib.request import url2pathname

from django.apps import AppConfig, apps
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import module_has_submodule
from django_compose.components import Closure, InstalledComponents, installed_components

ADDON_ENTRY_POINT_GROUP = "angee.addons"


def addon_facts(
    app_name: str,
    capability: str,
    *,
    index: InstalledComponents | None = None,
) -> dict[str, Any]:
    """Read a capability table without importing the app's Python modules."""

    if index is None:
        index = installed_components(ADDON_ENTRY_POINT_GROUP)
    provider = index.providers.get(app_name)
    if provider is None:
        return {}
    return capability_facts(package_document(index.distributions[provider], app_name), capability)


def capability_facts(document: Mapping[str, Any], capability: str) -> dict[str, Any]:
    """Read a dotted capability path beneath the TOML tool table."""

    table: object = document
    for key in ("tool", *capability.split(".")):
        if not isinstance(table, Mapping):
            raise ImproperlyConfigured(f"tool.{capability} must be a TOML table")
        table = table.get(key, {})
    if isinstance(table, Mapping):
        return dict(table)
    raise ImproperlyConfigured(f"tool.{capability} must be a TOML table")


def package_document(dist: metadata.Distribution, app_name: str) -> dict[str, Any]:
    """Read the manifest named by wheel RECORD or the PEP 610 editable source."""

    resource = app_name.replace(".", "/") + "/pyproject.toml"
    paths = [dist.locate_file(path) for path in dist.files or () if path.as_posix() == resource]
    try:
        if not paths and (raw_url := dist.read_text("direct_url.json")):
            origin = json.loads(raw_url)
            url = urlsplit(origin.get("url", ""))
            if origin.get("dir_info", {}).get("editable") and url.scheme == "file" and url.netloc in ("", "localhost"):
                paths.append(Path(url2pathname(url.path)) / "pyproject.toml")
        if len(paths) != 1:
            raise ImproperlyConfigured(f"{app_name}: expected one packaged pyproject.toml, found {len(paths)}")
        return tomllib.loads(paths[0].read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ImproperlyConfigured(f"{app_name}: cannot read package pyproject.toml") from error


def require_installed_addons(closure: Closure) -> None:
    """Detect source add-ons enabled as plain Django apps without installed metadata."""

    selected = set(closure.components.values())
    for entry in closure.app_entries:
        manifest = Path(entry.path) / "pyproject.toml"
        if entry.name not in selected and manifest.is_file():
            package = tomllib.loads(manifest.read_text(encoding="utf-8")).get("project", {}).get("name")
            raise ImproperlyConfigured(
                f"{entry.name} is enabled from source, but its package {package!r} is not installed. "
                "Add it to the project's dependencies."
            )


def is_angee_addon(app_config: AppConfig, *, index: InstalledComponents | None = None) -> bool:
    """Identify addons by their installed entry point or its selected closure."""

    if index is None:
        closure = getattr(settings, "COMPOSE_CLOSURE", None) if settings.configured else None
        if closure is not None and app_config.name in closure.dependencies:
            return app_config.name in closure.components.values()
        index = installed_components(ADDON_ENTRY_POINT_GROUP)
    return app_config.name in index.providers


def optional_addon_module(
    app_config: AppConfig,
    module_name: str,
    *,
    index: InstalledComponents | None = None,
) -> ModuleType | None:
    """Import the named convention module if its addon provides it."""

    if is_angee_addon(app_config, index=index) and module_has_submodule(app_config.module, module_name):
        dotted = f"{app_config.name}.{module_name}"
        try:
            return import_module(dotted)
        except ImportError as error:
            raise ImproperlyConfigured(f"{dotted} failed to import") from error
    return None


def addon_modules(module_name: str) -> Iterator[tuple[AppConfig, ModuleType]]:
    """Yield enabled addon modules in Django app order."""

    index = installed_components(ADDON_ENTRY_POINT_GROUP)
    for config in apps.get_app_configs():
        if (module := optional_addon_module(config, module_name, index=index)) is not None:
            yield config, module


@overload
def addon_contribution(
    module: ModuleType,
    name: str,
    *,
    kind: Literal["iterable"] = "iterable",
    allow_callable: bool | Literal["required"] = True,
) -> list[Any]: ...


@overload
def addon_contribution(
    module: ModuleType,
    name: str,
    *,
    kind: Literal["mapping"],
    allow_callable: bool | Literal["required"] = True,
) -> Mapping[str, Any]: ...


@overload
def addon_contribution(
    module: ModuleType,
    name: str,
    *,
    kind: Literal["callable"],
) -> Callable[..., Any] | None: ...


def addon_contribution(
    module: ModuleType,
    name: str,
    *,
    kind: Literal["iterable", "mapping", "callable"] = "iterable",
    allow_callable: bool | Literal["required"] = True,
) -> list[Any] | Mapping[str, Any] | Callable[..., Any] | None:
    """Interpret an optional export under its caller's declared contribution contract."""

    missing = object()
    value = getattr(module, name, missing)
    dotted = f"{module.__name__}.{name}"
    if kind == "callable":
        if value is missing:
            return None
        if not callable(value):
            raise ImproperlyConfigured(f"{dotted} must be callable")
        return value
    if value is missing:
        return {} if kind == "mapping" else []
    if callable(value) and allow_callable:
        value = value()
    elif allow_callable == "required":
        raise ImproperlyConfigured(f"{dotted} must be callable")
    if kind == "mapping":
        if isinstance(value, Mapping):
            return value
        raise ImproperlyConfigured(f"{dotted} must resolve to a mapping")
    if not isinstance(value, Iterable) or isinstance(value, (str, bytes, Mapping, set, frozenset)):
        expected = "iterable or callable" if allow_callable else "iterable"
        raise ImproperlyConfigured(f"{dotted} must be {expected}")
    return list(value)
