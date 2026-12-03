"""Import authored model classes whose addons have no isolated test host.

Native addon hosts already build their model classes during composition and
Django startup. This probe covers the remaining framework and example sources.
"""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest
from django_compose.components import installed_components

ROOT = Path(__file__).resolve().parents[1]
ADDON_PROVIDERS = installed_components("angee.addons").providers
MODEL_MODULES = sorted(
    [
        f"angee.{path.parent.name}.models"
        for path in (ROOT / "src" / "angee").glob("*/models.py")
        if not (
            f"angee.{path.parent.name}" in ADDON_PROVIDERS
            and (path.parent / "pytest.ini").is_file()
        )
    ]
    + [
        f"{path.parent.parent.name}.{path.parent.name}.models"
        for path in (ROOT / "examples" / "src").glob("*/*/models.py")
    ]
)


@pytest.mark.parametrize("module", MODEL_MODULES)
def test_addon_model_classes_build(module: str) -> None:
    try:
        importlib.import_module(module)
    except TypeError as error:
        pytest.fail(f"{module}: {error}")
    except RuntimeError as error:
        # An addon the host does not install declares concrete models Django cannot
        # place; its classes were built (bases linearized) before that refusal.
        if "INSTALLED_APPS" not in str(error):
            raise
