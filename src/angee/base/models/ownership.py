from __future__ import annotations

from typing import Any, ClassVar

from django.conf import settings
from django.core import checks
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import models, router
from rebac import system_context
from rebac.schema.walker import find_permission

from angee.base.models.audit import AuditMixin
from angee.base.rebac import declared_rebac_definition


class ItemOwnershipMixin(models.Model):
    """Let a container retain ownership of new items."""

    owns_items = models.BooleanField(default=False)

    class Meta:
        abstract = True


class OwnerMixin(AuditMixin):
    """Give a record an owner, defaulting to the user who creates it.

    The model's ``permissions.zed`` reads the column as a relation:
    ``relation owner: auth/user // rebac:field=owner``. Compose with ``AngeeModel``.
    """

    owner_container: ClassVar[str | None] = None
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, editable=False, on_delete=models.SET_NULL, related_name="+",
    )

    class Meta:
        abstract = True

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        """ReBAC enforces the declared field gate on both saves and queryset updates."""

        errors = super().check(**kwargs)
        if not cls._meta.abstract:
            definition = declared_rebac_definition(cls)
            if definition is not None and find_permission(definition, "write__owner") is None:
                errors.append(checks.Error(
                    f"{cls._meta.label} must gate transfers with write__owner.",
                    obj=cls,
                    id="angee.E027",
                ))
        return errors

    def container_owns_items(self, *, using: str | None = None) -> bool:
        """Apply the container policy independently of the actor's read access."""

        if self.owner_container is None:
            return False
        field = self._meta.get_field(self.owner_container)
        if not isinstance(field, models.ForeignKey) or not issubclass(field.related_model, ItemOwnershipMixin):
            raise ImproperlyConfigured(f"{self._meta.label}.owner_container must reference an ItemOwnershipMixin.")
        container_id = getattr(self, field.attname)
        if container_id is None:
            return False
        cached = field.get_cached_value(self, default=None)
        if cached is not None and not cached._state.adding and "owns_items" not in cached.get_deferred_fields():
            return bool(cached.owns_items)
        using = using or router.db_for_write(type(self), instance=self)
        with system_context(reason="ownership.container"):
            return field.related_model._base_manager.using(using).filter(
                **{field.target_field.name: container_id}, owns_items=True,
            ).exists()

    def save(self, *args: Any, ownerless: bool = False, **kwargs: Any) -> None:
        """Default ownership on instance inserts only. Bulk imports supply their own values."""

        if ownerless and (not self._state.adding or self.owner_id is not None):
            raise ValidationError({"owner": "Ownerless insertion requires a new row with no owner."})
        if ownerless:
            # A constructed instance may carry an existing primary key.
            kwargs["force_insert"] = True
        elif self._state.adding and self.owner_id is None:
            if not self.container_owns_items(using=kwargs.get("using")):
                self.owner_id = self.created_by_id if self.created_by_id is not None else self.acting_user_id()
        super().save(*args, **kwargs)
