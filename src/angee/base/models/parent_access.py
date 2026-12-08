"""Read polymorphic children through the records that own their authority."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any, ClassVar

from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured
from django.db import models
from rebac import CheckResult, PermissionDenied, PermissionDepthExceeded, generic_target, to_object_ref
from rebac.backends import backend
from rebac.conf import app_settings
from rebac.resources import model_resource_type
from rebac.schema import FieldBinding
from rebac.schema.introspection import permission_sources
from rebac.schema.walker import WalkContext, eval_expr, find_permission, find_relation
from rebac.types import SubjectRef

PARENT_READ_REASON = "base.parent.read"
"""Read-only discovery and delivery after the parent's permission admission."""


class ParentAccessMixin(models.Model):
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

        definition = backend().schema().get_definition(model_resource_type(cls))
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
        """Admit bounded-only children only while their declared and effective policies agree.

        Existing parent access owners retain their automatic decomposition. Bounded-only
        owners keep native REBAC admission for ordinary queries and overrides.
        Parent policies are always checked through their native scope.
        """
        from angee.base.permissions import declared_rebac_definition, effective_rebac_definition

        if not cls.parent_bounded_only:
            return True
        if not bounded:
            return False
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
        schema = backend().schema()
        resource_type = model_resource_type(cls)
        definition = schema.get_definition(resource_type)
        term = find_permission(definition, permission) if definition is not None else None
        if term is None or permission not in cls.parent_permissions:
            return False
        sources = permission_sources(schema, resource_type, permission)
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
        parents: models.QuerySet | None = None,
    ) -> models.Q:
        """Build one native actor-scoped id subquery per parent type present."""

        pointer = cls.parent_pointer()
        ct_column = cls._meta.get_field(pointer.ct_field).attname
        admitted = models.Q(pk__in=[])
        allowed_types = cls.parent_types()
        parent_permission = cls.parent_permissions.get(permission)
        conditional = cls.conditional_permissions.get(permission)
        candidates = rows.order_by()
        # Discovery does not lock evidence. PostgreSQL rejects FOR UPDATE on
        # these DISTINCT projections; the delivered queryset keeps its lock.
        candidates.query.select_for_update = False
        bounded = []
        if parents is None:
            try:
                bounded = list(candidates.values_list(ct_column, pointer.fk_field).distinct()[:2])
            except ValueError as error:
                if "reference to an outer query" not in str(error):
                    raise
                # A correlated selection cannot execute alone. Discover a safe
                # superset of types; the outer query retains all its correlations.
                candidates = cls._default_manager.system_context(reason=PARENT_READ_REASON).using(rows.db).order_by()
        if len(bounded) == 1 and parent_permission is not None:
            type_id, object_id = bounded[0]
            if type_id is not None and object_id is not None:
                model = ContentType.objects.db_manager(rows.db).get_for_id(type_id).model_class()
                if model is not None and model_resource_type(model) in allowed_types:
                    parent = model._base_manager.using(rows.db).filter(pk=object_id).first()
                    if parent is not None:
                        try:
                            parent.require_access(parent_permission, actor)
                        except PermissionDenied:
                            pass
                        else:
                            return models.Q(**{ct_column: type_id, pointer.fk_field: object_id})
        type_ids = (
            [ContentType.objects.db_manager(rows.db).get_for_model(parents.model).pk]
            if parents is not None
            else candidates.values_list(ct_column, flat=True).distinct()
        )
        for type_id in sorted(key for key in type_ids if key is not None):
            content_type = ContentType.objects.db_manager(rows.db).get_for_id(type_id)
            model = content_type.model_class()
            if model is None or model_resource_type(model) not in allowed_types:
                continue
            # Default managers may hide trash independently of permission. The
            # parent policy, including its manager exception, decides admission.
            targets = parents if parents is not None else model._default_manager.including_trashed().using(rows.db)
            if parent_permission is not None:
                readable = targets.through_parent(actor=actor, permission=parent_permission).order_by().values("pk")
                if parents is not None:
                    readable = list(readable.values_list("pk", flat=True))
                admitted |= models.Q(**{ct_column: type_id, f"{pointer.fk_field}__in": readable})
            if conditional is not None:
                action, relation = conditional
                readable = targets.through_parent(actor=actor, permission=action).order_by().values("pk")
                if parents is not None:
                    readable = list(readable.values_list("pk", flat=True))
                admitted |= models.Q(**{ct_column: type_id, f"{pointer.fk_field}__in": readable}) & (
                    backend().queryset_filter(model=cls, subject=actor, action=relation, using=rows.db)
                )
        if direct := cls.direct_permissions.get(permission):
            admitted |= backend().queryset_filter(model=cls, subject=actor, action=direct, using=rows.db)
        return admitted

    def check_access(self, action: str, *, context: Any = None, consistency: Any = None) -> CheckResult:
        """Check the persisted parent and the native direct arms, never their union."""

        if self.parent_bounded_only or (
            action not in self.parent_permissions and action not in self.direct_permissions
        ):
            return super().check_access(action, context=context, consistency=consistency)
        actor, unscoped = self.effective_actor(strict=True)
        if unscoped:
            return CheckResult.has(reason="unscoped")
        if self._state.adding and action == "create":
            return super().check_access(action, context=context, consistency=consistency)
        if self._state.adding:
            allowed = type(self)._default_manager.through_parent(actor=actor, permission=action).exists()
            return CheckResult.has() if allowed else CheckResult.no()
        pointer = type(self).parent_pointer()
        stored = (
            type(self)
            ._base_manager.using(self._state.db)
            .filter(pk=self.pk)
            .values(
                f"{pointer.ct_field}_id",
                pointer.fk_field,
            )
            .first()
        )
        if stored is None:
            return CheckResult.no()
        type_id, object_id = stored[f"{pointer.ct_field}_id"], stored[pointer.fk_field]
        if type_id is not None and object_id is not None:
            model = ContentType.objects.db_manager(self._state.db).get_for_id(type_id).model_class()
            if model is not None and model_resource_type(model) in type(self).parent_types():
                parent = model._base_manager.using(self._state.db).filter(pk=object_id).first()
                if parent is not None:
                    parent.with_actor(actor)
                    if permission := self.parent_permissions.get(action):
                        if parent.has_access(permission, context=context, consistency=consistency):
                            return CheckResult.has()
                    if conditional := self.conditional_permissions.get(action):
                        permission, relation = conditional
                        if parent.has_access(permission, context=context, consistency=consistency) and (
                            backend()
                            .check_access(
                                subject=actor,
                                resource=to_object_ref(self),
                                action=relation,
                                context=context,
                                consistency=consistency,
                            )
                            .allowed
                        ):
                            return CheckResult.has()
        if direct := self.direct_permissions.get(action):
            return backend().check_access(
                subject=actor, resource=to_object_ref(self), action=direct, context=context, consistency=consistency
            )
        return CheckResult.no()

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
