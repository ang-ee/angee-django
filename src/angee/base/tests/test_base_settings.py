"""Angee deployment policy around the separately owned compiler configure seam."""
from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import django_yamlconf
import environ
import pytest
from django.core.exceptions import ImproperlyConfigured
from django_compose import conf as compose_conf
from django_compose.autoreload import inputs

from angee.base.conf import configure

_DEPLOYMENT_VARIABLES = {"DATABASE_URL", "CACHE_URL", "CELERY_BROKER_URL"}


@pytest.fixture(autouse=True)
def deployment_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Each test starts without deployment inputs, and what a ``.env`` file loads is undone after it."""

    saved = dict(os.environ)
    for name in list(os.environ):
        if name.startswith(("ANGEE_", "YAMLCONF_", "DJANGO_COMPOSE_")) or name in _DEPLOYMENT_VARIABLES:
            monkeypatch.delenv(name)
    monkeypatch.setattr(inputs, "files", set())
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def seam(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the compiler boundary is substituted; yamlconf and environ run. Compose is tested in its own repo."""

    monkeypatch.setattr(compose_conf, "configure", lambda namespace: None)


def _settings(directory: Path, **values: Any) -> dict[str, Any]:
    return {"__name__": "settings", "__file__": str(directory / "settings.py"), **values}


def test_overlays_preserve_native_append_and_python_declarations(tmp_path: Path, seam: None) -> None:
    source, project = tmp_path / "source", tmp_path / "project"
    source.mkdir()
    project.mkdir()
    (source / "settings.yaml").write_text("VALUES:append: [source]\n")
    (project / "settings.yaml").write_text("VALUES:append: [project]\n")
    final = tmp_path / "final.yaml"
    final.write_text("VALUES:append: [final]\n")
    os.environ.update(ANGEE_PROJECT_DIR=str(project), YAMLCONF_CONFFILE=str(final))
    authored = {"nested": {"value": "original"}}
    namespace = _settings(
        source, VALUES=["python"], AUTHORED=authored, COMPOSE_WATCH_PATHS=(tmp_path / "authored-watch",),
    )
    configure(namespace)
    assert namespace["VALUES"] == ["python", "source", "project", "final"]
    assert authored == {"nested": {"value": "original"}}
    assert inputs.files == {source / "settings.yaml", project / "settings.yaml", final, project / ".env"}
    assert namespace["COMPOSE_WATCH_PATHS"] == (tmp_path / "authored-watch",)


def test_dotenv_urls_pool_cache_and_broker_under_the_process_environment(tmp_path: Path, seam: None) -> None:
    (tmp_path / ".env").write_text(
        "DATABASE_URL=postgres://user:pass@localhost:5432/example\nANGEE_DB_POOL=true\nANGEE_DB_POOL_MAX_SIZE=3\n"
        "CACHE_URL=locmemcache://policy\nCELERY_BROKER_URL=redis://localhost:6379/4\n"
    )
    namespace = _settings(tmp_path)
    configure(namespace)
    database = namespace["DATABASES"]["default"]
    assert database["ENGINE"] == "django.db.backends.postgresql"
    assert database["OPTIONS"]["options"] == "-c jit=off"
    assert database["OPTIONS"]["pool"] == {"min_size": 0, "max_size": 3, "timeout": 5.0}
    assert namespace["CACHES"]["default"]["BACKEND"] == "django.core.cache.backends.locmem.LocMemCache"
    assert namespace["CELERY_BROKER_URL"] == "redis://localhost:6379/4"
    os.environ["CELERY_BROKER_URL"] = "redis://localhost:6379/9"
    namespace = _settings(tmp_path)
    configure(namespace)
    assert namespace["CELERY_BROKER_URL"] == "redis://localhost:6379/9"


def test_operator_database_secret_supplies_the_host_url(tmp_path: Path, seam: None) -> None:
    (tmp_path / ".env").write_text(
        'ANGEE_SECRET_DJANGO_DATABASE="postgres://user:pass@127.0.0.1:5433/example"\n'
        'ANGEE_SECRET_SECRET_KEY="operator-test-key"\n'
    )
    namespace = _settings(tmp_path)
    configure(namespace)
    database = namespace["DATABASES"]["default"]
    assert (database["HOST"], database["PORT"], database["NAME"]) == ("127.0.0.1", 5433, "example")
    assert namespace["SECRET_KEY"] == "operator-test-key"
    os.environ.update(DATABASE_URL="sqlite:///override.sqlite3", YAMLCONF_SECRET_KEY="process-test-key")
    namespace = _settings(tmp_path)
    configure(namespace)
    assert namespace["DATABASES"]["default"]["NAME"] == "override.sqlite3"
    assert namespace["SECRET_KEY"] == "process-test-key"


@pytest.mark.parametrize(("database_url", "options"), [
    ("postgres://user:pass@localhost:5432/example", "-c jit=off"),
    # PostgreSQL applies the last setting it is given, so a URL's own jit wins.
    ("postgres://user:pass@localhost:5432/example?options=-c%20jit%3Don", "-c jit=off -c jit=on"),
    ("postgis://user:pass@localhost:5432/example", "-c jit=off"),
    ("sqlite:///example.sqlite3", None),
])
def test_postgresql_sessions_run_without_jit_unless_the_url_sets_it(
    tmp_path: Path, seam: None, database_url: str, options: str | None,
) -> None:
    os.environ["DATABASE_URL"] = database_url
    namespace = _settings(tmp_path)
    configure(namespace)
    assert namespace["DATABASES"]["default"].get("OPTIONS", {}).get("options") == options


def test_explicit_databases_and_caches_win_over_urls(tmp_path: Path, seam: None) -> None:
    os.environ.update(DATABASE_URL="sqlite:///ignored.sqlite3", CACHE_URL="locmemcache://ignored")
    databases = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
    caches = {"default": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}}
    namespace = _settings(tmp_path, DATABASES=databases, CACHES=caches)
    configure(namespace)
    assert namespace["DATABASES"] == databases
    assert namespace["CACHES"] == caches


def test_failed_yaml_reports_all_candidates_before_reading_including_dotenv_override(
    tmp_path: Path, seam: None,
) -> None:
    source, project = tmp_path / "source", tmp_path / "project"
    source.mkdir()
    project.mkdir()
    os.environ["ANGEE_PROJECT_DIR"] = str(project)
    final = tmp_path / "absent-final.yaml"
    (project / ".env").write_text(f"YAMLCONF_CONFFILE={final}\n")
    (source / "settings.yaml").write_text("INSTALLED_APPS: [unterminated\n")
    namespace = _settings(source)
    original_read, original_env_read = django_yamlconf.load_conffile, environ.Env.read_env

    def read_env(*args: object, **kwargs: object) -> object:
        assert inputs.files == {source / "settings.yaml", project / "settings.yaml", project / ".env"}
        return original_env_read(*args, **kwargs)

    def read(*args: object, **kwargs: object) -> object:
        assert inputs.files == {source / "settings.yaml", project / "settings.yaml", project / ".env", final}
        return original_read(*args, **kwargs)

    with (
        patch.object(environ.Env, "read_env", side_effect=read_env),
        patch.object(django_yamlconf, "load_conffile", read),
        pytest.raises(ImproperlyConfigured),
    ):
        configure(namespace)
    assert inputs.files == {source / "settings.yaml", project / "settings.yaml", project / ".env", final}
    assert not (project / "settings.yaml").exists() and not final.exists()
    assert "COMPOSE_WATCH_PATHS" not in namespace


def test_native_yamlconf_handoff_retains_transitive_environment_evidence(tmp_path: Path) -> None:
    (tmp_path / "settings.yaml").write_text(
        "INSTALLED_APPS: []\nCUSTOM_INPUT:\n  nested: ['{TASK_INPUT}']\nCOMPOSE_FINGERPRINT_SETTINGS: [CUSTOM_INPUT]\n"
    )
    os.environ["YAMLCONF_TASK_INPUT"] = "environment"
    namespace = _settings(tmp_path, COMPOSE_OUTPUT_DIR=tmp_path / "runtime", COMPOSE_OUTPUT_MODULE="runtime")
    with pytest.raises(ImproperlyConfigured) as error:
        configure(namespace)
    assert all(part in str(error.value) for part in ("CUSTOM_INPUT", "TASK_INPUT", "environment"))
    record = namespace["_YAMLCONF_ATTRIBUTES"]["CUSTOM_INPUT"]
    assert record["value"] == {"nested": ["{TASK_INPUT}"]}
    assert record["evalue"] == {"nested": ["environment"]}
