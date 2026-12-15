"""Direct relationship grants for models that expose a sharing surface."""

from collections.abc import Mapping, Sequence
from typing import Any, ClassVar

from django.core import checks
from django.db import models, router, transaction
from django.utils.text import capfirst
from rebac import RelationshipTuple, SubjectRef, to_object_ref, to_subject_ref
from rebac.errors import NoActorResolvedError
from rebac.models import active_relationship_model

from angee.base.grants import write_grants
from angee.base.models.base import AngeeModel
from angee.base.permissions import DirectRecordAccess, RecordGrant, declared_grants, declared_rebac_definition
from angee.base.signals import record_access_granted, record_access_revoked


class SharingMixin(AngeeModel):
    """Declare the stored relations that callers may grant and their managing permissions."""

    rebac_grantable: ClassVar[Mapping[str, str | RecordGrant | tuple[str, str | None]]] = {}

    class Meta(AngeeModel.Meta):
        abstract = True

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        errors = super().check(**kwargs)
        grants = declared_grants(cls)
        if not grants:
            return errors
        policy = declared_rebac_definition(cls)
        relations = {r.name: r for r in policy.relations} if policy else {}
        permissions = {p.name for p in policy.permissions} if policy else set()
        for name, grant in grants.items():
            if name not in relations:
                errors.append(checks.Error(f"Unknown relation {name}.", obj=cls, id="angee.E015"))
            elif relations[name].backing is not None:
                errors.append(checks.Error(f"{name} is field-backed.", obj=cls, id="angee.E016"))
            if grant.permission not in permissions:
                errors.append(checks.Error(f"Unknown permission {grant.permission}.", obj=cls, id="angee.E017"))
        return errors

    @classmethod
    def grant_for(cls, relation: str) -> RecordGrant:
        try:
            return declared_grants(cls)[relation]
        except KeyError as exc:
            raise ValueError(f"{cls._meta.label} does not offer {relation!r}.") from exc

    @classmethod
    def record_access_label(cls, relation: str) -> str:
        return cls.grant_for(relation).label or capfirst(relation.replace("_", " "))

    def validate_record_access_target(self) -> None:
        """Reject a record that cannot currently be shared."""

    def grant_record_access(
        self, relation: str, subject: models.Model | SubjectRef, *,
        origin: str = "base.record_access.grant", mark: str | None = None,
    ) -> None:
        self._share(relation, subject, origin=origin, grant=True, mark=mark)

    def revoke_record_access(
        self, relation: str, subject: models.Model | SubjectRef, *, origin: str = "base.record_access.revoke",
    ) -> None:
        self._share(relation, subject, origin=origin, grant=False)

    def _share(
        self, relation: str, subject: models.Model | SubjectRef, *, origin: str, grant: bool, mark: str | None = None,
    ) -> None:
        permission = self.grant_for(relation).permission
        self.require_access(permission)
        try:
            ref = to_subject_ref(subject)
        except NoActorResolvedError:
            resource = to_object_ref(subject)
            ref = SubjectRef.of(resource.resource_type, resource.resource_id)

        with transaction.atomic(using=router.db_for_write(active_relationship_model())):
            target = self.lock_subject()
            actor, elevated = self.effective_actor(strict=True)
            if elevated:
                target.sudo(reason="base.record_access.admitted")
            else:
                target.require_access(permission, actor)
            target.validate_record_access_target()
            edge = RelationshipTuple(to_object_ref(target), relation, ref)
            if grant:
                target.validate_record_access_subject(relation, subject)
                write_grants(grants=[edge], origin=origin, mark=mark, actor=actor)
                event = record_access_granted
            else:
                write_grants(revocations=[edge], origin=origin, actor=actor)
                event = record_access_revoked
            event.send(sender=type(target), instance=target, relation=relation, subject=ref, origin=origin)

    def direct_record_access(self, relations: Sequence[str] | None = None) -> tuple[DirectRecordAccess, ...]:
        self.validate_record_access_target()
        names = set(declared_grants(type(self)) if relations is None else relations)
        for permission in sorted({self.grant_for(name).permission for name in names}):
            self.require_access(permission)
        resource = to_object_ref(self)
        model = active_relationship_model()
        fields = ("relation", "subject_type", "subject_id", "subject_relation")
        rows = (
            model.objects.db_manager(router.db_for_write(model))
            .for_resource(resource.resource_type, resource.resource_id)
            .filter(relation__in=names).wire_projection().order_by(*fields).values_list(*fields)
        )
        return tuple(DirectRecordAccess(name, SubjectRef.of(kind, key, via)) for name, kind, key, via in rows)
