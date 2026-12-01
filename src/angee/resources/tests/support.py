"""Resource fixtures backed by native addon test distributions."""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from django.apps import AppConfig

from angee.base.testing.packages import make_addon
from angee.resources.entries import ResourceEntry


def addon(
    tmp_path: Path,
    *,
    name: str = "tests.resource_addon",
    label: str = "resource_addon",
    manifest: Mapping[str, tuple[Mapping[str, Any], ...]] | None = None,
) -> AppConfig:
    """Return a resource addon rooted at ``tmp_path``."""

    config = make_addon(name=name, label=label, path=tmp_path, resources=dict(manifest or {}))
    return config


def entry(
    tmp_path: Path,
    declaration: dict[str, Any],
    *,
    tier: str = "master",
    owner: AppConfig | None = None,
) -> ResourceEntry:
    """Return a resource entry for one declaration mapping."""

    return ResourceEntry.from_declaration(
        owner or addon(tmp_path),
        tier,
        declaration,
    )
