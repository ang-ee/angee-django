"""REBAC read gating for GraphQL schema surfaces and change payloads."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from typing import Any

from django.apps import apps
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured
from django.db import models, router
from rebac import ObjectRef, SubjectRef, current_actor, evaluator_scope
from rebac.backends import backend
from rebac.field_visibility import check_field_access, gated_read_fields, visible_id_sets
from rebac.resources import model_for_resource_type, model_resource_type
from rebac.schema import Definition
from rebac.schema.walker import field_gated_actions

from angee.base.models.identity import instance_from_public_id, user_subject_ref
from angee.base.models.parent_access import ParentAccessMixin
from angee.base.models.trash import TrashMixin
from angee.base.querysets import require_rebac_queryset
from angee.base.rebac_schema import effective_rebac_definition
from angee.graphql.data.contracts import DataResourceMetadata
from angee.graphql.events import ChangeEvent, ChangePayload


def warm_read_scopes(resources: Iterable[DataResourceMetadata]) -> None:
    """Compile each REBAC resource's read scope for a signed-in user, so no request pays the first compile.

    REBAC compiles a whole permission to learn whether its constant arms hold
    outright, once per policy and actor shape, and keeps the answer on the policy;
    every signed-in user, admin or member, has one shape, so the first signed-in
    read of each model in a process pays for it (about half a second for a person).
    Each scope is compiled here through the backend's ``queryset_filter``, inside
    one evaluator scope as a request compiles it, on the model's read database,
    for a user subject whose placeholder id 0 is canonical for the integer key and
    names no row a sequence assigns. The scopes are never run: compiling them only
    reads the policy and the grants that name the placeholder. A newly published
    policy (``rebac sync`` on a running stack) starts without the answers, and the
    statements compiled for each grant profile stay first-use.
    """

    actor = user_subject_ref(user_id=0)
    scoped = dict.fromkeys(resource.model for resource in resources if resource.model and resource.resource_type)
    with evaluator_scope():
        for model in scoped:
            if issubclass(model, ParentAccessMixin):
                # Its actual parent types are discovered at read time. Warming the
                # reference union would compile the very scope this owner avoids.
                continue
            # Explicit trash reads compose delete permission with the normal row scope.
            for action in ("read", "delete") if issubclass(model, TrashMixin) else ("read",):
                backend().queryset_filter(model=model, subject=actor, action=action, using=router.db_for_read(model))


def actor_can_read(resource: ObjectRef) -> bool:
    """Return whether the current actor holds ``read`` on ``resource``.

    The GraphQL-layer read gate for surfaces that anchor visibility on a single
    REBAC object rather than a per-model resource (e.g. the platform console's
    ``platform/explorer`` anchor, the operator daemon's ``operator/connection``
    anchor). Callers pass their own anchor as ``resource`` so each surface keeps
    its anchor explicit; an actorless request (no authenticated subject) reads as
    not allowed.
    """

    actor = current_actor()
    if actor is None:
        return False
    return check_field_access(backend(), subject=actor, action="read", resource=resource).allowed


def assert_no_gated_read_fields(
    model: type[models.Model], field_names: Iterable[str], owner: str, reason: str, *,
    definition_for: Callable[[type[models.Model]], Definition | None] = effective_rebac_definition,
) -> None:
    if gated := sorted(
        name for name in set(field_names) if is_gated_read_axis(model, name, definition_for=definition_for)
    ):
        raise ImproperlyConfigured(f"{model._meta.label}: {owner} {gated} are field-gated reads; {reason}")


def is_gated_read_axis(
    model: type[models.Model], axis: str, *,
    definition_for: Callable[[type[models.Model]], Definition | None] = effective_rebac_definition,
) -> bool:
    """Whether a (possibly relation-leaf) group-by axis reads a field-gated column.

    A dotted axis (``party__display_name``) is never a field on ``model``, so it
    would slip past a same-model check; walk its forward to-one relations to the
    leaf model and gate-check the leaf there — a gated read reached through a
    relation leaks owner-only values into bucket keys exactly as a direct one does.
    """

    *path, leaf = axis.split("__")
    leaf_model: type[models.Model] = model
    for step in path:
        field_name = step.split(".", maxsplit=1)[0]
        if field_name in _gated_read_fields(leaf_model, definition_for=definition_for):
            return True
        try:
            field = leaf_model._meta.get_field(field_name)
        except FieldDoesNotExist:
            return False
        related = field.related_model
        if related is None:
            return False
        leaf_model = related
    return leaf.split(".", maxsplit=1)[0] in _gated_read_fields(leaf_model, definition_for=definition_for)


def _gated_read_fields(
    model: type[models.Model], *, definition_for: Callable[[type[models.Model]], Definition | None],
) -> frozenset[str]:
    """Resolve native gate declarations through the caller's policy authority."""

    definition = definition_for(model)
    if definition is None:
        # Untyped models cannot cause the backend helper to resolve a schema, and
        # retaining that empty fast path keeps synthetic callers injectable.
        return gated_read_fields(model) if not model_resource_type(model) else frozenset()
    prefix = "read__"
    fields = {
        field_name
        for action in field_gated_actions(definition, "read")
        if (field_name := _model_field_name(model, action.removeprefix(prefix))) is not None
    }
    return frozenset(fields)


def _model_field_name(model: type[models.Model], name: str) -> str | None:
    """Resolve a declared field action to its canonical Django field name."""

    if name == "pk":
        pk = model._meta.pk
        return pk.name if pk is not None else None
    try:
        field = model._meta.get_field(name)
    except FieldDoesNotExist:
        return next(
            (
                candidate.name
                for candidate in model._meta.concrete_fields
                if candidate.attname == name
            ),
            None,
        )
    return field.name if field is not None and field.concrete else None


class ChangeReadGate:
    """Filter and redact change payloads for one model and actor."""

    def __init__(
        self,
        model: type[models.Model],
        actor: SubjectRef,
    ) -> None:
        """Resolve model authorization facts for ``actor`` once."""

        self.model = model
        self.actor = actor
        self.resource_type = model_resource_type(model)
        self.gated_fields = gated_read_fields(model)
        self.active_backend = backend()

    def filter(
        self,
        payload: Mapping[str, Any] | ChangePayload,
    ) -> ChangeEvent | None:
        """Return a readable change event, or ``None`` when hidden."""

        change = self._change(payload)
        if not self.resource_type:
            return self._emit(change)

        resource = change.read_resource or ObjectRef(self.resource_type, change.resource_identifier)
        parent_model = model_for_resource_type(resource.resource_type)
        if parent_model is not None and issubclass(parent_model, ParentAccessMixin):
            row = parent_model._base_manager.filter(pk=resource.resource_id).first()
            if row is None or not row.with_actor(self.actor).has_access("read"):
                return None
            return self._emit(change)
        allowed = check_field_access(
            self.active_backend,
            subject=self.actor,
            action="read",
            resource=resource,
        )
        if not allowed.allowed:
            return None
        return self._emit(change)

    def _change(
        self,
        payload: Mapping[str, Any] | ChangePayload,
    ) -> ChangePayload:
        """Normalize one channel value into the gate's policy input."""

        return payload if isinstance(payload, ChangePayload) else ChangePayload.from_mapping(payload)

    def _emit(self, change: ChangePayload) -> ChangeEvent:
        """Redact one policy-approved change and project its GraphQL event."""

        change = self._filter_related_records(change)
        if not self.resource_type:
            return ChangeEvent.from_payload(change)
        resource = ObjectRef(self.resource_type, change.resource_identifier)
        return ChangeEvent.from_payload(self._redact(change, resource))

    def _filter_related_records(self, change: ChangePayload) -> ChangePayload:
        """Retain only canonical related rows readable by this subscriber."""

        readable = []
        for reference in change.related_records:
            try:
                model = apps.get_model(reference.model)
            except (LookupError, ValueError):
                continue
            scope = require_rebac_queryset(model, actor=self.actor).with_action("read")
            if instance_from_public_id(model, reference.id, queryset=scope) is not None:
                readable.append(reference)
        return replace(change, related_records=tuple(readable))

    def _redact(
        self,
        payload: ChangePayload,
        resource: ObjectRef,
    ) -> ChangePayload:
        """Return ``payload`` with unreadable field-gated values removed.

        The resource-level ``read`` check already decided whether the actor may
        receive this delivery. Changed field-gated values are then decided
        together by the upstream batch that redacts ordinary query rows: one
        statement per distinct ``read__<field>`` permission, so a row-readable
        actor keeps fields it may read and loses only denied ones.

        The batch returns definite holds only, so a conditional answer redacts the
        field. Query rows agree only under REBAC's default
        ``REBAC_FIELD_READ_FAIL_CLOSED_ON_CONDITIONAL = True``; ``angee.E024``
        refuses caveated relations, so no field decision here is conditional.
        """

        if not self.gated_fields or payload.changed_fields is None:
            return payload

        fields = frozenset(payload.changed_fields) & self.gated_fields
        visible = visible_id_sets(
            model=self.model,
            actor=self.actor,
            fields=fields,
            resource_ids=(resource.resource_id,),
            active_backend=self.active_backend,
        )
        return payload.redacted({name for name in fields if resource.resource_id not in visible[name]})


class ActorSelfChangeReadGate(ChangeReadGate):
    """Expose changes only when the changed resource is the subscribing actor.

    Self-service schema surfaces use this gate when ordinary row-read permission
    is intentionally broader than the private event stream. The actor/resource
    identity is still derived by REBAC; no session or model-specific identifier
    is reimplemented here.
    """

    def filter(
        self,
        payload: Mapping[str, Any] | ChangePayload,
    ) -> ChangeEvent | None:
        """Return only this actor's own resource change event."""

        change = self._change(payload)
        if self.actor.optional_relation:
            return None
        if self.resource_type != self.actor.subject_type:
            return None
        if change.resource_identifier != self.actor.subject_id:
            return None
        return self._emit(change)
