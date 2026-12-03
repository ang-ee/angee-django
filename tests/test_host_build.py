"""Authored project templates use the native launcher before output exists."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

from angee.base.testing.host import render_project_entrypoint

ROOT = Path(__file__).resolve().parents[1]


def test_project_entrypoints_dispatch_to_native_owners() -> None:
    """The authored host delegates configuration and dispatch without a build wrapper."""

    launcher = ast.parse(render_project_entrypoint(ROOT, "manage.py", project_name="host-probe"))
    settings = ast.parse(render_project_entrypoint(ROOT, "settings.py"))
    assert any(isinstance(node, ast.ImportFrom) and node.module == "angee.server.management"
               and [alias.name for alias in node.names] == ["execute"] for node in ast.walk(launcher))
    assert any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "execute"
               for node in ast.walk(launcher))
    assert any(isinstance(node, ast.ImportFrom) and node.module == "angee.base.conf"
               and [alias.name for alias in node.names] == ["configure"] for node in ast.walk(settings))
    assert any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "configure"
               for node in ast.walk(settings))


def test_first_compose_help_does_not_load_generated_settings(tmp_path: Path) -> None:
    """The actual project launcher can explain compose without importing settings."""

    launcher = tmp_path / "manage.py"
    launcher.write_text(render_project_entrypoint(ROOT, "manage.py", project_name="host-probe"))
    environment = {**os.environ, "DJANGO_SETTINGS_MODULE": "missing_generated_runtime.settings"}
    environment.pop("DJANGO_COMPOSE_MODE", None)
    result = subprocess.run(
        [sys.executable, str(launcher), "compose", "--help"], cwd=tmp_path, env=environment,
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "--check" in result.stdout
    assert "--if-stale" in result.stdout
