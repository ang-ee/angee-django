"""Audit attribution and the collector policy for retained foreign keys."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, ClassVar, TypeVar

from django.conf import settings
from django.db import models
from rebac import system_context
from rebac.managers import TrackedQuerySet

from angee.base.models.timestamps import update_fields_with_auto_now
from angee.base.permissions import actor_user_id, instance_actor
from angee.base.querysets import AngeeQuerySetMixin, ClosedUpdateQuerySet, by_key

_ModelT = TypeVar("_ModelT", bound=models.Model)


class RetainedReferenceQuerySet(AngeeQuerySetMixin[_ModelT], TrackedQuerySet[_ModelT]):
    """Carry Django's collector selection to the retained model's write queryset."""

    def update(self, **kwargs: Any) -> int:
        with system_context(reason="delete.retain"):
            queryset_type = type(self.model._base_manager.get_queryset())
            rows = queryset_type(
                model=self.model, query=self.query.chain(), using=self.db, hints=self._hints,
            )
            if isinstance(rows, ClosedUpdateQuerySet):
                return rows._owner_update(**kwargs)
            return rows.update(**kwargs)


def retained_set_null(collector: Any, field: Any, sub_objs: Iterable[models.Model], using: str) -> None:
    """Clear a reference in the delete transaction through the retained row's owner."""

    if isinstance(sub_objs, models.QuerySet):
        rows = RetainedReferenceQuerySet(model=field.model, query=sub_objs.query.chain(), using=using)
        collector.add_field_update(field, None, rows)
        return
    rows = RetainedReferenceQuerySet(model=field.model, using=using)
    for batch in by_key(rows, [row.pk for row in sub_objs]):
        collector.add_field_update(field, None, batch)


setattr(retained_set_null, "lazy_sub_objs", True)


class AuditMixin(models.Model):
    """Stamp the acting user on creation and subsequent saves."""

    immutable_write_reasons: ClassVar[Mapping[str, tuple[str, ...]]] = {
        "created_by_id": ("delete.retain",),
        "updated_by_id": ("delete.retain",),
    }

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=retained_set_null, related_name="+",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=retained_set_null, related_name="+",
    )

    class Meta:
        abstract = True

    def save(self, *args: Any, **kwargs: Any) -> None:
        selected = kwargs.get("update_fields")
        fields = None if selected is None else set(selected)

        if fields is None or fields:
            user = actor_user_id(instance_actor(self))
            if user is not None:
                stamped = set()
                if self._state.adding and self.created_by_id is None:
                    self.created_by_id = user
                    stamped.add("created_by")
                if not self._state.adding or self.updated_by_id is None:
                    self.updated_by_id = user
                    stamped.add("updated_by")
                if fields is not None:
                    fields.update(stamped)

        if fields is not None:
            kwargs["update_fields"] = update_fields_with_auto_now(self, fields)
        super().save(*args, **kwargs)
