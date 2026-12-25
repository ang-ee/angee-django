"""Authored settings and deployment overlays retain native compiler ownership."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from django.core.exceptions import ImproperlyConfigured

from angee.base.conf import configure


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("DJANGO_COMPOSE_MODE", "write")
    monkeypatch.setenv("ANGEE_PROJECT_DIR", str(tmp_path))
    monkeypatch.delenv("YAMLCONF_CONFFILE", raising=False)
    return tmp_path


def _namespace(project: Path, **values: Any) -> dict[str, Any]:
    return {
        "__name__": "project_settings",
        "__file__": str(project / "settings.py"),
        "SECRET_KEY": "runtime-settings-test",
        "INSTALLED_APPS": [],
        "COMPOSE_OUTPUT_DIR": project / "runtime",
        "COMPOSE_OUTPUT_MODULE": "generated_runtime",
        **values,
    }


def test_environment_cannot_replace_authored_compiler_structure(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Native protected-input validation replaces the retired environment override."""
    declarations = {"COMPOSE_OUTPUT_DIR": project / "runtime", "COMPOSE_OUTPUT_MODULE": "generated_runtime"}
    monkeypatch.setenv("YAMLCONF_COMPOSE_OUTPUT_DIR", str(project / "overridden"))
    namespace = _namespace(project, **declarations)
    with pytest.raises(ImproperlyConfigured, match="environment"):
        configure(namespace)
    assert declarations == {"COMPOSE_OUTPUT_DIR": project / "runtime", "COMPOSE_OUTPUT_MODULE": "generated_runtime"}


def test_nested_environment_override_does_not_mutate_python_declarations(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    options = {"cache": {"ttl": 10, "enabled": True}}
    monkeypatch.setenv("YAMLCONF_OPTIONS.cache.ttl", "20")
    namespace = _namespace(project, OPTIONS=options)
    configure(namespace)
    assert namespace["OPTIONS"] == {"cache": {"ttl": "20", "enabled": True}}
    assert options == {"cache": {"ttl": 10, "enabled": True}}


def test_host_declared_settings_file_layers_between_project_yaml_and_explicit_final(
    project: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The layer a host's settings module declares loads after its YAML, relative to the deployment directory."""

    source = tmp_path_factory.mktemp("source")
    (project / "settings.yaml").write_text(
        "SECRET_KEY: project-secret\nDEFAULT_FROM_EMAIL: project@example.com\nSESSION_COOKIE_NAME: project\n"
    )
    (project / "deploy").mkdir()
    (project / "deploy" / "product.yaml").write_text(
        "DEFAULT_FROM_EMAIL: product@example.com\nSESSION_COOKIE_NAME: product\n"
    )
    namespace = {**_namespace(project), "__file__": str(source / "settings.py")}
    del namespace["SECRET_KEY"]
    configure(namespace, settings_file="deploy/product.yaml")
    assert namespace["SECRET_KEY"] == "project-secret"
    assert (namespace["DEFAULT_FROM_EMAIL"], namespace["SESSION_COOKIE_NAME"]) == ("product@example.com", "product")
    assert namespace["_YAMLCONF_ATTRIBUTES"]["DEFAULT_FROM_EMAIL"]["source"] == str(project / "deploy" / "product.yaml")

    # An explicit YAMLCONF_CONFFILE stays the final layer.
    final = project / "local.yaml"
    final.write_text("SESSION_COOKIE_NAME: final\n")
    monkeypatch.setenv("YAMLCONF_CONFFILE", str(final))
    namespace = {**_namespace(project), "__file__": str(source / "settings.py")}
    del namespace["SECRET_KEY"]
    configure(namespace, settings_file="deploy/product.yaml")
    assert (namespace["DEFAULT_FROM_EMAIL"], namespace["SESSION_COOKIE_NAME"]) == ("product@example.com", "final")


def test_a_declared_settings_file_that_is_missing_is_refused(project: Path) -> None:
    """A typo or an uncut slot never runs an entrypoint without the settings its host declares."""

    (project / "settings.yaml").write_text("SECRET_KEY: project-secret\n")
    with pytest.raises(ImproperlyConfigured, match="declares settings_file 'deploy/missing.yaml'"):
        configure(_namespace(project), settings_file="deploy/missing.yaml")


def test_native_yaml_errors_propagate_before_composition(project: Path) -> None:
    (project / "settings.yaml").write_text('COMPOSE_OUTPUT_DIR: "{BASE_DR}/runtime"\n')
    with pytest.raises(ImproperlyConfigured, match="Undefined attribute"):
        configure(_namespace(project))


def test_ancestor_yaml_never_replaces_explicit_project_inputs(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    nested = project / "nested"
    nested.mkdir()
    (project / "settings.yaml").write_text("SECRET_KEY: ancestor-secret\n")
    (nested / "settings.yaml").write_text("SECRET_KEY: nested-secret\n")
    monkeypatch.setenv("ANGEE_PROJECT_DIR", str(nested))
    namespace = _namespace(nested)
    configure(namespace)
    assert namespace["SECRET_KEY"] == "nested-secret"
    assert Path(namespace["BASE_DIR"]) == nested


def test_source_and_deployment_overlays_preserve_native_source_dir(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = project / "artifact"
    deployment = project / "deployment"
    source.mkdir()
    deployment.mkdir()
    (source / "settings.yaml").write_text(
        "CUSTOM_CONFIG: {path: '{SOURCE_DIR}/assets', value: authored}\nSECRET_KEY: placeholder\n",
    )
    (deployment / "settings.yaml").write_text(
        "SECRET_KEY: deployment-secret\n'CUSTOM_CONFIG:append': {value: deployed}\n"
    )
    monkeypatch.setenv("ANGEE_PROJECT_DIR", str(deployment))
    namespace = _namespace(source)
    configure(namespace)
    assert namespace["SECRET_KEY"] == "deployment-secret"
    assert Path(namespace["BASE_DIR"]) == deployment
    assert namespace["CUSTOM_CONFIG"] == {"path": str(source / "assets"), "value": "deployed"}
    assert not {"SOURCE_DIR", "TOP_DIR", "CPU_COUNT"} & namespace.keys()


def test_live_yaml_applies_once_without_reading_runtime_snapshots(project: Path) -> None:
    (project / "settings.yaml").write_text("'CUSTOM_LIST:append': [live]\n")
    runtime = project / "runtime"
    runtime.mkdir()
    (runtime / "settings.yaml").write_text("'CUSTOM_LIST:append': [stale-snapshot]\n")
    namespace = _namespace(project, CUSTOM_LIST=["base"])
    configure(namespace)
    assert namespace["CUSTOM_LIST"] == ["base", "live"]


def test_data_directory_belongs_to_base_defaults(project: Path) -> None:
    namespace = _namespace(project, INSTALLED_APPS=["angee.base"])
    configure(namespace)
    assert namespace["ANGEE_DATA_DIR"] == project / ".angee/data"
    assert namespace["DATABASES"]["default"]["NAME"] == project / ".angee/data/db.sqlite3"
    assert namespace["STATIC_ROOT"] == project / ".angee/data/static"
    assert namespace["MEDIA_ROOT"] == project / ".angee/data/media"
