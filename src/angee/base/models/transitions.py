"""Guarded transition methods for ``StateField`` columns.

API contract:

``StateTransitions(field, graph, policy_setting=None)`` opts one ``StateField``
on a ``StateTransitionsMixin`` host into guarding and binds it to the declared
source-to-target graph. Graph keys are source values or source lists; graph
values are target values or target lists.
Values are normalized through the field, so callers may use enum members, stored
values, or the enum member names the field accepts.

``policy_setting`` names a composed Django settings key holding a policy overlay
``{"allow": [[source, target], ...], "deny": [[source, target], ...]}`` whose edge
values are enum values (strings). The overlay is merged over the declared graph
when a transition runs — ``allow`` adds edges, ``deny`` removes them, deny winning
over allow — so a deployment enables or disables specific edges through composed
settings (autoconfig defaults overridden by the project ``settings.yaml``) with no
code change. Reading the overlay at call time is what lets composed settings and
test overrides take effect.

``@transition(field, source=..., target=..., conditions=[...], on_success=...,
policy=...)`` decorates the model's own transition methods. ``source`` is a single
value or a list of values. Conditions are pure ``condition(instance)`` callables;
a false condition raises ``TransitionNotAllowed`` and the method body does not run.
``on_success`` is an explicit ``hook(instance, source, target)`` callback; there is
no signal dispatch. ``policy`` marks a transition whose edge is governed by the
declaration's ``policy_setting``: such an edge need not appear in the declared
graph (it may be default-disabled), so class construction does not require it, and
calling the method while the policy leaves the edge disabled raises
``TransitionNotAllowed``. A policy-enabled edge still runs the declared guards and
conditions. Model methods and their callers own the exposed actions.

The decorated method body runs after the source/graph/condition checks and before
the target write. The primitive owns the state write and then calls
``on_success``. Persistence is explicit: ``save_state`` writes the state together
with ``StateTransitionsMixin.transition_fields`` supplied by the method body.
Illegal transitions raise ``TransitionNotAllowed`` with the field, source, and
target in the message.
The body, target write and success hook share one ``transaction.atomic``, so a
hook failure rolls back the body's database writes too. Existing outer
transactions compose through Django savepoints; commit callbacks wait for the
outermost transaction.

``get_transition_save_field(instance)`` exposes the active save context's field
attname, or ``None``, for model save guards without inspecting private markers.

``StateTransitions.get_field_names(model)`` returns the names of fields guarded
by declarations on the model or its ancestors, including multi-table parents.

``StateTransitions.copy_persisted_state(instance, source, fields)`` copies named
fields, including guarded state, from an owner's persisted copy of the same row.
It asserts the same concrete model and primary key and a persisted source
(``not source._state.adding``). All requested values must already be loaded on
``source``; a deferred value raises ``KeyError`` before any copy. It uses normal
field descriptors and invalidates relation caches without querying or saving.
Use ``refresh_from_db`` for native database reloads; its authorization is private.

Direct Python assignment to a guarded field is rejected at descriptor level after
initial model construction, including on composed and inherited concrete models.
The descriptor still permits initial loading,
idempotent field normalization, and the primitive's own target write, so existing
``StateField`` users are untouched unless they declare ``StateTransitions``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
from typing import Any, NoReturn, cast

from django.conf import settings
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured
from django.db import models, transaction
from django.db.models.fields.mixins import FieldCacheMixin
from django.db.models.signals import class_prepared
from django.dispatch import receiver

from angee.base.exceptions import TransitionNotAllowed
from angee.base.fields.state import StateField, enum_member_for
from angee.base.models.persistence import PersistenceMixin
from angee.base.querysets import AngeeQuerySetMixin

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
    """Decorate a model method as a guarded transition for ``field``.

    The matching ``StateTransitions`` declaration validates the source and target
    against its declared graph when the model class is built. At call time the
    wrapper checks the current source against the policy-merged graph, evaluates
    pure conditions, runs the method body, writes the target state, and invokes the
    explicit success hook. The ``save_state`` is the common ``on_success`` hook for
    ordinary models that persist the transitioned state plus fields touched by the
    method body. ``policy`` marks a policy-governed edge (see the module docstring):
    it is validated against the declaration's ``policy_setting`` overlay at call
    time rather than required in the declared graph at class-build time.
    """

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


class StateTransitionsMixin(PersistenceMixin):
    """Own guarded hydration, declarations and companion fields for state saves.

    Assign ``transition_fields`` to the names of extra fields the next
    ``save_state`` must write with the guarded state. It defaults to an immutable
    empty set. The save hook consumes these names and resets the attribute to an
    empty ``frozenset`` even when its concurrency check or save fails. Readers
    may inspect it during the save; callers replace it, never delete it.
    ``force_state`` uses the same contract for saved rows and clears it after
    an unsaved in-memory write. Other saves do not consume it.
    """

    transition_fields: set[str] | frozenset[str] = frozenset()
    _angee_transition_write_fields: set[str] | None = None
    _angee_transition_save: str | None = None
    _angee_locked_source: tuple[int, Any, str, Any] | None = None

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
    """Declaration that guards one ``StateField`` and its model methods.

    Declare this in the model body after the field it guards:

    ``status_transitions = StateTransitions(status, {Status.DRAFT: [Status.READY]})``

    Then decorate the model's own methods with ``@transition(status, ...)``.
    An abstract donor may reference another abstract source's field. Django's
    ``class_prepared`` binds that guard only to concrete hosts composing the donor;
    the source field and hosts without the donor remain unchanged.
    The field's native descriptor guards assignment; the declaration and
    ``StateTransitionsMixin`` validate decorated methods against the
    source-to-target graph during class construction. An optional ``policy_setting``
    names a composed settings key whose overlay enables or disables edges over
    that graph at call time (see the module docstring). It
    is intentionally local to the model class: no global registry, no off-model
    flow object, and no hidden success dispatch.
    """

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
        """Re-run this declaration's class-build validation against ``cls``'s MRO.

        ``contribute_to_class`` validates only the *declaring* class's own methods.
        The native model capability validates each final class at subclass
        creation; field cloning carries its descriptor and declaration. The complete
        MRO must satisfy the same class-build checks —
        every reachable ``@transition`` method still guards a declared or policy
        edge. It validates without mutating ``cls`` (no descriptor install).

        Deliberately stricter than runtime dispatch: at call time a decorated
        method runs under its *own* bound declaration (``spec.declaration``), but
        here every reachable spec that matches this declaration's field is checked
        against *this* declaration's graph — including one bound to another
        declaration for the same field. This over-approximation is what gives the
        composition check teeth: it rejects a reorder that brings a transition method and
        a narrower same-field declaration together, at build time, rather than
        trusting the emitted MRO to dispatch it to a graph that happens to allow
        it. With the usual single declaration per field the two are equivalent (a
        field's specs are all bound to the one declaration that guards it).
        """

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

    @contextmanager
    def lock_rows[T: StateTransitionsMixin](self, rows: AngeeQuerySetMixin[T]) -> Iterator[tuple[T, ...]]:
        """Lock the whole batch in primary-key order before transitioning any row.

        Use each returned instance as the sole writer of this state in the
        scope. Its first save verifies the source against the locking read.
        Deferred states, copies and later saves get the usual check.
        """

        field = self.field.attname
        selection = rows.lock_if_supported().order_by("pk")
        with transaction.atomic(using=selection.db, savepoint=False):
            locked = tuple(selection)
            try:
                for row in locked:
                    if field in row.__dict__:
                        row._angee_locked_source = (id(row), row.pk, field, row.__dict__[field])
                yield locked
            finally:
                for row in locked:
                    row._angee_locked_source = None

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

        with transaction.atomic():
            result = method(instance, *args, **kwargs)
            self._write_target(instance, target)
            if spec.on_success is not None:
                with _transition_save_context(instance, self.field.attname):
                    spec.on_success(instance, source, target)
        return result

    def can_run(self, instance: models.Model, method_name: str) -> bool:
        """Project a declared method's source, effective graph and pure conditions.

        Does not invoke the method, mutate state, save or grant permission.
        Permission and any method-body admissions remain with the model owner.
        """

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
        """Force this field to ``target`` while bypassing the declared graph.

        This is the explicit escape hatch for state targets that are data-dependent
        rather than graph-derived: recovery code may need to reconcile a lifecycle
        from persisted external resource names, and unsaved instances may need an
        initial target before the row exists. It still uses the same guarded field
        write and, for saved rows, the same ``save_state`` concurrency check as a
        declared transition. Callers must pass a concrete ``reason`` so every graph
        bypass is greppable and intentional.
        """

        if not str(reason).strip():
            raise ValueError("StateTransitions.force_state() requires a reason.")
        source = self.field.to_python(getattr(instance, self.field.attname))
        target_value = self.field.to_python(target)
        self._write_target(instance, target_value)
        if instance.pk is None:
            # Unsaved row: the in-memory write is the whole operation, so a
            # caller-set transition_fields must not leak into a later
            # save_state on the same instance (saved-row-only contract).
            cast(StateTransitionsMixin, instance).transition_fields = frozenset()
            return
        try:
            with _transition_save_context(instance, self.field.attname):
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
        """Return the declared graph merged with the policy overlay.

        ``allow`` edges are added and ``deny`` edges removed (deny winning), read
        from composed settings on each call so ``settings.yaml`` overrides and test
        overrides take effect without rebuilding the declaration.
        """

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
        """Return the composed ``{allow, deny}`` overlay, validated, or empty when unset.

        The overlay is settings-supplied, so its shape is validated here — before
        ``_effective_allowed`` unpacks it mid-transition — and every edge value is
        checked against the guarded field's enum, so a malformed pair or an unknown
        state fails fast with an ``ImproperlyConfigured`` that names the setting
        rather than raising an opaque error while a transition is running.
        """

        if not self.policy_setting:
            return {}
        overlay = getattr(settings, self.policy_setting)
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
        """Write ``target`` in memory, bypassing the declared graph; the caller owns the save.

        The in-memory half of :meth:`force_state`, for an owner that already
        persists the row itself in one write with the other facts it applies: an
        aspect apply mirroring a system of record's state. ``reason`` keeps every
        graph bypass greppable and intentional.
        """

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
    def _reload_state(cls, instance: models.Model) -> Iterator[None]:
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
        """Copy loaded field values from the owner's persisted copy of the same row.

        Both instances must have the same concrete model and primary key, and
        ``source`` must be a row loaded by a queryset. Every named field must
        already be loaded; copying never queries or saves. Relation caches are
        invalidated through Django's field API. Transition and recovery writes
        remain separate.
        """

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
    def _allow_write(instance: models.Model, fields: set[str]) -> Iterator[None]:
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
def _transition_save_context(instance: models.Model, field_name: str) -> Iterator[None]:
    """Expose this save's field and restore any enclosing transition context."""

    guarded = cast(StateTransitionsMixin, instance)
    previous = guarded._angee_transition_save
    guarded._angee_transition_save = field_name
    try:
        yield
    finally:
        guarded._angee_transition_save = previous


def get_transition_save_field(instance: models.Model) -> str | None:
    """Return the active transition-save field's attname, or ``None``.

    The context spans the success hook (including ``save_state``) or a saved-row
    ``force_state`` save, not the transition body. A nested transition on the same
    instance retains the outer context until its own hook begins, then restores
    it when that hook exits, including on failure.
    """

    return instance._angee_transition_save if isinstance(instance, StateTransitionsMixin) else None


def save_state(
    instance: models.Model,
    source: Any,
    target: Any,
) -> None:
    """Persist a transition-owned state change plus method-touched fields.

    The guard compares the state read under lock with ``source`` and raises
    :class:`TransitionNotAllowed` if they differ. ``StateTransitions.lock_rows``
    supplies that read for the first transition of each locked state.
    The guard and ``instance.save`` share one transaction. The native save
    performs the write so ``post_save`` receivers, audit stamping, ``changes``
    publishers and pre-save change trackers observe the real transition.
    ``StateTransitionsMixin.transition_fields`` supplies companion field names
    and is reset after the attempt, whether the guard and save succeed or fail.
    """

    field_name = get_transition_save_field(instance)
    if field_name is None:
        raise ImproperlyConfigured("save_state must run as a StateTransitions on_success hook.")
    guarded = cast(StateTransitionsMixin, instance)
    fields = {field_name, *guarded.transition_fields}
    try:
        with transaction.atomic():
            _verify_uncontended_source(guarded, field_name, source, target)
            instance.save(update_fields=fields)
    finally:
        guarded.transition_fields = frozenset()


def _verify_uncontended_source(instance: StateTransitionsMixin, field_name: str, source: Any, target: Any) -> None:
    """Consume the matching locking read once, otherwise lock and read this row."""

    match instance._angee_locked_source:
        case (identity, pk, name, committed) if identity == id(instance) and pk == instance.pk and name == field_name:
            instance._angee_locked_source = None
        case _:
            reader = type(instance).system_queryset(lock=("self",))
            committed = reader.filter(pk=instance.pk).values_list(field_name, flat=True).first()
    field = cast(StateField, instance._meta.get_field(field_name))
    if _state_key(field, committed) != _state_key(field, source):
        raise TransitionNotAllowed(_message(field, source, target, "state changed under a concurrent transition"))


def _state_key(field: StateField, value: Any) -> str:
    return str(field.to_python(value))


def _message(field: StateField, source: Any, target: Any, reason: str) -> str:
    field_name = field.name or field.attname
    return (
        f"{field_name} transition from {_state_key(field, source)} "
        f"to {_state_key(field, target)} is not allowed: {reason}."
    )
