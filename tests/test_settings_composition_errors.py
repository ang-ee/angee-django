"""Loading the money addon's app config leaves Django settings unconfigured."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_money_config_discovery_does_not_configure_settings(tmp_path: Path) -> None:
    environment = {name: value for name, value in os.environ.items()
                   if not name.startswith(("ANGEE_", "YAMLCONF_", "DJANGO_"))}
    environment["PYTHONPATH"] = os.pathsep.join(filter(None, (
        str(Path(__file__).resolve().parents[1] / "src"), os.environ.get("PYTHONPATH"),
    )))
    result = subprocess.run(
        [sys.executable, "-c", "from django.apps import AppConfig; from django.conf import settings; "
         "assert not settings.configured; AppConfig.create('angee.money'); assert not settings.configured"],
        cwd=tmp_path, env=environment, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr


