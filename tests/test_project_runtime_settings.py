"""The web addon's compiler-input setting is authored configuration only."""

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


def test_capability_fingerprinted_setting_cannot_come_from_the_environment(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Web declares ``ANGEE_UI`` a compiler input, so it is authored configuration only."""
    monkeypatch.setenv("YAMLCONF_ANGEE_UI", "shell")
    with pytest.raises(ImproperlyConfigured, match="Structural setting ANGEE_UI must not come from the environment"):
        configure(_namespace(project, INSTALLED_APPS=["angee.web"]))


