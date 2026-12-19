"""The record base classes every addon model inherits, and their opt-in mixins."""

from __future__ import annotations

import sys
from datetime import datetime
from typing import Any, ClassVar, Self

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import F
from django.utils import timezone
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

from angee.base.exceptions import StaleRevisionError
from angee.base.fields import CreatedAtField, SqidField
from angee.base.managers import AngeeManager, TrashManager


class TimestampMixin(models.Model):
    """Record when a row was created and when it was last saved."""

    created_at = CreatedAtField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        abstract = True

    def stamp_created_at(self, at: datetime | None) -> Self:
        """Use a source date for the next insert only, capped at the insertion time."""

        if not self._state.adding:
            raise ValueError("A creation time is stated for a row's insert, before the row is saved.")
        if at is None:
            self.__dict__.pop("_stated_created_at", None)
        else:
            self._stated_created_at = at
        return self

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Stamp partial writes and consume a stated creation date even if the insert fails."""

        if kwargs.get("update_fields"):
            kwargs["update_fields"] = {*kwargs["update_fields"], "updated_at"}
        stated = self.__dict__.pop("_stated_created_at", None)
        if stated is None:
            super().save(*args, **kwargs)
            return

        # Django may call pre_save more than once during a single insert.
        self._saving_created_at = stated
        try:
            super().save(*args, **kwargs)
        finally:
            del self._saving_created_at

    def __getstate__(self) -> dict[str, Any]:
        """Copies and pickled instances must receive their own insertion time."""

        state = super().__getstate__()
        state.pop("_stated_created_at", None)
        state.pop("_saving_created_at", None)
        return state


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

    @classmethod
    def pk_from_public_id(cls, public_id: str) -> Any | None:
        """Return the primary key ``public_id`` names, or ``None`` if it is not one of this model's ids."""

        field = cls._meta.get_field("sqid")
        pk = field.get_prep_value(public_id)
        # sqids decodes some non-canonical strings to a number; only the id the model would issue counts.
        return pk if pk is not None and field.from_db_value(pk, None, None) == public_id else None


class RevisionMixin(models.Model):
    """Count saves, so a writer holding a row lock can tell whether the row changed since a client read it."""

    revision = models.PositiveIntegerField(default=1, editable=False)

    class Meta:
        abstract = True

    def save(self, *args: Any, **kwargs: Any) -> None:
        bump = not self._state.adding
        if bump:
            self.revision = models.F("revision") + 1
            if kwargs.get("update_fields"):
                kwargs["update_fields"] = {*kwargs["update_fields"], "revision"}
        super().save(*args, **kwargs)
        if bump:
            self.refresh_from_db(fields=["revision"])

    def require_revision(self, expected: int) -> None:
        """Refuse a change based on an older read of this row. Call it on a row locked with ``select_for_update``."""

        if self.revision != expected:
            raise ValidationError(
                "Someone else changed this record since you loaded it. Reload and try again.", code="stale"
            )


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


class ArchiveMixin(models.Model):
    """Let a record be archived: kept and readable, but hidden from default lists.

    The model's queryset inherits ``ArchiveQuerySet`` for ``archived()`` and
    ``unarchived()``. Archiving is an ordinary field write, unlike trash.
    """

    is_archived = models.BooleanField(default=False, db_index=True)

    class Meta:
        abstract = True


class TrashMixin(models.Model):
    """Let a record be moved to the trash and restored, instead of deleted.

    ``objects`` leaves trashed rows out; ``objects.trashed()`` and
    ``objects.including_trashed()`` reach them. Both verbs need ``delete`` on
    the record, and ``write`` as any save does. List this mixin before
    ``AngeeModel`` so its manager is the default one.
    """

    is_trashed = models.BooleanField(default=False, db_index=True, editable=False)
    trashed_at = models.DateTimeField(null=True, blank=True, editable=False)
    trashed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, editable=False, on_delete=models.SET_NULL, related_name="+",
    )
    trash_reason = models.TextField(blank=True, default="", editable=False)

    objects: ClassVar[TrashManager[Self]] = TrashManager()

    class Meta:
        abstract = True

    def trash(self, *, reason: str = "") -> None:
        """Move this record to the trash, recording who did it, when and why."""

        self._set_trashed(True, reason)

    def restore(self) -> None:
        """Take this record out of the trash and clear its trash stamps."""

        self._set_trashed(False, "")

    def _set_trashed(self, trashed: bool, reason: str) -> None:
        if self.is_trashed == trashed:
            state = "already in" if trashed else "not in"
            raise ValidationError(f"This {self._meta.verbose_name} is {state} the trash.")
        if not self.has_access("delete"):
            raise PermissionDenied("Delete access to the record is required to trash or restore it.")
        self.is_trashed = trashed
        self.trashed_at = timezone.now() if trashed else None
        self.trashed_by_id = self.acting_user_id() if trashed else None
        self.trash_reason = reason
        self.save(update_fields={"is_trashed", "trashed_at", "trashed_by", "trash_reason"})


class OptimisticLockMixin(models.Model):
    """Refuse a save made from a stale copy of the row.

    Every save of an existing row must match the stored ``revision`` and
    advances it by one. By default the revision the instance was loaded with is
    the one expected; a caller holding the revision a client last saw passes it
    as ``save(expected_revision=...)``. A mismatch raises ``StaleRevisionError``
    and writes nothing. Queryset ``update()`` is not checked. List this mixin
    before ``AngeeModel``.
    """

    revision = models.PositiveIntegerField(default=1, editable=False)

    class Meta:
        abstract = True

    def require_revision(self, expected: int) -> None:
        """Raise ``StaleRevisionError`` unless this row is at the revision the caller expects."""

        if expected != self.revision:
            raise StaleRevisionError(expected, self.revision)

    def save(self, *args: Any, expected_revision: int | None = None, **kwargs: Any) -> None:
        update_fields = kwargs.get("update_fields")
        if self._state.adding or (update_fields is not None and not update_fields):
            super().save(*args, **kwargs)
            return
        loaded = self.revision
        expected = loaded if expected_revision is None else expected_revision
        rows = type(self)._base_manager.filter(pk=self.pk)
        with transaction.atomic():
            if not rows.filter(revision=expected).update(revision=F("revision") + 1):
                raise StaleRevisionError(expected, rows.values_list("revision", flat=True).first())
            self.revision = expected + 1
            try:
                super().save(*args, **kwargs)
            except Exception:
                self.revision = loaded
                raise


def role_anchor(resource_type: str, *, name: str, module: str | None = None) -> type[AngeeModel]:
    """Return the table-less model that stands for a role namespace such as ``"storage/role"``.

    ``permissions.zed`` may name a role as a constant subject
    (``relation admin: storage/role // rebac:const=admin``). REBAC needs a model
    carrying that resource type, though a role has no rows. An addon declares
    one beside its models, binding it to the same ``name``::

        StorageRole = role_anchor("storage/role", name="StorageRole")

    ``module`` defaults to the calling module, where the composer looks the
    model up. Pass ``module=__name__`` when calling through a helper.
    """

    meta = type("Meta", (), {"abstract": True, "managed": False, "rebac_resource_type": resource_type})
    namespace = {
        "__module__": module or sys._getframe(1).f_globals["__name__"],
        "__qualname__": name,
        "__doc__": f"Table-less anchor for the ``{resource_type}`` roles.",
        "id": models.CharField(max_length=64, primary_key=True),
        "Meta": meta,
    }
    return type(name, (AngeeModel,), namespace, concrete=True)
