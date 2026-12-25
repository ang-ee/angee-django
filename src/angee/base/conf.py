"""Load a project's deployment settings, then compose the project."""

from __future__ import annotations

import os
from collections.abc import Callable, MutableMapping
from copy import deepcopy
from pathlib import Path
from types import ModuleType
from typing import Any

import django_yamlconf
import environ
from django.conf import settings
from django.core import checks
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string
from django_compose import conf as compose_conf
from django_compose.autoreload import report_inputs
from django_compose.conf import expand_attribute_refs, fail_on_yamlconf_errors


def configure(namespace: MutableMapping[str, Any], *, settings_file: str | os.PathLike[str] | None = None) -> None:
    """Layer the deployment's settings over the settings module, then hand off to django-compose.

    Layers, later wins: the settings module, ``settings.yaml`` beside it, ``settings.yaml`` in the
    deployment directory (``ANGEE_PROJECT_DIR``, default: beside the settings module), the
    ``settings_file`` the host declares (relative to the deployment directory; must exist),
    ``YAMLCONF_CONFFILE``, then ``YAMLCONF_*`` environment variables. A ``.env`` file in the
    deployment directory is read into the environment first. ``ANGEE_*`` environment variables
    override addon defaults through django-compose.
    """

    source = Path(namespace["__file__"]).resolve().parent
    project = Path(os.environ.get("ANGEE_PROJECT_DIR") or source).resolve()
    env_file = project / ".env"
    layers = [source / "settings.yaml", project / "settings.yaml"]
    declared = project / settings_file if settings_file is not None else None
    if declared is not None:
        layers.append(declared)
    report_inputs(files=(*layers, env_file))
    if declared is not None and not declared.is_file():
        raise ImproperlyConfigured(
            f"The settings module declares settings_file {str(settings_file)!r}, but {declared} is not a file."
        )
    if env_file.is_file():
        environ.Env.read_env(env_file)
    if final := os.environ.get("YAMLCONF_CONFFILE"):
        layers.append(Path(final))
    layers = list(dict.fromkeys(path.resolve() for path in layers))
    report_inputs(files=layers)

    target = ModuleType(str(namespace.get("__name__", "settings")))
    target.__dict__.update({
        name: deepcopy(value) if name.isupper() and isinstance(value, dict | list) else value
        for name, value in namespace.items()
    })
    with fail_on_yamlconf_errors():
        # Not django_yamlconf.load(): it also reads config files from every parent directory.
        attributes = django_yamlconf.bootstrap_attributes(str(project))
        django_yamlconf.add_attr_info(attributes, "SOURCE_DIR", str(source))
        internal = frozenset(attributes) - {"BASE_DIR"}
        loader, kwargs = django_yamlconf.get_loader("yaml")
        for path in layers:
            if path.is_file():
                django_yamlconf.load_conffile(attributes, target, loader, kwargs, str(path))
        django_yamlconf.load_envdefs(attributes, target)
        expand_attribute_refs(attributes)
        django_yamlconf.inject_attr(attributes, target)
    namespace.update(
        (name, value)
        for name, value in vars(target).items()
        if name == "_YAMLCONF_ATTRIBUTES" or (name.isupper() and not name.startswith("_") and name not in internal)
    )
    namespace.setdefault("BASE_DIR", project)
    namespace["COMPOSE_COMPONENT_GROUP"] = "angee.addons"
    namespace["COMPOSE_ENV_PREFIXES"] = ("ANGEE_",)
    _deployment_defaults(namespace)
    compose_conf.configure(namespace)


def _is_postgresql(database: dict[str, Any]) -> bool:
    return database.get("ENGINE") in {environ.Env.DB_SCHEMES[scheme] for scheme in environ.Env.POSTGRES_FAMILY}


def disable_jit(database: dict[str, Any]) -> None:
    """Run a PostgreSQL database's sessions with JIT off; ``jit`` in its own ``options`` still wins."""
    if _is_postgresql(database):
        options = database.setdefault("OPTIONS", {})
        options["options"] = f"-c jit=off {options.get('options', '')}".rstrip()


def _deployment_defaults(namespace: MutableMapping[str, Any]) -> None:
    """Read service URLs only for services the project did not configure."""
    for name, variable in (("SECRET_KEY", "ANGEE_SECRET_SECRET_KEY"), ("CELERY_BROKER_URL", "CELERY_BROKER_URL")):
        if value := os.environ.get(variable):
            namespace.setdefault(name, value)
    database = os.environ.get("DATABASE_URL") or os.environ.get("ANGEE_SECRET_DJANGO_DATABASE")
    if database and "DATABASES" not in namespace:
        env = environ.Env()
        config = env.db_url_config(database)
        disable_jit(config)
        if _is_postgresql(config) and env.bool("ANGEE_DB_POOL", default=False):
            config["OPTIONS"].setdefault("pool", {
                "min_size": env.int("ANGEE_DB_POOL_MIN_SIZE", default=0),
                "max_size": env.int("ANGEE_DB_POOL_MAX_SIZE", default=10),
                "timeout": env.float("ANGEE_DB_POOL_TIMEOUT", default=5.0),
            })
        namespace["DATABASES"] = {"default": config}
    if "CACHES" not in namespace and os.environ.get("CACHE_URL"):
        namespace["CACHES"] = {"default": environ.Env().cache_url()}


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
