"""Actor stamps and deletion policy for retained references."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.conf import settings
from django.db import models
from rebac import system_context
from rebac.managers import TrackedQuerySet
from rebac.watch import by_key


class _RetainedReferences(TrackedQuerySet):
    def update(self, **kwargs: Any) -> int:
        """Apply the collector's exact predicate inside its transaction, keeping change capture."""

        with system_context(reason="delete.retain"):
            return super().update(**kwargs)


def retained_set_null(collector: Any, field: Any, sub_objs: Iterable[models.Model], using: str) -> None:
    """Drop only the selected edges, including on historical migration models."""

    if isinstance(sub_objs, models.QuerySet):
        rows = _RetainedReferences(model=field.model, query=sub_objs.query.chain(), using=using)
        collector.add_field_update(field, None, rows)
    else:
        rows = _RetainedReferences(model=field.model, using=using)
        for _, batch in by_key(rows, [obj.pk for obj in sub_objs]):
            collector.add_field_update(field, None, batch)


retained_set_null.lazy_sub_objs = True


class AuditMixin(models.Model):
    """Stamp the acting user on every save. Compose with ``AngeeModel``."""

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, editable=False, on_delete=retained_set_null, related_name="+",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, editable=False, on_delete=retained_set_null, related_name="+",
    )

    class Meta:
        abstract = True

    def save(self, *args: Any, **kwargs: Any) -> None:
        fields = kwargs.get("update_fields")
        if fields is not None:
            fields = kwargs["update_fields"] = set(fields)
            if not fields:
                return super().save(*args, **kwargs)

        user_id = self.acting_user_id()
        if user_id is not None:
            if self._state.adding and self.created_by_id is None:
                self.created_by_id = user_id
            if not self._state.adding or self.updated_by_id is None:
                self.updated_by_id = user_id
                if fields is not None:
                    fields.add("updated_by")
        super().save(*args, **kwargs)
