from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import ClassVar, NamedTuple, Self

from django.core.exceptions import ImproperlyConfigured
from django.db import models, router, transaction
from rebac import (
    PermissionDenied,
    RelationshipTuple,
    SubjectRef,
    delete_relationship,
    is_sudo,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.backends import backend
from rebac.models import active_relationship_model
from rebac.schema.walker import find_permission, find_relation, subject_allowed_by_relation


class RecordGrant(NamedTuple):
    """The permission managing a direct relation and its optional source-language label."""

    permission: str = "share"
    label: str | None = None


class DirectRecordAccess(NamedTuple):
    """One stored grant, including any subject-set relation."""

    relation: str
    subject: SubjectRef


class SharingMixin(models.Model):
    """Opt into direct sharing by declaring the relations on the participating model.

    For example, rebac_grantable = {"viewer": RecordGrant(), "editor": "admin"}.
    A composed model may carry a labelled grant as its literal (permission, label) pair.
    """

    rebac_grantable: ClassVar[Mapping[str, str | RecordGrant | tuple[str, str | None]]] = {}

    class Meta:
        abstract = True

    @classmethod
    def _declared_grants(cls) -> dict[str, RecordGrant]:
        declaration = vars(cls).get("rebac_grantable", {})
        if not isinstance(declaration, Mapping):
            raise ImproperlyConfigured(f"{cls._meta.label}.rebac_grantable must be a mapping.")
        grants = {}
        for relation, value in declaration.items():
            if not isinstance(relation, str) or not relation.strip():
                raise ImproperlyConfigured("Grantable relations must have non-empty names.")
            if isinstance(value, tuple) and len(value) == 2:
                grant = RecordGrant(*value)
            elif isinstance(value, str):
                grant = RecordGrant(value)
            else:
                raise ImproperlyConfigured(f"Invalid grant declaration for {relation!r}.")
            if not isinstance(grant.permission, str) or not grant.permission.strip():
                raise ImproperlyConfigured(f"Missing permission for {relation!r}.")
            if grant.label is not None and (type(grant.label) is not str or not grant.label.strip()):
                raise ImproperlyConfigured(f"Expected a non-empty source-language label for {relation!r}.")
            grants[relation] = grant
        return grants

    @classmethod
    def get_rebac_grantable(cls) -> dict[str, str]:
        """Return the managing permission for each declared relation."""

        return {name: grant.permission for name, grant in cls._declared_grants().items()}

    @classmethod
    def _declared_grant(cls, relation: str) -> RecordGrant:
        try:
            return cls._declared_grants()[relation]
        except KeyError as error:
            raise ValueError(f"{cls._meta.label} does not declare grantable relation {relation!r}.") from error

    @classmethod
    def record_access_permission(cls, relation: str) -> str:
        """Return the permission required to manage this relation."""

        return cls._declared_grant(relation).permission

    @classmethod
    def record_access_label(cls, relation: str) -> str:
        """Return a stable source-language label for metadata."""

        return cls._declared_grant(relation).label or relation.replace("_", " ").capitalize()

    def validate_record_access_target(self) -> None:
        """Override to restrict which records may participate in sharing."""

    def validate_record_access_subject(self, relation: str, subject: models.Model | SubjectRef) -> None:
        """Override to restrict new grants without blocking later revocations."""

    def _authorize_sharing(
        self, relations: Collection[str], *, system: bool, subject: SubjectRef | None = None
    ) -> SubjectRef | None:
        actor = None
        if system:
            if not is_sudo():
                raise PermissionDenied("System sharing requires an explicit system scope.")
        else:
            actor, _ = self.effective_actor()
            if actor is None:
                raise PermissionDenied("Changing or listing record access requires an actor.")
        if self._state.adding or self.pk is None:
            raise ValueError("Sharing requires a saved record.")
        permissions = {self.record_access_permission(name) for name in relations}
        definition = backend().schema().get_definition(to_object_ref(self).resource_type)
        if definition is None:
            raise ImproperlyConfigured(f"No sharing definition for {self._meta.label}.")
        for name in relations:
            relation = find_relation(definition, name)
            if relation is None or relation.backing is not None:
                raise ImproperlyConfigured(f"{name!r} must be a stored relation. Backed relations cannot be granted.")
            if subject is not None and not subject_allowed_by_relation(relation, subject, caveat_name=""):
                raise ValueError(f"Subject {subject} is not allowed for {name!r}.")
        for permission in sorted(permissions):
            if find_permission(definition, permission) is None:
                raise ImproperlyConfigured(f"Unknown sharing permission {permission!r}.")
            if not system and not self.has_access(permission):
                raise PermissionDenied(f"Managing record access requires {permission!r}.")
        self.validate_record_access_target()
        return actor

    def grant_record_access(self, relation: str, subject: models.Model | SubjectRef) -> None:
        """Grant a declared direct relation idempotently."""

        self._change_record_access(relation, subject, system=False, revoke=False)

    def revoke_record_access(self, relation: str, subject: models.Model | SubjectRef) -> None:
        """Remove only the named direct grant, if present."""

        self._change_record_access(relation, subject, system=False, revoke=True)

    def system_grant_record_access(self, relation: str, subject: models.Model | SubjectRef) -> None:
        """Grant for a trusted flow inside an explicit ReBAC system scope."""

        self._change_record_access(relation, subject, system=True, revoke=False)

    def system_revoke_record_access(self, relation: str, subject: models.Model | SubjectRef) -> None:
        """Revoke for a trusted flow inside an explicit ReBAC system scope."""

        self._change_record_access(relation, subject, system=True, revoke=True)

    def _change_record_access(
        self, relation: str, subject: models.Model | SubjectRef, *, system: bool, revoke: bool
    ) -> None:
        if isinstance(subject, models.Model) and (subject._state.adding or subject.pk is None):
            raise ValueError("Sharing requires a saved subject.")
        grant = RelationshipTuple(resource=to_object_ref(self), relation=relation, subject=to_subject_ref(subject))
        actor = self._authorize_sharing((relation,), system=system, subject=grant.subject)
        if revoke:
            delete_relationship(grant)
            return
        using = router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            with system_context(reason="base.record_access.lock"):
                target = self.lock_for_record_access()
            if actor is not None:
                target.with_actor(actor)
            if to_object_ref(target) != grant.resource:
                raise ValueError("The sharing target has changed.")
            target.validate_record_access_target()
            target.validate_record_access_subject(relation, subject)
            write_relationships([grant])

    def lock_for_record_access(self) -> Self:
        """Reload the authorized target for admission. Owners may acquire prerequisite locks first."""

        using = router.db_for_write(type(self), instance=self)
        if not is_sudo():
            raise PermissionDenied("Locking a sharing target requires an explicit system scope.")
        rows = type(self)._default_manager.using(using)
        return rows.select_for_update(of=("self",)).get(pk=self.pk)

    def direct_record_access(self, relations: Collection[str] | None = None) -> tuple[DirectRecordAccess, ...]:
        """List stored tuples only, requiring authority for every requested relation."""

        return self._direct_record_access(relations, system=False)

    def system_direct_record_access(self, relations: Collection[str] | None = None) -> tuple[DirectRecordAccess, ...]:
        """List declared direct grants inside an explicit ReBAC system scope."""

        return self._direct_record_access(relations, system=True)

    def _direct_record_access(
        self, relations: Collection[str] | None, *, system: bool
    ) -> tuple[DirectRecordAccess, ...]:
        selected = tuple(self.get_rebac_grantable() if relations is None else dict.fromkeys(relations))
        self._authorize_sharing(selected, system=system)
        resource = to_object_ref(self)
        rows = active_relationship_model().objects.filter(
            resource_type=resource.resource_type, resource_id=resource.resource_id, relation__in=selected
        ).order_by("relation", "subject_type", "subject_id", "optional_subject_relation")
        return tuple(
            DirectRecordAccess(
                relation=row.relation,
                subject=SubjectRef.of(row.subject_type, row.subject_id, row.optional_subject_relation),
            )
            for row in rows
        )
