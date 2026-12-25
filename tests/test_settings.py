"""Angee settings policy composes the native package and configuration owners."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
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


@pytest.mark.parametrize("origin", ["http://app.example.com", "https://*.example.com", "https://u:p@app.example.com"])
def test_an_invalid_public_origin_is_never_trusted_for_csrf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: str,
) -> None:
    monkeypatch.setenv("ANGEE_PUBLIC_ORIGIN", origin)
    namespace = _compose(tmp_path)
    assert namespace["ANGEE_PUBLIC_ORIGIN"] == origin
    assert origin not in namespace["CSRF_TRUSTED_ORIGINS"]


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
