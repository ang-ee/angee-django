"""Read polymorphic children through the records that own their authority."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, ClassVar, cast

from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured
from django.db import models
from rebac import CheckResult, PermissionDenied, PermissionDepthExceeded, generic_target
from rebac.backends import backend
from rebac.conf import app_settings
from rebac.resources import model_resource_type, row_alias
from rebac.schema import FieldBinding
from rebac.schema.cache import schema_operation
from rebac.schema.introspection import permission_sources
from rebac.schema.walker import WalkContext, eval_expr, find_permission, find_relation
from rebac.types import SubjectRef

from angee.base.permissions import candidate_relationships, declared_rebac_definition, effective_rebac_definition

if TYPE_CHECKING:
    from angee.base.models.base import AngeeModel as _ParentAccessBase
    from angee.base.querysets import AngeeQuerySet
else:
    _ParentAccessBase = models.Model

PARENT_READ_REASON = "base.parent.read"
"""Read-only delivery after native policy or a bounded parent proof."""


class ParentAccessMixin(_ParentAccessBase):
    """A child whose declared permissions follow one stored generic parent.

    ``parent_field`` names the canonical pointer. ``parent_permissions`` maps a
    child permission to the permission checked on that parent; ``direct_permissions``
    names native relations or subpermissions for independent grants. The full
    Zed permission remains the reference, tested against this decomposition.
    Registration is inheritance, not a second resource-type registry.
    """

    parent_field: ClassVar[str] = "parent"
    parent_permissions: ClassVar[Mapping[str, str]] = {
        "read": "read",
        "comment": "comment",
        "write": "write",
        "manage": "manage",
        "create": "manage",
        "delete": "manage",
    }
    direct_permissions: ClassVar[Mapping[str, str]] = {}
    conditional_permissions: ClassVar[Mapping[str, tuple[str, str]]] = {}
    """Additional parent permission intersected with a native local relation."""
    parent_bounded_only: ClassVar[bool] = False
    """Keep native scopes except when a caller explicitly supplies the parents."""

    class Meta:
        abstract = True

    @classmethod
    def parent_copy_source(cls) -> str | None:
        """The relation/property path whose owner binds this copied access parent.

        This declaration changes no reads or lifecycle policy. An independent
        generic parent instead declares RecordRefMixin.record_ref_name.
        """

        return None

    @classmethod
    def validate_persistence_operation(cls, operation: str, reason: str | None) -> None:
        if reason == PARENT_READ_REASON:
            raise PermissionDenied("Parent read admission cannot authorize persistence; use the owner's write verb.")
        super().validate_persistence_operation(operation, reason)

    @classmethod
    def parent_pointer(cls) -> GenericForeignKey:
        field = cls._meta.get_field(cls.parent_field)
        if not isinstance(field, GenericForeignKey):
            raise ImproperlyConfigured(f"{cls._meta.label}.{cls.parent_field} must be a GenericForeignKey.")
        return field

    @classmethod
    def parent_types(cls) -> frozenset[str]:
        """The installed policy owns which concrete types may supply the parent."""

        definition = effective_rebac_definition(cls)
        if definition is None:
            return frozenset()
        return frozenset(
            subject.type
            for relation in definition.relations
            if isinstance(relation.backing, FieldBinding) and relation.backing.path == cls.parent_field
            for subject in relation.allowed_subjects
        )

    @classmethod
    def uses_parent_permission(cls, permission: str, *, bounded: bool = False) -> bool:
        """Use bounded proofs only while declared and effective policies agree.

        Ordinary parent queries compile the full native rule. Bounded-only owners
        need this adapter only when a caller explicitly supplies the parents.
        """
        if not bounded:
            return not cls.parent_bounded_only
        if not any(
            permission in mapping
            for mapping in (
                cls.parent_permissions,
                cls.direct_permissions,
                cls.conditional_permissions,
            )
        ):
            return False
        declared, effective = declared_rebac_definition(cls), effective_rebac_definition(cls)
        return bool(
            declared
            and effective
            and declared.relations == effective.relations
            and (
                {item.name: item.expression for item in declared.permissions}
                == {item.name: item.expression for item in effective.permissions}
            )
        )

    @classmethod
    def bounded_parent_permission_matches(cls, model: type[models.Model], permission: str) -> bool:
        """Prove a bounded-only permission equals the one parent check before decomposing it.

        Native introspection limits its inputs to unfiltered arrows on the same
        pointer and permission. Those arrows are one Boolean for this parent type
        (all other types are absent). The native walker checks both values;
        intersections, exclusions and authored stricter rules cannot widen it.
        """
        if not cls.parent_bounded_only:
            return True
        if permission in cls.direct_permissions or permission in cls.conditional_permissions:
            return False
        schema = backend().schema()
        definition = effective_rebac_definition(cls, schema=schema)
        if definition is None:
            return False
        term = find_permission(definition, permission)
        if term is None or permission not in cls.parent_permissions:
            return False
        sources = permission_sources(schema, definition.resource_type, permission)
        if sources.direct_relations or sources.builtins:
            return False
        applicable = set()
        for via, action in sources.arrows:
            relation = find_relation(definition, via)
            if (
                relation is None
                or not isinstance(relation.backing, FieldBinding)
                or relation.backing.path != cls.parent_field
                or relation.backing.filters
                or action != cls.parent_permissions[permission]
                or any(
                    subject.relation or subject.wildcard or subject.with_caveat or subject.id
                    for subject in relation.allowed_subjects
                )
            ):
                return False
            if any(subject.type == model_resource_type(model) for subject in relation.allowed_subjects):
                applicable.add(via)
        for admitted in (False, True):

            def arrow(_ctx, _definition, _resource_id, via, _target, _depth, _constraint):
                return admitted and via in applicable

            context = WalkContext(
                schema=schema,
                subject=SubjectRef.of("parent_access/proof", "parent"),
                context=None,
                missing=set(),
                depth_limit=app_settings.REBAC_DEPTH_LIMIT,
                resolve_relation=lambda *_args: False,
                resolve_arrow=arrow,
            )
            try:
                answer = eval_expr(term.expression, definition=definition, resource_id="", depth=0, ctx=context)
            except PermissionDepthExceeded:
                return False
            if answer != admitted:
                return False
        return True

    @classmethod
    def parent_filter(
        cls,
        rows: Any,
        actor: Any,
        permission: str,
        *,
        parents: AngeeQuerySet | None = None,
    ) -> models.Q:
        """Compile ordinary reads natively; a supplied parent set stays a scoped subquery."""
        if parents is None:
            return backend().queryset_filter(model=cls, subject=actor, action=permission, using=rows.db)
        pointer = cls.parent_pointer()
        ct_column = cast(models.ForeignKey, cls._meta.get_field(pointer.ct_field)).attname
        admitted = models.Q(pk__in=[])
        model = parents.model
        if model_resource_type(model) not in cls.parent_types():
            return admitted
        type_id = ContentType.objects.db_manager(rows.db).get_for_model(model).pk
        parent_permission = cls.parent_permissions.get(permission)
        conditional = cls.conditional_permissions.get(permission)
        if parent_permission is not None:
            readable = parents.through_parent(actor=actor, permission=parent_permission).order_by().values("pk")
            admitted |= models.Q(**{ct_column: type_id, f"{pointer.fk_field}__in": readable})
        if conditional is not None:
            action, relation = conditional
            readable = parents.through_parent(actor=actor, permission=action).order_by().values("pk")
            admitted |= models.Q(**{ct_column: type_id, f"{pointer.fk_field}__in": readable}) & (
                backend().queryset_filter(model=cls, subject=actor, action=relation, using=rows.db)
            )
        if direct := cls.direct_permissions.get(permission):
            admitted |= backend().queryset_filter(model=cls, subject=actor, action=direct, using=rows.db)
        return admitted

    @schema_operation
    def check_access(self, action: str, *, context: Any = None, consistency: Any = None) -> CheckResult:
        """Use native row policy without parent discovery, or this unsaved candidate's bindings."""
        if action == "create":
            return super().check_access(action, context=context, consistency=consistency)
        if not self._state.adding and (
            self.parent_bounded_only or context is not None or consistency is not None
        ):
            return super().check_access(action, context=context, consistency=consistency)
        actor, unscoped = self.effective_actor(strict=True)
        if unscoped:
            return CheckResult.has(reason="unscoped")
        assert actor is not None  # Strict scoped resolution raises for a missing actor.
        if self._state.adding:
            if consistency is not None:
                # The native unsaved-create check uses this same backend validation.
                backend()._validate_consistency(consistency, None)
            candidate = candidate_relationships(self, action)
            allowed = candidate is not None and candidate.allows(actor, action, context=context)
        else:
            rows = type(self)._base_manager.using(row_alias(self, action)).filter(pk=self.pk)
            allowed = rows.filter(backend().queryset_filter(
                model=type(self), subject=actor, action=action, using=rows.db,
            )).exists()
        return CheckResult.has() if allowed else CheckResult.no()

    @classmethod
    def parent_lookups(cls, parent: models.Model) -> dict[str, Any]:
        """Use the native canonical identity for a bounded parent selection."""

        return generic_target(parent).lookups(cls, cls.parent_field)

    @contextmanager
    def parent_write(self, permission: str, *, reason: str) -> Iterator[None]:
        """Admit an owner verb once, preserving structural guards and the reader.

        Candidate inserts must have their canonical parent bound before entering.
        Named reasons belong to the concrete owner's persistence allow-list.
        Ordinary save/update APIs retain the native candidate and field gates.
        """
        actor, bypass = self.effective_actor(strict=True)
        if bypass:
            yield
            return
        if not self.accepts_system_reason(reason):
            raise ImproperlyConfigured(f"{self._meta.label} does not admit {reason!r}.")
        if self._state.adding:
            parent = getattr(self, self.parent_field)
            if parent is None or model_resource_type(type(parent)) not in self.parent_types():
                raise PermissionDenied("This write requires a declared parent.")
            parent.require_access(self.parent_permissions[permission], actor)
        else:
            self.require_access(permission, actor)
        self.with_actor(actor).sudo(reason=reason)
        try:
            yield
        finally:
            self.unsudo()
