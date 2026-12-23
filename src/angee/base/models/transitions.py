"""Opt-in state graphs for StateField.

Use @transition to declare a method and on_success=save_state to persist it.
Settings overlays add allow edges before removing deny edges at call time.
"""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
from typing import Any, NoReturn, cast

from django.conf import settings
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured
from django.db import models, router, transaction
from django.db.models.fields.mixins import FieldCacheMixin
from django.db.models.signals import class_prepared
from django.dispatch import receiver

from angee.base.exceptions import TransitionNotAllowed
from angee.base.fields import StateField, enum_member_for

Condition = Callable[[models.Model], bool]
SuccessHook = Callable[..., None]
TransitionMethod = Callable[..., Any]


@dataclass
class _TransitionSpec:
    """Model-method transition declaration captured by ``transition``."""

    field: StateField
    source: Any
    target: Any
    conditions: tuple[Condition, ...]
    on_success: SuccessHook | None
    policy: str | None = None
    name: str = ""
    declaration: StateTransitions | None = None


def _transition_spec(value: Any) -> _TransitionSpec | None:
    """Read decorator metadata preserved by functools.wraps on transition methods."""

    # Ordinary Python methods have no transition declaration.
    spec = getattr(value, "_angee_transition_spec", None)
    return spec if isinstance(spec, _TransitionSpec) else None


def transition(
    field: StateField,
    *,
    source: Any,
    target: Any,
    conditions: list[Condition] | tuple[Condition, ...] | None = None,
    on_success: SuccessHook | None = None,
    policy: str | None = None,
) -> Callable[[TransitionMethod], TransitionMethod]:
    """Decorate a model method as a guarded transition for ``field``."""

    spec = _TransitionSpec(
        field=field,
        source=source,
        target=target,
        conditions=tuple(conditions or ()),
        on_success=on_success,
        policy=policy,
    )

    def decorate(method: TransitionMethod) -> TransitionMethod:
        @wraps(method)
        def wrapped(instance: models.Model, *args: Any, **kwargs: Any) -> Any:
            declaration = spec.declaration
            if declaration is None:
                raise ImproperlyConfigured(
                    f"{method.__qualname__} is decorated as a transition but no "
                    "StateTransitions declaration guards its field."
                )
            return declaration.run(instance, spec, method, args, kwargs)

        setattr(wrapped, "_angee_transition_spec", spec)
        return wrapped

    return decorate


class StateTransitionsMixin(models.Model):
    """Own guarded hydration, declarations and companion fields for state saves."""

    transition_fields: set[str] | frozenset[str] = frozenset()
    _angee_transition_write_fields: set[str] | None = None
    _angee_transition_save: str | None = None

    class Meta:
        abstract = True

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for declaration in StateTransitions._iter_declarations(cls):
            # Django fields acquire model only when contribute_to_class binds them.
            if getattr(declaration.field, "model", None) is not None:
                field_name = declaration.field.name
                # Django removes inherited abstract fields with a None class declaration.
                # Options still belongs to the parent while __init_subclass__ runs.
                if cls.__dict__.get(field_name, declaration.field) is None:
                    raise ImproperlyConfigured(
                        f"{cls.__module__}.{cls.__qualname__}.{declaration.name} "
                        f"cannot remove guarded StateField {field_name!r}."
                    )
                declaration.revalidate_for(cls)

    def refresh_from_db(
        self,
        using: str | None = None,
        fields: Iterable[str] | None = None,
        from_queryset: models.QuerySet[Any] | None = None,
    ) -> None:
        """Reload native stored state without treating hydration as a transition."""

        with StateTransitions._reload_state(self):
            super().refresh_from_db(using=using, fields=fields, from_queryset=from_queryset)


class StateTransitions:
    """Declaration that guards one ``StateField`` and its model methods."""

    def __init__(
        self,
        field: StateField,
        graph: Mapping[Any, Any],
        policy_setting: str | None = None,
    ) -> None:
        """Store the field, declared graph, and optional policy-overlay setting."""

        if not isinstance(field, StateField):
            raise TypeError("StateTransitions can guard only a StateField.")
        self.field = field
        self.graph = graph
        self.policy_setting = policy_setting
        self.name = ""
        self._declared: dict[str, set[str]] = {}

    def contribute_to_class(self, cls: type[models.Model], name: str) -> None:
        """Attach the declaration and validate the declaring class's methods."""

        self.name = name
        self.owner = cls
        setattr(cls, name, self)
        # Django fields acquire model only when contribute_to_class binds them.
        field_owner = getattr(self.field, "model", None)
        if field_owner is None or field_owner is not cls and not (cls._meta.abstract and field_owner._meta.abstract):
            raise ImproperlyConfigured(f"{cls.__name__}.{name} must follow a local or abstract source StateField.")

        self._declared = self._normalize_graph()
        if field_owner is cls:
            self.field.transition_guard = self
        if not issubclass(cls, StateTransitionsMixin):
            raise ImproperlyConfigured(
                f"{cls._meta.label} must inherit StateTransitionsMixin to host StateTransitions."
            )

        for method_name, value in cls.__dict__.items():
            spec = _transition_spec(value)
            if spec is None or not self._matches_field(spec.field):
                continue
            spec.name = method_name
            spec.declaration = self
            self._validate_declared_transition(spec)

    @classmethod
    def get_field_names(cls, model: type[models.Model]) -> frozenset[str]:
        """Return guarded state field names, including inherited declarations."""

        return frozenset(value.field.name or value.field.attname for value in cls._iter_declarations(model))

    @classmethod
    def _iter_declarations(cls, model: type[models.Model]) -> Iterator[StateTransitions]:
        """Yield each reachable declaration once, in model MRO order."""

        seen: set[int] = set()
        for owner in model.__mro__:
            for value in vars(owner).values():
                if isinstance(value, cls) and id(value) not in seen:
                    seen.add(id(value))
                    yield value

    def revalidate_for(self, cls: type[models.Model]) -> None:
        """Re-run this declaration's class-build validation against ``cls``'s MRO."""

        self._declared = self._normalize_graph()
        seen: set[str] = set()
        for klass in cls.__mro__:
            for method_name, value in vars(klass).items():
                if method_name in seen:
                    continue
                spec = _transition_spec(value)
                if spec is None or not self._matches_field(spec.field):
                    continue
                seen.add(method_name)
                self._validate_declared_transition(spec)

    def run(
        self,
        instance: models.Model,
        spec: _TransitionSpec,
        method: TransitionMethod,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        """Execute the body, target write and success hook atomically."""

        source, target = self._allowed_values(instance, spec)

        using = router.db_for_write(type(instance), instance=instance)
        with _transition_scope(instance):
            with transaction.atomic(using=using):
                result = method(instance, *args, **kwargs)
                self._write_target(instance, target)
                if spec.on_success is not None:
                    try:
                        with _transition_save_context(instance, self.field.attname):
                            spec.on_success(instance, source, target)
                    except Exception:
                        self._write_target(instance, source)
                        raise
        return result

    def can_run(self, instance: models.Model, method_name: str) -> bool:
        """Project a declared method's source, effective graph and pure conditions."""

        method = getattr(type(instance), method_name)
        spec = _transition_spec(method)
        if spec is None or spec.declaration is not self:
            raise ImproperlyConfigured(f"{method_name!r} is not a transition guarded by {self.name}.")
        try:
            self._allowed_values(instance, spec)
        except TransitionNotAllowed:
            return False
        return True

    def _allowed_values(self, instance: models.Model, spec: _TransitionSpec) -> tuple[Any, Any]:
        """Validate the single admission rule used by execution and projection."""

        source = self.field.to_python(getattr(instance, self.field.attname))
        target = self.field.to_python(spec.target)
        source_key = self._state_key(source)
        target_key = self._state_key(target)

        effective = self._effective_allowed()
        if not self._source_matches(spec.source, source_key) or target_key not in effective.get(source_key, set()):
            self._raise_not_allowed(source, target, "source-to-target pair is not allowed")
        for condition in spec.conditions:
            if not condition(instance):
                self._raise_not_allowed(source, target, "condition returned false")

        return source, target

    def force_state(self, instance: models.Model, target: Any, *, reason: str) -> None:
        """Force this field to ``target`` while bypassing the declared graph."""

        if not str(reason).strip():
            raise ValueError("StateTransitions.force_state() requires a reason.")
        source = self.field.to_python(getattr(instance, self.field.attname))
        target_value = self.field.to_python(target)
        self._write_target(instance, target_value)
        if instance._state.adding:
            # Unsaved row: the in-memory write is the whole operation, so a
            # caller-set transition_fields must not leak into a later
            # save_state on the same instance (saved-row-only contract).
            cast(StateTransitionsMixin, instance).transition_fields = frozenset()
            return
        try:
            with _transition_scope(instance), _transition_save_context(instance, self.field.attname):
                save_state(instance, source, target_value)
        except Exception:
            self._write_target(instance, source)
            raise

    def not_allowed(self, source: Any, target: Any) -> NoReturn:
        """Raise the primitive's standard ``TransitionNotAllowed`` for this field."""

        self._raise_not_allowed(source, target, "source-to-target pair is not allowed")

    def _normalize_graph(self) -> dict[str, set[str]]:
        declared: dict[str, set[str]] = {}
        for source_spec, target_spec in self.graph.items():
            target_keys = {self._state_key(target) for target in _as_values(target_spec)}
            for source_key in self._source_keys(source_spec):
                declared.setdefault(source_key, set()).update(target_keys)
        return declared

    def _validate_declared_transition(self, spec: _TransitionSpec) -> None:
        if spec.policy is not None:
            if not self.policy_setting:
                raise ImproperlyConfigured(
                    f"{spec.name} marks {self.field.name} as a policy edge, but {self.name} "
                    "declares no policy_setting to resolve it."
                )
            return
        target_key = self._state_key(spec.target)
        for source_key in self._source_keys(spec.source):
            if target_key not in self._declared.get(source_key, set()):
                raise ImproperlyConfigured(
                    f"{spec.name} declares {self.field.name} from {source_key} "
                    f"to {target_key}, but that pair is not in {self.name}."
                )

    def _effective_allowed(self) -> dict[str, set[str]]:
        """Return the declared graph merged with the policy overlay."""

        effective = {source_key: set(targets) for source_key, targets in self._declared.items()}
        overlay = self._policy_overlay()
        for source, target in overlay.get("allow", ()):
            effective.setdefault(self._state_key(source), set()).add(self._state_key(target))
        for source, target in overlay.get("deny", ()):
            targets = effective.get(self._state_key(source))
            if targets is not None:
                targets.discard(self._state_key(target))
        return effective

    def _policy_overlay(self) -> Mapping[str, Any]:
        """Return the composed ``{allow, deny}`` overlay, validated, or empty when unset."""

        if not self.policy_setting:
            return {}
        overlay = getattr(settings, self.policy_setting, None)
        if overlay is None:
            return {}
        if not isinstance(overlay, Mapping):
            raise ImproperlyConfigured(
                f"settings.{self.policy_setting} must be a mapping with 'allow'/'deny' "
                "edge lists, one [source, target] pair each."
            )
        for verb in ("allow", "deny"):
            self._validate_overlay_edges(verb, overlay.get(verb, ()))
        return overlay

    def _validate_overlay_edges(self, verb: str, edges: Any) -> None:
        """Validate one overlay edge list: a sequence of ``[source, target]`` enum pairs."""

        if isinstance(edges, str) or not isinstance(edges, Sequence):
            raise ImproperlyConfigured(
                f"settings.{self.policy_setting}[{verb!r}] must be a list of [source, target] pairs."
            )
        choices_enum = self.field.choices_enum
        for edge in edges:
            if isinstance(edge, str) or not isinstance(edge, Sequence) or len(edge) != 2:
                raise ImproperlyConfigured(
                    f"settings.{self.policy_setting}[{verb!r}] edge {edge!r} must be a [source, target] pair."
                )
            for value in edge:
                if enum_member_for(choices_enum, value) is None:
                    raise ImproperlyConfigured(
                        f"settings.{self.policy_setting}[{verb!r}] edge {edge!r} names unknown state "
                        f"{value!r} for {self.field.name}."
                    )

    def _matches_field(self, field: StateField) -> bool:
        return field is self.field or (field.name == self.field.name and field.attname == self.field.attname)

    def _source_matches(self, source_spec: Any, source_key: str) -> bool:
        source_keys = self._source_keys(source_spec)
        return source_key in source_keys

    def _source_keys(self, source_spec: Any) -> tuple[str, ...]:
        return tuple(self._state_key(source) for source in _as_values(source_spec))

    def _state_key(self, value: Any) -> str:
        return _state_key(self.field, value)

    def write_state(self, instance: models.Model, target: Any, *, reason: str) -> None:
        """Write ``target`` in memory, bypassing the declared graph; the caller owns the save."""

        if not str(reason).strip():
            raise ValueError("StateTransitions.write_state() requires a reason.")
        self._write_target(instance, self.field.to_python(target))

    def assign(
        self,
        instance: models.Model,
        field: StateField,
        value: Any,
        load: Callable[[], Any],
    ) -> None:
        """Guard this declaration's model and its native descendants."""

        if not isinstance(instance, self.owner):
            # A scalar field copy does not opt its new model into domain policy.
            instance.__dict__[field.attname] = value
            return
        target = field.to_python(value)
        active = cast(StateTransitionsMixin, instance)._angee_transition_write_fields
        authorized = active is not None and field.attname in active
        if field.attname not in instance.__dict__:
            if instance._state.adding or authorized:
                instance.__dict__[field.attname] = target
                return
            load()

        source = instance.__dict__[field.attname]
        if authorized or _state_key(field, source) == _state_key(field, target):
            instance.__dict__[field.attname] = target
            return

        raise TransitionNotAllowed(_message(field, source, target, "direct assignment is not allowed"))

    def _write_target(self, instance: models.Model, target: Any) -> None:
        with self._allow_write(instance, {self.field.attname}):
            setattr(instance, self.field.attname, target)

    @classmethod
    @contextmanager
    def _reload_state(cls, instance: models.Model) -> Generator[None]:
        """Authorize guarded hydration inside the transition model capability."""

        fields = {declaration.field.attname for declaration in cls._iter_declarations(type(instance))}
        with cls._allow_write(instance, fields):
            yield

    @classmethod
    def copy_persisted_state(
        cls,
        instance: models.Model,
        source: models.Model,
        fields: Iterable[str],
    ) -> None:
        """Copy loaded field values from the owner's persisted copy of the same row."""

        if instance._meta.concrete_model is not source._meta.concrete_model:
            raise TypeError("Copy requires the same concrete model.")
        if instance.pk != source.pk:
            raise ValueError("Copy requires the same primary key.")
        if source._state.adding:
            raise ValueError("Copy requires a persisted source row.")
        model_fields = []
        for name in fields:
            field = source._meta.get_field(name)
            if not isinstance(field, models.Field):
                raise TypeError(f"{source._meta.label}.{name} is not a forward field.")
            model_fields.append(field)
        values = [(field, source.__dict__[field.attname]) for field in model_fields]
        guarded = cls.get_field_names(type(instance))
        with cls._allow_write(instance, {field.attname for field, _ in values if field.name in guarded}):
            for field, value in values:
                setattr(instance, field.attname, value)
                if isinstance(field, FieldCacheMixin) and field.is_cached(instance):
                    field.delete_cached_value(instance)

    @staticmethod
    @contextmanager
    def _allow_write(instance: models.Model, fields: set[str]) -> Generator[None]:
        """Authorize an owner write while preserving any enclosing context."""

        if not fields:
            yield
            return
        guarded = cast(StateTransitionsMixin, instance)
        previous = guarded._angee_transition_write_fields
        guarded._angee_transition_write_fields = (previous or set()) | fields
        try:
            yield
        finally:
            guarded._angee_transition_write_fields = previous

    def _raise_not_allowed(self, source: Any, target: Any, reason: str) -> NoReturn:
        raise TransitionNotAllowed(_message(self.field, source, target, reason))


@receiver(class_prepared, dispatch_uid="angee.state_transitions.donors")
def _bind_donor_state_guards(sender: type[models.Model], **kwargs: Any) -> None:
    """Bind abstract donor declarations to the final host's own field copies."""

    if not issubclass(sender, StateTransitionsMixin):
        return
    for declaration in StateTransitions._iter_declarations(sender):
        if declaration.field.model is declaration.owner:
            continue
        try:
            field = sender._meta.get_field(declaration.field.name)
        except FieldDoesNotExist as error:
            raise ImproperlyConfigured(
                f"{sender._meta.label}.{declaration.name} requires StateField {declaration.field.name!r}."
            ) from error
        if isinstance(field, StateField) and field.transition_guard is declaration:
            continue
        if not isinstance(field, StateField) or field.model is not sender:
            raise ImproperlyConfigured(
                f"{sender._meta.label}.{declaration.name} requires a local StateField {declaration.field.name!r}."
            )
        if field.transition_guard is not None and field.transition_guard is not declaration:
            raise ImproperlyConfigured(f"{sender._meta.label}.{field.name} has competing transition guards.")
        field.transition_guard = declaration


def _as_values(value: Any) -> tuple[Any, ...]:
    if isinstance(value, list | tuple | set | frozenset):
        return tuple(value)
    return (value,)


@contextmanager
def _transition_scope(instance: models.Model) -> Generator[None]:
    """Keep a nested hook's companion fields separate from its caller's."""
    guarded = cast(StateTransitionsMixin, instance)
    if get_transition_save_field(instance) is None:
        yield
        return
    previous = guarded.transition_fields
    guarded.transition_fields = frozenset()
    try:
        yield
    finally:
        guarded.transition_fields = previous


@contextmanager
def _transition_save_context(instance: models.Model, field_name: str) -> Generator[None]:
    """Expose this save's field and restore any enclosing transition context."""

    guarded = cast(StateTransitionsMixin, instance)
    previous = guarded._angee_transition_save
    guarded._angee_transition_save = field_name
    try:
        yield
    finally:
        guarded._angee_transition_save = previous


def get_transition_save_field(instance: models.Model) -> str | None:
    """Return the active transition-save field's attname, or ``None``."""

    return instance._angee_transition_save if isinstance(instance, StateTransitionsMixin) else None


def save_state(
    instance: models.Model,
    source: Any,
    target: Any,
) -> None:
    """Persist a transition-owned state change plus method-touched fields."""

    field_name = get_transition_save_field(instance)
    if field_name is None:
        raise ImproperlyConfigured("save_state must run as a StateTransitions on_success hook.")
    guarded = cast(StateTransitionsMixin, instance)
    fields = {field_name, *guarded.transition_fields}
    try:
        using = router.db_for_write(type(instance), instance=instance)
        with transaction.atomic(using=using):
            _verify_uncontended_source(instance, field_name, source, target, using)
            instance.save(using=using, update_fields=fields)
    finally:
        guarded.transition_fields = frozenset()


def _verify_uncontended_source(
    instance: models.Model, field_name: str, source: Any, target: Any, using: str,
) -> None:
    """Lock the row and reject a committed state that already left ``source``."""

    reader = type(instance)._base_manager.using(using).select_for_update()
    row = reader.filter(pk=instance.pk).values_list(field_name).first()
    field = cast(StateField, instance._meta.get_field(field_name))
    if row is None or _state_key(field, row[0]) != _state_key(field, source):
        raise TransitionNotAllowed(_message(field, source, target, "state changed under a concurrent transition"))


def _state_key(field: StateField, value: Any) -> str:
    return str(field.to_python(value))


def _message(field: StateField, source: Any, target: Any, reason: str) -> str:
    field_name = field.name or field.attname
    return (
        f"{field_name} transition from {_state_key(field, source)} "
        f"to {_state_key(field, target)} is not allowed: {reason}."
    )
