from __future__ import annotations

from typing import ClassVar, Self

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, router, transaction
from django.utils import timezone
from rebac import PermissionDenied

from angee.base.managers import TrashManager


class ArchiveMixin(models.Model):
    """Let a record be archived: kept and readable, but hidden from default lists.

    The model's queryset inherits ``ArchiveQuerySet`` for ``archived()`` and
    ``unarchived()``. Archiving is an ordinary field write, unlike trash.
    """

    is_archived = models.BooleanField(default=False, db_index=True)

    class Meta:
        abstract = True


TRASH_REASON_MAX_LENGTH = 1000


def clean_trash_reason(reason: str) -> str:
    """Normalize the reason before checking the stored character count."""

    text = str(reason or "").replace("\x00", "").strip()
    if len(text) > TRASH_REASON_MAX_LENGTH:
        raise ValidationError({"reason": f"Keep the reason within {TRASH_REASON_MAX_LENGTH} characters."})
    return text


class TrashMixin(models.Model):
    """Let a record be moved to the trash and restored, instead of deleted.

    ``objects`` leaves trashed rows out; ``objects.trashed()`` and
    ``objects.including_trashed()`` reach them. Both verbs need ``delete`` on
    the record, and ``write`` as any save does. List this mixin before
    ``AngeeModel`` so its manager is the default one.
    """

    is_trashed = models.BooleanField(default=False, db_index=True, editable=False)
    trashed_at = models.DateTimeField(null=True, blank=True, editable=False)
    trashed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, editable=False, on_delete=models.SET_NULL, related_name="+",
    )
    trash_reason = models.TextField(blank=True, default="", editable=False)

    objects: ClassVar[TrashManager[Self]] = TrashManager()

    class Meta:
        abstract = True

    def trash(self, *, reason: str = "") -> None:
        """Move this record to the trash, recording who did it, when and why."""

        self._set_trashed(True, clean_trash_reason(reason))

    def restore(self) -> None:
        """Take this record out of the trash and clear its trash stamps."""

        self._set_trashed(False, "")

    def _set_trashed(self, trashed: bool, reason: str) -> None:
        if self._state.adding or self.pk is None:
            raise ValidationError(f"This {self._meta.verbose_name} is not saved.")
        if not self.has_access("delete"):
            raise PermissionDenied("Delete access to the record is required to trash or restore it.")
        using = router.db_for_write(type(self), instance=self)
        fields = ("is_trashed", "trashed_at", "trashed_by_id", "trash_reason")
        before = {name: getattr(self, name) for name in fields}
        with transaction.atomic(using=using):
            # Decide on the locked stored row, not this instance: a stale copy
            # must not trash or restore again and overwrite the stamps.
            stored = self.lock_for_delete(queryset=type(self)._base_manager.using(using))
            if stored is None:
                raise ValidationError(f"This {self._meta.verbose_name} no longer exists.")
            if stored.is_trashed == trashed:
                state = "already in" if trashed else "not in"
                raise ValidationError(f"This {self._meta.verbose_name} is {state} the trash.")
            self.is_trashed = trashed
            self.trashed_at = timezone.now() if trashed else None
            self.trashed_by_id = self.acting_user_id() if trashed else None
            self.trash_reason = reason
            try:
                self.save(using=using, update_fields={"is_trashed", "trashed_at", "trashed_by", "trash_reason"})
            except Exception:
                for name, value in before.items():
                    setattr(self, name, value)
                raise
