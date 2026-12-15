"""Resolve callable declarations owned by Django settings."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from django.apps import AppConfig
from django.conf import settings
from django.core import checks
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string


def _paths(name: str) -> tuple[str, ...]:
    value = getattr(settings, name, "")
    if isinstance(value, str):
        return (value,) if value else ()
    if not isinstance(value, (tuple, list)) or not all(isinstance(path, str) for path in value):
        raise ImproperlyConfigured(f"settings.{name} must be a dotted path or a list of dotted paths.")
    if "" in value:
        raise ImproperlyConfigured(f"settings.{name} contains an empty hook path.")
    return tuple(value)


def _load(name: str, path: str) -> Callable[..., Any]:
    try:
        target = import_string(path)
    except ImportError as error:
        raise ImproperlyConfigured(f"settings.{name} hook {path!r} cannot be imported: {error}") from error
    if not callable(target):
        raise ImproperlyConfigured(f"settings.{name} hook {path!r} is not callable.")
    return target


def resolve_hooks(setting: str) -> tuple[Callable[..., Any], ...]:
    """Load the declared hooks in settings order."""

    return tuple(_load(setting, path) for path in _paths(setting))


def resolve_hook(setting: str) -> Callable[..., Any] | None:
    """Load a single optional callback and reject multiple declarations."""

    paths = _paths(setting)
    if len(paths) > 1:
        raise ImproperlyConfigured(f"settings.{setting} must name at most one hook.")
    return _load(setting, paths[0]) if paths else None


def check_hook(
    name: str,
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Report an invalid optional single hook through Django checks."""

    try:
        resolve_hook(name)
    except ImproperlyConfigured as error:
        return [checks.Error(str(error), id="angee.E033")]
    return []


def check_hooks(
    names: Sequence[str],
    app_configs: Sequence[AppConfig] | None = None,
    **kwargs: object,
) -> list[checks.CheckMessage]:
    """Report all invalid paths across the capability's settings."""

    errors: list[checks.CheckMessage] = []
    for name in names:
        try:
            paths = _paths(name)
        except ImproperlyConfigured as error:
            errors.append(checks.Error(str(error), id="angee.E033"))
            continue
        for path in paths:
            try:
                _load(name, path)
            except ImproperlyConfigured as error:
                errors.append(checks.Error(str(error), id="angee.E033"))
    return errors
