"""The rebac depth default follows the database backend unless a project sets it."""
from __future__ import annotations

from pathlib import Path

import pytest

from angee.base.conf import configure


@pytest.mark.parametrize(
    ("engine", "depth", "expected"), [(None, None, 8), ("postgresql", None, 16), ("postgresql", 4, 4)],
)
def test_rebac_depth_uses_explicit_settings_before_backend_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, engine: str | None, depth: int | None, expected: int,
) -> None:
    monkeypatch.setenv("DJANGO_COMPOSE_MODE", "write")
    monkeypatch.delenv("YAMLCONF_REBAC_DEPTH_LIMIT", raising=False)
    namespace = {
        "__file__": str(tmp_path / "settings.py"), "INSTALLED_APPS": ["angee.base"],
        "COMPOSE_OUTPUT_DIR": tmp_path / "runtime",
    }
    if engine is not None:
        namespace["DATABASES"] = {"default": {"ENGINE": f"django.db.backends.{engine}", "NAME": "test"}}
    if depth is not None:
        namespace["REBAC_DEPTH_LIMIT"] = depth
    configure(namespace)
    assert namespace["REBAC_DEPTH_LIMIT"] == expected
    assert isinstance(namespace["REBAC_DEPTH_LIMIT"], int)
