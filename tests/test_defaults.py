"""The server adds a public origin to CSRF trusted origins only when it is valid."""
from __future__ import annotations

from pathlib import Path

import pytest

from angee.base.conf import configure


@pytest.mark.parametrize(
    ("origin", "debug", "trusted"),
    [
        ("https://app.example.test/", False, ["https://app.example.test"]),
        ("https://authored.example.test/", False, []),
        ("http://localhost:5173", True, ["http://localhost:5173"]),
        ("http://localhost:5173", False, []),
    ],
)
def test_server_adds_only_a_valid_public_origin_to_authored_csrf_origins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: str, debug: bool, trusted: list[str],
) -> None:
    monkeypatch.setenv("DJANGO_COMPOSE_MODE", "write")
    monkeypatch.setenv("ANGEE_PUBLIC_ORIGIN", origin)
    namespace = {
        "__file__": str(tmp_path / "settings.py"), "INSTALLED_APPS": ["angee.server"],
        "COMPOSE_OUTPUT_DIR": tmp_path / "runtime", "DEBUG": debug,
        "CSRF_TRUSTED_ORIGINS": ["https://authored.example.test"],
    }

    configure(namespace)

    assert namespace["ANGEE_PUBLIC_ORIGIN"] == origin
    assert namespace["CSRF_TRUSTED_ORIGINS"] == ["https://authored.example.test", *trusted]
