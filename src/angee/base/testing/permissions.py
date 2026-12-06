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

from angee.base.permissions import bind_rebac_schema, declared_schema_path, merged_schema_relpath


def installed_field_owners(app_configs: Iterable[AppConfig]) -> dict[str, dict[str, str]]:
    """Use source composition's field ownership in installed-schema test callers."""

    # Pytest imports plugins before Django populates each worker's app registry.
    from django_compose.model_composition import ModelComposition

    from angee.base.build import field_gate_owners

    return field_gate_owners(ModelComposition.discover(app_configs))


def emit_permissions(
    app_configs: Iterable[AppConfig],
    runtime: Path,
    *,
    sources: Mapping[Path, str] | None = None,
) -> Mapping[Path, str]:
    """Bind merged inputs under ``runtime`` through the native AppConfig schema seam.

    ``sources`` defaults to the installed addons' merged permission fragments, the
    inputs the compiler emits for a composed host; the bound sources are returned.
    """

    configs = tuple(app_configs)
    if sources is None:
        # Permission compilation reads Django models; callers run after setup.
        from angee.base.build import extension_source_map

        sources = extension_source_map(configs, field_owners=installed_field_owners(configs))
    for relative, content in sorted(sources.items()):
        atomic_write(runtime / relative, content.encode("utf-8"))
    for config in configs:
        relative = merged_schema_relpath(config.name)
        path = runtime / relative if relative in sources else declared_schema_path(config)
        bind_rebac_schema(config, path)
    return sources


@pytest.fixture
def composed_permissions(restore_composed_permission_bindings: None, tmp_path: Path) -> None:
    """Bind a test-owned copy of the merged permission inputs, for a test that edits one on disk.

    The session already binds and synchronizes these inputs; a test that rewrites a
    bound ``.zed`` edits this copy instead of the session's, and synchronizes the
    edit itself.
    """

    configs = tuple(apps.get_app_configs())
    sources = {
        merged_schema_relpath(config.name): source.read_text(encoding="utf-8")
        for config in configs
        if (source := resolve_schema_path(config)) is not None
    }
    emit_permissions(configs, tmp_path / "permissions", sources=sources)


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

    from unittest.mock import patch

    configs = tuple(app_configs)
    by_label = {config.label: config for config in configs}
    with patch.object(apps, "get_app_config", side_effect=by_label.__getitem__):
        emit_permissions(configs, runtime_dir, sources=sources)


def permission_addon(tmp_path: Path, name: str, filename: str, text: str) -> SimpleNamespace:
    """Write a zed file into a fresh addon dir and return an app-config stand-in."""

    directory = tmp_path / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / filename).write_text(text, encoding="utf-8")
    return SimpleNamespace(name=name, label=name, path=str(directory))


def permissions_extension_addon(tmp_path: Path, text: str, name: str = "contrib") -> SimpleNamespace:
    return permission_addon(tmp_path, name, "permissions.extends.zed", text)


def installed_permission_addons(tmp_path: Path, app_configs: Iterable[AppConfig]) -> list[SimpleNamespace]:
    """Copy the host's effective schemas as test-owned base declarations."""

    declarations = []
    for config in app_configs:
        if (path := resolve_schema_path(config)) is None:
            continue
        addon = permission_addon(tmp_path, config.label, "permissions.zed", path.read_text(encoding="utf-8"))
        addon.name = config.name
        declarations.append(addon)
    return declarations


@pytest.fixture
def explicit_grants(db: None, settings: Any) -> None:
    """Exercise declared role checks even when an operator is a superuser."""
    del db
    settings.REBAC_SUPERUSER_BYPASS = False
