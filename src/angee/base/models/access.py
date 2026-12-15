"""The record-level contract with REBAC."""

from typing import Any, ClassVar

from django.core import checks
from django.core.exceptions import ValidationError
from django.db import models
from rebac import PermissionDenied, RebacMixin, SubjectRef
from rebac.actors import is_sudo
from rebac.field_visibility import redacted_fields
from rebac.resources import model_resource_type, resource_id_attr
from rebac.schema import Schema

from angee.base.permissions import effective_rebac_definition


class RecordAccessMixin(RebacMixin):
    """Bind an actor once for a model verb and delegate the decision to REBAC."""

    reference_permissions: ClassVar[frozenset[str]] = frozenset()

    class Meta:
        abstract = True

    def require_access(self, permission: str, actor: Any = None) -> SubjectRef | None:
        if actor is not None:
            self.with_actor(actor)
        reader, bypass = self.effective_actor(strict=True)
        if bypass and (self.is_sudo() or is_sudo()):
            return reader
        if reader is None:
            raise PermissionDenied(f"{permission!r} requires an actor.")
        if self.actor() is None:
            self.with_actor(reader)
        if not self.has_access(permission):
            raise PermissionDenied(f"Access denied for {self._meta.label}.{permission}.")
        return reader

    def redacted_fields(self) -> frozenset[str]:
        return redacted_fields(self)

    def validate_record_access_subject(self, relation: str, subject: models.Model | SubjectRef) -> None:
        """Constrain subjects for ownership and direct sharing under the record lock."""

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        errors = super().check(**kwargs)
        if (
            not cls._meta.abstract and cls._meta.managed and model_resource_type(cls)
            and resource_id_attr(cls) not in {"pk", cls._meta.pk.attname}
        ):
            errors.append(checks.Error("Records must use their primary key as the resource ID.", obj=cls, id="angee.E018"))
        return errors

    @classmethod
    def validate_reference_permissions(cls, permission: str | None = None, *, schema: Schema | None = None) -> None:
        """Only explicitly declared, read-only citation permissions may expose a reference."""
        declared = cls.reference_permissions
        if not isinstance(declared, frozenset) or any(not isinstance(name, str) for name in declared):
            raise ValidationError(f"{cls._meta.label}.reference_permissions must be a frozenset of names.")
        names = {permission} if permission is not None else declared
        if not names:
            return
        policy = effective_rebac_definition(cls, schema=schema)
        available = {rule.name for rule in policy.permissions} if policy else set()
        for name in sorted(names):
            if (
                name not in declared or name not in available or name == "read"
                or name.partition("_")[0] in {"create", "write", "manage", "delete"}
            ):
                raise ValidationError(f"{cls._meta.label} cannot use {name!r} for citations.")
