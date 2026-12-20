"""The queryset every Angee record shares, and the scopes of its opt-in mixins."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from datetime import datetime
from typing import Any, Self

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models.expressions import Combinable
from django.utils import timezone
from rebac import RebacQuerySet, generic_target
from rebac.field_backing import canonical_model
from rebac.managers import TrackedQuerySet
from rebac.resources import model_resource_type
from rebac.watch import by_key


class GuardedWrites[T: models.Model](models.QuerySet[T]):
    """Apply the same invariants on scoped writes and Django's unfiltered manager."""

    def update(self, **kwargs: Any) -> int:
        from angee.base.models.locks import ImmutableFieldsMixin, RowLockMixin, system_reason

        if not issubclass(self.model, (ImmutableFieldsMixin, RowLockMixin)) or not kwargs:
            return super().update(**kwargs)
        if {"pk", self.model._meta.pk.name, self.model._meta.pk.attname}.intersection(kwargs):
            raise ValidationError("Guarded rows cannot change primary key.")
        reason = system_reason(self)
        locked = issubclass(self.model, RowLockMixin) and reason is None
        protected = self.model.protected_fields(kwargs, reason) if issubclass(self.model, ImmutableFieldsMixin) else {}
        if not (locked or protected):
            return super().update(**kwargs)

        rows = self.select_for_update()
        using = rows.db
        with transaction.atomic(using=using):
            # Keep the caller's complete selection. ReBAC checks write permission
            # on every visible target, including those the actor can only read.
            rows = rows.using(using)
            keys = list(dict.fromkeys(rows.values_list("pk", flat=True)))
            total = 0
            # Only locked identities may reach the statement. Check the actual
            # SQL results so volatile expressions are never evaluated twice.
            base = self.model._base_manager.using(using)
            for batch, selected in by_key(self.using(using), keys, values=kwargs):
                before = base.in_bulk(batch)
                total += super(GuardedWrites, selected).update(**kwargs)
                for row in base.filter(pk__in=batch):
                    previous = before[row.pk]
                    if protected:
                        row.validate_immutable(previous, protected)
                    if locked:
                        row.validate_row_lock(previous.row_lock())
            self._result_cache = None
            return total

    def bulk_create(
        self, objs: Iterable[T], batch_size: int | None = None, ignore_conflicts: bool = False,
        update_conflicts: bool = False, update_fields: Collection[str] | None = None,
        unique_fields: Collection[str] | None = None,
    ) -> list[T]:
        from angee.base.models.locks import ImmutableFieldsMixin, RowLockMixin, system_reason

        if update_conflicts and issubclass(self.model, (ImmutableFieldsMixin, RowLockMixin)):
            raise ValidationError("Conflict updates require checked saves.")
        if issubclass(self.model, RowLockMixin) and system_reason(self) is None:
            objs = list(objs)
            for row in objs:
                if any(isinstance(value, Combinable) for value in vars(row).values()):
                    raise ValidationError("Guarded bulk inserts require concrete values.")
                row.validate_row_lock(None)
        return super().bulk_create(
            objs, batch_size=batch_size, ignore_conflicts=ignore_conflicts, update_conflicts=update_conflicts,
            update_fields=update_fields, unique_fields=unique_fields,
        )

    def _raw_delete(self, using: str) -> int:
        from angee.base.models.locks import RowLockMixin

        if issubclass(self.model, RowLockMixin):
            raise ValidationError("System row deletion requires the collector.")
        return super()._raw_delete(using)


class UnscopedGuardedQuerySet[T: models.Model](GuardedWrites[T], TrackedQuerySet[T]):
    """Unfiltered reads for the base manager, retaining native change capture."""


class AngeeQuerySet[T: models.Model](GuardedWrites[T], RebacQuerySet[T]):
    """A permission-scoped queryset: it returns only rows its actor may read."""

    def with_public_id(self, public_id: str) -> Self:
        """Narrow to the row a public id names. An unknown id matches no row."""

        from angee.base.models import public_id_lookup

        try:
            lookup = public_id_lookup(self.model, public_id)
            return self.filter(**lookup) if lookup else self.none()
        except TypeError, ValueError, ValidationError:
            return self.none()


class ArchiveQuerySet[T: models.Model](AngeeQuerySet[T]):
    """Scopes for ``ArchiveMixin`` models."""

    def archived(self) -> Self:
        return self.filter(is_archived=True)

    def unarchived(self) -> Self:
        return self.filter(is_archived=False)


class TrashQuerySet[T: models.Model](AngeeQuerySet[T]):
    """Scopes for ``TrashMixin`` models."""

    def trashed(self) -> Self:
        return self.filter(is_trashed=True)

    def untrashed(self) -> Self:
        return self.filter(is_trashed=False)

    def trash_targets(self) -> Self:
        """Override to exclude rows that only a domain-specific verb may trash or restore."""

        return self

    def trash(self, *, reason: str = "", at: datetime | None = None) -> int:
        """Trash rows already authorized for removal by the owning verb."""

        from angee.base.models import clean_trash_reason

        return self.untrashed()._update_trash(True, reason=clean_trash_reason(reason), at=at)

    def restore(self) -> int:
        """Restore an authorized selection made through objects.trashed()."""

        return self.trashed()._update_trash(False)

    def _update_trash(self, trashed: bool, *, reason: str = "", at: datetime | None = None) -> int:
        from angee.base.changes import publish_bulk_update
        from angee.base.models import actor_user_id

        locked = self.select_for_update()
        using = locked.db
        with transaction.atomic(using=using):
            keys = list(dict.fromkeys(locked.using(using).values_list("pk", flat=True)))
            if not keys:
                return 0
            now = timezone.now()
            values: dict[str, Any] = {
                field.name: now for field in self.model._meta.concrete_fields if getattr(field, "auto_now", False)
            }
            values.update(
                is_trashed=trashed,
                trashed_at=(at or now) if trashed else None,
                trashed_by_id=actor_user_id(self.effective_actor()[0]) if trashed else None,
                trash_reason=reason,
            )
            # Keep actor, predicates and history on every write. The new state
            # falls outside the original scope, so reload only locked identities.
            changed = sum(batch.update(**values) for _, batch in by_key(self.using(using), keys, values=values))
            if not changed:
                return 0
            stored = self.model._base_manager.using(using).filter(is_trashed=trashed)
            for _, batch in by_key(stored, keys):
                if changed == len(keys) or batch:
                    publish_bulk_update(self.model, instances=batch, update_fields=values)
            return changed


class ParentAccessQuerySet[T: models.Model](AngeeQuerySet[T]):
    """Bound generic children by parent identity while retaining native row and field policy."""

    def through_parent(self, *, actor: Any = None, permission: str = "read") -> Self:
        """Apply the full child rule, including direct grants and conditional parent arrows."""

        rows = self.with_actor(actor) if actor is not None else self
        return rows.with_action(permission).scoped()

    def for_parent(self, parent: models.Model, *, actor: Any = None, permission: str = "read") -> Self:
        """Select one canonical parent without inheriting its actor or bypass."""

        target = generic_target(parent, using=self.db)
        return self.for_parents(
            target.content_type.model_class(), [target.object_id], actor=actor, permission=permission,
        )

    def for_parents(
        self,
        model: type[models.Model],
        record_ids: Sequence[Any],
        *,
        actor: Any = None,
        permission: str = "read",
    ) -> Self:
        """Restrict the candidate set only. ReBAC checks the stored edges in SQL.

        A parent manager's default visibility is independent of its permissions.
        Matching the stored key directly works with both trash and ordinary managers.
        """

        target = canonical_model(model)
        if target is None or model_resource_type(target) not in self.model.parent_types():
            return self.none()
        pointer = self.model.parent_pointer()
        rows = self.filter(**{
            pointer.ct_field: ContentType.objects.db_manager(self.db).get_for_model(target),
            f"{pointer.fk_field}__in": record_ids,
        })
        return rows.through_parent(actor=actor, permission=permission)
