"""Generic parent identity and explicit parent-authorized mutations."""

from typing import Any, ClassVar, Self

from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ImproperlyConfigured
from django.db import models, router, transaction
from rebac import CheckResult, PermissionDenied, generic_target
from rebac.field_backing import canonical_model
from rebac.resources import model_resource_type, row_alias

from angee.base.models.access import RecordAccessMixin
from angee.base.permissions import (
    candidate_relationships,
    effective_rebac_definition,
    field_backed_target_types,
    require_rebac_queryset,
)
from angee.base.querysets import AngeeQuerySet
from angee.base.writes import PersistenceRulesMixin


class ParentAccessMixin(PersistenceRulesMixin, RecordAccessMixin):
    """Expose the generic link once. The installed policy owns every read predicate."""

    parent_field: ClassVar[str] = "parent"

    class Meta:
        abstract = True

    @classmethod
    def parent_copy_source(cls) -> str | None:
        """A derived link can name its source instead of owning a second reference."""
        return None

    @classmethod
    def parent_pointer(cls) -> GenericForeignKey:
        field = cls._meta.get_field(cls.parent_field)
        if not isinstance(field, GenericForeignKey):
            raise ImproperlyConfigured(f"{cls._meta.label}.{cls.parent_field} must be a GenericForeignKey.")
        return field

    @classmethod
    def parent_types(cls) -> frozenset[str]:
        return field_backed_target_types(effective_rebac_definition(cls), cls.parent_field)

    @classmethod
    def parent_lookups(cls, parent: models.Model, *, using: str | None = None) -> dict[str, Any]:
        target = generic_target(parent, using=using)
        if target.ref.resource_type not in cls.parent_types():
            raise PermissionDenied("Undeclared parent type.")
        return target.lookups(cls, cls.parent_field)

    def check_access(self, action: str, *, context: Any = None, consistency: Any = None) -> CheckResult:
        """Distinguish an individual proposed row from a type-level permission question."""
        if action == "create":
            return super().check_access(action, context=context, consistency=consistency)
        actor, bypass = self.effective_actor(strict=True)
        if bypass:
            return CheckResult.has(reason="unscoped")
        if self._state.adding:
            if consistency is not None:
                raise ValueError("A proposed row cannot be checked at a stored revision.")
            candidate = candidate_relationships(self, action)
            allowed = candidate is not None and candidate.allows(actor, action, context=context)
        else:
            # A generic parent must still exist. A point grant alone cannot prove that.
            if context is not None or consistency is not None:
                answer = super().check_access(action, context=context, consistency=consistency)
                if not answer.allowed:
                    return answer
            rows = require_rebac_queryset(type(self), actor=actor).using(row_alias(self, action))
            allowed = rows.with_action(action).filter(pk=self.pk).exists()
        return CheckResult.has() if allowed else CheckResult.no()

    def insert_for_parent(self, *, parent_permission: str, reason: str) -> None:
        """Insert this proposed child under an admitted parent. Existing rows use normal saves."""
        if not self._state.adding:
            raise ValueError("Parent admission applies only to a new child.")
        if not self.accepts_system_reason(reason):
            raise ImproperlyConfigured(f"{self._meta.label} does not admit {reason!r}.")
        alias = router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=alias):
            parent = getattr(self, self.parent_field)
            if not isinstance(parent, RecordAccessMixin) or not parent_permission:
                raise PermissionDenied("Creating a child requires a parent and its managing permission.")
            for name, value in self.parent_lookups(parent, using=alias).items():
                setattr(self, name, value)
            actor, bypass = self.effective_actor(strict=True)
            if not bypass:
                parent.require_access(parent_permission, actor)
                self.require_access("create", actor)
                self.sudo(reason=reason)
            try:
                self.save(using=alias, force_insert=(models.Model,))
            finally:
                if not bypass:
                    self.with_actor(actor)


class ParentQuerySet[T: ParentAccessMixin](AngeeQuerySet[T]):
    """Limit by canonical parent identities before applying the native child scope."""

    def for_parent(self, parent: models.Model) -> Self:
        return self.filter(**self.model.parent_lookups(parent, using=self.db))

    def for_parents(self, model: type[models.Model], record_ids: Any) -> Self:
        target = canonical_model(model)
        if target is None or model_resource_type(target) not in self.model.parent_types():
            return self.none()
        pointer = self.model.parent_pointer()
        content_type = ContentType.objects.db_manager(self.db).get_for_model(target)
        return self.filter(**{pointer.ct_field: content_type, f"{pointer.fk_field}__in": record_ids})
