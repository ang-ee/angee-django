"""The record base classes every addon model inherits, and their opt-in mixins."""

from __future__ import annotations

from typing import Any, ClassVar, Self

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import models
from django_compose.models import Composable
from rebac import (
    PermissionDenied,
    RebacMixin,
    RelationshipTuple,
    current_actor,
    delete_relationship,
    to_object_ref,
    to_subject_ref,
    user_subject_type,
    write_relationships,
)

from angee.base.fields import SqidField
from angee.base.managers import AngeeManager


class TimestampMixin(models.Model):
    """Record when a row was created and when it was last saved."""

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        abstract = True

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Stamp ``updated_at`` on a partial save too: Django writes only the named fields."""

        if kwargs.get("update_fields"):
            kwargs["update_fields"] = {*kwargs["update_fields"], "updated_at"}
        super().save(*args, **kwargs)


class SqidMixin(models.Model):
    """Give a record an opaque public id, so primary keys never leave the server."""

    sqid_prefix: ClassVar[str] = ""
    """The model's public-id prefix, for example ``"nte_"``."""

    sqid = SqidField(real_field_name="id", min_length=8)

    class Meta:
        abstract = True

    @property
    def public_id(self) -> str:
        """Return the id clients use for this row, or ``""`` before it is saved."""

        return "" if self.pk is None else str(self.sqid)


class AngeeModel(TimestampMixin, RebacMixin, Composable):
    """A permission-scoped record.

    Reads go through ``objects`` and return only rows the acting user may read.
    Saves and deletes are checked against the model's ``permissions.zed``
    definition, named by ``Meta.rebac_resource_type``.
    """

    objects: ClassVar[AngeeManager[Self]] = AngeeManager()

    class Meta:
        abstract = True

    def acting_user_id(self) -> Any | None:
        """Return the primary key of the user acting on this row, or ``None``.

        The actor pinned on the instance wins over the request's actor. An
        anonymous or non-user actor has no user id.
        """

        actor = self.actor() or current_actor()
        if actor is None or actor.subject_type != user_subject_type() or actor.subject_id in ("", "*"):
            return None
        return get_user_model()._meta.pk.to_python(actor.subject_id)


class AngeeDataModel(SqidMixin, AngeeModel):
    """A record exposed through the API: it also carries a public id."""

    class Meta:
        abstract = True


class AuditMixin(models.Model):
    """Stamp the acting user on every save. Compose with ``AngeeModel``."""

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, editable=False, on_delete=models.SET_NULL, related_name="+",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, editable=False, on_delete=models.SET_NULL, related_name="+",
    )

    class Meta:
        abstract = True

    def save(self, *args: Any, **kwargs: Any) -> None:
        user_id = self.acting_user_id()
        if user_id is not None:
            if self._state.adding and self.created_by_id is None:
                self.created_by_id = user_id
            self.updated_by_id = user_id
            if kwargs.get("update_fields"):
                kwargs["update_fields"] = {*kwargs["update_fields"], "updated_by"}
        super().save(*args, **kwargs)


class OwnerMixin(models.Model):
    """Give a record an owner, defaulting to the user who creates it.

    The model's ``permissions.zed`` reads the column as a relation:
    ``relation owner: auth/user // rebac:field=owner``. Compose with ``AngeeModel``.
    """

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, editable=False, on_delete=models.SET_NULL, related_name="+",
    )

    class Meta:
        abstract = True

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding and self.owner_id is None:
            self.owner_id = self.acting_user_id()
        super().save(*args, **kwargs)


class SharingMixin(models.Model):
    """Let people who hold ``share`` on a record grant it to others.

    The model names the relations that may be handed out, and its
    ``permissions.zed`` declares each one and the ``share`` permission::

        shareable_relations = ("reader",)

        relation reader: auth/user | auth/group#member
        permission share = owner

    A subject is a user, or a group standing for all its members. Compose with
    ``AngeeModel``.
    """

    shareable_relations: ClassVar[tuple[str, ...]] = ()

    class Meta:
        abstract = True

    def share_with(self, subject: models.Model, relation: str) -> None:
        """Grant ``relation`` on this record. Granting it twice changes nothing."""

        write_relationships([self._grant(subject, relation)])

    def unshare_with(self, subject: models.Model, relation: str) -> None:
        """Withdraw ``relation`` from the subject. Withdrawing an absent grant changes nothing."""

        delete_relationship(self._grant(subject, relation))

    def _grant(self, subject: models.Model, relation: str) -> RelationshipTuple:
        """Return the grant, refusing an unshareable relation or an actor who may not share."""

        if relation not in self.shareable_relations:
            raise ValueError(f"{type(self).__name__} does not share the {relation!r} relation.")
        if not self.has_access("share"):
            raise PermissionDenied("Share access to the record is required to change who it is shared with.")
        return RelationshipTuple(resource=to_object_ref(self), relation=relation, subject=to_subject_ref(subject))
