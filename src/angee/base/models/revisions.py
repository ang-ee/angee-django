from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import Any, ClassVar, Self

from django.core.exceptions import ValidationError
from django.db import models, router, transaction
from django.db.models import F

from angee.base.exceptions import StaleRevisionError


class RevisionMixin(models.Model):
    """Count saves, so a writer holding a row lock can tell whether the row changed since a client read it."""

    REVISION_FIELD: ClassVar[str] = "revision"
    revision = models.PositiveIntegerField(default=1, editable=False)

    class Meta:
        abstract = True

    @staticmethod
    def _validate_revision(expected: int) -> None:
        if type(expected) is not int or not 1 <= expected < 2**31:
            raise ValidationError({"expected_revision": "Supply a positive 32-bit integer."})

    def require_revision(self, expected: int) -> None:
        """Compare against this instance. Lock the row before checking an explicit write policy."""

        self._validate_revision(expected)
        current = getattr(self, self.REVISION_FIELD)
        if current != expected:
            raise self._stale_error(expected, current)

    def _stale_error(self, expected: int, current: int) -> Exception:
        return ValidationError(
            "Someone else changed this record since you loaded it. Reload and try again.", code="stale"
        )

    def save(self, **kwargs: Any) -> None:
        if self._state.adding:
            super().save(**kwargs)
            return
        if kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = set(kwargs["update_fields"])
            if not kwargs["update_fields"]:
                return
        self._save_revision(F(self.REVISION_FIELD) + 1, **kwargs)

    def _save_revision(self, value: Any, **kwargs: Any) -> None:
        """Pass one increment or the already reserved number through the normal permission and signal chain."""

        counter = self.REVISION_FIELD
        previous = self.__dict__.get(counter, models.DEFERRED)
        if kwargs.get("update_fields") is not None:
            kwargs["update_fields"] = {*kwargs["update_fields"], counter}
        setattr(self, counter, value)
        try:
            super().save(**kwargs)
            # Backends without UPDATE RETURNING defer expression results.
            if counter not in self.__dict__:
                self.refresh_from_db(using=self._state.db, fields=[counter])
        except Exception:
            if previous is models.DEFERRED:
                self.__dict__.pop(counter, None)
            else:
                setattr(self, counter, previous)
            raise


class OptimisticLockMixin(RevisionMixin):
    """Compare each nonempty update with the loaded snapshot or an explicit client revision.

    Pass unconditional=True only when intervening changes may be overwritten.
    Queryset updates remain unchecked. List this mixin before AngeeModel.
    """

    _loaded_revision: int | None = None

    class Meta:
        abstract = True

    def _stale_error(self, expected: int, current: int) -> StaleRevisionError:
        return StaleRevisionError(expected, current)

    @classmethod
    def from_db(cls, db: str, field_names: Collection[str], values: Collection[Any], *, fetch_mode: Any = None) -> Self:
        row = super().from_db(db, field_names, values, fetch_mode=fetch_mode)
        row._loaded_revision = row.__dict__.get(cls.REVISION_FIELD)
        return row

    def refresh_from_db(
        self, using: str | None = None, fields: Iterable[str] | None = None, from_queryset: Any = None
    ) -> None:
        if fields is None and from_queryset is not None:
            # Renew the snapshot only after reloading every previously loaded column.
            from_queryset = from_queryset.defer(None)
        super().refresh_from_db(using=using, fields=fields, from_queryset=from_queryset)
        if fields is None:
            self._loaded_revision = self.__dict__.get(self.REVISION_FIELD)

    def save(self, *, expected_revision: int | None = None, unconditional: bool = False, **kwargs: Any) -> None:
        if expected_revision is not None:
            self._validate_revision(expected_revision)
            if unconditional or self._state.adding:
                raise ValidationError(
                    {"expected_revision": "A revision requires a conditional save of an existing row."}
                )

        using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        kwargs["using"] = using
        counter = self.REVISION_FIELD
        owner = self._meta.get_field(counter).model
        rows = owner._base_manager.using(using).filter(pk=self._get_pk_val(owner._meta))
        fields = kwargs.get("update_fields")
        if fields is not None:
            kwargs["update_fields"] = set(fields)
            if not kwargs["update_fields"]:
                if expected_revision is not None:
                    current = rows.values_list(counter, flat=True).first()
                    if current != expected_revision:
                        raise StaleRevisionError(expected_revision, current)
                return

        if self._state.adding:
            kwargs["force_insert"] = (owner,)
            super().save(**kwargs)
            self._loaded_revision = getattr(self, counter)
            return

        baseline = self._loaded_revision
        if expected_revision is None and not unconditional:
            if baseline is None:
                raise ValidationError(
                    {"expected_revision": "Revision deferred or unknown. Supply it or refresh the row."}
                )
            expected_revision = baseline

        partial = fields is not None or bool(self.get_deferred_fields())
        kwargs["force_update"] = True
        with transaction.atomic(using=using):
            if expected_revision is None:
                # Django may otherwise try to reinsert a vanished parent during a child update.
                if not rows.select_for_update().exists():
                    raise StaleRevisionError(None, None)
                super().save(**kwargs)
            else:
                if not rows.filter(**{counter: expected_revision}).update(**{counter: F(counter) + 1}):
                    raise StaleRevisionError(expected_revision, rows.values_list(counter, flat=True).first())
                self._save_revision(expected_revision + 1, **kwargs)

        # Overriding one field cannot certify the untouched columns of a stale copy.
        saved = getattr(self, counter)
        if not partial or (baseline is not None and saved == baseline + 1):
            self._loaded_revision = saved
