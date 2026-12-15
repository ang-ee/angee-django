"""Model-declared write rules on Django's instance and queryset entry points."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from copy import copy, deepcopy
from itertools import groupby
from typing import Any, ClassVar, Self, cast

from django.core import checks
from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS, connections, models, router, transaction
from django.db.models.base import ModelBase
from django.db.models.expressions import DatabaseDefault
from django.views.decorators.debug import sensitive_variables
from rebac import PermissionDenied, RebacMixin
from rebac.actors import current_sudo_reason
from rebac.managers import RebacQuerySet
from rebac.mixins import INJECTED_BASE_MANAGER

from angee.base.batching import key_batches

_FIELD_RULES = ("immutable_fields", "binding_fields", "initialized_fields", "system_fields")


def copy_bound_row[Row: models.Model](row: Row) -> Row:
    """Copy an in-process row and its Django state without serializing its actor."""
    result = object.__new__(type(row))
    vars(result).update(vars(row))
    result._state = copy(row._state)
    result._state.fields_cache = row._state.fields_cache.copy()
    return result


def system_write_reason(writer: Any) -> str | None:
    """Return an audited writer's reason with REBAC's native scope precedence."""
    if isinstance(writer, (RebacMixin, RebacQuerySet)):
        _, bypass = writer.effective_actor()
        if writer.is_sudo():
            if isinstance(writer, RebacMixin):
                writer.effective_actor(strict=True)
            return writer._rebac_sudo_reason
        if not bypass or writer.actor() is not None:
            return None
    return current_sudo_reason()


def retained_null(field: models.Field[Any, Any], value: Any, reason: str | None) -> bool:
    return reason == "delete.retain" and isinstance(field, models.ForeignKey) and field.null and value is None


@sensitive_variables()
def locked_rows[Row: models.Model](rows: models.QuerySet[Row]) -> list[Row]:
    """Take committed structural locks in stable order within an atomic block."""
    connection = connections[rows.db]
    if not connection.in_atomic_block:
        raise transaction.TransactionManagementError("A persistence lock requires an atomic block.")
    if connection.vendor == "sqlite" and connection.transaction_mode not in {"IMMEDIATE", "EXCLUSIVE"}:
        # Reserve a deferred SQLite writer without firing an update trigger on a real row.
        field = rows.model._meta.pk_fields[0].attname
        empty = rows.model._base_manager.using(rows.db).filter(pk__isnull=True)
        models.QuerySet.update(empty, **{field: models.F(field)})
    return list(rows.order_by("pk").select_for_update())


@contextmanager
def lock_binding_targets[Row: models.Model](
    rows: Iterable[Row], *, using: str | None = None,
) -> Iterator[list[Row]]:
    """Lock existing targets by concrete model label and primary key."""
    targets = set()
    aliases = set()
    for row in rows:
        if not row._is_pk_set():
            raise ValueError("A binding target must have a primary key.")
        alias = using or row._state.db or router.db_for_write(type(row), instance=row)
        if row._state.db is not None and row._state.db != alias:
            raise ValueError("A binding target belongs to another database.")
        aliases.add(alias)
        targets.add((row._meta.concrete_model or type(row), row.pk))
    if len(aliases) > 1:
        raise ValueError("Binding targets must share one database.")
    alias = next(iter(aliases), using or DEFAULT_DB_ALIAS)
    ordered = sorted(targets, key=lambda target: (target[0]._meta.label_lower, target[1]))
    with transaction.atomic(using=alias):
        result = []
        for model, group in groupby(ordered, key=lambda target: target[0]):
            keys = [pk for _, pk in group]
            for batch, selection in key_batches(model._base_manager.using(alias), keys):
                found = locked_rows(selection)
                if len(found) != len(batch):
                    raise model.DoesNotExist("A binding target disappeared before it could be locked.")
                result.extend(found)
        yield cast("list[Row]", result)


class PersistenceRulesMixin(models.Model):
    """Validate stored values and named system writes under a native transaction."""

    system_written: ClassVar[tuple[str, ...]] = ()
    system_fields: ClassVar[tuple[str, ...]] = ()
    system_write_reasons: ClassVar[tuple[str, ...]] = (
        "fixtures.load", "resources.import", "resources.load", "resources.validate", "delete.retain",
    )
    system_field_reasons: ClassVar[Mapping[str, tuple[str, ...]]] = {}
    immutable_write_reasons: ClassVar[Mapping[str, tuple[str, ...]]] = {}
    binding_fields: ClassVar[tuple[str, ...]] = ()
    binding_move_reasons: ClassVar[tuple[str, ...]] = ()
    initialized_fields: ClassVar[tuple[str, ...]] = ()
    raw_save_reasons: ClassVar[tuple[str, ...]] = ("fixtures.load", "resources.import")
    _allowed_immutable_fields: frozenset[str] = frozenset()
    _system_defaults: Mapping[str, Any] = {}

    class Meta:
        abstract = True

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        columns = self._meta.concrete_fields
        if len(args) == len(columns):
            return  # Django hydrates all columns positionally, including deferred values.
        if protected := self.persistence_fields("system_fields"):
            # Remember the actual defaults Django supplied, including one-shot callables.
            self._system_defaults = {
                field.attname: deepcopy(vars(self)[field.attname])
                for field in columns[len(args):]
                if field.attname in protected and field.attname in vars(self)
                and field.attname not in kwargs and field.name not in kwargs
            }

    @classmethod
    def persistence_fields(cls, declaration: str) -> frozenset[str]:
        return frozenset(
            cls._meta.get_field(name).attname
            for donor in cls.__mro__ for name in donor.__dict__.get(declaration, ())
        )

    @classmethod
    def persistence_reasons(cls, declaration: str, field: str) -> tuple[str, ...]:
        column = cls._meta.get_field(field)
        return tuple(
            reason
            for donor in cls.__mro__
            for name, reasons in donor.__dict__.get(declaration, {}).items()
            if name in (column.name, column.attname)
            for reason in reasons
        )

    @classmethod
    def _protected_persistence_fields(cls) -> frozenset[str]:
        return frozenset().union(*(cls.persistence_fields(rule) for rule in _FIELD_RULES))

    @classmethod
    def has_persistence_rules(cls) -> bool:
        return bool(
            any(cls.requires_system_write(operation) for operation in ("create", "update", "delete"))
            or cls._protected_persistence_fields()
            or cls.validate_persistence is not PersistenceRulesMixin.validate_persistence
            or cls._validate_row_lock_write is not PersistenceRulesMixin._validate_row_lock_write
        )

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        errors = super().check(**kwargs)
        if cls._meta.abstract or not cls.has_persistence_rules():
            return errors
        managers = {manager.name: manager for manager in (*cls._meta.managers, cls._base_manager)}
        for name, manager in managers.items():
            if name == INJECTED_BASE_MANAGER and name != cls._base_manager.name:
                continue
            if not isinstance(manager.get_queryset(), PersistenceRulesQuerySet):
                errors.append(checks.Error(
                    f"{cls._meta.label}.{name} must preserve persistence rules.",
                    obj=cls, id="angee.E053",
                ))
        return errors

    @classmethod
    def accepts_system_reason(cls, reason: str | None) -> bool:
        return reason is not None and any(
            reason in donor.__dict__.get("system_write_reasons", ()) for donor in cls.__mro__
        )

    @classmethod
    def requires_system_write(cls, operation: str) -> bool:
        return any(operation in donor.__dict__.get("system_written", ()) for donor in cls.__mro__)

    @classmethod
    def validate_persistence_operation(cls, operation: str, reason: str | None) -> None:
        if cls.requires_system_write(operation) and not cls.accepts_system_reason(reason):
            raise PermissionDenied(f"{cls._meta.label} {operation} requires an audited system writer.")

    @classmethod
    def has_persistence_validation(cls, *, reason: str | None) -> bool:
        return cls.validate_persistence is not PersistenceRulesMixin.validate_persistence

    @classmethod
    def _has_locked_update_scope(cls, rows: models.QuerySet[Any], *, fields: frozenset[str]) -> bool:
        """Whether the owner already holds this selection stable for one native call."""
        return False

    @classmethod
    def _checks_row_lock(cls, writer: models.Model | models.QuerySet[Any]) -> bool:
        return False

    def _validate_row_lock_write(self, previous: Self | None) -> None:
        pass

    def validate_raw_persistence(self, reason: str | None) -> None:
        if reason is None or reason not in self.raw_save_reasons:
            raise ValidationError("Raw persistence requires an admitted fixture or import scope.")

    @sensitive_variables()
    def _committed_persistence_row(self, using: str) -> Self | None:
        if self._is_pk_set():
            rows = type(self)._base_manager.using(using).filter(pk=self.pk)
            return next(iter(locked_rows(rows)), None)
        return None

    @classmethod
    def _validate_system_field(cls, name: str, reason: str | None) -> None:
        reasons = cls.persistence_reasons("system_field_reasons", name)
        admitted = reason in reasons if reasons else cls.accepts_system_reason(reason)
        if not admitted:
            field = cls._meta.get_field(name)
            raise PermissionDenied(f"{cls._meta.label}.{field.name} is system-written.")

    def validate_persistence(
        self, previous: models.Model | None, *, fields: frozenset[str], reason: str | None,
    ) -> None:
        """Validate a prospective row and the columns this writer selected."""
        cls = type(self)
        cls.validate_persistence_operation("create" if previous is None else "update", reason)
        for name in fields & cls.persistence_fields("system_fields"):
            if (
                previous is not None or name not in self._system_defaults
                or getattr(self, name) != self._system_defaults[name]
            ):
                cls._validate_system_field(name, reason)
        if previous is None:
            return
        immutable = cls.persistence_fields("immutable_fields")
        binding = cls.persistence_fields("binding_fields")
        initialized = cls.persistence_fields("initialized_fields")
        errors = {}
        for name in fields & (immutable | binding | initialized):
            field = cls._meta.get_field(name)
            old, new = getattr(previous, name), getattr(self, name)
            if new == old or retained_null(field, new, reason):
                continue
            if name in initialized and old not in (None, ""):
                errors[field.name] = "This field is immutable after initialization."
            elif name in binding and reason not in cls.binding_move_reasons:
                errors[field.name] = "This binding must change through its owning move."
            elif (
                name in immutable
                and name not in self._allowed_immutable_fields
                and reason not in cls.persistence_reasons("immutable_write_reasons", name)
            ):
                errors[field.name] = "This field is immutable."
        if errors:
            raise ValidationError(errors)

    @classmethod
    def validate_bulk_insert(
        cls, candidates: list[Any], *, fields: frozenset[str], reason: str | None,
    ) -> None:
        for candidate in candidates:
            candidate.validate_persistence(None, fields=fields, reason=reason)

    @sensitive_variables()
    def _validate_persistence_save(
        self, *, using: str, reason: str | None, force_insert: bool, update_fields: frozenset[str] | None,
    ) -> None:
        cls = type(self)
        row_lock = cls._checks_row_lock(self)
        protected = cls._protected_persistence_fields()
        columns = self._meta.concrete_fields
        fields = frozenset(
            field.attname
            for field in columns
            if (
                field.attname in vars(self) if update_fields is None
                else field.attname in update_fields or field.name in update_fields
            )
        )
        guarded = (
            row_lock or bool(protected & fields) or cls.has_persistence_validation(reason=reason)
            or cls.requires_system_write("create") or cls.requires_system_write("update")
        )
        if not guarded:
            return
        previous = None if force_insert else self._committed_persistence_row(using)
        candidate = copy_bound_row(self)
        candidate._state.db = using
        if previous is not None:
            for field in columns:
                if field.attname not in fields:
                    vars(candidate)[field.attname] = field.value_from_object(previous)
                    if field.is_relation and field.is_cached(candidate):
                        field.delete_cached_value(candidate)
            if update_fields is None:
                fields -= {
                    name for name in fields & cls.persistence_fields("system_fields")
                    if getattr(candidate, name) == getattr(previous, name)
                }
        for name in fields if row_lock else fields & protected:
            value = getattr(candidate, name)
            if previous is None and isinstance(value, DatabaseDefault) and self._meta.get_field(name).has_db_default():
                continue
            if callable(getattr(value, "resolve_expression", None)):
                raise ValidationError({name: "This guarded field requires an assigned value."})
        if row_lock:
            candidate._validate_row_lock_write(previous)
        candidate.validate_persistence(previous, fields=fields, reason=reason)

    @sensitive_variables()
    def save_base(
        self, raw: bool = False, force_insert: bool | tuple[ModelBase, ...] = False, force_update: bool = False,
        using: str | None = None, update_fields: Iterable[str] | None = None,
    ) -> None:
        alias = using or router.db_for_write(type(self), instance=self)
        fields = None if update_fields is None else frozenset(update_fields)
        # The fixture receiver also covers Django's direct Model.save_base(raw=True).
        if raw or not type(self).has_persistence_rules():
            return super().save_base(raw, force_insert, force_update, alias, fields)
        try:
            with transaction.atomic(using=alias):
                self._validate_persistence_save(
                    using=alias, reason=system_write_reason(self), force_insert=bool(force_insert), update_fields=fields,
                )
                super().save_base(raw, force_insert, force_update, alias, fields)
        finally:
            self._allowed_immutable_fields = frozenset()


class PersistenceRulesQuerySet[Row: models.Model](models.QuerySet[Row]):
    """Apply the model's policy around Django and REBAC's native collection writer."""

    def _persistence_write_reason(self) -> str | None:
        return system_write_reason(self)

    @sensitive_variables()
    def update(self, **kwargs: Any) -> int:
        model = self.model
        if not kwargs or not issubclass(model, PersistenceRulesMixin) or not model.has_persistence_rules():
            return super().update(**kwargs)
        if self.query.is_sliced or self.query.combinator or self.query.distinct_fields:
            raise ValidationError("A guarded update requires an unsliced selection of whole rows.")
        reason = self._persistence_write_reason()
        model.validate_persistence_operation("update", reason)
        fields = frozenset(model._meta.get_field(name).attname for name in kwargs)
        for name in fields & model.persistence_fields("system_fields"):
            model._validate_system_field(name, reason)
        row_lock = model._checks_row_lock(self)
        if not (row_lock or fields & model._protected_persistence_fields() or model.has_persistence_validation(reason=reason)):
            return super().update(**kwargs)
        if fields & {field.attname for field in model._meta.pk_fields} or "pk" in self.query.annotations:
            raise ValidationError("A guarded collection update must preserve row identities.")
        self._for_write = True
        alias = self.db
        source = self.using(alias)
        table = model._base_manager.using(alias)
        with transaction.atomic(using=alias):
            keys = sorted(set(source.order_by().values_list("pk", flat=True)))
            if not keys:
                return super(PersistenceRulesQuerySet, source.none()).update(**kwargs)
            owner_locked = model._has_locked_update_scope(source, fields=fields)
            batches = ((keys, source),) if owner_locked else key_batches(source, keys)
            count = 0
            for selected, writer in batches:
                before = {
                    row.pk: row
                    for _, selection in key_batches(table, selected)
                    for row in (selection if owner_locked else locked_rows(selection))
                }
                if len(before) != len(selected):
                    raise ValidationError("The guarded selection changed. Reload and retry.")
                changed = super(PersistenceRulesQuerySet, writer).update(**kwargs)
                if changed != len(before):
                    raise ValidationError("The guarded writer selected different rows. Reload and retry.")
                for _, selection in key_batches(table, selected):
                    for row in selection:
                        previous = before.pop(row.pk)
                        if row_lock:
                            row._validate_row_lock_write(previous)
                        row.validate_persistence(previous, fields=fields, reason=reason)
                if before:
                    raise ValidationError("The guarded update changed row identities.")
                count += changed
        self._result_cache = None
        return count

    @sensitive_variables()
    def bulk_create(
        self, objs: Iterable[Row], batch_size: int | None = None, ignore_conflicts: bool = False,
        update_conflicts: bool = False, update_fields: Iterable[str] | None = None,
        unique_fields: Iterable[str] | None = None,
    ) -> list[Row]:
        model = self.model
        if not issubclass(model, PersistenceRulesMixin) or not model.has_persistence_rules():
            return super().bulk_create(objs, batch_size, ignore_conflicts, update_conflicts, update_fields, unique_fields)
        reason = self._persistence_write_reason()
        model.validate_persistence_operation("create", reason)
        names = tuple(update_fields or ())
        fields = frozenset(model._meta.get_field(name).attname for name in names)
        row_lock = model._checks_row_lock(self)
        if update_conflicts:
            model.validate_persistence_operation("update", reason)
            if row_lock or fields & model._protected_persistence_fields() or model.has_persistence_validation(reason=reason):
                raise ValidationError("Conflict updates of guarded rows require instance saves.")
        self._for_write = True
        alias = self.db
        candidates = list(objs)
        with transaction.atomic(using=alias):
            pending = [copy_bound_row(row) for row in candidates]
            for row in pending:
                row._state.db = alias
                if row_lock:
                    row._validate_row_lock_write(None)
            columns = frozenset(field.attname for field in model._meta.concrete_fields)
            model.validate_bulk_insert(pending, fields=columns, reason=reason)
            return super().bulk_create(
                candidates, batch_size, ignore_conflicts, update_conflicts, names or None, unique_fields,
            )

    def delete(self) -> tuple[int, dict[str, int]]:
        if issubclass(self.model, PersistenceRulesMixin):
            self.model.validate_persistence_operation("delete", self._persistence_write_reason())
        return super().delete()

    def _raw_delete(self, using: str) -> int:
        model = self.model
        if issubclass(model, PersistenceRulesMixin):
            model.validate_persistence_operation("delete", self._persistence_write_reason())
            if model._checks_row_lock(self):
                raise ValidationError("A row-locked delete requires Django's collector.")
        return super()._raw_delete(using)


def refuse_persistence_delete(
    sender: Any, instance: PersistenceRulesMixin, origin: Any, using: str, **kwargs: Any,
) -> None:
    """Apply the deleted model's scope, including rows found by the collector."""
    reason = origin._persistence_write_reason() if isinstance(origin, PersistenceRulesQuerySet) else system_write_reason(origin)
    type(instance).validate_persistence_operation("delete", reason)


@sensitive_variables()
def refuse_raw_persistence(
    sender: Any, instance: PersistenceRulesMixin, raw: bool, using: str, **kwargs: Any,
) -> None:
    """Validate Django deserialization, which calls Model.save_base directly."""
    if not raw:
        return
    reason = system_write_reason(instance)
    instance.validate_raw_persistence(reason)
    if not connections[using].in_atomic_block:
        raise ValidationError("Raw fixture loading requires the loader's transaction.")
    selected = kwargs.get("update_fields")
    instance._validate_persistence_save(
        using=using, reason=reason, force_insert=False,
        update_fields=None if selected is None else frozenset(selected),
    )
