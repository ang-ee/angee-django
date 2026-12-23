from __future__ import annotations

from collections.abc import Generator, Mapping
from contextlib import contextmanager
from typing import ClassVar, Self

from django.contrib.contenttypes.fields import GenericForeignKey
from django.core.exceptions import ImproperlyConfigured
from django.db import models, router
from rebac import PermissionDenied
from rebac.backends import backend
from rebac.resources import model_resource_type
from rebac.schema import FieldBinding

from angee.base.managers import ParentAccessManager


class ParentAccessMixin(models.Model):
    """Opt into generic parent selection and batch write admission.

    Declare the parent actions used by the child policy. Direct and conditional
    alternatives stay with the native evaluator, as do all unbounded reads.
    """

    objects: ClassVar[ParentAccessManager[Self]] = ParentAccessManager()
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
    system_write_reasons: ClassVar[tuple[str, ...]] = ()

    class Meta:
        abstract = True

    @classmethod
    def parent_pointer(cls) -> GenericForeignKey:
        """Return the generic pointer that owns the parent binding."""

        pointer = cls._meta.get_field(cls.parent_field)
        if not isinstance(pointer, GenericForeignKey):
            raise ImproperlyConfigured(f"{cls._meta.label}.{cls.parent_field} must be a GenericForeignKey.")
        return pointer

    @classmethod
    def parent_types(cls) -> frozenset[str]:
        """Return parent resource types admitted by the installed schema."""

        definition = backend().schema().get_definition(model_resource_type(cls))
        if definition is None:
            return frozenset()
        return frozenset(
            subject.type
            for relation in definition.relations
            if isinstance(relation.backing, FieldBinding) and relation.backing.path == cls.parent_field
            for subject in relation.allowed_subjects
        )

    @contextmanager
    def parent_write(self, permission: str, *, reason: str) -> Generator[None]:
        """Authorize the owner's operation before its first mutation, then restore the actor."""

        actor, bypass = self.effective_actor(strict=True)
        if bypass:
            yield
            return
        if reason not in self.system_write_reasons:
            raise ImproperlyConfigured(f"{self._meta.label} does not admit {reason!r}.")
        if not self._state.adding and permission not in {"write", "manage", "delete"}:
            raise PermissionDenied("A stored child requires a mutation permission.")
        if self._state.adding:
            # Only create evaluates the proposed edges. Other unsaved actions
            # answer a model-wide question and cannot admit a specific batch.
            if permission != "create":
                raise PermissionDenied("A new child requires create permission.")
            pointer = self.parent_pointer()
            content_type = getattr(self, pointer.ct_field)
            model = content_type.model_class() if content_type else None
            if model is None or model_resource_type(model) not in self.parent_types():
                raise PermissionDenied("This write requires a declared parent.")
            action = self.parent_permissions.get(permission)
            if action and permission not in self.direct_permissions and permission not in self.conditional_permissions:
                using = router.db_for_write(type(self), instance=self)
                parents = model._default_manager.using(using).with_actor(actor).with_action(action)
                if not parents.filter(pk=getattr(self, pointer.fk_field)).exists():
                    raise PermissionDenied(f"Parent {action} permission is required.")
        if not self.has_access(permission):
            raise PermissionDenied(f"Child {permission} permission is required.")
        self.with_actor(actor).sudo(reason=reason)
        try:
            yield
        finally:
            self.unsudo()
