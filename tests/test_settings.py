"""Angee settings policy composes the native package and configuration owners."""
from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

import pytest
from django.apps import AppConfig
from django.core.exceptions import ImproperlyConfigured

from angee.base.conf import configure
from angee.base.testing.host import sqlite_database
from angee.base.testing.packages import write_addon_distribution

BASE_APP = "angee.base"
GRAPHQL_APP = "angee.graphql"
RESOURCES_APP = "angee.resources"
COMPOSE_APP = "django_compose.apps.BuildComposeConfig"


@pytest.fixture(autouse=True)
def native_write_inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DJANGO_COMPOSE_MODE", "write")
    monkeypatch.setenv("ANGEE_PROJECT_DIR", str(tmp_path))
    monkeypatch.delenv("YAMLCONF_CONFFILE", raising=False)


def _configure(namespace: dict[str, Any], directory: Path) -> None:
    namespace.setdefault("__file__", str(directory / "settings.py"))
    namespace.setdefault("COMPOSE_OUTPUT_DIR", directory / "runtime")
    configure(namespace)


def _compose(directory: Path) -> dict[str, Any]:
    namespace: dict[str, Any] = {"INSTALLED_APPS": ("example.notes",)}
    _configure(namespace, directory)
    return namespace


def _write_addon(
    root: Path, name: str, *, depends_on: tuple[str, ...] = (), autoconfig: str = "SETTINGS = {}\n",
) -> None:
    package = root / name
    package.mkdir()
    (package / "__init__.py").write_text("")
    write_addon_distribution(package, name, depends_on=depends_on)
    (package / "autoconfig.py").write_text(autoconfig)
    (package / "apps.py").write_text(
        "from django.apps import AppConfig\nclass TestConfig(AppConfig):\n"
        f"    name = {name!r}\n",
    )


def test_base_is_installed_exactly_once(tmp_path: Path) -> None:
    """The model foundation is a normal installed Django app."""

    settings = _compose(tmp_path)
    installed = settings["INSTALLED_APPS"]
    assert installed.count(BASE_APP) == 1



def test_resources_root_expands_framework_dependencies(tmp_path: Path) -> None:
    """A host can name resources alone and get its framework boot closure."""

    settings: dict[str, Any] = {
        "INSTALLED_APPS": ("angee.resources",),
        "COMPOSE_OUTPUT_DIR": tmp_path / "runtime",
    }
    _configure(settings, tmp_path)
    installed = settings["INSTALLED_APPS"]

    compose_at = installed.index(COMPOSE_APP)
    base_at = installed.index(BASE_APP)
    resources_at = installed.index(RESOURCES_APP)

    assert base_at < resources_at < compose_at
    assert GRAPHQL_APP not in installed
    assert "angee.iam" not in installed
    assert "REBAC_UNIVERSAL_ADMIN_ROLE" not in settings
    assert "angee.jobs" not in installed
    assert "simple_history" not in installed
    assert "angee.provenance" not in installed
    assert "CELERY_TASK_SOFT_TIME_LIMIT" not in settings
    assert "ANGEE_CHANGESET_MODEL" not in settings



def test_iam_user_is_the_default_auth_model(tmp_path: Path) -> None:
    """Composed hosts use Angee's swappable IAM user."""

    settings = _compose(tmp_path)
    installed = settings["INSTALLED_APPS"]

    assert COMPOSE_APP in installed
    assert BASE_APP in installed
    assert GRAPHQL_APP in installed
    assert RESOURCES_APP in installed
    assert settings["AUTH_USER_MODEL"] == "iam.User"
    assert "angee.iam" in installed



@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, "angee/role:admin"),
        ({"REBAC_UNIVERSAL_ADMIN_ROLE": "example/role:owner"}, "example/role:owner"),
        ({"REBAC_UNIVERSAL_ADMIN_ROLE": None}, None),
    ],
)
def test_iam_admin_role_default_preserves_project_policy(
    tmp_path: Path,
    overrides: dict[str, str | None],
    expected: str | None,
) -> None:
    """IAM supplies its role to native REBAC unless the project chooses another policy."""

    from django.test import override_settings
    from rebac import app_settings

    settings: dict[str, Any] = {
        "INSTALLED_APPS": ("angee.iam",),
        "COMPOSE_OUTPUT_DIR": tmp_path / "runtime",
        **overrides,
    }
    _configure(settings, tmp_path)

    assert settings["REBAC_UNIVERSAL_ADMIN_ROLE"] == expected
    with override_settings(REBAC_UNIVERSAL_ADMIN_ROLE=settings["REBAC_UNIVERSAL_ADMIN_ROLE"]):
        assert app_settings.REBAC_UNIVERSAL_ADMIN_ROLE == expected



def test_graphql_public_pk_is_sqid(tmp_path: Path) -> None:
    """Composed GraphQL filters expose sqid as the public pk name."""

    settings = _compose(tmp_path)

    assert settings["STRAWBERRY_DJANGO"]["DEFAULT_PK_FIELD_NAME"] == "sqid"
    assert settings["STRAWBERRY_DJANGO"]["MAP_AUTO_ID_AS_GLOBAL_ID"] is False



def test_iam_installs_csrf_middleware_for_session_graphql(tmp_path: Path) -> None:
    """IAM installs CSRF protection while bearer requests can opt out."""

    settings = _compose(tmp_path)
    middleware = settings["MIDDLEWARE"]

    session_at = middleware.index("django.contrib.sessions.middleware.SessionMiddleware")
    csrf_at = middleware.index("django.middleware.csrf.CsrfViewMiddleware")
    auth_at = middleware.index("django.contrib.auth.middleware.AuthenticationMiddleware")
    actor_at = middleware.index("rebac.middleware.ActorMiddleware")
    bearer_at = middleware.index("angee.iam.middleware.BearerTokenCsrfExemptMiddleware")

    assert session_at < csrf_at < auth_at < actor_at < bearer_at



def test_django_security_headers_lead_and_csp_middleware_applies_view_policies(tmp_path: Path) -> None:
    """Every response passes Django's SecurityMiddleware first; its CSP middleware is composed too."""

    middleware = _compose(tmp_path)["MIDDLEWARE"]

    assert middleware[0] == "django.middleware.security.SecurityMiddleware"
    assert "django.middleware.csp.ContentSecurityPolicyMiddleware" in middleware



def test_iam_auth_throttling_comes_from_axes(tmp_path: Path) -> None:
    """IAM wires login throttling at Django's authenticate/backend seam."""

    from angee.iam.autoconfig import SETTINGS

    settings = _compose(tmp_path)
    installed = settings["INSTALLED_APPS"]

    assert "axes" in installed
    assert "axes.middleware.AxesMiddleware" in settings["MIDDLEWARE"]
    assert SETTINGS["AUTHENTICATION_BACKENDS:append"] == [
        "axes.backends.AxesStandaloneBackend",
        "angee.iam.auth.ModelBackend",
    ]
    assert settings["AUTHENTICATION_BACKENDS"][0] == "axes.backends.AxesStandaloneBackend"
    assert "rebac.W001" in settings["SILENCED_SYSTEM_CHECKS"]


def test_only_a_host_with_emailed_sign_in_links_authenticates_them(tmp_path: Path) -> None:
    """IAM alone has no link backend; the link addon appends its own after IAM's axes and ModelBackend."""

    iam_only = _compose(tmp_path / "iam")
    assert "angee.iam_messaging" not in iam_only["INSTALLED_APPS"]
    assert not any("SignInLink" in backend for backend in iam_only["AUTHENTICATION_BACKENDS"])
    assert not any(name.startswith("ANGEE_IAM_MESSAGING_") for name in iam_only)

    linked: dict[str, Any] = {"INSTALLED_APPS": ("angee.iam_messaging",)}
    _configure(linked, tmp_path / "linked")
    backends = list(linked["AUTHENTICATION_BACKENDS"])
    assert backends.index("axes.backends.AxesStandaloneBackend") < backends.index("angee.iam.auth.ModelBackend")
    assert backends[-1] == "angee.iam_messaging.auth.SignInLinkBackend"
    assert (linked["ANGEE_IAM_MESSAGING_SIGN_IN_LINK_TTL"], linked["ANGEE_IAM_MESSAGING_SIGN_IN_LINK_COOLDOWN"]) == (
        259_200, 60,
    )



def test_knowledge_alone_installs_neither_messaging_nor_parties(tmp_path: Path) -> None:
    """Page comments and the people vault are bridges: knowledge's own requirements reach neither addon."""

    alone: dict[str, Any] = {"INSTALLED_APPS": ("angee.knowledge",)}
    _configure(alone, tmp_path / "knowledge")
    installed = set(alone["INSTALLED_APPS"])
    assert "angee.knowledge" in installed and "angee.storage" in installed
    assert not installed & {"angee.messaging", "angee.parties", "angee.knowledge_messaging", "angee.parties_knowledge"}


def test_addons_are_sorted_by_declared_dependencies(tmp_path: Path) -> None:
    """The host may list addons in any order; Their native requirements order them."""

    settings = _compose(tmp_path)
    installed = settings["INSTALLED_APPS"]

    compose_at = installed.index(COMPOSE_APP)
    base_at = installed.index(BASE_APP)
    graphql_at = installed.index(GRAPHQL_APP)
    iam_at = installed.index("angee.iam")
    resources_at = installed.index(RESOURCES_APP)
    notes_at = installed.index("example.notes")

    assert base_at < resources_at < compose_at
    assert base_at < graphql_at < iam_at
    assert resources_at < iam_at
    assert iam_at < notes_at



def test_rebac_strict_mode_is_explicitly_pinned(tmp_path: Path) -> None:
    """Composed hosts keep REBAC strict mode enabled by default."""

    settings = _compose(tmp_path)

    assert settings["REBAC_STRICT_MODE"] is True



def test_rebac_bare_prefetch_lint_is_quiet_by_default(tmp_path: Path) -> None:
    """Composed hosts disable the structural REBAC relation audit by default."""

    settings = _compose(tmp_path)

    assert settings["REBAC_LINT_BARE_PREFETCH"] is False



def test_rebac_bare_prefetch_lint_can_be_enabled_by_project(tmp_path: Path) -> None:
    """Project settings can still opt in to the structural REBAC relation audit."""

    settings: dict[str, Any] = {
        "INSTALLED_APPS": ("example.notes",),
        "COMPOSE_OUTPUT_DIR": tmp_path / "runtime",
        "REBAC_LINT_BARE_PREFETCH": True,
    }
    _configure(settings, tmp_path)

    assert settings["REBAC_LINT_BARE_PREFETCH"] is True



def test_auth_user_model_comes_from_iam_autoconfig(
    tmp_path: Path,
) -> None:
    """The run user model is contributed by IAM, not hardcoded in compose."""

    from angee.iam.autoconfig import SETTINGS

    settings = _compose(tmp_path)

    assert SETTINGS["AUTH_USER_MODEL"] == "iam.User"
    assert SETTINGS["AUTHENTICATION_BACKENDS:append"] == [
        "axes.backends.AxesStandaloneBackend",
        "angee.iam.auth.ModelBackend",
    ]
    assert settings["AUTH_USER_MODEL"] == "iam.User"



def test_graphql_ide_default_is_debug_only(tmp_path: Path) -> None:
    """GraphQL owns its IDE default and only enables it for DEBUG projects."""

    from angee.graphql.autoconfig import settings as graphql_settings

    settings = _compose(tmp_path)

    assert graphql_settings({"DEBUG": True})["ANGEE_GRAPHQL_IDE"] == "graphiql"
    assert settings["ANGEE_GRAPHQL_IDE"] is None

    debug_settings: dict[str, Any] = {
        "INSTALLED_APPS": ("angee.graphql",),
        "COMPOSE_OUTPUT_DIR": tmp_path / "debug-runtime",
        "DEBUG": True,
    }
    _configure(debug_settings, tmp_path)

    assert debug_settings["ANGEE_GRAPHQL_IDE"] == "graphiql"



def test_graphql_uses_channels_redis_when_redis_url_is_set(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A shared Redis channel layer replaces the dev-only in-memory layer."""

    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6379/0")

    settings = _compose(tmp_path)

    assert settings["CHANNEL_LAYERS"]["default"] == {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {
            "hosts": [{"address": "redis://127.0.0.1:6379/0", "socket_timeout": 15.0}],
            "group_expiry": 900,
        },
    }


def test_channel_layer_reads_outlast_its_blocking_pop() -> None:
    """redis-py 8's 5 s default read timeout must not cut off the layer's blocking receive."""

    from channels_redis.core import RedisChannelLayer

    from angee.graphql.constants import CHANNEL_LAYER_SOCKET_TIMEOUT_SECONDS

    assert CHANNEL_LAYER_SOCKET_TIMEOUT_SECONDS > RedisChannelLayer.brpop_timeout


@pytest.mark.parametrize(
    ("broker_url", "expected_backend"),
    [
        ("redis://127.0.0.1:6379/1", "channels_redis.core.RedisChannelLayer"),
        ("rediss://redis.example.test/1", "channels_redis.core.RedisChannelLayer"),
        ("memory://", "channels.layers.InMemoryChannelLayer"),
    ],
)
def test_graphql_uses_redis_broker_when_no_channel_url_is_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, broker_url: str, expected_backend: str,
) -> None:
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("CHANNEL_REDIS_URL", raising=False)
    monkeypatch.setenv("CELERY_BROKER_URL", broker_url)

    settings = _compose(tmp_path)

    layer = settings["CHANNEL_LAYERS"]["default"]
    assert layer["BACKEND"] == expected_backend
    if expected_backend == "channels_redis.core.RedisChannelLayer":
        assert [host["address"] for host in layer["CONFIG"]["hosts"]] == [broker_url]


def test_jobs_use_celery_broker_url_from_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Celery uses the job broker URL injected by the stack."""

    monkeypatch.setenv("CELERY_BROKER_URL", "redis://127.0.0.1:6379/1")

    settings = _compose(tmp_path)

    assert settings["CELERY_BROKER_URL"] == "redis://127.0.0.1:6379/1"
    assert settings["CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP"] is True


def test_job_kinds_share_prefork_limits(settings) -> None:
    from angee.jobs.enqueue import celery_app
    from angee.jobs.kinds import CONTRACTS, JobKind

    celery_app.autodiscover_tasks(force=True)
    limits = (celery_app.conf.task_soft_time_limit, celery_app.conf.task_time_limit)
    assert limits == (840, 900)
    assert not celery_app.conf.task_annotations
    covered = set()
    for name, value in settings.ANGEE_JOB_KINDS.items():
        kind = JobKind(value)
        if "prefork" in CONTRACTS[kind].pools:
            task = celery_app.tasks[name]
            assert (task.soft_time_limit, task.time_limit) == limits, name
            covered.add(kind)
    assert covered == set(JobKind) - {JobKind.LIVE}


@pytest.mark.parametrize("control", ["", "recovery"])
@pytest.mark.parametrize("workflow", ["", "steps"])
def test_job_kinds_register_exact_tasks_without_pinning_periodic_queues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    control: str,
    workflow: str,
) -> None:
    """Exercise the stack environment through the real composition callbacks."""
    for key, value in (("ANGEE_CONTROL_QUEUE", control), ("ANGEE_WORKFLOW_QUEUE", workflow)):
        if value:
            monkeypatch.setenv(key, value)
        else:
            monkeypatch.delenv(key, raising=False)
    settings: dict[str, Any] = {
        "INSTALLED_APPS": (
            "angee.workflows_celery",
            "angee.messaging",
            "angee.webforms",
            "angee.workflows_checklists",
            "angee.agents",
        ),
    }
    _configure(settings, tmp_path)
    schedule = settings["CELERY_BEAT_SCHEDULE"]
    assert settings["ANGEE_WORKFLOW_QUEUE"] == workflow
    assert settings["ANGEE_AGENT_QUEUE"] == settings["ANGEE_BULK_QUEUE"] == ""
    assert settings["ANGEE_JOB_KINDS"] == {
        "workflows.tick": "control",
        "workflows.cancel": "control",
        "workflows.execute": "workflow",
        "workflows.wake_run": "workflow",
        "workflows.wake_records": "workflow",
        "workflows.wake_decisions": "workflow",
        "workflows_checklists.sweep_all": "control",
        "agents.sweep_turns": "control",
        "agents.run_session": "agent",
        "integrate.sync_bridge_now": "bulk",
        "integrate.run_bridge_session": "live",
        "webforms.redeliver_responses": "control",
        "messaging.release_held_messages": "control",
        "messaging.deliver_message": "default",
    }
    assert settings["ANGEE_CONTROL_QUEUE"] == control
    assert schedule["agents.sweep_turns"] == {
        "task": "agents.sweep_turns",
        "schedule": 15.0,
        "options": {"expires": 15},
    }
    assert schedule["workflows.tick"]["options"] == {"expires": 45}
    assert all("queue" not in entry.get("options", {}) for entry in schedule.values())
    for name in ("webforms.purge_expired_responses", "integrate.sync_due_bridges", "integrate.ensure_bridge_sessions"):
        assert name in schedule


def _addon_test_config(name: str) -> AppConfig:
    """Return an ``AppConfig`` for a temp addon package.

    The temp package's native distribution entry point declares addon identity;
    requires_apps on its config supplies foreign Django dependencies.
    """

    module = importlib.import_module(name)
    config_cls = getattr(importlib.import_module(f"{name}.apps"), "TestConfig")
    return config_cls(name, module)



def test_capability_owners_ignore_unbound_conventional_annotations(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Conventional seams are declarations, not type-only annotations."""

    _write_addon(tmp_path, "alpha_annotations")
    (tmp_path / "alpha_annotations" / "schema.py").write_text(
        "schemas: dict[str, object]\n",
        encoding="utf-8",
    )
    (tmp_path / "alpha_annotations" / "mcp_tools.py").write_text(
        "register: object\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    from angee.base.addons import addon_facts
    from angee.graphql.schema import schema_parts_for
    from angee.mcp.server import tool_registrar

    config = _addon_test_config("alpha_annotations")
    assert addon_facts(config.name, "angee.graphql") == {}
    assert schema_parts_for(config) == {}
    assert tool_registrar(config) is None



def test_composed_settings_use_addon_owned_defaults(tmp_path: Path):
    """A composed host gets policy and provider defaults from the installed addons."""

    production = {"INSTALLED_APPS": (
        "example.notes", "angee.workflows_extraction", "angee.agents_runtime_pydantic",
        "angee.agents_integrate_openai", "angee.agents_integrate_ollama", "angee.webforms_messaging",
    )}
    _configure(production, tmp_path)
    assert production["REBAC_LOCAL_BACKEND_STORAGE"] == "denormalized"
    assert production["REBAC_STRICT_MODE"] is True
    assert production["CELERY_WORKER_PREFETCH_MULTIPLIER"] == 1
    assert production["CELERY_WORKER_PROC_ALIVE_TIMEOUT"] == 30
    steps = production["ANGEE_WORKFLOW_STEP_CLASSES"]
    assert steps["ask_decision"] == "angee.workflows.decision_steps.AskDecision"
    assert steps["map"] == "angee.workflows.maps.Map"
    assert steps["await_run"] == "angee.workflows.awaits.AwaitRun"
    assert production["ANGEE_WORKFLOW_MAP_CONCURRENCY"] == 10
    assert production["ANGEE_WORKFLOW_RETENTION_DAYS"] == 90
    assert {
        "prepare_pages",
        "recognize_page",
        "process_evidence",
        "infer_evidence",
    } <= production["ANGEE_WORKFLOW_STEP_CLASSES"].keys()
    assert "none" in production["ANGEE_EXTRACTION_PROFILE_CLASSES"]
    assert "ANGEE_EXTRACTION_BACKEND_CLASSES" not in production
    assert {"email", "webform", "manual"} <= production["ANGEE_CHANNEL_BACKEND_CLASSES"].keys()
    assert {"anthropic", "openai", "ollama"} <= production["ANGEE_INFERENCE_BACKEND_CLASSES"].keys()
    assert "pydantic" in production["ANGEE_AGENT_RUNTIME_CLASSES"]


@pytest.mark.parametrize("include_messaging", [False, True])
def test_mail_provider_environment_belongs_to_messaging(tmp_path, monkeypatch, include_messaging):
    """Installed messaging derives provider values with the shared environment precedence."""

    (tmp_path / "settings.yaml").write_text("ANYMAIL:jsonenv: true\n")
    monkeypatch.setenv("YAMLCONF_ANYMAIL", '{"MAILGUN_API_KEY": "environment"}')
    monkeypatch.setenv("YAMLCONF_ANYMAIL_MAILGUN_SENDER_DOMAIN", "example.test")
    namespace = {
        "INSTALLED_APPS": ("angee.messaging",) if include_messaging else (),
        "COMPOSE_OUTPUT_DIR": tmp_path / "runtime",
        "MAILERS": {"transport": {"BACKEND": "anymail.backends.mailgun.EmailBackend"}},
        "ANYMAIL": {"MAILGUN_API_KEY": "project"},
    }
    _configure(namespace, tmp_path)
    assert namespace["ANYMAIL"] == {"MAILGUN_API_KEY": "environment"}
    assert namespace["MAILERS"]["transport"] == {"BACKEND": "anymail.backends.mailgun.EmailBackend"}
    assert namespace["ANYMAIL_MAILGUN_SENDER_DOMAIN"] == "example.test"


def test_public_origin_joins_csrf_trusted_origins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANGEE_PUBLIC_ORIGIN", "https://demo.example.com")
    namespace = _compose(tmp_path)
    assert namespace["ANGEE_PUBLIC_ORIGIN"] == "https://demo.example.com"
    assert "https://demo.example.com" in namespace["CSRF_TRUSTED_ORIGINS"]


@pytest.mark.parametrize("origin", ["http://app.example.com", "https://*.example.com", "https://u:p@app.example.com"])
def test_an_invalid_public_origin_is_never_trusted_for_csrf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: str,
) -> None:
    monkeypatch.setenv("ANGEE_PUBLIC_ORIGIN", origin)
    namespace = _compose(tmp_path)
    assert namespace["ANGEE_PUBLIC_ORIGIN"] == origin
    assert origin not in namespace["CSRF_TRUSTED_ORIGINS"]


def test_an_authored_public_origin_is_the_resolved_setting_csrf_trusts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANGEE_PUBLIC_ORIGIN", raising=False)
    assert _compose(tmp_path / "unset")["ANGEE_PUBLIC_ORIGIN"] == ""
    namespace: dict[str, Any] = {
        "INSTALLED_APPS": ("example.notes",),
        "ANGEE_PUBLIC_ORIGIN": "https://authored.example.com",
        "CSRF_TRUSTED_ORIGINS": ["https://other.example.com"],
    }
    _configure(namespace, tmp_path)
    assert namespace["ANGEE_PUBLIC_ORIGIN"] == "https://authored.example.com"
    assert namespace["CSRF_TRUSTED_ORIGINS"] == ["https://other.example.com", "https://authored.example.com"]


@pytest.mark.parametrize(("project", "environment", "expected"), [(None, None, 60), (30, None, 30), (30, "15", 15)])
def test_server_statement_timeout_preserves_project_and_environment_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project: int | None, environment: str | None, expected: int,
) -> None:
    monkeypatch.delenv("ANGEE_WEB_STATEMENT_TIMEOUT", raising=False)
    if environment is not None:
        monkeypatch.setenv("ANGEE_WEB_STATEMENT_TIMEOUT", environment)
    namespace = {"INSTALLED_APPS": ["angee.server"]}
    if project is not None:
        namespace["ANGEE_WEB_STATEMENT_TIMEOUT"] = project
    _configure(namespace, tmp_path)
    assert float(namespace["ANGEE_WEB_STATEMENT_TIMEOUT"]) == expected


@pytest.mark.parametrize(
    ("project", "environment", "expected"), [(None, None, 100), (200, None, 200), (200, "400", 400)],
)
def test_server_prepared_statements_max_preserves_project_and_environment_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project: int | None, environment: str | None, expected: int,
) -> None:
    monkeypatch.delenv("ANGEE_DB_PREPARED_STATEMENTS_MAX", raising=False)
    if environment is not None:
        monkeypatch.setenv("ANGEE_DB_PREPARED_STATEMENTS_MAX", environment)
    namespace = {"INSTALLED_APPS": ["angee.server"]}
    if project is not None:
        namespace["ANGEE_DB_PREPARED_STATEMENTS_MAX"] = project
    _configure(namespace, tmp_path)
    assert int(namespace["ANGEE_DB_PREPARED_STATEMENTS_MAX"]) == expected


SILK_MIDDLEWARE = "silk.middleware.SilkyMiddleware"


def test_profiling_is_absent_until_the_project_roots_silk(tmp_path: Path) -> None:
    """The installed profiling extra alone adds no silk app, middleware, templates or silk settings."""

    namespace: dict[str, Any] = {"INSTALLED_APPS": ["angee.server"]}
    _configure(namespace, tmp_path)

    assert "silk" not in namespace["INSTALLED_APPS"]
    assert SILK_MIDDLEWARE not in namespace["MIDDLEWARE"]
    assert "TEMPLATES" not in namespace
    assert [name for name in namespace if name.startswith("SILKY_")] == []
    assert namespace["ANGEE_PROFILING_ALLOW_PRODUCTION"] is False


def test_rooting_silk_profiles_requests_for_platform_admins(tmp_path: Path) -> None:
    """Silk's middleware leads, silk's UI requires login and IAM's platform-admin predicate; authored values win."""

    from angee.server.profiling import profiling_permitted

    namespace: dict[str, Any] = {"INSTALLED_APPS": ["angee.iam", "silk"], "SILKY_MAX_RECORDED_REQUESTS": 50}
    _configure(namespace, tmp_path)
    middleware = namespace["MIDDLEWARE"]

    assert "silk" in namespace["INSTALLED_APPS"]
    assert middleware[:2] == [SILK_MIDDLEWARE, "django.middleware.security.SecurityMiddleware"]
    assert middleware.count(SILK_MIDDLEWARE) == 1
    assert "rebac.middleware.ActorMiddleware" in middleware
    [engine] = namespace["TEMPLATES"]
    assert engine["BACKEND"] == "django.template.backends.django.DjangoTemplates"
    assert engine["APP_DIRS"] is True
    assert "django.template.context_processors.request" in engine["OPTIONS"]["context_processors"]
    assert namespace["SILKY_AUTHENTICATION"] is True
    assert namespace["SILKY_AUTHORISATION"] is True
    assert namespace["SILKY_PERMISSIONS"] is profiling_permitted
    assert namespace["ANGEE_PROFILING_PERMISSION"] == "angee.iam.permissions.is_platform_admin"
    assert namespace["SILKY_IGNORE_PATHS"] == ["/health/ready"]
    assert namespace["SILKY_META"] is True
    assert namespace["SILKY_MAX_RECORDED_REQUESTS"] == 50


def test_data_directory_belongs_to_base_defaults(tmp_path: Path) -> None:
    namespace = {"INSTALLED_APPS": ["angee.base"]}
    _configure(namespace, tmp_path)
    assert namespace["ANGEE_DATA_DIR"] == tmp_path / ".angee/data"
    assert namespace["DATABASES"]["default"]["NAME"] == tmp_path / ".angee/data/db.sqlite3"
    assert namespace["STATIC_ROOT"] == tmp_path / ".angee/data/static"
    assert namespace["MEDIA_ROOT"] == tmp_path / ".angee/data/media"


def test_sqlite_test_hosts_use_the_application_connection_policy(tmp_path: Path) -> None:
    namespace: dict[str, Any] = {"INSTALLED_APPS": ["angee.base"]}
    _configure(namespace, tmp_path)
    options = namespace["DATABASES"]["default"]["OPTIONS"]
    assert options["transaction_mode"] == "IMMEDIATE"
    assert sqlite_database(tmp_path / "test.sqlite3")["OPTIONS"] == {**options, "timeout": 30}


def test_graphql_ide_rejects_competing_defaults_and_preserves_authored_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_addon(
        tmp_path, "custom_ide", depends_on=("angee.graphql",),
        autoconfig="SETTINGS = {'ANGEE_GRAPHQL_IDE': 'custom'}\n",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(ImproperlyConfigured, match="ANGEE_GRAPHQL_IDE has competing scalar defaults"):
        _configure({"INSTALLED_APPS": ["custom_ide"]}, tmp_path)
    namespace = {"INSTALLED_APPS": ["angee.graphql"], "ANGEE_GRAPHQL_IDE": "custom"}
    _configure(namespace, tmp_path)
    assert namespace["ANGEE_GRAPHQL_IDE"] == "custom"


@pytest.mark.parametrize("environment", [False, True])
def test_native_environment_values_reach_declared_and_derived_capability_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environment: bool,
) -> None:
    (tmp_path / "settings.yaml").write_text("ANYMAIL:jsonenv: true\n")
    values = {
        "ANGEE_JOBS_DRAIN_DELAY": "0.25",
        "YAMLCONF_CELERY_BROKER_URL": "redis://broker.example.test/1",
        "YAMLCONF_CHANNEL_REDIS_URL": "redis://channels.example.test/2",
        "ANGEE_OPERATOR_URL": "https://operator.example.test",
        "YAMLCONF_ANYMAIL": '{"MAILGUN_API_KEY": "environment"}',
    }
    for name, value in values.items():
        monkeypatch.delenv(name, raising=False)
        if environment:
            monkeypatch.setenv(name, value)
    namespace = {
        "INSTALLED_APPS": ["angee.jobs", "angee.graphql", "angee.operator", "angee.messaging"],
        "CELERY_BROKER_URL": "redis://project.example.test/0", "CHANNEL_REDIS_URL": "redis://project.example.test/1",
        "ANGEE_OPERATOR_URL": "https://project.example.test", "ANYMAIL": {"MAILGUN_API_KEY": "project"},
    }
    _configure(namespace, tmp_path)
    assert float(namespace["ANGEE_JOBS_DRAIN_DELAY"]) == (0.25 if environment else 10)
    assert namespace["CELERY_BROKER_URL"] == (
        "redis://broker.example.test/1" if environment else "redis://project.example.test/0"
    )
    assert [host["address"] for host in namespace["CHANNEL_LAYERS"]["default"]["CONFIG"]["hosts"]] == [
        "redis://channels.example.test/2" if environment else "redis://project.example.test/1"
    ]
    assert namespace["ANGEE_OPERATOR_URL"] == (
        "https://operator.example.test" if environment else "https://project.example.test"
    )
    assert namespace["ANYMAIL"] == {"MAILGUN_API_KEY": "environment" if environment else "project"}


SYSTEM_MAILER = {"BACKEND": "angee.messaging.email.SystemMailer"}
SMTP_YAML = """\
  {alias}:
    BACKEND: django.core.mail.backends.smtp.EmailBackend
    OPTIONS:
      host: smtp.example.test
      port: 587
"""
SMTP = {"BACKEND": "django.core.mail.backends.smtp.EmailBackend", "OPTIONS": {"host": "smtp.example.test", "port": 587}}


def _mail_host(tmp_path: Path, authored: str, *, installed: tuple[str, ...] = ("angee.messaging",)) -> dict[str, Any]:
    """Configure a host that authors ``authored`` in its settings.yaml, as a deployment states its mail."""

    (tmp_path / "settings.yaml").write_text(authored)
    namespace: dict[str, Any] = {"INSTALLED_APPS": installed}
    _configure(namespace, tmp_path)
    return namespace


def _mailers(*aliases: str) -> str:
    return "MAILERS:\n" + "".join(SMTP_YAML.format(alias=alias) for alias in aliases)


def test_a_host_stating_no_mailer_gets_the_system_mailer_and_error_mail_through_the_transport(tmp_path: Path) -> None:
    namespace = _mail_host(tmp_path, "SECRET_KEY: mail-host\n")
    assert namespace["MAILERS"] == {"default": SYSTEM_MAILER}
    logging = namespace["LOGGING"]
    assert logging["handlers"]["mail_admins"]["using"] == "transport"
    assert logging["loggers"]["django"]["handlers"] == ["console", "mail_admins"]
    # Kept as text: the settings loader does not read Django's server-log formatter as a reference.
    assert logging["formatters"]["django.server"]["format"] == "[{server_time}] {message}"


@pytest.mark.parametrize("stated", ["transport", "default-and-transport"])
def test_a_stated_transport_reaches_the_settings_as_authored_beside_the_system_mailer(
    tmp_path: Path, stated: str,
) -> None:
    authored = _mailers("transport")
    if stated == "default-and-transport":
        authored += "  default:\n    BACKEND: angee.messaging.email.SystemMailer\n"
    assert _mail_host(tmp_path, authored)["MAILERS"] == {"default": SYSTEM_MAILER, "transport": SMTP}


@pytest.mark.parametrize(
    ("authored", "remedied"),
    [
        pytest.param(_mailers("default"), _mailers("transport"), id="own-default-renamed"),
        pytest.param(_mailers("default", "transport"), _mailers("transport"), id="own-default-removed"),
        pytest.param(
            "MAILERS:\n  transport:\n    BACKEND: angee.messaging.email.SystemMailer\n", _mailers("transport"),
            id="transport-that-records",
        ),
    ],
)
def test_a_mailer_setting_that_collides_with_messagings_is_refused_and_the_stated_edit_starts(
    tmp_path: Path, authored: str, remedied: str,
) -> None:
    with pytest.raises(ImproperlyConfigured):
        _mail_host(tmp_path, authored)
    assert _mail_host(tmp_path, remedied)["MAILERS"] == {"default": SYSTEM_MAILER, "transport": SMTP}


def test_a_host_that_authors_logging_keeps_it(tmp_path: Path) -> None:
    authored = "LOGGING:\n  version: 1\n  disable_existing_loggers: false\n"
    assert _mail_host(tmp_path, authored)["LOGGING"] == {"version": 1, "disable_existing_loggers": False}


def test_without_messaging_mail_and_logging_are_the_hosts(tmp_path: Path) -> None:
    namespace = _mail_host(tmp_path, _mailers("default"), installed=(BASE_APP,))
    assert namespace["MAILERS"] == {"default": SMTP}
    assert "LOGGING" not in namespace
