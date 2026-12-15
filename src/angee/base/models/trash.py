"""Archive scopes and reversible trash transitions."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from types import MappingProxyType
from typing import Any, ClassVar, Self, TypeVar, cast

from django.conf import settings
from django.core import checks
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models, transaction
from django.utils import timezone
from rebac import RebacMixin

from angee.base.managers import AngeeManager
from angee.base.models.persistence import PersistenceMixin
from angee.base.models.timestamps import auto_now_stamps, update_fields_with_auto_now
from angee.base.permissions import actor_user_id, instance_actor
from angee.base.querysets import AngeeQuerySet, by_key
from angee.base.serialization import strip_null_bytes
from angee.base.signals import bulk_updated, send_bulk_update

_ModelT = TypeVar("_ModelT", bound=models.Model)

ARCHIVE_FLAG_FIELD = "is_archived"
TRASH_FLAG_FIELD = "is_trashed"
TRASH_REASON_MAX_LENGTH = 1000


class ArchiveMixin(models.Model):
    """Keep rows available while hiding them from the ordinary picker scope."""

    is_archived = models.BooleanField(default=False, db_index=True)

    class Meta:
        abstract = True


class ArchiveQuerySet(models.QuerySet[_ModelT]):
    """Compose explicit reads of either archive state."""

    def archived(self) -> Self:
        return cast(Self, self.filter(is_archived=True))

    def unarchived(self) -> Self:
        return cast(Self, self.filter(is_archived=False))


def clean_trash_reason(reason: Any) -> str:
    """Normalize the optional reason and enforce its stored length."""

    text = strip_null_bytes(str(reason or "")).strip()
    if len(text) > TRASH_REASON_MAX_LENGTH:
        raise ValidationError({"reason": f"Keep the reason within {TRASH_REASON_MAX_LENGTH} characters."})
    return text


def _trash_values(reason: str, at: datetime, user_id: Any) -> dict[str, Any]:
    return {
        TRASH_FLAG_FIELD: True,
        "trashed_at": at,
        "trashed_by_id": user_id,
        "trash_reason": reason,
    }


class TrashQuerySet(AngeeQuerySet[_ModelT]):
    """Trash-aware read scopes and bulk transitions for authorized owners."""

    def trashed(self) -> Self:
        return cast(Self, self.filter(**{TRASH_FLAG_FIELD: True}))

    def untrashed(self) -> Self:
        return cast(Self, self.filter(self.untrashed_q()))

    @staticmethod
    def untrashed_q(through: str = "") -> models.Q:
        """Select untrashed rows, optionally through a relation prefix ending in ``__``."""

        return models.Q(**{f"{through}{TRASH_FLAG_FIELD}": False})

    def canonical(self) -> Self:
        return super().canonical().untrashed()

    def trash_targets(self) -> Self:
        """Allow the model to narrow the shared trash and restore surface."""

        return self

    def trash(self, *, reason: str = "", at: datetime | None = None) -> int:
        """Trash the untrashed rows selected by an authorizing owner."""

        now = timezone.now()
        values = _trash_values(clean_trash_reason(reason), at or now, actor_user_id(self.effective_actor(strict=True)[0]))
        return self.trash_targets().untrashed()._update_trash(values, now=now)

    def restore(self) -> int:
        """Restore the trashed rows selected by an authorizing owner."""

        return self.trash_targets().trashed()._update_trash(TrashMixin.UNTRASHED_VALUES, now=timezone.now())

    def _update_trash(self, values: Mapping[str, Any], *, now: datetime) -> int:
        changes = {**auto_now_stamps(self.model, now), **values}
        with transaction.atomic(using=self.db):
            locked = self.lock_if_supported().order_by("pk")
            if values[TRASH_FLAG_FIELD] and self.model.validate_trash is not TrashMixin.validate_trash:
                keys = []
                for row in locked:
                    row.validate_trash()
                    keys.append(row.pk)
            else:
                keys = list(locked.values_list("pk", flat=True))
            changed = sum(batch.update(**changes) for batch in by_key(self, keys))
            if keys and bulk_updated.has_listeners(self.model):
                for batch in by_key(self.model._base_manager.using(self.db), keys):
                    send_bulk_update(sender=self.model, instances=batch, update_fields=changes)
            return changed


class TrashManager(AngeeManager.from_queryset(TrashQuerySet)):
    """The default selection excludes trashed records."""

    def get_queryset(self) -> TrashQuerySet:
        return super().get_queryset().untrashed()


class TrashMixin(PersistenceMixin):
    """Keep removed rows and their attribution available for explicit restore."""

    objects = TrashManager()
    all_objects = AngeeManager.from_queryset(TrashQuerySet)()

    UNTRASHED_VALUES: ClassVar[Mapping[str, Any]] = MappingProxyType({
        TRASH_FLAG_FIELD: False,
        "trashed_at": None,
        "trashed_by": None,
        "trash_reason": "",
    })
    TRASH_FIELDS: ClassVar[tuple[str, ...]] = tuple(UNTRASHED_VALUES)

    is_trashed = models.BooleanField(default=False, db_index=True, editable=False)
    trashed_at = models.DateTimeField(null=True, blank=True, editable=False)
    trashed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+", editable=False,
    )
    trash_reason = models.TextField(blank=True, default="", editable=False)

    class Meta:
        abstract = True

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        errors = super().check(**kwargs)
        if (
            not cls._meta.abstract
            and cls.stores_trash()
            and not isinstance(cls._default_manager, TrashManager)
        ):
            errors.append(checks.Error(
                f"{cls._meta.label}'s default manager must exclude trashed rows.",
                hint="Use TrashManager or a subclass built with TrashManager.from_queryset().",
                obj=cls,
                id="angee.E036",
            ))
        return errors

    @classmethod
    def stores_trash(cls) -> bool:
        return cls.trash_model() is cls

    @classmethod
    def trash_model(cls) -> type[TrashMixin]:
        """Return the concrete model that stores this row's trash state."""

        owner = cls._meta.get_field(TRASH_FLAG_FIELD).model
        if not issubclass(owner, TrashMixin):
            raise ImproperlyConfigured("The trash flag must be declared by TrashMixin.")
        return owner

    def trash(self, *, reason: str = "") -> None:
        """Move this row to the trash and stamp the current write attribution."""

        reason = clean_trash_reason(reason)
        with transaction.atomic(using=self._state.db):
            self._require_trash_state(trashed=False).validate_trash()
            self._save_trash(_trash_values(reason, timezone.now(), actor_user_id(instance_actor(self))))

    def validate_trash(self) -> None:
        """Allow the domain owner to refuse removal while the row is locked."""

    def restore(self) -> None:
        """Clear the trash state and stamps under the same row lock as removal."""

        with transaction.atomic(using=self._state.db):
            self._require_trash_state(trashed=True)
            self._save_trash(self.UNTRASHED_VALUES)

    def revert_removal(self, previous: Any = None, *, reason: str = "") -> None:
        """Replay a removal at the table that stores the trash flag."""

        target = self.trash_model()._base_manager.using(self._state.db).get(pk=self.pk)
        actor = instance_actor(self)
        if actor is not None:
            if not isinstance(target, RebacMixin):
                raise ImproperlyConfigured("Actor-attributed trash replay requires RebacMixin.")
            target.with_actor(actor)
        if previous is not None and previous.history_type != "-":
            if previous.is_trashed == target.is_trashed:
                return
            if not previous.is_trashed:
                target.restore()
                return
            reason = previous.trash_reason
        if not target.is_trashed:
            target.trash(reason=reason)

    def _save_trash(self, values: Mapping[str, Any]) -> None:
        for name, value in values.items():
            setattr(self, name, value)
        self.save(update_fields=update_fields_with_auto_now(self, self.TRASH_FIELDS))

    def _require_trash_state(self, *, trashed: bool) -> Self:
        label = self._meta.verbose_name
        if self._state.adding:
            raise ValidationError(f"Save this {label} first.")
        try:
            stored = self.lock_subject()
        except type(self).DoesNotExist as exc:
            raise ValidationError(f"This {label} no longer exists.") from exc
        if stored.is_trashed != trashed:
            state = "is not in" if trashed else "is already in"
            raise ValidationError({TRASH_FLAG_FIELD: f"This {label} {state} the trash."})
        if isinstance(stored, RebacMixin) and (actor := instance_actor(self)) is not None:
            stored.with_actor(actor)
        return stored
