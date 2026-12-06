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

HOME_READ_REASON = "base.homed.read"
"""Read-only discovery and delivery after the home's permission admission."""


class HomedModelMixin(models.Model):
    """A child whose declared permissions follow one stored generic home.

    ``homed_field`` names the canonical pointer. ``homed_permissions`` maps a
    child permission to the permission checked on that home; ``homed_direct``
    names native relations or subpermissions for independent grants. The full
    Zed permission remains the reference, tested against this decomposition.
    Registration is inheritance, not a second resource-type registry.
    """

    homed_field: ClassVar[str] = "root"
    homed_permissions: ClassVar[Mapping[str, str]] = {
        "read": "read", "comment": "comment", "write": "write",
        "manage": "manage", "create": "manage", "delete": "manage",
    }
    homed_direct: ClassVar[Mapping[str, str]] = {}
    homed_conditional: ClassVar[Mapping[str, tuple[str, str]]] = {}
    """Additional home permission intersected with a native local relation."""
    homed_related: ClassVar[Mapping[str, tuple[str, str]]] = {}
    """Additional permission on one concrete foreign-key target."""
    homed_bounded_only: ClassVar[bool] = False
    """Keep native scopes except when a caller explicitly supplies the homes."""

    class Meta:
        abstract = True

    @classmethod
    def validate_persistence_operation(cls, operation: str, reason: str | None) -> None:
        if reason == HOME_READ_REASON:
            raise PermissionDenied("Home read admission cannot authorize persistence; use the owner's write verb.")
        super().validate_persistence_operation(operation, reason)

    @classmethod
    def home_pointer(cls) -> GenericForeignKey:
        field = cls._meta.get_field(cls.homed_field)
        if not isinstance(field, GenericForeignKey):
            raise ImproperlyConfigured(f"{cls._meta.label}.{cls.homed_field} must be a GenericForeignKey.")
        return field

    @classmethod
    def home_types(cls) -> frozenset[str]:
        """The installed policy owns which concrete types may supply the home."""

        definition = backend().schema().get_definition(model_resource_type(cls))
        if definition is None:
            return frozenset()
        return frozenset(
            subject.type
            for relation in definition.relations
            if isinstance(relation.backing, FieldBinding) and relation.backing.path == cls.homed_field
            for subject in relation.allowed_subjects
        )

    @classmethod
    def uses_home_permission(cls, permission: str, *, bounded: bool = False) -> bool:
        """Admit bounded-only children only while their declared and effective policies agree.

        Existing homed owners retain their automatic decomposition. Bounded-only
        owners keep native REBAC admission for ordinary queries and overrides.
        Home policies are always checked through their native scope.
        """
        from angee.base.permissions import declared_rebac_definition, effective_rebac_definition

        if not cls.homed_bounded_only:
            return True
        if not bounded:
            return False
        if not any(permission in mapping for mapping in (
            cls.homed_permissions, cls.homed_direct, cls.homed_conditional, cls.homed_related,
        )):
            return False
        declared, effective = declared_rebac_definition(cls), effective_rebac_definition(cls)
        return bool(declared and effective and declared.relations == effective.relations and (
            {item.name: item.expression for item in declared.permissions}
            == {item.name: item.expression for item in effective.permissions}
        ))

    @classmethod
    def bounded_home_permission_matches(cls, model: type[models.Model], permission: str) -> bool:
        """Prove a bounded-only permission equals the one home check before decomposing it.

        Native introspection limits its inputs to unfiltered arrows on the same
        pointer and permission. Those arrows are one Boolean for this home type
        (all other types are absent). The native walker checks both values;
        intersections, exclusions and authored stricter rules cannot widen it.
        """
        if not cls.homed_bounded_only:
            return True
        schema = backend().schema()
        resource_type = model_resource_type(cls)
        definition = schema.get_definition(resource_type)
        term = find_permission(definition, permission) if definition is not None else None
        if term is None or permission not in cls.homed_permissions:
            return False
        sources = permission_sources(schema, resource_type, permission)
        if sources.direct_relations or sources.builtins:
            return False
        applicable = set()
        for via, action in sources.arrows:
            relation = find_relation(definition, via)
            if (relation is None or not isinstance(relation.backing, FieldBinding)
                or relation.backing.path != cls.homed_field or relation.backing.filters
                or action != cls.homed_permissions[permission]
                or any(subject.relation or subject.wildcard or subject.with_caveat or subject.id
                       for subject in relation.allowed_subjects)):
                return False
            if any(subject.type == model_resource_type(model) for subject in relation.allowed_subjects):
                applicable.add(via)
        for admitted in (False, True):
            def arrow(_ctx, _definition, _resource_id, via, _target, _depth, _constraint):
                return admitted and via in applicable

            context = WalkContext(
                schema=schema, subject=SubjectRef.of("homed/proof", "home"), context=None, missing=set(),
                depth_limit=app_settings.REBAC_DEPTH_LIMIT,
                resolve_relation=lambda *_args: False, resolve_arrow=arrow,
            )
            try:
                answer = eval_expr(term.expression, definition=definition, resource_id="", depth=0, ctx=context)
            except PermissionDepthExceeded:
                return False
            if answer != admitted:
                return False
        return True

    @classmethod
    def home_filter(
        cls, rows: Any, actor: Any, permission: str, *, homes: models.QuerySet | None = None,
    ) -> models.Q:
        """Build one native actor-scoped id subquery per home type present."""

        pointer = cls.home_pointer()
        ct_column = cls._meta.get_field(pointer.ct_field).attname
        admitted = models.Q(pk__in=[])
        allowed_types = cls.home_types()
        home_permission = cls.homed_permissions.get(permission)
        conditional = cls.homed_conditional.get(permission)
        candidates = rows.order_by()
        # Discovery does not lock evidence. PostgreSQL rejects FOR UPDATE on
        # these DISTINCT projections; the delivered queryset keeps its lock.
        candidates.query.select_for_update = False
        bounded = []
        if homes is None:
            try:
                bounded = list(candidates.values_list(ct_column, pointer.fk_field).distinct()[:2])
            except ValueError as error:
                if "reference to an outer query" not in str(error):
                    raise
                # A correlated selection cannot execute alone. Discover a safe
                # superset of types; the outer query retains all its correlations.
                candidates = cls._default_manager.system_context(reason=HOME_READ_REASON).using(rows.db).order_by()
        if len(bounded) == 1 and home_permission is not None:
            type_id, object_id = bounded[0]
            if type_id is not None and object_id is not None:
                model = ContentType.objects.db_manager(rows.db).get_for_id(type_id).model_class()
                if model is not None and model_resource_type(model) in allowed_types:
                    home = model._base_manager.using(rows.db).filter(pk=object_id).first()
                    if home is not None:
                        try:
                            home.require_access(home_permission, actor)
                        except PermissionDenied:
                            pass
                        else:
                            return models.Q(**{ct_column: type_id, pointer.fk_field: object_id})
        type_ids = (
            [ContentType.objects.db_manager(rows.db).get_for_model(homes.model).pk]
            if homes is not None else candidates.values_list(ct_column, flat=True).distinct()
        )
        for type_id in sorted(key for key in type_ids if key is not None):
            content_type = ContentType.objects.db_manager(rows.db).get_for_id(type_id)
            model = content_type.model_class()
            if model is None or model_resource_type(model) not in allowed_types:
                continue
            # Default managers may hide trash independently of permission. The
            # home policy, including its manager exception, decides admission.
            targets = homes if homes is not None else model._default_manager.including_trashed().using(rows.db)
            if home_permission is not None:
                readable = targets.through_home(actor=actor, permission=home_permission).order_by().values("pk")
                if homes is not None:
                    readable = list(readable.values_list("pk", flat=True))
                admitted |= models.Q(**{ct_column: type_id, f"{pointer.fk_field}__in": readable})
            if conditional is not None:
                action, relation = conditional
                readable = targets.through_home(actor=actor, permission=action).order_by().values("pk")
                if homes is not None:
                    readable = list(readable.values_list("pk", flat=True))
                admitted |= models.Q(**{ct_column: type_id, f"{pointer.fk_field}__in": readable}) & (
                    backend().queryset_filter(model=cls, subject=actor, action=relation, using=rows.db)
                )
        if direct := cls.homed_direct.get(permission):
            admitted |= backend().queryset_filter(model=cls, subject=actor, action=direct, using=rows.db)
        if related := cls.homed_related.get(permission):
            field, action = related
            target = cls._meta.get_field(field).related_model
            readable = target._default_manager.through_home(actor=actor, permission=action).values("pk")
            admitted |= models.Q(**{f"{field}__in": readable})
        return admitted

    def check_access(self, action: str, *, context: Any = None, consistency: Any = None) -> CheckResult:
        """Check the persisted home and the native direct arms, never their union."""

        if self.homed_bounded_only or (action not in self.homed_permissions and action not in self.homed_direct):
            return super().check_access(action, context=context, consistency=consistency)
        actor, unscoped = self.effective_actor(strict=True)
        if unscoped:
            return CheckResult.has(reason="unscoped")
        if self._state.adding and action == "create":
            return super().check_access(action, context=context, consistency=consistency)
        if self._state.adding:
            allowed = type(self)._default_manager.through_home(actor=actor, permission=action).exists()
            return CheckResult.has() if allowed else CheckResult.no()
        pointer = type(self).home_pointer()
        stored = type(self)._base_manager.using(self._state.db).filter(pk=self.pk).values(
            f"{pointer.ct_field}_id", pointer.fk_field,
        ).first()
        if stored is None:
            return CheckResult.no()
        type_id, object_id = stored[f"{pointer.ct_field}_id"], stored[pointer.fk_field]
        if type_id is not None and object_id is not None:
            model = ContentType.objects.db_manager(self._state.db).get_for_id(type_id).model_class()
            if model is not None and model_resource_type(model) in type(self).home_types():
                home = model._base_manager.using(self._state.db).filter(pk=object_id).first()
                if home is not None:
                    home.with_actor(actor)
                    if permission := self.homed_permissions.get(action):
                        if home.has_access(permission, context=context, consistency=consistency):
                            return CheckResult.has()
                    if conditional := self.homed_conditional.get(action):
                        permission, relation = conditional
                        if home.has_access(permission, context=context, consistency=consistency) and (
                            backend().check_access(subject=actor, resource=to_object_ref(self), action=relation,
                                                   context=context, consistency=consistency).allowed
                        ):
                            return CheckResult.has()
        if related := self.homed_related.get(action):
            field, permission = related
            relation = type(self)._meta.get_field(field)
            key = (
                type(self)._base_manager.using(self._state.db).values_list(relation.attname, flat=True).get(pk=self.pk)
            )
            if relation.related_model._default_manager.filter(pk=key).through_home(
                actor=actor, permission=permission,
            ).exists():
                return CheckResult.has()
        if direct := self.homed_direct.get(action):
            return backend().check_access(subject=actor, resource=to_object_ref(self), action=direct,
                                          context=context, consistency=consistency)
        return CheckResult.no()

    @classmethod
    def home_lookups(cls, home: models.Model) -> dict[str, Any]:
        """Use the native canonical identity for a bounded home selection."""

        return generic_target(home).lookups(cls, cls.homed_field)

    @contextmanager
    def home_write(self, permission: str, *, reason: str) -> Iterator[None]:
        """Admit an owner verb once, preserving structural guards and the reader.

        Candidate inserts must have their canonical home bound before entering.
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
            home = getattr(self, self.homed_field)
            if home is None or model_resource_type(type(home)) not in self.home_types():
                raise PermissionDenied("This write requires a declared home.")
            home.require_access(self.homed_permissions[permission], actor)
        else:
            self.require_access(permission, actor)
        self.with_actor(actor).sudo(reason=reason)
        try:
            yield
        finally:
            self.unsudo()
