"""Deployment inputs for Django's composed settings."""

from __future__ import annotations

import logging
import os
from collections.abc import MutableMapping
from copy import deepcopy
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

import django_yamlconf
import environ
from django.core.exceptions import ImproperlyConfigured
from django_compose.autoreload import report_inputs
from django_compose.conf import configure as compose_configure
from django_compose.conf import expand_attribute_refs, fail_on_yamlconf_errors

from angee.base.addons import ADDON_ENTRY_POINT_GROUP, require_installed_addons
from angee.base.paths import resolve_path

if TYPE_CHECKING:
    from sentry_sdk.types import DataCollectionUserOptions

_POSTGRESQL_ENGINES = frozenset({
    "django.db.backends.postgresql",
    "django.contrib.gis.db.backends.postgis",
    "django_prometheus.db.backends.postgresql",
    "django_prometheus.db.backends.postgis",
})

PREPARE_THRESHOLD = 1
"""The number of executions psycopg allows before preparing a repeated statement."""

_SENTRY_DATA_COLLECTION: DataCollectionUserOptions = {
    "user_info": False,
    "cookies": {"mode": "off"},
    "http_bodies": [],
    "graphql": {"variables": False},
    "gen_ai": {"inputs": False, "outputs": False},
    "mcp": {"inputs": False, "outputs": False},
    "database_query_data": False,
    "queues": False,
    "stack_frame_variables": False,
}


def configure(namespace: MutableMapping[str, Any], *, settings_file: str | os.PathLike[str] | None = None) -> None:
    """Load source and deployment overlays before composing the application's settings."""

    source = resolve_path(namespace["__file__"]).parent
    project = resolve_path(os.environ.get("ANGEE_PROJECT_DIR", source))
    dotenv = project / ".env"
    report_inputs(files=(dotenv,))
    env = environ.Env()
    if dotenv.is_file():
        env.read_env(dotenv)

    _load_yaml(namespace, source=source, project=project, settings_file=settings_file)
    namespace.setdefault("BASE_DIR", project)
    _apply_service_urls(namespace, env)
    origins = namespace.get("CSRF_TRUSTED_ORIGINS", ())
    namespace["CSRF_TRUSTED_ORIGINS"] = [origins] if isinstance(origins, str) else list(origins)
    namespace["COMPOSE_COMPONENT_GROUP"] = ADDON_ENTRY_POINT_GROUP
    namespace["COMPOSE_ENV_PREFIXES"] = ("ANGEE_",)

    try:
        compose_configure(namespace)
        require_installed_addons(namespace["COMPOSE_CLOSURE"])
    finally:
        _report_errors(namespace, env)


def _load_yaml(
    namespace: MutableMapping[str, Any],
    *,
    source: Path,
    project: Path,
    settings_file: str | os.PathLike[str] | None,
) -> None:
    project_yaml = project / "settings.yaml"
    paths = [source / "settings.yaml", project_yaml]
    required = project / settings_file if settings_file else None
    if required is not None:
        paths.append(required)
    if override := os.environ.get("YAMLCONF_CONFFILE"):
        paths.append(resolve_path(override))
    inputs = tuple(dict.fromkeys(path.resolve() for path in paths))
    report_inputs(files=inputs)
    if required is not None and not required.is_file():
        raise ImproperlyConfigured(
            f"The settings module declares settings_file {str(settings_file)!r}, but {required} is not a file."
        )

    module = ModuleType(str(namespace.get("__name__", "settings")))
    vars(module).update({
        key: deepcopy(value) if key.isupper() and not key.startswith("_") and isinstance(value, dict) else value
        for key, value in namespace.items()
    })
    with fail_on_yamlconf_errors():
        attributes = django_yamlconf.bootstrap_attributes(str(project))
        django_yamlconf.add_attr_info(attributes, "SOURCE_DIR", str(source))
        metadata = set(attributes) - {"BASE_DIR"}
        loader, options = django_yamlconf.get_loader("yaml")
        if loader is not None:
            for path in inputs:
                if os.access(path, os.R_OK):
                    django_yamlconf.load_conffile(attributes, module, loader, options, str(path))
        django_yamlconf.load_envdefs(attributes, module)
        expand_attribute_refs(attributes)
        django_yamlconf.inject_attr(attributes, module)

    for key, value in vars(module).items():
        if key == "_YAMLCONF_ATTRIBUTES" or key.isupper() and not key.startswith("_") and key not in metadata:
            namespace[key] = value
    namespace["ANGEE_PROJECT_YAML_SETTINGS"] = frozenset(
        name for name in django_yamlconf.defined_attributes(module)
        if (info := django_yamlconf.get_attr_info(name, module)) is not None
        and info.get("source") == str(project_yaml.resolve())
    )


def sqlite_connection_options(*, timeout: int = 20) -> dict[str, int | str]:
    """Use WAL and reserve the SQLite writer when a transaction starts."""

    return {
        "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;",
        "transaction_mode": "IMMEDIATE",
        "timeout": timeout,
    }


def disable_jit(database: MutableMapping[str, Any]) -> None:
    """Set PostgreSQL's JIT default while letting explicit libpq options override it."""

    if database.get("ENGINE") in _POSTGRESQL_ENGINES:
        options = database.setdefault("OPTIONS", {})
        carried = options.get("options")
        options["options"] = f"-c jit=off {carried}" if carried else "-c jit=off"


def enable_prepared_statements(options: MutableMapping[str, Any]) -> None:
    """Use native PostgreSQL cursor options to prepare repeated statements."""

    options.update(server_side_binding=True, prepare_threshold=PREPARE_THRESHOLD)


def _url_database(env: environ.Env, namespace: MutableMapping[str, Any]) -> dict[str, Any]:
    database = env.db()
    if database["ENGINE"] not in _POSTGRESQL_ENGINES:
        return database
    disable_jit(database)
    options = database["OPTIONS"]
    prepared = "ANGEE_DB_PREPARED_STATEMENTS"
    if env.bool(prepared, default=environ.Env.parse_value(namespace.get(prepared, False), bool)):
        named = [name for name in ("server_side_binding", "prepare_threshold") if name in options]
        if named:
            raise ImproperlyConfigured(f"{prepared} cannot be used with DATABASE_URL {' or '.join(named)}")
        enable_prepared_statements(options)
    pool = "ANGEE_DB_POOL"
    if env.bool(pool, default=environ.Env.parse_value(namespace.get(pool, False), bool)):
        if database.get("CONN_MAX_AGE"):
            raise ImproperlyConfigured(f"{pool} cannot be used with DATABASE_URL CONN_MAX_AGE")
        options["pool"] = {
            "min_size": env.int("ANGEE_DB_POOL_MIN_SIZE", default=int(namespace.get("ANGEE_DB_POOL_MIN_SIZE", 0))),
            "max_size": env.int("ANGEE_DB_POOL_MAX_SIZE", default=int(namespace.get("ANGEE_DB_POOL_MAX_SIZE", 2))),
            "timeout": env.float("ANGEE_DB_POOL_TIMEOUT", default=float(namespace.get("ANGEE_DB_POOL_TIMEOUT", 5))),
        }
    return database


def _apply_service_urls(namespace: MutableMapping[str, Any], env: environ.Env) -> None:
    if "DATABASES" not in namespace and "DATABASE_URL" in env.ENVIRON:
        namespace["DATABASES"] = {"default": _url_database(env, namespace)}
    if "CACHES" not in namespace and "CACHE_URL" in env.ENVIRON:
        namespace["CACHES"] = {"default": env.cache()}
    for key in ("REDIS_URL", "CELERY_BROKER_URL"):
        if key not in namespace and key in env.ENVIRON:
            namespace[key] = env.str(key)


def _report_errors(namespace: MutableMapping[str, Any], env: environ.Env) -> None:
    if not env.str("SENTRY_DSN", default=""):
        return

    import sentry_sdk
    from sentry_sdk.integrations.logging import LoggingIntegration

    if sentry_sdk.is_initialized():
        return
    sentry_sdk.init(
        integrations=[LoggingIntegration(level=None, event_level=logging.ERROR, breadcrumb_level=logging.INFO)],
        attach_stacktrace=False,
        disabled_integrations=namespace.get("SENTRY_DISABLED_INTEGRATIONS", ()),
        data_collection=deepcopy(_SENTRY_DATA_COLLECTION),
        max_request_body_size="never",
    )
