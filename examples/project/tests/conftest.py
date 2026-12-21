"""One composed project for the whole test run, built the way a deployment builds it."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def project(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the example project in a scratch directory and load it into this process."""

    root = tmp_path_factory.mktemp("host") / "project"
    shutil.copytree(PROJECT, root, ignore=shutil.ignore_patterns("runtime", "*.sqlite3", "__pycache__", "tests", "web"))
    for command in ("compose", "makemigrations", "provision"):
        subprocess.run([sys.executable, "manage.py", command], cwd=root, check=True, capture_output=True)

    import django

    sys.path.insert(0, str(root))
    os.environ["DJANGO_SETTINGS_MODULE"] = "settings"
    django.setup()
    return root
