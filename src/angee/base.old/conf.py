"""Deployment settings and configured callables for Angee addons."""
from __future__ import annotations

import os
from collections.abc import Callable, MutableMapping
from copy import deepcopy
from types import ModuleType
from typing import Any

import environ
from django.conf import settings
from django.core import checks
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string


def configure(namespace: MutableMapping[str, Any], *, settings_file: str | os.PathLike[str] | None = None) -> None:
    """Load Angee deployment inputs, then delegate composition once.

    The calling settings module owns the source directory. ANGEE_PROJECT_DIR
    may select a deployment directory; no ancestor configuration is searched.
    Candidates are reported before reads, including absent files. Python
    declarations, source YAML, deployment YAML, the host's ``settings_file``,
    explicit final YAML and YAMLCONF environment definitions keep
    django-yamlconf's native precedence. ``settings_file`` is a YAML layer the
    host's settings module declares, relative to the deployment directory, so
    every entrypoint of the host loads it, a hand-run ``manage.py`` included.
    Unlike the optional YAML files, a declared layer that is not a file is
    refused: running without the settings the host declares is never silent.
    """
    # AppConfig modules also read callable settings in hosts that skip deployment bootstrap.
    import django_yamlconf
    from django_compose import conf as compose_conf
    from django_compose.autoreload import report_inputs
    from django_compose.conf import expand_attribute_refs, fail_on_yamlconf_errors

    from angee.base.paths import resolve_path

    source = resolve_path(namespace["__file__"]).parent
    project = resolve_path(os.environ.get("ANGEE_PROJECT_DIR", source))
    env_file = project / ".env"
    candidates = list(dict.fromkeys((source / "settings.yaml", project / "settings.yaml")))
    declared = project / settings_file if settings_file else None
    if declared is not None:
        candidates.append(declared)
    report_inputs(files=(*candidates, env_file))
    if declared is not None and not declared.is_file():
        raise ImproperlyConfigured(
            f"The settings module declares settings_file {str(settings_file)!r}, but {declared} is not a file."
        )
    if env_file.is_file():
        environ.Env.read_env(env_file)
    target = ModuleType(str(namespace.get("__name__", "settings")))
    target.__dict__.update({
        name: deepcopy(value) if name.isupper() and not name.startswith("_") and isinstance(value, dict) else value
        for name, value in namespace.items()
    })
    if final := os.environ.get("YAMLCONF_CONFFILE"):
        candidates.append(resolve_path(final))
    candidates = list(dict.fromkeys(path.resolve() for path in candidates))
    report_inputs(files=candidates)
    with fail_on_yamlconf_errors():
        attributes = django_yamlconf.bootstrap_attributes(str(project))
        django_yamlconf.add_attr_info(attributes, "SOURCE_DIR", str(source))
        bootstrap = frozenset(attributes) - {"BASE_DIR"}
        loader, kwargs = django_yamlconf.get_loader("yaml")
        if loader is not None:
            for path in candidates:
                if os.access(path, os.R_OK):
                    django_yamlconf.load_conffile(attributes, target, loader, kwargs, str(path))
        django_yamlconf.load_envdefs(attributes, target)
        expand_attribute_refs(attributes)
        django_yamlconf.inject_attr(attributes, target)
    namespace.update({
        name: value for name, value in vars(target).items()
        if name == "_YAMLCONF_ATTRIBUTES" or (name.isupper() and not name.startswith("_") and name not in bootstrap)
    })
    namespace.setdefault("BASE_DIR", project)
    namespace["COMPOSE_COMPONENT_GROUP"] = "angee.addons"
    namespace["COMPOSE_ENV_PREFIXES"] = ("ANGEE_",)
    compose_conf.configure(namespace)


def _import_callable(setting: str, path: object) -> Callable[..., Any]:
    if not isinstance(path, str) or not path:
        raise ImproperlyConfigured(f"settings.{setting} expected a nonempty dotted path, got {path!r}.")
    try:
        provider = import_string(path)
    except ImportError as error:
        raise ImproperlyConfigured(f"settings.{setting} cannot import {path!r}: {error}") from error
    if not callable(provider):
        raise ImproperlyConfigured(f"settings.{setting} entry {path!r} is not callable.")
    return provider


def get_callable(setting: str) -> Callable[..., Any] | None:
    """Import one configured callable. An absent setting or empty string disables it."""
    path = getattr(settings, setting, "")
    return None if path == "" else _import_callable(setting, path)


def _callable_paths(setting: str) -> list[str] | tuple[str, ...]:
    paths = getattr(settings, setting, ())
    if not isinstance(paths, list | tuple):
        raise ImproperlyConfigured(f"settings.{setting} must be a list or tuple of dotted paths.")
    return paths


def get_callables(setting: str) -> tuple[Callable[..., Any], ...]:
    """Import an ordered list or tuple of callables. An absent setting contributes none."""
    return tuple(_import_callable(setting, path) for path in _callable_paths(setting))


def check_callable_settings(
    *,
    single: tuple[str, ...] = (),
    multiple: tuple[str, ...] = (),
    **kwargs: object,
) -> list[checks.Error]:
    """Report every invalid provider for an addon's settings without invoking any of them."""
    errors: list[ImproperlyConfigured] = []
    for name in single:
        try:
            get_callable(name)
        except ImproperlyConfigured as error:
            errors.append(error)
    for name in multiple:
        try:
            paths = _callable_paths(name)
        except ImproperlyConfigured as error:
            errors.append(error)
            continue
        for path in paths:
            try:
                _import_callable(name, path)
            except ImproperlyConfigured as error:
                errors.append(error)
    return [checks.Error(str(error), id="angee.E033") for error in errors]
