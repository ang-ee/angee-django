"""Deployment settings and configured callables for Angee addons."""
from __future__ import annotations

import os
from collections.abc import Callable, MutableMapping
from copy import deepcopy
from types import ModuleType
from typing import TYPE_CHECKING, Any

import environ
from django.conf import settings
from django.core import checks
from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string

if TYPE_CHECKING:
    from sentry_sdk.types import DataCollectionUserOptions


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
    from django_compose.autoreload import report_inputs
    from django_compose.conf import expand_attribute_refs, fail_on_yamlconf_errors

    from angee.base.paths import resolve_path

    source = resolve_path(namespace["__file__"]).parent
    project = resolve_path(os.environ.get("ANGEE_PROJECT_DIR", source))
    env_file = project / ".env"
    env = environ.Env()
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
        env.read_env(env_file)
    if "ANGEE_SECRET_SECRET_KEY" in os.environ:
        os.environ.setdefault("YAMLCONF_SECRET_KEY", os.environ["ANGEE_SECRET_SECRET_KEY"])
    target = ModuleType(str(namespace.get("__name__", "settings")))
    target.__dict__.update({
        name: deepcopy(value) if _is_setting_name(name) and isinstance(value, dict) else value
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
        if name == "_YAMLCONF_ATTRIBUTES" or _is_setting_name(name) and name not in bootstrap
    })
    namespace.setdefault("BASE_DIR", project)
    # Carry native yamlconf provenance into the compiler. Its protected-input
    # owner validates direct environment values and environment-derived refs.
    namespace["ANGEE_PROJECT_YAML_SETTINGS"] = frozenset(
        name for name in django_yamlconf.defined_attributes(target)
        if (info := django_yamlconf.get_attr_info(name, target)) is not None
        and info.get("source") == str(project / "settings.yaml")
    )
    _deployment_urls(namespace, env)
    # Base's autoconfig joins the resolved ANGEE_PUBLIC_ORIGIN to this list.
    origins = namespace.get("CSRF_TRUSTED_ORIGINS", ())
    namespace["CSRF_TRUSTED_ORIGINS"] = [origins] if isinstance(origins, str) else list(origins)
    namespace["COMPOSE_COMPONENT_GROUP"] = "angee.addons"
    namespace["COMPOSE_ENV_PREFIXES"] = ("ANGEE_",)
    from django_compose.conf import configure as compose_configure

    try:
        compose_configure(namespace)
        if (closure := namespace.get("COMPOSE_CLOSURE")) is not None:
            from angee.base.addons import require_installed_addons

            require_installed_addons(closure)
    finally:
        _start_error_reporting(namespace, env)


def sqlite_connection_options(*, timeout: int = 20) -> dict[str, int | str]:
    """Use WAL for concurrent readers and reserve the SQLite writer at transaction start."""
    return {
        "init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;",
        "transaction_mode": "IMMEDIATE",
        "timeout": timeout,
    }


# The PostgreSQL engines django-environ's URL schemes select. Its `POSTGRES_FAMILY` is
# undocumented, so the set is explicit, and a test pins it to django-environ's mapping.
_POSTGRESQL_ENGINES = frozenset({
    "django.db.backends.postgresql",
    "django.contrib.gis.db.backends.postgis",
    "django_prometheus.db.backends.postgresql",
    "django_prometheus.db.backends.postgis",
})


def disable_jit(database: MutableMapping[str, Any]) -> None:
    """Run a PostgreSQL database's Django sessions with JIT off.

    On permission-scoped reads JIT compiles thousands of functions per
    statement for no plan change. ``configure`` applies this to the database
    ``DATABASE_URL`` selects; a hand-written ``DATABASES`` entry opts in by
    calling it. ``-c jit=off`` goes before the libpq ``options`` the entry
    already carries, so a ``jit`` set in them wins: PostgreSQL applies the
    last setting. Only the four PostgreSQL engines django-environ selects are
    recognised; any other engine, a custom backend path included, is left
    unchanged.
    """
    if database.get("ENGINE") not in _POSTGRESQL_ENGINES:
        return
    options = database.setdefault("OPTIONS", {})
    carried = options.get("options")
    options["options"] = f"-c jit=off {carried}" if carried else "-c jit=off"


PREPARE_THRESHOLD = 1
"""Executions of a statement on a connection before psycopg prepares it under ``ANGEE_DB_PREPARED_STATEMENTS``.

At 1 a statement is prepared on its second execution, so one that runs once, such
as a migration's DDL, is never prepared. Neither is one carrying several commands,
such as Django's schema editor's ``ALTER TABLE …; SET CONSTRAINTS …``: psycopg sends
it unprepared and drops its count, because it returned more than one result. At 0
psycopg would prepare that statement on its first execution and PostgreSQL would
refuse it. ``docs/stack.md`` (Prepared statements) owns the operating guidance.
"""


def enable_prepared_statements(options: MutableMapping[str, Any]) -> None:
    """Set Django's native options that make a PostgreSQL connection prepare its repeated statements.

    ``server_side_binding`` sends parameters apart from the statement text, without
    which psycopg prepares nothing; ``prepare_threshold`` is :data:`PREPARE_THRESHOLD`.
    PostgreSQL's ``plan_cache_mode`` is left at ``auto``. It must stay off behind a
    PgBouncer that cannot route named prepared statements or ``DEALLOCATE ALL``.
    ``docs/stack.md`` (Prepared statements) says when this pays, what it costs and
    where else it must stay off.
    """

    options["server_side_binding"] = True
    options["prepare_threshold"] = PREPARE_THRESHOLD


def _deployment_urls(namespace: MutableMapping[str, Any], env: environ.Env) -> None:
    """Project URL environment inputs through django-environ's native parsers.

    ``ANGEE_DB_PREPARED_STATEMENTS`` applies to a PostgreSQL ``DATABASE_URL`` and
    refuses a URL that names the options it sets.
    """
    database_url = "DATABASE_URL" if "DATABASE_URL" in os.environ else "ANGEE_SECRET_DJANGO_DATABASE"
    if database_url in os.environ:
        database = env.db(database_url)
        disable_jit(database)
        if database.get("ENGINE") in _POSTGRESQL_ENGINES:
            options = database.setdefault("OPTIONS", {})
            if env.bool(
                "ANGEE_DB_PREPARED_STATEMENTS",
                default=environ.Env.parse_value(namespace.get("ANGEE_DB_PREPARED_STATEMENTS", False), bool),
            ):
                if named := [name for name in ("server_side_binding", "prepare_threshold") if name in options]:
                    raise ImproperlyConfigured(
                        f"ANGEE_DB_PREPARED_STATEMENTS cannot be used with DATABASE_URL {' or '.join(named)}"
                    )
                enable_prepared_statements(options)
            if env.bool("ANGEE_DB_POOL", default=environ.Env.parse_value(namespace.get("ANGEE_DB_POOL", False), bool)):
                if database.get("CONN_MAX_AGE"):
                    raise ImproperlyConfigured("ANGEE_DB_POOL cannot be used with DATABASE_URL CONN_MAX_AGE")
                options["pool"] = {
                    "min_size": env.int(
                        "ANGEE_DB_POOL_MIN_SIZE", default=int(namespace.get("ANGEE_DB_POOL_MIN_SIZE", 0)),
                    ),
                    "max_size": env.int(
                        "ANGEE_DB_POOL_MAX_SIZE", default=int(namespace.get("ANGEE_DB_POOL_MAX_SIZE", 2)),
                    ),
                    "timeout": env.float(
                        "ANGEE_DB_POOL_TIMEOUT", default=float(namespace.get("ANGEE_DB_POOL_TIMEOUT", 5)),
                    ),
                }
        namespace.setdefault("DATABASES", {"default": database})
    if "CACHE_URL" in os.environ:
        namespace.setdefault("CACHES", {"default": env.cache()})
    if "REDIS_URL" in os.environ:
        namespace.setdefault("REDIS_URL", env.str("REDIS_URL"))
    if "CELERY_BROKER_URL" in os.environ:
        namespace.setdefault("CELERY_BROKER_URL", env.str("CELERY_BROKER_URL"))


# What Sentry may collect (sentry-sdk 3 ``data_collection``): nothing about people, request
# content or local state leaves the process. No user identity, cookies, request bodies, GraphQL
# variables, generative-AI or MCP payloads, database query parameters, queue payloads or
# stack-frame variables; headers and URL query parameters keep the SDK's sensitive-term denylist.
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


def _start_error_reporting(namespace: MutableMapping[str, Any], env: environ.Env) -> None:
    """Start Sentry once after addon integration policy has been contributed.

    sentry-sdk 3 no longer turns error logs into events by default. Owners such as the GraphQL
    schema report failures by logging them, so ``LoggingIntegration`` keeps the 2.x behaviour:
    events at ERROR, breadcrumbs at INFO, and no log records sent as Sentry Logs. 3 also attaches
    a stack, with source context, to every message event; 2.x did not, so it stays off.
    """
    import logging

    import sentry_sdk
    from sentry_sdk.integrations.logging import LoggingIntegration

    if not env.str("SENTRY_DSN", default="") or sentry_sdk.is_initialized():
        return
    sentry_sdk.init(
        integrations=[LoggingIntegration(level=None, event_level=logging.ERROR, breadcrumb_level=logging.INFO)],
        attach_stacktrace=False,
        disabled_integrations=namespace.get("SENTRY_DISABLED_INTEGRATIONS", ()),
        data_collection=deepcopy(_SENTRY_DATA_COLLECTION),
        max_request_body_size="never",
    )


def _is_setting_name(name: str) -> bool:
    """Select public Django settings for the native composition handoff."""

    return not name.startswith("_") and name.isupper()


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
