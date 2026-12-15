"""Declare and execute model-owned state transitions.

A model declares one graph per guarded StateField. A decorated method executes
under that graph and any settings overlay. Its body, target assignment and
success hook share one transaction. The hook owns persistence, with save_state
provided for ordinary Django writes.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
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
from angee.base.fields.state import StateField, enum_member_for
from angee.base.models.persistence import PersistenceMixin

Condition = Callable[[models.Model], bool]
SuccessHook = Callable[..., None]
TransitionMethod = Callable[..., Any]
type _Edge = tuple[str | None, str | None]


@dataclass(frozen=True)
class _PendingState:
    key: Any
    using: str | None
    edge: _Edge


@dataclass
class _Transition:
    field: StateField
    source: Any
    target: Any
    conditions: tuple[Condition, ...]
    on_success: SuccessHook | None
    policy: str | None
    name: str
    declaration: StateTransitions | None = None


def _spec(method: Any) -> _Transition | None:
    spec = getattr(method, "_angee_transition_spec", None)
    return spec if isinstance(spec, _Transition) else None


def transition(
    field: StateField, *, source: Any, target: Any,
    conditions: list[Condition] | tuple[Condition, ...] | None = None,
    on_success: SuccessHook | None = None, policy: str | None = None,
) -> Callable[[TransitionMethod], TransitionMethod]:
    """Declare a method that may move a guarded state from source to target."""

    def decorate(method: TransitionMethod) -> TransitionMethod:
        spec = _Transition(field, source, target, tuple(conditions or ()), on_success, policy, method.__qualname__)

        @wraps(method)
        def wrapped(instance: models.Model, *args: Any, **kwargs: Any) -> Any:
            if spec.declaration is None:
                raise ImproperlyConfigured(f"{spec.name} has no StateTransitions declaration for its field.")
            return spec.declaration.run(instance, spec, method, args, kwargs)

        setattr(wrapped, "_angee_transition_spec", spec)
        return wrapped

    return decorate


def _values(value: Any) -> Iterable[Any]:
    return value if isinstance(value, (list, tuple, set, frozenset)) else (value,)


def _state_key(field: StateField, value: Any) -> str | None:
    member = field.to_python(value)
    return str(member) if member is not None else None


def _refused(field: StateField, source: Any, target: Any, reason: str) -> NoReturn:
    before, after = _state_key(field, source), _state_key(field, target)
    raise TransitionNotAllowed(f"{field.name} transition from {before} to {after} is not allowed: {reason}.")


class StateTransitionsMixin(PersistenceMixin):
    """Hydrate guarded columns and admit writes through persistence-aware managers."""

    transition_fields: set[str] | frozenset[str] = frozenset()
    _state_writes: frozenset[str] = frozenset()
    _transition_save_field: str | None = None
    _pending_state: Mapping[str, _PendingState] = {}

    class Meta:
        abstract = True

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for declaration in StateTransitions._declarations(cls):
            # ModelBase installs field contributions after __init_subclass__.
            if cls.__dict__.get(declaration.field.name, declaration.field) is None:
                raise ImproperlyConfigured(f"{cls.__name__} cannot remove guarded StateField {declaration.field.name!r}.")
            declaration.revalidate_for(cls)

    @contextmanager
    def _allow_state_writes(self, fields: Iterable[str]) -> Iterator[None]:
        previous = self._state_writes
        self._state_writes = previous.union(fields)
        try:
            yield
        finally:
            self._state_writes = previous

    @contextmanager
    def _save_transition(self, field: str) -> Iterator[None]:
        previous = self._transition_save_field
        self._transition_save_field = field
        try:
            yield
        finally:
            self._transition_save_field = previous

    def refresh_from_db(
        self, using: str | None = None, fields: Iterable[str] | None = None,
        from_queryset: models.QuerySet[Any] | None = None,
    ) -> None:
        guarded = StateTransitions.get_field_names(type(self))
        selected = None if fields is None else tuple(fields)
        self._forget_pending(guarded if selected is None else selected)
        with self._allow_state_writes(guarded):
            super().refresh_from_db(using=using, fields=selected, from_queryset=from_queryset)

    def _forget_pending(self, fields: Iterable[str]) -> None:
        if self._pending_state:
            discarded = set(fields)
            self._pending_state = {name: plan for name, plan in self._pending_state.items() if name not in discarded}

    @classmethod
    def persistence_fields(cls, declaration: str) -> frozenset[str]:
        columns = super().persistence_fields(declaration)
        if declaration == "immutable_fields":
            return columns | StateTransitions.get_field_names(cls)
        return columns

    def validate_persistence(
        self, previous: models.Model | None, *, fields: frozenset[str], reason: str | None,
    ) -> None:
        """Authorize only the staged edge against the shared persistence lock."""
        allowed = self._allowed_immutable_fields
        try:
            for name in fields & StateTransitions.get_field_names(type(self)):
                field = cast(StateField, self._meta.get_field(name))
                plan = self._pending_state.get(name)
                proposed = getattr(self, name)
                if previous is None:
                    if not self._state.adding:
                        _refused(field, None, proposed, "the persisted row disappeared")
                    continue
                committed = getattr(previous, name)
                actual = (_state_key(field, committed), _state_key(field, proposed))
                if plan is None:
                    if actual[0] != actual[1]:
                        _refused(field, committed, proposed, "a guarded write requires a model transition")
                elif (plan.key, plan.using) != (previous.pk, previous._state.db):
                    _refused(field, committed, proposed, "the transition belongs to another row")
                elif plan.edge != actual:
                    _refused(field, committed, proposed, "state changed under a concurrent transition")
                else:
                    self._allowed_immutable_fields |= {name}
            super().validate_persistence(previous, fields=fields, reason=reason)
        finally:
            self._allowed_immutable_fields = allowed

    def _validate_persistence_save(
        self, *, using: str, reason: str | None, force_insert: bool, update_fields: frozenset[str] | None,
    ) -> None:
        try:
            super()._validate_persistence_save(
                using=using, reason=reason, force_insert=force_insert, update_fields=update_fields,
            )
        finally:
            self._pending_state = {}


class StateTransitions:
    """One guarded field, its declared edges, and an optional live settings overlay."""

    def __init__(self, field: StateField, graph: Mapping[Any, Any], policy_setting: str | None = None) -> None:
        if not isinstance(field, StateField):
            raise TypeError("StateTransitions can guard only a StateField.")
        self.field = field
        self.graph = graph
        self.policy_setting = policy_setting
        self.name = ""

    def contribute_to_class(self, cls: type[models.Model], name: str) -> None:
        field_owner = getattr(self.field, "model", None)
        if field_owner is None or (field_owner is not cls and not (cls._meta.abstract and field_owner._meta.abstract)):
            raise ImproperlyConfigured(f"{cls.__name__}.{name} must follow a local or abstract source StateField.")
        if not issubclass(cls, StateTransitionsMixin):
            raise ImproperlyConfigured(f"{cls._meta.label} must inherit StateTransitionsMixin to host StateTransitions.")

        self.owner = cls
        self.name = name
        self._edges = self._declared_edges()
        if field_owner is cls:
            if self.field.transition_guard is not None:
                raise ImproperlyConfigured(f"{cls._meta.label}.{self.field.name} has competing transition guards.")
            self.field.transition_guard = self
        setattr(cls, name, self)
        for method in vars(cls).values():
            spec = _spec(method)
            if spec is not None and spec.field.name == self.field.name:
                self._validate(spec)
                spec.declaration = self

    @staticmethod
    def _declarations(model: type[models.Model]) -> Iterator[StateTransitions]:
        seen: set[StateTransitions] = set()
        for owner in model.__mro__:
            for value in vars(owner).values():
                if isinstance(value, StateTransitions) and value not in seen:
                    seen.add(value)
                    yield value

    @classmethod
    def get_field_names(cls, model: type[models.Model]) -> frozenset[str]:
        """Return guarded columns contributed to this model by its MRO."""
        return frozenset(declaration.field.name for declaration in cls._declarations(model))

    def revalidate_for(self, cls: type[models.Model]) -> None:
        """Validate inherited transition methods against this declaration's graph."""
        seen: set[str] = set()
        for owner in cls.__mro__:
            for name, method in vars(owner).items():
                if name in seen:
                    continue
                spec = _spec(method)
                if spec is not None and spec.field.name == self.field.name:
                    self._validate(spec)
                    seen.add(name)

    def _declared_edges(self) -> set[_Edge]:
        return {
            (_state_key(self.field, source), _state_key(self.field, target))
            for starts, ends in self.graph.items()
            for source in _values(starts)
            for target in _values(ends)
        }

    def _validate(self, spec: _Transition) -> None:
        if spec.policy is not None:
            if not self.policy_setting:
                raise ImproperlyConfigured(f"{spec.name} requires a policy_setting on {self.name}.")
            return
        end = _state_key(self.field, spec.target)
        for source in _values(spec.source):
            start = _state_key(self.field, source)
            if (start, end) not in self._edges:
                raise ImproperlyConfigured(
                    f"{spec.name} declares {self.field.name} from {start} to {end}, "
                    f"but that pair is not in {self.name}."
                )

    def _overlay(self, overlay: Mapping[str, Any], verb: str) -> set[_Edge]:
        label = f"settings.{self.policy_setting}[{verb!r}]"
        raw_edges = overlay.get(verb, ())
        if not isinstance(raw_edges, Sequence) or isinstance(raw_edges, str):
            raise ImproperlyConfigured(f"{label} must be a list of [source, target] pairs.")
        edges: set[_Edge] = set()
        for edge in raw_edges:
            if not isinstance(edge, Sequence) or isinstance(edge, str) or len(edge) != 2:
                raise ImproperlyConfigured(f"{label} edge {edge!r} must be a [source, target] pair.")
            for value in edge:
                if enum_member_for(self.field.choices_enum, value) is None:
                    raise ImproperlyConfigured(
                        f"{label} edge {edge!r} names unknown state {value!r} for {self.field.name}."
                    )
            edges.add((_state_key(self.field, edge[0]), _state_key(self.field, edge[1])))
        return edges

    def _effective_edges(self) -> set[_Edge]:
        overlay = getattr(settings, self.policy_setting, None) if self.policy_setting else None
        if overlay is None:
            return self._edges
        if not isinstance(overlay, Mapping):
            raise ImproperlyConfigured(f"settings.{self.policy_setting} must be a mapping with allow and deny edges.")
        return (self._edges | self._overlay(overlay, "allow")) - self._overlay(overlay, "deny")

    def _admit(self, instance: models.Model, spec: _Transition) -> tuple[Any, Any]:
        source = self.field.to_python(getattr(instance, self.field.attname))
        target = self.field.to_python(spec.target)
        start, end = _state_key(self.field, source), _state_key(self.field, target)
        edges = self._effective_edges()
        sources = {_state_key(self.field, value) for value in _values(spec.source)}
        if start not in sources or (start, end) not in edges:
            self.not_allowed(source, target)
        if not all(condition(instance) for condition in spec.conditions):
            _refused(self.field, source, target, "condition returned false")
        return source, target

    def can_run(self, instance: models.Model, method_name: str) -> bool:
        """Evaluate the graph and pure conditions of a declared method."""
        spec = _spec(getattr(type(instance), method_name))
        if spec is None or spec.declaration is not self:
            raise ImproperlyConfigured(f"{method_name!r} is not a transition guarded by {self.name}.")
        try:
            self._admit(instance, spec)
        except TransitionNotAllowed:
            return False
        return True

    def run(
        self, instance: models.Model, spec: _Transition, method: TransitionMethod,
        args: tuple[Any, ...], kwargs: dict[str, Any],
    ) -> Any:
        """Execute a transition body, guarded target write and success hook atomically."""
        row = cast(StateTransitionsMixin, instance)
        source, target = self._admit(row, spec)
        name = self.field.attname
        alias = router.db_for_write(type(row), instance=row)
        try:
            with transaction.atomic(using=alias):
                result = method(row, *args, **kwargs)
                self._stage_state(row, _state_key(self.field, source), target)
                if spec.on_success is not None:
                    with row._save_transition(name):
                        spec.on_success(row, source, target)
        except BaseException:
            row._forget_pending((name,))
            self._set_state(row, source)
            raise
        return result

    def not_allowed(self, source: Any, target: Any) -> NoReturn:
        """Raise the standard refusal for a source-to-target pair."""
        _refused(self.field, source, target, "source-to-target pair is not allowed")

    def assign(
        self, instance: models.Model, field: StateField, value: Any, load: Callable[[], Any],
    ) -> None:
        """Admit native hydration, idempotent normalization and explicit owner writes."""
        stored = instance.__dict__
        column = field.attname
        if not isinstance(instance, self.owner):
            stored[column] = value
            return
        row = cast(StateTransitionsMixin, instance)
        target = field.to_python(value)
        if column in row._state_writes or (row._state.adding and column not in stored):
            stored[column] = target
            return
        source = stored[column] if column in stored else load()
        if _state_key(field, source) != _state_key(field, target):
            _refused(field, source, target, "direct assignment is not allowed")
        stored[column] = target

    @contextmanager
    def hydrate(self, instances: Sequence[models.Model], field: StateField) -> Iterator[None]:
        """Authorize Django's native batch hydration on its peer instances."""
        with ExitStack() as stack:
            for instance in instances:
                if isinstance(instance, StateTransitionsMixin):
                    if field.attname not in vars(instance):
                        instance._forget_pending((field.attname,))
                    stack.enter_context(instance._allow_state_writes((field.attname,)))
            yield

    def _set_state(self, row: StateTransitionsMixin, target: Any) -> None:
        with row._allow_state_writes((self.field.attname,)):
            setattr(row, self.field.attname, target)

    def _stage_state(self, row: StateTransitionsMixin, source: str | None, target: Any) -> None:
        self._set_state(row, target)
        if not row._state.adding:
            edge = (source, _state_key(self.field, target))
            plan = _PendingState(row.pk, row._state.db, edge)
            row._pending_state = {**row._pending_state, self.field.attname: plan}

    def write_state(self, instance: models.Model, target: Any, *, reason: str) -> None:
        """Change the state in memory for an owning verb that performs its own save."""
        if not str(reason).strip():
            raise ValueError("StateTransitions.write_state() requires a reason.")
        row = cast(StateTransitionsMixin, instance)
        name = self.field.attname
        source = _state_key(self.field, getattr(row, name))
        projected = row._pending_state.get(name)
        if projected is not None and source == projected.edge[1]:
            # A subsequent projection keeps the original committed source.
            source = projected.edge[0]
        self._stage_state(row, source, target)

    def force_state(self, instance: models.Model, target: Any, *, reason: str) -> None:
        """Reconcile a state outside the transition graph and save a persisted row."""
        if not str(reason).strip():
            raise ValueError("StateTransitions.force_state() requires a reason.")
        row = cast(StateTransitionsMixin, instance)
        source = self.field.to_python(getattr(row, self.field.attname))
        value = self.field.to_python(target)
        self._stage_state(row, _state_key(self.field, source), value)
        if row._state.adding:
            row.transition_fields = frozenset()
            return
        try:
            with row._save_transition(self.field.attname):
                save_state(row, source, value)
        except BaseException:
            row._forget_pending((self.field.attname,))
            self._set_state(row, source)
            raise

    @classmethod
    def copy_persisted_state(cls, instance: models.Model, source: models.Model, fields: Iterable[str]) -> None:
        """Copy loaded columns from the same persisted row through their descriptors."""
        if instance._meta.concrete_model is not source._meta.concrete_model:
            raise TypeError("Copy requires the same concrete model.")
        if instance.pk != source.pk:
            raise ValueError("Copy requires the same primary key.")
        if source._state.adding:
            raise ValueError("Copy requires a persisted source row.")

        values = []
        for name in fields:
            field = source._meta.get_field(name)
            if not isinstance(field, models.Field) or not field.concrete:
                raise TypeError(f"{source._meta.label}.{name} is not a forward field.")
            values.append((field, source.__dict__[field.attname]))
        if isinstance(instance, StateTransitionsMixin):
            instance._forget_pending(field.attname for field, _ in values)
            with instance._allow_state_writes(cls.get_field_names(type(instance))):
                _copy_columns(instance, values)
        else:
            _copy_columns(instance, values)


def _copy_columns(instance: models.Model, values: list[tuple[models.Field, Any]]) -> None:
    for field, value in values:
        setattr(instance, field.attname, value)
        if isinstance(field, FieldCacheMixin) and field.is_cached(instance):
            field.delete_cached_value(instance)


@receiver(class_prepared, dispatch_uid="angee.state_transitions.donors")
def _bind_state_guards(sender: type[models.Model], **kwargs: Any) -> None:
    """Attach each declaration to its finalized Django field, including donor copies."""
    if not issubclass(sender, StateTransitionsMixin):
        return
    for declaration in StateTransitions._declarations(sender):
        name = declaration.field.name
        try:
            field = sender._meta.get_field(name)
        except FieldDoesNotExist as error:
            raise ImproperlyConfigured(f"{sender._meta.label}.{declaration.name} requires StateField {name!r}.") from error
        if not isinstance(field, StateField):
            raise ImproperlyConfigured(f"{sender._meta.label}.{declaration.name} requires StateField {name!r}.")
        if field.transition_guard is declaration:
            continue
        if field.transition_guard is not None or (
            field.model is not sender and declaration.field.model is not declaration.owner
        ):
            raise ImproperlyConfigured(f"{sender._meta.label}.{name} has competing transition guards.")
        field.transition_guard = declaration


def get_transition_save_field(instance: models.Model) -> str | None:
    """Return the active success hook's field attname, if any."""
    return instance._transition_save_field if isinstance(instance, StateTransitionsMixin) else None


def save_state(instance: models.Model, source: Any, target: Any) -> None:
    """Write the guarded state and companion fields after verifying the locked source."""
    name = get_transition_save_field(instance)
    if name is None or not isinstance(instance, StateTransitionsMixin):
        raise ImproperlyConfigured("save_state must run as a StateTransitions on_success hook.")
    field = cast(StateField, instance._meta.get_field(name))
    try:
        edge = (_state_key(field, source), _state_key(field, target))
        plan = instance._pending_state.get(name)
        if plan is None or plan.edge != edge:
            _refused(field, source, target, "no matching state change is pending")
        # Persistence verifies the source on the committed row under the write lock.
        instance.save(update_fields={name, *instance.transition_fields})
    finally:
        instance.transition_fields = frozenset()
