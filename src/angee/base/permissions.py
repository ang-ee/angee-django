"""Angee declarations and row permission adapters for REBAC."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from os import PathLike
from pathlib import Path
from typing import Any, NamedTuple, overload

from django.apps import AppConfig, apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models, router
from django.db.models.query import EmptyQuerySet
from rebac import (
    PermissionDenied,
    SubjectRef,
    check_new,
    current_actor,
    current_evaluator,
    evaluator_scope,
    proposed_forward_relationships,
    to_subject_ref,
    user_subject_type,
)
from rebac.backends import backend
from rebac.managers import RebacQuerySet
from rebac.relation_loading import relation_actor
from rebac.resources import model_resource_type, row_alias
from rebac.schema import Definition, FieldBinding, Schema, parse_zed, relation_dependencies, resolve_schema_path


class RecordGrant(NamedTuple):
    """A share permission and its optional source-language gettext_noop label."""

    permission: str
    label: str | None = None


def declared_grants(model: type[models.Model]) -> dict[str, RecordGrant]:
    """Normalize and validate the share surface declared directly on the model."""
    declaration = vars(model).get("rebac_grantable", {})
    name = f"{model._meta.label}.rebac_grantable"
    if not isinstance(declaration, Mapping):
        raise ImproperlyConfigured(f"{name} must be a mapping.")
    grants = {}
    for relation, value in declaration.items():
        if not isinstance(relation, str) or not relation:
            raise ImproperlyConfigured(f"{name} requires non-empty relation names.")
        permission, label = value if isinstance(value, tuple) and len(value) == 2 else (value, None)
        if not isinstance(permission, str) or not permission:
            raise ImproperlyConfigured(f"{name}[{relation!r}] must name a permission.")
        if label is not None and (type(label) is not str or not label):
            raise ImproperlyConfigured(f"{name}[{relation!r}] requires a non-empty gettext_noop label.")
        grants[relation] = RecordGrant(permission, label)
    return grants


@contextmanager
def ensure_evaluator_scope() -> Iterator[None]:
    """Reuse the caller's REBAC evaluator or open one for this unit of work."""
    if current_evaluator() is None:
        with evaluator_scope():
            yield
    else:
        yield


_AMBIENT = object()


def require_rebac_queryset[M: models.Model](model: type[M], *, actor: Any = _AMBIENT) -> RebacQuerySet[M]:
    """Keep the model's default filters. An explicit None produces an empty scope."""
    rows = model._default_manager.get_queryset()
    if not isinstance(rows, RebacQuerySet):
        raise ImproperlyConfigured(f"{model._meta.label} requires a RebacQuerySet default manager.")
    if actor is _AMBIENT:
        return rows
    return rows.none() if actor is None else rows.with_actor(actor)


@overload
def reader_queryset[Q: RebacQuerySet[Any]](source: Q, actor: Any) -> Q: ...


@overload
def reader_queryset[M: models.Model](source: type[M], actor: Any) -> RebacQuerySet[M]: ...


def reader_queryset(source: type[models.Model] | RebacQuerySet[Any], actor: Any) -> RebacQuerySet[Any]:
    """Read with the supplied actor, or with the ambient actor or system scope."""
    rows = source if isinstance(source, RebacQuerySet) else require_rebac_queryset(source)
    if actor is not None:
        rows = rows.with_actor(actor)
    return rows.with_action("read")


def relation_read_queryset[M: models.Model](
    model: type[M] | RebacQuerySet[M], source: models.QuerySet[Any],
) -> RebacQuerySet[M]:
    """Read related rows with the source's reader and preserve an empty source."""
    if isinstance(source, EmptyQuerySet):
        rows = model if isinstance(model, RebacQuerySet) else require_rebac_queryset(model)
        return rows.none()
    return reader_queryset(model, relation_actor(source))


def scoped_relation_read[M: models.Model](
    model: type[M] | RebacQuerySet[M], source: models.QuerySet[Any],
) -> RebacQuerySet[M]:
    """Apply related-row permissions before embedding the result in a subquery."""
    rows = relation_read_queryset(model, source)
    return rows if isinstance(source, EmptyQuerySet) else rows.scoped()


@dataclass(slots=True)
class _SchemaBinding:
    authored_path: Path | None
    authored: str | PathLike[str] | None
    effective: str | PathLike[str] | None
    stamp: tuple[Path, int, int, int, int, int] | None = None
    schema: Schema | None = None

    def load(self, path: Path | None) -> Schema | None:
        if path is None:
            self.stamp = None
            self.schema = None
            return None
        stat = path.stat()
        stamp = path, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
        if stamp != self.stamp:
            self.schema = parse_zed(path.read_text(encoding="utf-8"))
            self.stamp = stamp
        return self.schema


SCHEMA_BINDING = "_angee_rebac_schema_binding"
"""AppConfig attribute that retains and caches the authored schema binding."""


def _schema_binding(config: AppConfig) -> _SchemaBinding:
    native = getattr(config, "rebac_schema", None)
    binding = vars(config).get(SCHEMA_BINDING)
    if not isinstance(binding, _SchemaBinding) or binding.effective != native:
        binding = _SchemaBinding(resolve_schema_path(config), native, native)
        setattr(config, SCHEMA_BINDING, binding)
    return binding


def declared_schema_path(app_config: AppConfig) -> Path | None:
    """Return the original source path, including after the compiler output is bound."""
    binding = _schema_binding(app_config)
    if binding.effective == binding.authored:
        binding.authored_path = resolve_schema_path(app_config)
    return binding.authored_path


def bind_rebac_schema(app_config: AppConfig, path: Path | None) -> None:
    """Point native schema discovery at a composed file or restore the authored source."""
    declared_schema_path(app_config)
    binding = _schema_binding(app_config)
    binding.effective = binding.authored if path is None else path
    setattr(app_config, "rebac_schema", binding.effective)


def merged_schema_relpath(package: str) -> Path:
    """Return a composed schema's path relative to the artifact root."""
    return Path("permissions") / f"{package}.zed"


def declared_rebac_schema(app_config: AppConfig) -> Schema | None:
    """Read this app's effective file without consulting runtime policy."""
    return _schema_binding(app_config).load(resolve_schema_path(app_config))


def composed_rebac_schema() -> Schema:
    """Collect installed declarations for startup checks before policy sync."""
    schemas = [
        schema for config in apps.get_app_configs()
        if (schema := declared_rebac_schema(config)) is not None
    ]
    return Schema(
        definitions=[definition for schema in schemas for definition in schema.definitions],
        caveats=[caveat for schema in schemas for caveat in schema.caveats],
    )


def declared_rebac_definition(model: type[models.Model]) -> Definition | None:
    """Find a model's definition in its app's bound declaration."""
    resource_type = model_resource_type(model)
    if resource_type is None:
        return None
    try:
        config = apps.get_app_config(model._meta.app_label)
    except LookupError:
        return None
    schema = declared_rebac_schema(config)
    return None if schema is None else schema.get_definition(resource_type)


def effective_rebac_definition(model: type[models.Model], *, schema: Schema | None = None) -> Definition | None:
    """Find a runtime definition, or use the supplied schema for startup checks."""
    resource_type = model_resource_type(model)
    if resource_type is None:
        return None
    return (backend().schema() if schema is None else schema).get_definition(resource_type)


def field_backed_target_types(definition: Definition | None, path: str) -> frozenset[str]:
    """Collect declared subject types reached by the specified field path."""
    if definition is None:
        return frozenset()
    return frozenset(
        subject.type
        for relation in definition.relations
        if isinstance(relation.backing, FieldBinding) and relation.backing.path == path
        for subject in relation.allowed_subjects
    )


def instance_actor(instance: models.Model) -> SubjectRef | None:
    """Resolve the attributed actor even when the instance writes in system scope."""
    # The composer imports declarations before Django loads REBAC's models.
    from rebac import RebacMixin

    return (instance.actor() if isinstance(instance, RebacMixin) else None) or current_actor()


def user_subject_ref(*, user: models.Model | None = None, user_id: Any = None) -> SubjectRef:
    """Use the native user subject identity, with no query for a bare key."""
    if user is not None:
        return to_subject_ref(user)
    if user_id is None:
        raise ValueError("A user or user_id is required.")
    return SubjectRef.of(user_subject_type(), str(user_id))


def actor_user_id(actor: SubjectRef | None) -> Any | None:
    """Convert a user subject's native identity to the user model's FK value."""
    if actor is None or actor.subject_type != user_subject_type() or not actor.subject_id:
        return None
    pk = get_user_model()._meta.pk
    if pk is None:
        return None
    try:
        return pk.to_python(actor.subject_id)
    except (TypeError, ValueError, ValidationError):
        return None


def subject_reaches_user(subject: models.Model | SubjectRef, user_id: Any) -> bool:
    """Check whether a direct subject, wildcard, or subject set reaches a user."""
    if user_id is None:
        return False
    ref = to_subject_ref(subject)
    user = user_subject_ref(user_id=user_id)
    if ref.subject_id == "*":
        return ref.subject_type == user.subject_type and not ref.optional_relation
    if ref == user:
        return True
    return bool(ref.optional_relation) and backend().check_access(
        subject=user, action=ref.optional_relation, resource=ref.object,
    ).allowed


@dataclass(frozen=True, slots=True)
class DirectRecordAccess:
    """One direct subject on a record's declared share surface."""

    relation: str
    subject: SubjectRef


@dataclass(frozen=True, slots=True)
class CandidateRelationships:
    """The field-backed proposal for an individual row, regardless of action."""

    resource_type: str
    definition: Definition
    required: frozenset[str]
    relationships: dict[str, tuple[SubjectRef, ...] | None]
    parents: tuple[CandidateRelationships, ...] = ()

    def allows(self, subject: Any, action: str, *, context: dict[str, Any] | None = None) -> bool:
        """Evaluate an action against the proposed field-backed relationships."""
        if not all(parent.allows(subject, action, context=context) for parent in self.parents):
            return False
        return check_new(
            subject=to_subject_ref(subject),
            action=action,
            resource_type=self.resource_type,
            relationships=self.relationships,
            context=context,
        ).allowed


def candidate_relationships(instance: models.Model, action: str) -> CandidateRelationships | None:
    """Project the proposed row through native REBAC, including tables a write spans."""
    if model_resource_type(type(instance)) is None:
        return None
    schema = backend().schema()
    using = row_alias(instance, action) or router.db_for_write(type(instance), instance=instance)

    def project(row: models.Model) -> CandidateRelationships | None:
        resource = model_resource_type(type(row))
        if resource is None or (definition := schema.get_definition(resource)) is None:
            return None
        required = relation_dependencies(schema, resource, action)
        relationships = proposed_forward_relationships(row, definition, required_relations=required, using=using)
        parents = []
        if action == "write":
            for owner in row._meta.parents:
                values = {field.attname: getattr(row, field.attname) for field in owner._meta.concrete_fields}
                parent = project(owner(**values))
                if parent is not None:
                    parents.append(parent)
        return CandidateRelationships(resource, definition, required, relationships, tuple(parents))

    return project(instance)


def require_save_allowed(instance: models.Model, *, update_fields: Iterable[str] | None = None) -> None:
    """Raise a native save refusal before a caller validates the instance."""
    from rebac import RebacMixin, RebacTrackedMixin

    if isinstance(instance, RebacTrackedMixin):
        if isinstance(instance, RebacMixin) and instance.effective_actor()[1]:
            return
        result = instance.check_save(update_fields=update_fields)
        if not result.allowed:
            raise PermissionDenied(result.reason)
