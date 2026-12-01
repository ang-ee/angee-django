"""The MCP deployment check on a fresh composed project database."""

import os
import subprocess
import sys
from pathlib import Path

from tests.composed_host import COMPOSED_TEST_TIMEOUT


def test_resource_tool_check_passes_on_a_fresh_database(tmp_path: Path) -> None:
    """Django's check passes on a composed host whose empty database holds no synced policy."""

    root = Path(__file__).resolve().parents[1]
    environment = os.environ.copy()
    environment.pop("DJANGO_SETTINGS_MODULE", None)
    environment.pop("DATABASE_URL", None)
    result = subprocess.run(
        [
            sys.executable,
            str(root / "tests/composed_host.py"),
            "--runtime-dir",
            str(tmp_path / "runtime"),
            "--app",
            "angee.mcp",
            "--app",
            "angee.parties",
            "--no-examples",
            "--action",
            "state",
            "--output",
            str(tmp_path / "state.py"),
        ],
        cwd=root,
        env=environment,
        capture_output=True,
        text=True,
        timeout=COMPOSED_TEST_TIMEOUT,
        check=False,
    )

    assert result.returncode == 0, f"check failed on a fresh database:\n{result.stdout}\n{result.stderr}"
    assert "angee.mcp.E001" not in result.stdout + result.stderr
