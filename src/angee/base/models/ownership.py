"""Transferable ownership and the insert policy for owned items."""

from __future__ import annotations

from collections.abc import Collection, Iterator
from contextlib import contextmanager
from typing import Any, ClassVar, Self, TypeVar

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import checks
from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured, ValidationError
from django.db import models, transaction
from rebac import PermissionDenied, RebacMixin, system_context
from rebac.resources import model_resource_type
from rebac.schema import AllowedSubject, ConstBinding, Definition, FieldBinding, PermArrow, PermRef

from angee.base.models.audit import AuditMixin, retained_set_null
from angee.base.models.base import AngeeModel
from angee.base.models.persistence import PersistenceMixin
from angee.base.permissions import actor_user_id, declared_rebac_definition, instance_actor
from angee.base.querysets import AngeeQuerySet

_ModelT = TypeVar("_ModelT", bound=models.Model)


class OwnerQuerySet(AngeeQuerySet[_ModelT]):
    """Collection operations for an already authorized ownership writer."""

    def release(self, user: models.Model) -> int:
        """Clear the specified user's ownership within these selected rows."""

        if user.pk is None:
            raise ValidationError("Releasing ownership requires a saved user.")
        return self.filter(owner=user).update(owner=None)


class ItemOwnershipMixin(PersistenceMixin):
    """Let a container retain ownership of new items through parent access."""

    owns_items = models.BooleanField(default=False)

    class Meta:
        abstract = True


class OwnerMixin(AuditMixin, PersistenceMixin):
    """Default ownership on insertion and reserve transfers for the owner gate."""

    owner_transfer_permission: ClassVar[str] = "manage"
    owner_container: ClassVar[str | None] = None

    owner_id: Any
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, editable=False,
        on_delete=retained_set_null, related_name="+",
    )

    class Meta:
        abstract = True

    @classmethod
    def _owner_model(cls) -> type[OwnerMixin]:
        model = cls._meta.get_field("owner").model
        if not issubclass(model, OwnerMixin):
            raise ImproperlyConfigured("The owner field must be declared by OwnerMixin.")
        return model

    @classmethod
    def _container_field(cls) -> models.ForeignKey[Any, Any] | None:
        if cls.owner_container is None:
            return None
        try:
            field = cls._meta.get_field(cls.owner_container)
        except FieldDoesNotExist:
            field = None
        if (
            not isinstance(field, models.ForeignKey)
            or not isinstance(field.related_model, type)
            or not issubclass(field.related_model, ItemOwnershipMixin)
        ):
            raise ImproperlyConfigured(
                f"{cls._meta.label}.owner_container must name a foreign key to an ItemOwnershipMixin model.",
            )
        return field

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        errors = super().check(**kwargs)
        if cls._meta.abstract:
            return errors

        owner = cls._owner_model()
        transfer = owner.owner_transfer_permission
        definition = declared_rebac_definition(cls)
        permissions = (
            {permission.name: permission.expression for permission in definition.permissions}
            if definition is not None else {}
        )
        if owner is cls:
            try:
                cls._container_field()
            except ImproperlyConfigured as error:
                errors.append(checks.Error(str(error), obj=cls, id="angee.E025"))
            if transfer not in permissions or definition is None or not any(
                relation.name == "owner" and relation.backing == FieldBinding(path="owner")
                for relation in definition.relations
            ):
                errors.append(checks.Error(
                    f"{cls._meta.label} must declare an owner relation backed by owner and permission {transfer!r}.",
                    hint="Declare ownership and transfer on the grant root's effective permissions.zed.",
                    obj=cls,
                    id="angee.E022",
                ))

        resource_type = model_resource_type(cls)
        owner_type = model_resource_type(owner)
        gates: list[PermRef | PermArrow] = [PermRef(transfer)]
        expected = transfer
        if owner is not cls and resource_type != owner_type:
            parent_gates = cls._parent_transfer_gates(owner, definition)
            gates = list(parent_gates)
            if permissions.get(transfer) in parent_gates:
                gates.append(PermRef(transfer))
            expected = " or ".join(f"{gate.via}->{gate.target}" for gate in parent_gates) or (
                f"<relation to an owning parent of {owner_type}>->{transfer}"
            )
        if definition is not None and any(
            relation.name == "admin"
            and relation.backing == ConstBinding(target_id="admin")
            and relation.allowed_subjects == (AllowedSubject(type="angee/role"),)
            for relation in definition.relations
        ):
            gates.append(PermArrow("admin", "member"))
        if permissions.get("write__owner") not in gates:
            errors.append(checks.Error(
                f"{cls._meta.label}: definition {resource_type!r} must declare write__owner = {expected}.",
                hint="Gate owner writes on the owning model's transfer permission; "
                "multi-table children delegate through their field-backed parent relation.",
                obj=cls,
                id="angee.E027",
            ))
        return errors

    @classmethod
    def _parent_transfer_gates(
        cls, owner: type[OwnerMixin], definition: Definition | None,
    ) -> tuple[PermArrow, ...]:
        if definition is None:
            return ()
        parent_paths = {
            (
                "__".join(hop.join_field.name for hop in cls._meta.get_path_to_parent(parent)),
                model_resource_type(parent),
            )
            for parent in cls._meta.get_parent_list()
            if issubclass(parent, OwnerMixin) and parent._owner_model() is owner
        }
        return tuple(
            PermArrow(relation.name, owner.owner_transfer_permission)
            for relation in definition.relations
            if isinstance(relation.backing, FieldBinding)
            and not relation.backing.filters
            and len(relation.allowed_subjects) == 1
            and (relation.backing.path, relation.allowed_subjects[0].type) in parent_paths
        )

    def container_owns_items(self) -> bool:
        """Read the declared container's insert policy independently of read access."""

        field = self._container_field()
        if field is None:
            return False
        key = field.value_from_object(self)
        if key is None:
            return False
        return field.related_model._base_manager.using(self._state.db).filter(
            **{field.target_field.attname: key}, owns_items=True,
        ).exists()

    def save(self, *args: Any, ownerless: bool = False, **kwargs: Any) -> None:
        if ownerless:
            if not self._state.adding or self.owner_id is not None:
                raise ValidationError({"owner": "Ownerless insertion requires a new row with no owner."})
        elif self._state.adding and self.owner_id is None:
            self.owner_id = self.insert_owner_default()
        super().save(*args, **kwargs)

    def insert_owner_default(self) -> Any:
        """Use the creator, then the acting user, when the container leaves ownership to the item."""

        if self.container_owns_items():
            return None
        if self.created_by_id is not None:
            return self.created_by_id
        return actor_user_id(instance_actor(self))

    def validate_unique(self, exclude: Collection[str] | None = None) -> None:
        with self._default_owner_during_validation():
            super().validate_unique(exclude)

    def validate_constraints(self, exclude: Collection[str] | None = None) -> None:
        with self._default_owner_during_validation():
            super().validate_constraints(exclude)

    @contextmanager
    def _default_owner_during_validation(self) -> Iterator[None]:
        if not self._state.adding or self.owner_id is not None:
            yield
            return
        self.owner_id = self.insert_owner_default()
        try:
            yield
        finally:
            self.owner_id = None

    def transfer_ownership(self, user: models.Model | None) -> Self:
        """Authorize through the locked owner and persist a transfer or release."""

        if self.pk is None or self._state.adding:
            raise ValidationError("Ownership transfer requires a saved row.")
        if user is not None and user.pk is None:
            raise ValidationError({"owner": "The new owner must be a saved user."})
        actor = instance_actor(self)
        if actor is None:
            raise PermissionDenied("Ownership transfer requires an acting user.")
        if not isinstance(self, AngeeModel):
            raise ImproperlyConfigured("Ownership transfer requires AngeeModel's record-access contract.")

        with transaction.atomic(using=self._state.db):
            locked = self.lock_subject().with_actor(actor)
            owner = locked._owner_model()
            target = locked if owner is type(locked) else owner._base_manager.using(self._state.db).get(
                pk=locked._get_pk_val(owner._meta),
            )
            if not isinstance(target, RebacMixin):
                raise ImproperlyConfigured("Ownership transfer requires a model composing RebacMixin.")
            target.with_actor(actor)
            if not target.has_access(target.owner_transfer_permission):
                raise PermissionDenied("You cannot transfer ownership of this row.")
            if not target.has_access("write__owner"):
                raise PermissionDenied("You cannot change this row's owner field.")
            if user is not None:
                locked.validate_record_access_subject(relation="owner", subject=user)
                assert isinstance(user, get_user_model())
            if locked.owner_id != (None if user is None else user.pk):
                locked.owner = user
                with system_context(reason="ownership.transfer.validate_constraints"):
                    locked.validate_constraints()
                locked.sudo(reason="ownership.transfer").save()
            self.refresh_from_db()
        return self
