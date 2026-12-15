"""Installed multi-table models sharing a native Django identity."""

from collections.abc import Container

from django.core.exceptions import ImproperlyConfigured
from django.db import models


def concrete_child_models[T: models.Model](parent_model: type[T]) -> tuple[type[T], ...]:
    """Direct, unambiguous parent links in stable model order."""
    children = []
    for relation in parent_model._meta.related_objects:
        if not isinstance(relation, models.OneToOneRel) or not relation.parent_link:
            continue
        child = relation.related_model
        meta = child._meta
        if meta.managed and not meta.proxy and meta.parents == {parent_model: meta.pk}:
            children.append(child)
    return tuple(sorted(children, key=lambda child: child._meta.label_lower))


def concrete_lineage(model: type[models.Model]) -> tuple[type[models.Model], ...]:
    """Include a row's ancestors and all specializations of those tables."""
    lineage: set[type[models.Model]] = set()
    pending = [model, *model._meta.get_parent_list()]
    while pending:
        current = pending.pop()
        if current not in lineage:
            lineage.add(current)
            pending.extend(concrete_child_models(current))
    return tuple(sorted(lineage, key=lambda cls: cls._meta.label_lower))


def nearest_lineage_model(
    model: type[models.Model], owners: Container[type[models.Model]],
) -> type[models.Model] | None:
    for table in (model, *model._meta.get_parent_list()):
        if table in owners:
            return table
    return None


def concrete_child_accessor(parent_model: type[models.Model], child_model: type[models.Model]) -> str:
    link = child_model._meta.parents.get(parent_model)
    if link is None or link.remote_field is None:
        raise ImproperlyConfigured(f"{child_model._meta.label} has no direct link to {parent_model._meta.label}.")
    return link.remote_field.get_accessor_name()


def concrete_child[T: models.Model](
    parent: models.Model, child_model: type[T], *, queryset: models.QuerySet[T] | None = None,
    cache_attr: str | None = None,
) -> T | None:
    """Use the caller's scoped prefetch or query. A structural lookup uses the base manager."""
    if cache_attr and cache_attr in vars(parent):
        value = vars(parent)[cache_attr]
        if isinstance(value, (tuple, list)):
            value = next(iter(value), None)
        if value is not None and not isinstance(value, child_model):
            raise TypeError(f"Invalid {child_model._meta.label} prefetch.")
        return value
    if queryset is not None:
        return queryset.filter(pk=parent.pk).first()
    if isinstance(parent, child_model):
        return parent
    owner = next((cls for cls in child_model._meta.parents if isinstance(parent, cls)), type(parent))
    accessor = concrete_child_accessor(owner, child_model)
    if accessor in parent._state.fields_cache:
        return parent._state.fields_cache[accessor]
    return child_model._base_manager.db_manager(parent._state.db).filter(pk=parent.pk).first()


def most_derived_concrete[T: models.Model](row: T) -> T:
    """Follow actual parent links until the record has no more specific table."""
    descendants = (
        most_derived_concrete(instance)
        for child in concrete_child_models(type(row))
        if (instance := concrete_child(row, child)) is not None
    )
    return max(descendants, key=lambda instance: len(instance._meta.get_parent_list()), default=row)
