"""Model-declared invariants at Django's instance, collection and collector writers."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from itertools import groupby
from typing import TYPE_CHECKING, Any, ClassVar, cast

from django.core import checks
from django.core.exceptions import ValidationError
from django.db import connections, models, router, transaction
from django.db.models.base import ModelBase
from django.views.decorators.debug import sensitive_variables
from rebac import PermissionDenied, RebacMixin, system_context
from rebac.actors import current_sudo_reason, is_sudo
from rebac.managers import RebacQuerySet

from angee.base.signals import starts_delete

if TYPE_CHECKING:
    from angee.base.models.base import AngeeModel

_validated_saves: ContextVar[frozenset[int]] = ContextVar("validated_persistence_saves", default=frozenset())


def system_write_reason(writer: Any) -> str | None:
    """Resolve audited authority with the engine's pinned-actor precedence.

    An unscoped manager, permissive no-actor mode or a superuser is not itself
    a system writer. Explicit instance/queryset scopes retain their own reason.
    """

    if isinstance(writer, (RebacMixin, RebacQuerySet)):
        if not writer.effective_actor()[1]:
            return None
        if writer.is_sudo():
            if isinstance(writer, RebacMixin):
                writer.effective_actor(strict=True)  # Native once-per-instance bypass audit, also for save_base.
            return writer._rebac_sudo_reason
    return current_sudo_reason() if is_sudo() else None


def retained_null(field: models.Field[Any, Any], value: Any, reason: str | None) -> bool:
    """Recognize the collector's named removal of a nullable foreign-key edge."""

    return reason == "delete.retain" and isinstance(field, models.ForeignKey) and field.null and value is None


def _sensitive_write[F: Callable[..., object]](write: F) -> F:
    """Expose Django’s signature-preserving decorator to cooperative model bases."""
    return sensitive_variables()(write)


@_sensitive_write
def _read_locked_binding_targets[T: models.Model](
    targets: Iterable[tuple[type[T], Any]],
    alias: str,
) -> list[T]:
    """Read locked rows inside a reporter-protected call, including failed SQL."""

    locked = []
    with system_context(reason="base.persistence.lock"):
        ordered = sorted(targets, key=lambda item: (item[0]._meta.label_lower, item[1]))
        for model, group in groupby(ordered, key=lambda item: item[0]):
            keys = [pk for _, pk in group]
            query = models.QuerySet[T](model=model, using=alias).filter(pk__in=keys).order_by("pk")
            if connections[alias].vendor == "sqlite":
                query.update(**{model._meta.pk.attname: models.F("pk")})
            found = list(query.select_for_update())
            if len(found) != len(keys):
                raise model.DoesNotExist("A binding target no longer exists.")
            locked.extend(found)
    return locked


@contextmanager
def lock_binding_targets[T: models.Model](rows: Iterable[T], *, using: str | None = None) -> Iterator[list[T]]:
    """Lock shared binding targets before either side checks a home/root invariant.

    Both the child insert and home initialization must hold this context through
    their write. Batches lock by model label and primary key. SQLite reserves its
    single writer before reading (a no-op primary-key update); a competing writer
    waits or fails with a database lock error, never commits a stale validation.
    """

    targets = {(cast(type[T], row._meta.concrete_model) or type(row), row.pk): row for row in rows}
    if any(pk is None for _, pk in targets):
        raise ValueError("Binding targets must already be persisted.")
    aliases = {using or row._state.db or router.db_for_write(type(row), instance=row) for row in targets.values()}
    if len(aliases) > 1:
        raise ValueError("A binding transaction must use one database.")
    alias = next(iter(aliases), using or "default")
    keys = tuple(targets)
    # Generator frames outlive the protected caller; retain identities, never content.
    del rows, targets
    with transaction.atomic(using=alias, savepoint=False):
        yield _read_locked_binding_targets(keys, alias)



class PersistenceRulesMixin(models.Model):
    """Declare write rules once, enforced before every supported ORM mutation.

    ``system_written`` names create/update/delete operations requiring an audited
    system scope. ``system_fields`` admits defaults on actor inserts and refuses
    actor updates that name them; a full save names one only when it changes the
    stored value. ``system_write_reasons`` explicitly names trusted writers.
    Binding keys require a named move reason even in system scope. Initialized
    fields can be set once from NULL/empty, then cannot change, including by a
    system writer. ImmutableFieldsMixin contributes its existing declarations
    and one-save allowances to this same validator.

    Structural rules never disappear under sudo or raw loading. Raw loading
    additionally requires an explicit allow-listed loader reason. Addons extend
    ``validate_persistence`` cooperatively for invariants involving row values.
    """

    system_written: ClassVar[tuple[str, ...]] = ()
    system_fields: ClassVar[tuple[str, ...]] = ()
    system_write_reasons: ClassVar[tuple[str, ...]] = (
        "fixtures.load", "resources.import", "resources.load", "resources.validate", "delete.retain",
    )
    system_field_reasons: ClassVar[Mapping[str, tuple[str, ...]]] = {}
    immutable_write_reasons: ClassVar[Mapping[str, tuple[str, ...]]] = {}
    binding_fields: ClassVar[tuple[str, ...]] = ()
    binding_move_reasons: ClassVar[Mapping[str, tuple[str, ...]]] = {}
    """The verbs that may rebind each binding column, by attname; each donor's mapping adds to its bases'."""
    initialized_fields: ClassVar[tuple[str, ...]] = ()
    raw_save_reasons: ClassVar[tuple[str, ...]] = ("fixtures.load", "resources.import")

    class Meta:
        abstract = True

    @classmethod
    def persistence_fields(cls, declaration: str) -> frozenset[str]:
        """Combine donor declarations, normalizing names through Django's fields."""

        return frozenset(
            cast("models.Field[Any, Any]", cls._meta.get_field(name)).attname
            for base in cls.__mro__ for name in base.__dict__.get(declaration, ())
        )

    @classmethod
    def persistence_reasons(cls, declaration: str, field: str) -> tuple[str, ...]:
        """Accumulate a field's trusted verbs from its owning donors."""

        return tuple(reason for base in cls.__mro__ for reason in base.__dict__.get(declaration, {}).get(field, ()))

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        errors = super().check(**kwargs)
        if not cls._meta.abstract and (
            cls.system_written
            or cls.validate_persistence is not PersistenceRulesMixin.validate_persistence
            or any(
                cls.persistence_fields(name)
                for name in ("immutable_fields", "binding_fields", "initialized_fields", "system_fields")
            )
        ):
            for manager in (cls._default_manager, cls._base_manager):
                if not isinstance(manager.get_queryset(), PersistenceRulesQuerySet):
                    errors.append(
                        checks.Error(
                            f"{cls._meta.label}.{manager.name} must preserve persistence rules.",
                            obj=cls,
                            id="angee.E062",
                        )
                    )
        bindings = cls.persistence_fields("binding_fields")
        moves = cls.binding_move_reasons
        if not isinstance(moves, Mapping) or not set(moves) <= bindings:
            errors.append(
                checks.Error(
                    f"{cls._meta.label}.binding_move_reasons must map binding columns by attname to the verbs "
                    "that may rebind them.",
                    hint=f"Key it by these binding attnames: {', '.join(sorted(bindings)) or 'none declared'}.",
                    obj=cls,
                    id="angee.E065",
                )
            )
        return errors

    @classmethod
    def change_refusal(
        cls, attname: str, reason: str | None, *, allowed: Collection[str] = (), initialized: bool = True,
    ) -> str | None:
        """Why a write under ``reason`` may not change a stored ``attname``, or ``None`` when it may.

        An immutable identity changes only under one of its ``immutable_write_reasons``
        (or an instance's one-save ``allowed`` names), a binding only under one of
        its ``binding_move_reasons``, and an ``initialized`` field never.
        """

        refusal = None
        if (
            attname in cls.persistence_fields("immutable_fields")
            and attname not in allowed
            and reason not in cls.persistence_reasons("immutable_write_reasons", attname)
        ):
            refusal = "This identity or receipt is immutable."
        if (
            attname in cls.persistence_fields("binding_fields")
            and reason not in cls.persistence_reasons("binding_move_reasons", attname)
        ):
            refusal = "This binding changes only through its declared move verb."
        if attname in cls.persistence_fields("initialized_fields") and initialized:
            refusal = "This binding is immutable after initialization."
        return refusal

    @classmethod
    def validate_persistence_operation(cls, operation: str, reason: str | None) -> None:
        """Refuse a protected operation without the model's audited system authority."""

        if cls.operation_refused(operation, reason):
            raise PermissionDenied(f"{cls._meta.label} {operation} requires an audited system scope.")

    @classmethod
    def operation_refused(cls, operation: str, reason: str | None) -> bool:
        """Whether a ``system_written`` operation lacks the model's audited system reason."""

        return operation in cls.system_written and not cls.accepts_system_reason(reason)

    @classmethod
    def system_field_refused(cls, attname: str, reason: str | None) -> bool:
        """Whether ``reason`` is no trusted writer of the system field ``attname``."""

        allowed = cls.persistence_reasons("system_field_reasons", attname)
        return not (reason in allowed if allowed else cls.accepts_system_reason(reason))

    @classmethod
    def update_refusal(cls, attname: str, reason: str | None) -> str | None:
        """Why an update under ``reason`` may not change a stored ``attname``: every rule it meets, or ``None``.

        The operation's audited scope (``system_written``), a system field's
        trusted writers, then :meth:`change_refusal`. ``angee.E061`` asks it for
        every column a record merge moves, under the merge's ``"merge"`` reason.
        """

        if cls.operation_refused("update", reason):
            return "Its updates require an audited system scope."
        if attname in cls.persistence_fields("system_fields") and cls.system_field_refused(attname, reason):
            return "This column is system-written."
        return cls.change_refusal(attname, reason)

    @classmethod
    def accepts_system_reason(cls, reason: str | None) -> bool:
        return reason is not None and any(
            reason in base.__dict__.get("system_write_reasons", ()) for base in cls.__mro__
        )

    @classmethod
    def has_persistence_validation(cls, *, reason: str | None) -> bool:
        """Whether this writer needs custom row-value validation and its locked read.

        Custom validators apply to every writer by default. An owner whose
        additional rules apply only to particular writers may narrow this hook.
        Declared field rules and operation authority are always checked separately.
        """
        return cls.validate_persistence is not PersistenceRulesMixin.validate_persistence

    def validate_raw_persistence(self, reason: str | None) -> None:
        if not reason or reason not in self.raw_save_reasons:
            raise ValidationError("Raw persistence requires an audited fixture or import loader scope.")

    def validate_persistence(
        self,
        previous: models.Model | None,
        *,
        fields: frozenset[str],
        reason: str | None,
    ) -> None:
        """Validate prospective values while the caller holds the committed row lock."""

        cls = type(self)
        cls.validate_persistence_operation("create" if previous is None else "update", reason)
        errors = {}
        for name in cls.persistence_fields("system_fields") & fields:
            field = cast("models.Field[Any, Any]", cls._meta.get_field(name))
            if cls.system_field_refused(name, reason) and (
                previous is not None or getattr(self, name) != field.get_default()
            ):
                raise PermissionDenied(f"{cls._meta.label}.{field.name} is system-written.")
        if previous is not None:
            allowed = getattr(self, "_allowed_immutable_fields", ())
            guarded = (
                cls.persistence_fields("immutable_fields")
                | cls.persistence_fields("binding_fields")
                | cls.persistence_fields("initialized_fields")
            )
            for name in guarded & fields:
                if getattr(self, name) == getattr(previous, name):
                    continue
                field = cast("models.Field[Any, Any]", cls._meta.get_field(name))
                if retained_null(field, getattr(self, name), reason):
                    continue
                refusal = cls.change_refusal(
                    name, reason, allowed=allowed, initialized=getattr(previous, name) not in (None, ""),
                )
                if refusal is not None:
                    errors[field.name] = refusal
        if errors:
            raise ValidationError(errors)

    @classmethod
    def validate_bulk_insert(
        cls, candidates: list[Any], *, fields: frozenset[str], reason: str | None,
    ) -> None:
        """Validate every insertion; owners may share checks of identical bindings."""

        for candidate in candidates:
            candidate.validate_persistence(None, fields=fields, reason=reason)

    @_sensitive_write
    def save_base(
        self,
        raw: bool = False,
        force_insert: bool | tuple[ModelBase, ...] = False,
        force_update: bool = False,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
    ) -> None:
        if update_fields is not None:
            update_fields = frozenset(update_fields)
        reason = system_write_reason(self)
        if raw:
            self.validate_raw_persistence(reason)
        fields = frozenset(
            field.attname
            for field in self._meta.concrete_fields
            if (update_fields is None and field.attname in self.__dict__)
            or (update_fields is not None and (field.name in update_fields or field.attname in update_fields))
        )
        alias = using or router.db_for_write(type(self), instance=self)
        try:
            with transaction.atomic(using=alias) if not connections[alias].in_atomic_block else nullcontext():
                previous = None
                # Query even for an adding instance with a supplied key: Django's
                # direct save_base may UPDATE an existing row in that case.
                guarded = (
                    any(
                        type(self).persistence_fields(name) & fields
                        for name in (
                            "immutable_fields",
                            "binding_fields",
                            "initialized_fields",
                            "system_fields",
                        )
                    )
                    or (bool(self.system_written) and not self.accepts_system_reason(reason))
                    or type(self).has_persistence_validation(reason=reason)
                )
                if self.pk is not None and not force_insert and guarded:
                    with system_context(reason="base.persistence.read"):
                        exists = models.QuerySet(model=type(self), using=alias).filter(pk=self.pk).exists()
                    if exists:
                        with lock_binding_targets([self], using=alias) as locked:
                            previous = locked[0]
                if update_fields is None and previous is not None:
                    # A full save names a system field only when it changes the locked stored value.
                    fields -= {
                        name for name in type(self).persistence_fields("system_fields") & fields
                        if getattr(self, name) == getattr(previous, name)
                    }
                self.validate_persistence(previous, fields=fields, reason=reason)
                token = _validated_saves.set(_validated_saves.get() | {id(self)})
                try:
                    super().save_base(raw, force_insert, force_update, alias, update_fields)
                finally:
                    _validated_saves.reset(token)
        finally:
            if hasattr(self, "_allowed_immutable_fields"):
                setattr(self, "_allowed_immutable_fields", frozenset())


class PersistenceRulesQuerySet[_ModelT: models.Model](models.QuerySet[_ModelT]):
    """The collection half of PersistenceRulesMixin; compose on both managers."""

    @_sensitive_write
    def update(self, **kwargs: Any) -> int:
        if not issubclass(self.model, PersistenceRulesMixin) or not kwargs:
            return super().update(**kwargs)
        reason = system_write_reason(self)
        self.model.validate_persistence_operation("update", reason)
        fields: dict[str, models.Field[Any, Any]] = {}
        for name in kwargs:
            field = self.model._meta.get_field(name)
            if not isinstance(field, models.Field):
                raise ValidationError({name: "Collection writes require a stored field."})
            fields[name] = field
        attnames = frozenset(field.attname for field in fields.values())
        guarded = (
            any(
                self.model.persistence_fields(name) & attnames
                for name in (
                    "immutable_fields",
                    "binding_fields",
                    "initialized_fields",
                    "system_fields",
                )
            )
            or self.model.has_persistence_validation(reason=reason)
        )
        if not guarded:
            return super().update(**kwargs)
        with transaction.atomic(using=self.db):
            rows = self.with_action("write").scoped() if isinstance(self, RebacQuerySet) else self
            # Lock candidates before evaluating expressions or structural facts.
            identities = list(rows.order_by("pk"))
            with lock_binding_targets(identities, using=self.db):
                projections = {
                    f"_persistence_{index}": value
                    if hasattr(value, "resolve_expression")
                    else models.Value(
                        value.pk if isinstance(value, models.Model) else value,
                        output_field=field.target_field if isinstance(field, models.ForeignKey) else field,
                    )
                    for index, ((name, field), value) in enumerate(zip(fields.items(), kwargs.values(), strict=True))
                }
                keys = [row.pk for row in identities]
                # Use committed full values, not field-redacted read projections.
                previous_rows: models.QuerySet[_ModelT] = (
                    models.QuerySet[_ModelT](model=self.model, using=self.db).filter(pk__in=keys)
                )
                for previous in previous_rows.annotate(**projections):
                    values = {
                        field.attname: getattr(previous, field.attname) for field in self.model._meta.concrete_fields
                    }
                    values.update(
                        {
                            field.attname: getattr(previous, f"_persistence_{index}")
                            for index, field in enumerate(fields.values())
                        }
                    )
                    candidate = self.model(**values)
                    candidate.validate_persistence(previous, fields=attnames, reason=reason)
                result = super(PersistenceRulesQuerySet, self.filter(pk__in=keys)).update(**kwargs)
                self._result_cache = None
                return result

    def bulk_create(
        self,
        objs: Iterable[_ModelT],
        batch_size: int | None = None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields: Collection[str] | None = None,
        unique_fields: Collection[str] | None = None,
    ) -> list[_ModelT]:
        locks_rows = (
            issubclass(self.model, PersistenceRulesMixin)
            and self.model.validate_persistence is not PersistenceRulesMixin.validate_persistence
        )
        with (
            transaction.atomic(using=self.db)
            if locks_rows and not connections[self.db].in_atomic_block else nullcontext()
        ):
            candidates = list(objs)
            if issubclass(self.model, PersistenceRulesMixin):
                reason = system_write_reason(self)
                self.model.validate_persistence_operation("create", reason)
                if update_conflicts:
                    self.model.validate_persistence_operation("update", reason)
                    protected = set().union(
                        *(
                            self.model.persistence_fields(name)
                            for name in (
                                "immutable_fields",
                                "binding_fields",
                                "initialized_fields",
                                "system_fields",
                            )
                        )
                    )
                    written = {
                        cast("models.Field[Any, Any]", self.model._meta.get_field(name)).attname
                        for name in update_fields or ()
                    }
                    if (
                        protected & written
                        or reason is None
                        or self.model.validate_persistence is not PersistenceRulesMixin.validate_persistence
                    ):
                        raise ValidationError("Conflict updates require checked instance saves for protected fields.")
                fields = frozenset(field.attname for field in self.model._meta.concrete_fields)
                self.model.validate_bulk_insert(candidates, fields=fields, reason=reason)
            return super().bulk_create(
                candidates, batch_size, ignore_conflicts, update_conflicts, update_fields, unique_fields
            )

    def delete(self) -> tuple[int, dict[str, int]]:
        if issubclass(self.model, PersistenceRulesMixin):
            self.model.validate_persistence_operation("delete", system_write_reason(self))
        return super().delete()


def refuse_persistence_delete(
    sender: Any, instance: PersistenceRulesMixin, origin: Any, using: str, **kwargs: Any
) -> None:
    """Guard collector deletes, preserving an authorized root's native CASCADE edges."""

    del sender, kwargs
    reason = system_write_reason(origin)
    if type(instance).accepts_system_reason(reason):
        return
    if starts_delete(instance, origin):
        type(instance).validate_persistence_operation("delete", reason)
        return
    pending: list[models.Model] = [instance]
    visited = set()
    while pending:
        child = pending.pop()
        key = (type(child), child.pk)
        if key in visited:
            continue
        visited.add(key)
        for field in child._meta.fields:
            if not isinstance(field, models.ForeignKey) or field.remote_field.on_delete is not models.CASCADE:
                continue
            parent_pk = field.value_from_object(child)
            if parent_pk is None:
                continue
            if isinstance(origin, field.related_model) and origin.pk == parent_pk:
                if isinstance(origin, RebacMixin):
                    cast("AngeeModel", origin).require_access("delete")
                return
            if isinstance(origin, models.QuerySet) and issubclass(origin.model, field.related_model):
                roots = origin.with_action("delete") if isinstance(origin, RebacQuerySet) else origin
                root = roots.filter(pk=parent_pk).first()
                if root is not None:
                    if isinstance(root, RebacMixin):
                        cast("AngeeModel", root).require_access("delete")
                    return
            parent: models.Model | None = (
                models.QuerySet(model=field.related_model, using=using).filter(pk=parent_pk).first()
            )
            if parent is not None:
                pending.append(parent)
    type(instance).validate_persistence_operation("delete", reason)


def refuse_raw_persistence(sender: Any, instance: PersistenceRulesMixin, raw: bool, using: str, **kwargs: Any) -> None:
    """Also guard Django's fixture deserializer, which calls Model.save_base directly."""

    del sender, kwargs
    if raw and id(instance) not in _validated_saves.get():
        reason = system_write_reason(instance)
        instance.validate_raw_persistence(reason)
        if not connections[using].in_atomic_block:
            raise ValidationError("Native raw deserialization requires the loader's transaction.")
        # The native deserializer bypasses overrides. Validate its values too;
        # its outer transaction holds the row lock through Django's later write.
        # Hierarchy loaders must dispatch through the hierarchy's save_base.
        previous = None
        if instance.pk and models.QuerySet(model=type(instance), using=using).filter(pk=instance.pk).exists():
            with lock_binding_targets([instance], using=using) as rows:
                previous = rows[0]
        instance.validate_persistence(
            previous, fields=frozenset(field.attname for field in instance._meta.concrete_fields), reason=reason
        )
