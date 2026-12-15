"""Generic record edges and their lifecycle in Django's deletion collector."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from itertools import batched
from typing import Any, ClassVar

from django.apps import apps
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.core import checks
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models
from django.db.models.deletion import ProtectedError
from rebac import system_context
from rebac.field_backing import canonical_model
from rebac.resources import model_for_resource_type, model_resource_type, stores_rows
from rebac.schema import Definition
from rebac.schema.cache import schema_operation

from angee.base.batching import query_batch_size
from angee.base.identity import primary_key, public_id_for
from angee.base.models.merge import MergeableMixin
from angee.base.models.merge_references import MergePolicy, RecordRefMergeContract
from angee.base.permissions import (
    effective_rebac_definition,
    field_backed_target_types,
    reader_queryset,
    relation_read_queryset,
)
from angee.base.prefetch import InstancePrefetch, Related
from angee.base.querysets import MergeableQuerySet
from angee.base.refs import RecordRef, generic_pointer_model, generic_pointer_target

type DefinitionLookup = Callable[[type[models.Model]], Definition | None]
type RecordEdgeIndex = dict[type[models.Model], tuple[type[RecordRefMixin], ...]]
type RecordDeletion = tuple[type[RecordRefMixin], models.QuerySet[Any]]


class _ReadableTargets(InstancePrefetch):
    """Prefetch only through the source reader's policy for each represented model."""

    def related(self, instances: list[RecordRefMixin], queryset: models.QuerySet[Any]) -> Related:
        keys: dict[int, tuple[str, type[models.Model], Any]] = {}
        groups: dict[tuple[str, type[models.Model]], set[Any]] = defaultdict(set)
        for instance in instances:
            model, pk = instance._record_target()
            if model is not None and model_resource_type(model) and stores_rows(model):
                alias = instance._state.db or queryset.db
                keys[id(instance)] = (alias, model, pk)
                groups[alias, model].add(pk)
        rows: list[models.Model] = []
        for (alias, model), pks in groups.items():
            targets = relation_read_queryset(model, queryset).using(alias)
            for batch in batched(pks, query_batch_size(targets)):
                rows.extend(targets.filter(pk__in=batch))
        return rows, lambda row: (row._state.db, type(row), row.pk), lambda instance: keys.get(id(instance))


class RecordRefMixin(RecordRefMergeContract):
    """Bind an edge's native generic pointer to its read, merge and deletion contracts."""

    record_ref_name: ClassVar[str | None] = None
    on_target_delete: ClassVar[Callable[..., Any]] = models.PROTECT
    accepts_any_record_target: ClassVar[bool] = False
    # The composer emits native REBAC field gates for the two pointer columns.
    record_identity_read: ClassVar[bool] = False
    # A custom teardown replaces on_target_delete after the live-reference check.
    teardown_for_target: ClassVar[Callable[[models.Model], None] | None] = None

    _record_targets = _ReadableTargets()

    class Meta:
        abstract = True

    @classmethod
    def record_ref_field(cls) -> GenericForeignKey:
        fields = [
            field for field in cls._meta.private_fields
            if isinstance(field, GenericForeignKey) and cls.record_ref_name in (None, field.name)
        ]
        if len(fields) == 1:
            return fields[0]
        raise ImproperlyConfigured(f"{cls._meta.label} must identify one GenericForeignKey with record_ref_name.")

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        errors = super().check(**kwargs)
        try:
            pointer = cls.record_ref_field()
        except ImproperlyConfigured as error:
            return [*errors, checks.Error(str(error), obj=cls, id="angee.E029")]
        policy = cls.on_target_delete
        if policy not in (models.PROTECT, models.CASCADE, models.SET_NULL):
            errors.append(checks.Error("Use PROTECT, CASCADE or SET_NULL for on_target_delete.", obj=cls, id="angee.E039"))
        elif policy is models.SET_NULL and not all(
            cls._meta.get_field(name).null for name in (pointer.ct_field, pointer.fk_field)
        ):
            errors.append(checks.Error("SET_NULL requires two nullable pointer fields.", obj=cls, id="angee.E039"))
        return errors

    def _record_target(self) -> tuple[type[models.Model] | None, Any]:
        pointer = self.record_ref_field()
        content_type = getattr(self, pointer.ct_field_attname)
        key = getattr(self, pointer.fk_field)
        if content_type in (None, "") or key in (None, ""):
            return None, None
        try:
            model = pointer.get_content_type(id=content_type, using=self._state.db).model_class()
            if model is not None and (pk := model._meta.pk.to_python(key)) is not None:
                return model, pk
        except (ContentType.DoesNotExist, ValidationError, ValueError, TypeError, OverflowError):
            pass
        return None, None

    @property
    def record_ref(self) -> RecordRef:
        """Project the stored identity without fetching the target row."""
        model, pk = self._record_target()
        return RecordRef.from_model(model, pk) if model is not None else RecordRef("", None, "", "")

    @property
    def record_model_label(self) -> str:
        return self.record_ref.model_label

    @property
    def record_public_id(self) -> str:
        return self.record_ref.public_id

    @classmethod
    def record_targets_prefetch(cls, actor: Any, *, to_attr: str) -> models.Prefetch:
        """Populate the named attribute with a readable target or None."""
        return models.Prefetch("_record_targets", queryset=reader_queryset(cls, actor), to_attr=to_attr)

    @classmethod
    def record_filter(cls, record: models.Model) -> models.Q:
        """Select this identity, including its redirects for retained evidence."""
        pointer = cls.record_ref_field()
        content_type, pk = generic_pointer_target(record)
        model = generic_pointer_model(type(record))
        target = models.Q(**{pointer.ct_field: content_type})
        if cls.merge_policy == MergePolicy.KEEP and issubclass(model, MergeableMixin):
            group = model._base_manager.using(content_type._state.db)
            if not isinstance(group, MergeableQuerySet):
                raise ImproperlyConfigured(f"{model._meta.label} requires a redirect-aware base queryset.")
            redirects = group.redirect_group(record).order_by().values("pk")
            return target & models.Q(**{f"{pointer.fk_field}__in": redirects})
        return target & models.Q(**{pointer.fk_field: pk})

    @classmethod
    def declared_target_models(
        cls, *, definition_for: DefinitionLookup = effective_rebac_definition,
    ) -> dict[str, type[models.Model]]:
        """Use the native schema relations backed by the declared pointer."""
        targets = field_backed_target_types(definition_for(cls), cls.record_ref_field().name)
        return {
            model._meta.label_lower: model
            for resource_type in sorted(targets)
            if (model := model_for_resource_type(resource_type)) is not None and stores_rows(model)
        }

    @classmethod
    def accepted_target_models(
        cls, *, definition_for: DefinitionLookup = effective_rebac_definition,
    ) -> dict[str, type[models.Model]]:
        """The canonical typed targets exposed by this edge."""
        if not cls.accepts_any_record_target:
            return cls.declared_target_models(definition_for=definition_for)
        return {
            model._meta.label_lower: model for model in cls._meta.apps.get_models()
            if canonical_model(model) is model and stores_rows(model)
        }

    @classmethod
    def declares_target(cls, model: type[models.Model]) -> bool:
        target = canonical_model(model)
        return target is not None and target._meta.label_lower in cls.accepted_target_models()

    @classmethod
    def declared_target_model(cls, model_label: str) -> type[models.Model]:
        accepted = cls.accepted_target_models()
        try:
            model = cls._meta.apps.get_model(model_label.strip())
        except (ValueError, LookupError):
            raise cls._undeclared_target(accepted) from None
        canonical = canonical_model(model)
        if canonical is not None and canonical._meta.label_lower in accepted:
            return canonical
        raise cls._undeclared_target(accepted)

    @classmethod
    def validate_target(cls, target: models.Model) -> None:
        cls.declared_target_model(target._meta.label)

    @classmethod
    def _undeclared_target(cls, accepted: dict[str, type[models.Model]]) -> ValidationError:
        labels = ", ".join(sorted(str(model._meta.verbose_name) for model in accepted.values()))
        message = f"Select one of these record types: {labels}." if labels else "No target record types are declared."
        return ValidationError({cls.record_ref_field().name: message})

    @classmethod
    def record_edge_roles(cls, target: type[models.Model]) -> tuple[str, ...]:
        """Additional roles this edge can play on records of the given type."""
        return ()

    @classmethod
    def record_public_id_operand(cls, value: str) -> models.Case:
        """Decode the operand on the model of each edge row without reading its target."""
        content_type = cls.record_ref_field().ct_field
        cases = []
        for model in sorted(cls._meta.apps.get_models(), key=lambda candidate: candidate._meta.label_lower):
            if generic_pointer_model(model) is not model or not stores_rows(model):
                continue
            pk = primary_key(model, value)
            if pk is not None and public_id_for(model, pk) == value:
                cases.append(models.When(
                    models.Q(**{
                        f"{content_type}__app_label": model._meta.app_label,
                        f"{content_type}__model": model._meta.model_name,
                    }),
                    then=models.Value(str(pk)),
                ))
        return models.Case(*cases, output_field=models.CharField())

    @classmethod
    def blocks_target_delete(cls, target: type[models.Model]) -> bool:
        """Honor the lifecycle only for declared targets and explicit reverse cleanup."""
        if cls.on_target_delete is models.PROTECT and cls.teardown_for_target is None:
            return True
        return not cls.declares_target(target) and cls not in record_ref_cleanup_edges_for_target(target)


@schema_operation
def record_edges_by_target(
    *, definition_for: DefinitionLookup = effective_rebac_definition,
) -> RecordEdgeIndex:
    """Invert installed edges' declarations for a pinned schema read."""
    index: dict[type[models.Model], list[type[RecordRefMixin]]] = defaultdict(list)
    for edge in sorted(apps.get_models(), key=lambda model: model._meta.label_lower):
        if issubclass(edge, RecordRefMixin):
            for target in edge.accepted_target_models(definition_for=definition_for).values():
                index[target].append(edge)
    return {target: tuple(edges) for target, edges in index.items()}


def record_ref_cleanup_edges_for_target(target: type[models.Model]) -> tuple[type[RecordRefMixin], ...]:
    """Find owner teardowns through native reverse relations to the designated pointer."""
    edges = set()
    for relation in target._meta.private_fields:
        if not isinstance(relation, GenericRelation):
            continue
        edge = relation.related_model
        if not issubclass(edge, RecordRefMixin) or edge.teardown_for_target is None:
            continue
        pointer = edge.record_ref_field()
        if (relation.content_type_field_name, relation.object_id_field_name) == (pointer.ct_field, pointer.fk_field):
            edges.add(edge)
    return tuple(sorted(edges, key=lambda edge: edge._meta.label_lower))


@schema_operation
def record_refs_for_delete(instances: Iterable[models.Model], using: str) -> list[RecordDeletion]:
    """Admit a collector selection and return the generic edges needing cleanup.

    Typed targets use the effective schema. A reverse relation can also name
    an edge's custom teardown. A shared-key child leaves the canonical table's
    references to the collector pass for that table.
    """
    targets: dict[type[models.Model], set[Any]] = defaultdict(set)
    for instance in instances:
        concrete = instance._meta.concrete_model
        if generic_pointer_model(concrete) is concrete and instance.pk is not None:
            targets[concrete].add(instance.pk)

    index = record_edges_by_target() if any(model_resource_type(target) for target in targets) else {}
    content_types = ContentType.objects.db_manager(using)
    changes = []
    blocked = set()
    for target, pks in targets.items():
        edges = dict.fromkeys((*record_ref_cleanup_edges_for_target(target), *index.get(target, ())))
        if not edges:
            continue
        try:
            content_type = content_types.get_by_natural_key(target._meta.app_label, target._meta.model_name)
        except ContentType.DoesNotExist:
            continue
        for edge in edges:
            pointer = edge.record_ref_field()
            rows = edge._base_manager.using(using).filter(**{pointer.ct_field: content_type.pk})
            lookup = f"{pointer.fk_field}__in"
            if edge.blocks_target_delete(target):
                live = rows.filter(edge.live_reference_filter(principal=None))
                for batch in batched(pks, query_batch_size(live)):
                    blocked.update(live.filter(**{lookup: batch}).only("pk"))
            if edge.teardown_for_target is not None or edge.on_target_delete is not models.PROTECT:
                changes.extend((edge, rows.filter(**{lookup: batch})) for batch in batched(pks, query_batch_size(rows)))
    if blocked:
        raise ProtectedError("Live record references protect this deletion.", blocked)
    return changes


def delete_record_refs(instance: models.Model, using: str, **kwargs: Any) -> None:
    """Apply admitted edge policies within Django's pre-delete transaction."""
    for edge, rows in record_refs_for_delete((instance,), using):
        if not rows.exists():
            continue
        if edge.teardown_for_target is not None:
            edge.teardown_for_target(instance)
            continue
        with system_context(reason="record_ref.target_delete"):
            if edge.on_target_delete is models.CASCADE:
                rows.delete()
            elif edge.on_target_delete is models.SET_NULL:
                pointer = edge.record_ref_field()
                rows.update(**{pointer.ct_field: None, pointer.fk_field: None})
            else:
                raise ImproperlyConfigured(f"{edge._meta.label} has an invalid on_target_delete policy.")
