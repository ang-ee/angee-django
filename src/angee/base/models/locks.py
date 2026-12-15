"""Shared write-once fields, system rows and optimistic revisions."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar, Self

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models, router, transaction
from django.views.decorators.debug import sensitive_variables
from rebac.managers import RebacQuerySet

from angee.base.exceptions import DomainError
from angee.base.models.persistence import PersistenceMixin
from angee.base.writes import PersistenceRulesMixin, locked_rows, system_write_reason

_MAX_REVISION = 2**31 - 1


class ImmutableFieldsMixin(PersistenceRulesMixin):
    """Declare immutable fields and an allowance for one owner-validated save."""

    immutable_fields: ClassVar[tuple[str, ...]] = ()

    class Meta:
        abstract = True

    def allow_immutable_save(self, *field_names: str) -> None:
        self._allowed_immutable_fields |= frozenset(self._meta.get_field(name).attname for name in field_names)


class RowLockMixin(PersistenceRulesMixin):
    """Let a row's committed values determine which user writes it admits."""

    row_lock_cascade_parent: ClassVar[str | None] = None
    locked_rows_label: ClassVar[str | None] = None

    class Meta:
        abstract = True

    def locked_fields(self) -> tuple[str, ...]:
        return ()

    def row_lock(self) -> dict[str, Any]:
        """Read the current values of the row's system-owned columns."""
        return {name: self._meta.get_field(name).value_from_object(self) for name in self.locked_fields()}

    def validate_row_lock(self, previous: Mapping[str, Any] | None) -> None:
        """Protect existing locked values and keep provisioning system-owned."""
        before = previous or {}
        label = self._locked_rows_label()
        errors = {
            name: f"This field of {label.lower()} cannot change."
            for name, value in before.items()
            if self._meta.get_field(name).value_from_object(self) != value
        }
        if not before:
            errors.update(dict.fromkeys(self.locked_fields(), f"{label} are system-provisioned."))
        if errors:
            raise ValidationError(errors)

    def validate_row_delete(self) -> None:
        if self.locked_fields():
            raise ValidationError(f"{self._locked_rows_label()} cannot be deleted.")

    @classmethod
    def _checks_row_lock(cls, writer: models.Model | models.QuerySet[Any]) -> bool:
        return system_write_reason(writer) is None

    def _validate_row_lock_write(self, previous: Self | None) -> None:
        self.validate_row_lock(previous.row_lock() if previous is not None else None)

    def _locked_rows_label(self) -> str:
        return self.locked_rows_label or f"System {self._meta.verbose_name_plural}"


@sensitive_variables()
def refuse_locked_row_delete(
    sender: Any, instance: RowLockMixin, origin: Any, using: str, **kwargs: Any,
) -> None:
    """Validate the committed child and any explicitly declared cascade owner."""
    if system_write_reason(origin) is not None:
        return
    link = None
    parent = None
    if instance.row_lock_cascade_parent is not None:
        link = instance._meta.get_field(instance.row_lock_cascade_parent)
        if not isinstance(link, models.ForeignKey) or link.remote_field.on_delete is not models.CASCADE:
            raise ImproperlyConfigured("A row-lock cascade owner must be a cascading foreign key.")
        parent_key = link.value_from_object(instance)
        owner = link.related_model
        lookup = {link.target_field.attname: parent_key}
        if isinstance(origin, owner) and link.get_foreign_related_value(origin) == (parent_key,):
            parent = next(iter(locked_rows(owner._base_manager.using(using).filter(**lookup))), None)
        elif isinstance(origin, models.QuerySet) and issubclass(origin.model, owner):
            rows = origin.using(using).filter(**lookup)
            if isinstance(rows, RebacQuerySet):
                rows = rows.with_action("delete")
            parent = next(iter(locked_rows(owner._base_manager.using(using).filter(**lookup))), None)
            if parent is not None and not rows.exists():
                parent = None
    current = instance._committed_persistence_row(using)
    if current is not None and not (
        link is not None and parent is not None
        and link.get_foreign_related_value(parent) == (link.value_from_object(current),)
    ):
        current.validate_row_delete()


class StaleRevisionError(DomainError):
    """The expected revision differs from persisted state."""

    code = "STALE_REVISION"

    def __init__(self, expected: int | None, current: int | None) -> None:
        self.expected = expected
        self.current = current
        Exception.__init__(self, f"Expected revision {expected}; current revision is {current}.")


def validate_revision(value: Any, *, minimum: int = 1) -> None:
    if type(value) is not int or not minimum <= value <= _MAX_REVISION:
        raise ValidationError({"expected_revision": f"Expected an integer from {minimum} to {_MAX_REVISION}."})


def require_revision(*, expected: Any, current: int | None, minimum: int = 1) -> None:
    validate_revision(expected, minimum=minimum)
    if expected != current:
        raise StaleRevisionError(expected, current)


class OptimisticLockMixin(PersistenceMixin):
    """Increment the revision under the owning table's write lock on each instance update."""

    REVISION_FIELD: ClassVar[str] = "revision"
    revision = models.PositiveIntegerField(default=1, editable=False)

    class Meta:
        abstract = True

    def require_revision(self, expected: Any) -> None:
        require_revision(expected=expected, current=getattr(self, self.REVISION_FIELD))

    @sensitive_variables()
    def save(self, *, expected_revision: int | None = None, **kwargs: Any) -> None:
        counter = self._meta.get_field(self.REVISION_FIELD)
        if self._state.adding:
            if expected_revision is not None:
                raise ValidationError({"expected_revision": "An expected revision requires an existing row."})
            kwargs["force_insert"] = (models.Model,)
            setattr(self, counter.attname, 1)
            super().save(**kwargs)
            return
        if expected_revision is not None:
            validate_revision(expected_revision)
        owner = counter.model
        alias = kwargs.get("using") or router.db_for_write(type(self), instance=self)
        keys = {field.attname: getattr(self, field.attname) for field in owner._meta.pk_fields}
        fields = kwargs.get("update_fields")
        fields = frozenset(fields) if fields is not None else None
        if fields == frozenset() and expected_revision is None:
            return
        previous = vars(self).get(counter.attname, models.DEFERRED)
        try:
            with transaction.atomic(using=alias):
                selection = owner._base_manager.using(alias).filter(**keys)
                stored = next(iter(locked_rows(selection)), None)
                current = getattr(stored, counter.attname) if stored is not None else None
                if expected_revision is not None:
                    require_revision(expected=expected_revision, current=current)
                if current is None or not type(self)._base_manager.using(alias).filter(pk=self.pk).exists():
                    raise StaleRevisionError(expected_revision, None)
                if fields == frozenset():
                    return
                if current >= _MAX_REVISION:
                    raise ValidationError({counter.name: "The revision is at its maximum."})
                setattr(self, counter.attname, current + 1)
                kwargs["using"] = alias
                kwargs["force_update"] = True
                if fields is not None:
                    kwargs["update_fields"] = fields | {counter.name}
                super().save(**kwargs)
        except Exception:
            if previous is models.DEFERRED:
                vars(self).pop(counter.attname, None)
            else:
                setattr(self, counter.attname, previous)
            raise
