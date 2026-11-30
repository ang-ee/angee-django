"""Native editable metadata for isolated source-package test fixtures."""

from __future__ import annotations

import itertools
import json
import sys
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack
from importlib import metadata
from importlib.util import spec_from_file_location
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import tomlkit
from django.apps import AppConfig
from packaging.utils import canonicalize_name


def write_addon_distribution(
    package: Path,
    name: str,
    *,
    depends_on: tuple[str, ...] = (),
    label: str | None = None,
    capabilities: dict[str, Any] | None = None,
    metadata_root: Path | None = None,
) -> metadata.PathDistribution:
    """Write real package data and dist-info discoverable on the fixture source root."""

    entries = {entry.name: entry for entry in metadata.entry_points(group="angee.addons")}
    requirements = []
    for app in depends_on:
        if app in entries:
            provider = entries[app].dist
            if provider is None:
                raise ValueError(f"Addon entry point {app!r} has no owning distribution")
            requirements.append(provider.metadata["Name"])
    foreign = tuple(app for app in depends_on if app not in entries)
    distribution = canonicalize_name(name)
    project = {
        "name": distribution, "version": "0.0.0", "dependencies": requirements,
        "entry-points": {"angee.addons": {name: name}},
    }
    (package / "pyproject.toml").write_text(tomlkit.dumps({
        "project": project, "tool": {"angee": capabilities or {}},
    }), encoding="utf-8")
    source_root = metadata_root if metadata_root is not None else package.parents[len(name.split(".")) - 1]
    dist_info = source_root / f"{distribution.replace('-', '_')}-0.0.0.dist-info"
    dist_info.mkdir(exist_ok=True)
    (dist_info / "METADATA").write_text(
        f"Metadata-Version: 2.4\nName: {distribution}\nVersion: 0.0.0\n"
        + "".join(f"Requires-Dist: {requirement}\n" for requirement in requirements), encoding="utf-8",
    )
    (dist_info / "entry_points.txt").write_text(f"[angee.addons]\n{name} = {name}\n", encoding="utf-8")
    (dist_info / "direct_url.json").write_text(json.dumps({
        "url": package.as_uri(), "dir_info": {"editable": True},
    }), encoding="utf-8")
    if foreign or label is not None:
        (package / "apps.py").write_text(
            "from django.apps import AppConfig\n"
            "class FixtureConfig(AppConfig):\n"
            f"    name = {name!r}\n    requires_apps = {foreign!r}\n"
            + (f"    label = {label!r}\n" if label is not None else ""), encoding="utf-8",
        )
    return metadata.PathDistribution(dist_info)


_TEST_ADDON_SEQ = itertools.count()
_TEST_ADDON_CONTEXTS = ExitStack()


@pytest.fixture(autouse=True)
def addon_fixture_resources(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Release fake addons before restoring their callers' module monkeypatches."""

    del monkeypatch
    with _TEST_ADDON_CONTEXTS:
        yield


def make_addon(
    *,
    schemas: dict[str, Any] | None = None,
    depends_on: tuple[str, ...] = (),
    name: str | None = None,
    label: str | None = None,
    path: Path | None = None,
    web: dict[str, Any] | None = None,
    resources: dict[str, Any] | None = None,
) -> AppConfig:
    """Create a package-backed config and native editable distribution metadata.

    Resource convenience inputs use canonical ledger paths; authored TOML carries
    resources-relative paths. Dependencies on known addon apps become native
    Requires-Dist edges; foreign app declarations remain ``requires_apps``.
    Tests outside this directory import ``addon_fixture_resources`` to scope the
    temporary packages and metadata alongside their module monkeypatches.
    """

    name = name or f"tests._addon_{next(_TEST_ADDON_SEQ)}"
    path = path or Path(_TEST_ADDON_CONTEXTS.enter_context(tempfile.TemporaryDirectory()))
    path.mkdir(parents=True, exist_ok=True)
    (path / "__init__.py").touch()
    monkeypatch = _TEST_ADDON_CONTEXTS.enter_context(pytest.MonkeyPatch.context())
    module = ModuleType(name)
    module.__file__ = str(path / "__init__.py")
    module.__path__ = [str(path)]
    module.__spec__ = spec_from_file_location(name, module.__file__, submodule_search_locations=[str(path)])
    monkeypatch.setitem(sys.modules, name, module)
    tool: dict[str, Any] = {}
    if schemas is not None:
        schema_module = ModuleType(f"{name}.schema")
        vars(schema_module)["schemas"] = schemas
        monkeypatch.setitem(sys.modules, f"{name}.schema", schema_module)
        tool["graphql"] = {"schema": "schema.schemas"}
    if resources is not None:

        def authored_source(value: Any) -> Any:
            if isinstance(value, str):
                addon, separator, source = value.partition(":")
                if "://" in value:
                    return value
                if separator:
                    return f"{addon}:{source.removeprefix('resources/')}"
                return value.removeprefix("resources/")
            if isinstance(value, dict):
                return {
                    key: authored_source(item) if key in {"path", "depends_on"} else item for key, item in value.items()
                }
            if isinstance(value, tuple | list):
                return [authored_source(item) for item in value]
            return value

        tool["resources"] = {
            key: value if key == "retired_models" else authored_source(value) for key, value in resources.items()
        }
    write_addon_distribution(path, name, depends_on=depends_on, label=label, capabilities=tool, metadata_root=path)
    monkeypatch.syspath_prepend(str(path))
    if web is not None:
        web_root = path / "web"
        web_root.mkdir(exist_ok=True)
        package: dict[str, Any] = {}
        if "package" in web:
            package["name"] = web["package"]
        if "codegen" in web:
            package["angee"] = {"codegen": web["codegen"]}
        (web_root / "package.json").write_text(json.dumps(package), encoding="utf-8")
    # Foreign app edges belong to the selected native class, so rediscovery by
    # dependency traversal sees the same declarations as the returned root.
    monkeypatch.delitem(sys.modules, f"{name}.apps", raising=False)
    _TEST_ADDON_CONTEXTS.callback(sys.modules.pop, f"{name}.apps", None)
    config = AppConfig.create(name)
    return config


def write_addon_package(config: AppConfig, **capabilities: Any) -> None:
    """Replace the fixture's capability tables in the native package document."""

    path = Path(config.path) / "pyproject.toml"
    document = tomlkit.parse(path.read_text())
    document["tool"] = {"angee": capabilities}
    path.write_text(tomlkit.dumps(document), encoding="utf-8")
