"""Bind compiler permission artifacts and read declared or installed REBAC policy."""

from __future__ import annotations

from dataclasses import dataclass, replace
from os import PathLike
from pathlib import Path

from django.apps import AppConfig, apps
from django.db import models
from rebac.backends import backend
from rebac.resources import model_resource_type
from rebac.schema import Definition, Schema, resolve_schema_path
from rebac.schema.parser import parse_zed


@dataclass(frozen=True, slots=True)
class _RebacSchemaBinding:
    source: Path | None
    declaration: str | PathLike[str] | None
    effective: str | PathLike[str] | None
    signature: tuple[Path, int, int, int, int, int] | None = None
    schema: Schema | None = None


SCHEMA_BINDING = "_angee_rebac_schema_binding"
"""The AppConfig attribute holding the authored and effective schema paths."""


def declared_schema_path(app_config: AppConfig) -> Path | None:
    """Retain the native authored declaration before binding generated output."""

    binding = app_config.__dict__.get(SCHEMA_BINDING)
    declaration = getattr(app_config, "rebac_schema", None)
    if not isinstance(binding, _RebacSchemaBinding) or declaration != binding.effective:
        binding = _RebacSchemaBinding(resolve_schema_path(app_config), declaration, declaration)
        app_config.__dict__[SCHEMA_BINDING] = binding
    return binding.source


def bind_rebac_schema(app_config: AppConfig, path: Path | None) -> None:
    """Bind generated input; ``None`` restores the original native declaration."""

    source = declared_schema_path(app_config)
    binding = app_config.__dict__[SCHEMA_BINDING]
    assert isinstance(binding, _RebacSchemaBinding)
    effective = path if path is not None else binding.declaration
    setattr(app_config, "rebac_schema", effective)
    app_config.__dict__[SCHEMA_BINDING] = _RebacSchemaBinding(source, binding.declaration, effective)


def merged_schema_relpath(package: str) -> Path:
    """Return the permission artifact address relative to compiler output."""

    return Path('permissions') / f'{package}.zed'


def effective_rebac_definition(model: type[models.Model], *, schema: Schema | None = None) -> Definition | None:
    """Read effective policy from an explicit schema or the synced, scope-pinned backend.

    Declaration checks supply the complete composed schema to avoid database
    access before sync. Request callers omit it to include stored overrides.
    """

    resource_type = model_resource_type(model)
    if resource_type is None:
        return None
    return (schema if schema is not None else backend().schema()).get_definition(resource_type)


def declared_rebac_schema(app_config: AppConfig) -> Schema | None:
    """The declaration this AppConfig binds (a host's composed file, else the authored one), parsed once.

    The parse is reused while its source identity is unchanged. State lives only
    on this AppConfig's binding. Native path discovery still observes missing files
    and declaration changes; nanosecond modification/change times and inode identity
    invalidate same-path rewrites and atomic replacement. Request policy reads
    ``effective_rebac_definition`` (the synced store with its overrides), never this
    startup snapshot.
    """

    declared_schema_path(app_config)
    binding = app_config.__dict__[SCHEMA_BINDING]
    assert isinstance(binding, _RebacSchemaBinding)
    schema_path = resolve_schema_path(app_config)
    if schema_path is None:
        if binding.signature is not None:
            app_config.__dict__[SCHEMA_BINDING] = replace(binding, signature=None, schema=None)
        return None
    status = schema_path.stat()
    signature = (
        schema_path, status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns,
    )
    if signature != binding.signature:
        binding = replace(
            binding, signature=signature, schema=parse_zed(schema_path.read_text(encoding="utf-8")),
        )
        app_config.__dict__[SCHEMA_BINDING] = binding
    return binding.schema


def composed_rebac_schema() -> Schema:
    """Collect installed declarations for checks that must run before database sync."""
    return Schema(definitions=[
        definition for config in apps.get_app_configs()
        if (schema := declared_rebac_schema(config)) is not None
        for definition in schema.definitions
    ])


def declared_rebac_definition(model: type[models.Model]) -> Definition | None:
    """Read one model declaration without consulting database-backed policy."""

    resource_type = model_resource_type(model)
    if not resource_type:
        return None
    try:
        config = apps.get_app_config(model._meta.app_label)
    except LookupError:
        return None
    schema = declared_rebac_schema(config)
    return schema.get_definition(resource_type) if schema is not None else None
