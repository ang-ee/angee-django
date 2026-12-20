"""Compose installed permission declarations for source-model tests."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from django.apps import AppConfig, apps
from django_compose.artifacts import atomic_write
from rebac import RelationshipTuple, to_object_ref, to_subject_ref, write_relationships
from rebac.schema import resolve_schema_path


def merged_schema_relpath(package: str) -> Path:
    return Path("permissions") / f"{package}.zed"


def installed_field_owners(app_configs: Iterable[AppConfig]) -> dict[str, dict[str, str]]:
    """Use source composition's field ownership in installed-schema test callers."""

    # Pytest imports plugins before Django populates each worker's app registry.
    from django_compose.model_composition import ModelComposition
    from rebac.resources import model_resource_type

    composition = ModelComposition.discover(app_configs)
    owners = {}
    for source in composition.ordered_models:
        if resource_type := model_resource_type(source):
            columns = {field.name for field in composition.contributed_fields(source) if field.concrete}
            owners[resource_type] = {
                name: package for name, package in composition.contributed_field_origins(source) if name in columns
            }
    return owners


def emit_permissions(
    app_configs: Iterable[AppConfig],
    runtime: Path,
    *,
    sources: Mapping[Path, str] | None = None,
) -> Mapping[Path, str]:
    """Bind supplied compiler output or copy the schema paths selected by ReBAC."""

    configs = tuple(app_configs)
    if sources is None:
        sources = {
            merged_schema_relpath(config.name): source.read_text(encoding="utf-8")
            for config in configs
            if (source := resolve_schema_path(config)) is not None
        }
    for relative, content in sorted(sources.items()):
        atomic_write(runtime / relative, content.encode("utf-8"))
    for config in configs:
        relative = merged_schema_relpath(config.name)
        if relative in sources:
            vars(config)["rebac_schema"] = runtime / relative
    return sources


@pytest.fixture
def composed_permissions(restore_composed_permission_bindings: None, tmp_path: Path) -> None:
    """Bind a test-owned copy of the merged permission inputs, for a test that edits one on disk.

    The session already binds and synchronizes these inputs; a test that rewrites a
    bound ``.zed`` edits this copy instead of the session's, and synchronizes the
    edit itself.
    """

    emit_permissions(apps.get_app_configs(), tmp_path / "permissions")


def grant_test_relation(resource: Any, relation: str, user: Any) -> None:
    """Write one direct relationship tuple for ``user`` on ``resource``."""

    write_relationships(
        [
            RelationshipTuple(
                resource=to_object_ref(resource),
                relation=relation,
                subject=to_subject_ref(user),
            )
        ]
    )


def seat_cells(actor: Callable[[str], Any], *rows: tuple[Any, str, str, str]) -> list[tuple[Any, str, Any, bool]]:
    """Expand ``(resource, action, "allowed seats", "denied seats")`` rows into ``assert_decisions`` checks.

    Seats are space-separated names that ``actor`` resolves to subjects.
    """
    return [
        (actor(seat), action, resource, allowed)
        for resource, action, *seats in rows
        for names, allowed in zip(seats, (True, False), strict=True)
        for seat in names.split()
    ]


def bind_test_permissions(
    app_configs: Iterable[AppConfig], runtime_dir: Path, *, sources: Mapping[Path, str],
) -> None:
    """Run real emitted wiring against these native app-config test stand-ins."""

    emit_permissions(app_configs, runtime_dir, sources=sources)


def permission_addon(tmp_path: Path, name: str, filename: str, text: str) -> SimpleNamespace:
    """Write a zed file into a fresh addon dir and return an app-config stand-in."""

    directory = tmp_path / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / filename).write_text(text, encoding="utf-8")
    return SimpleNamespace(name=name, label=name, path=str(directory), models={})


def permissions_extension_addon(tmp_path: Path, text: str, name: str = "contrib") -> SimpleNamespace:
    return permission_addon(tmp_path, name, "permissions.extends.zed", text)


@pytest.fixture
def explicit_grants(db: None, settings: Any) -> None:
    """Exercise declared role checks even when an operator is a superuser."""
    del db
    settings.REBAC_SUPERUSER_BYPASS = False
