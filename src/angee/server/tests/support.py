"""Launch fresh Python interpreters for Django server bootstrap contracts."""

import os
import subprocess
import sys
from pathlib import Path


def run_python(script: str) -> None:
    env = dict(os.environ)
    for name in ('DJANGO_SETTINGS_MODULE', 'DJANGO_COMPOSE_MODE', 'ANGEE_PROJECT_DIR'):
        env.pop(name, None)
    result = subprocess.run(
        [sys.executable, '-c', script], cwd=Path(__file__).resolve().parents[4],
        env=env, capture_output=True, text=True, check=False, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
