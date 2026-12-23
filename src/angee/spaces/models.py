"""Group ownership, live roster audiences, and members' notification preferences.

``Group`` composes transferable ownership and messaging's audience contract.
``Membership`` owns each party's role, review status and notification preference;
only confirmed rows grant roster access. ``ThreadSpace`` binds
threads to groups; ``ChannelSpace`` and ``VaultSpace`` bind channels and
knowledge vaults to a team on their own rows. REBAC reads these facts live,
including public visibility from the group column.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any, ClassVar, Self

from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, router, transaction
from django.utils.text import slugify
from django_compose.models import Composable
from rebac import PermissionDenied, current_actor, system_context

from angee.base.fields.state import StateField
from angee.base.models.audit import AuditMixin
from angee.base.models.base import AngeeDataModel
from angee.base.models.hierarchy import HierarchyMixin
from angee.base.models.ownership import OwnerMixin
from angee.base.permissions import instance_actor
from angee.messaging.models import AudienceMember, NotificationPolicy, ThreadAudienceMixin
from angee.provenance.contrib.angee.history import HistoryMixin
from angee.spaces.managers import GroupManager, MembershipManager, ThreadSpaceManager


class Group(ThreadAudienceMixin, HierarchyMixin, OwnerMixin, AngeeDataModel, concrete=True):
    """A shared group with one canonical roster and an unscoped parent tree."""

    sqid_prefix = "grp_"

    class GroupVisibility(models.TextChoices):
        """Whether membership is required to read the group and its threads."""

        PUBLIC = "public", "Public"
        PRIVATE = "private", "Private"

    name = models.CharField(max_length=200)
    slug = models.SlugField(blank=True, unique=True)
    description = models.TextField(blank=True, default="")
    visibility = StateField(
        choices_enum=GroupVisibility,
        default=GroupVisibility.PRIVATE,
    )

    objects = GroupManager()

    class Meta(HierarchyMixin.Meta):
        """Django options carrying the hierarchy path index and REBAC identity."""

        abstract = True
        ordering = ("name", "sqid")
        rebac_resource_type = "spaces/group"

    def __str__(self) -> str:
        """Return the group name for Django displays."""

        return self.name

    def thread_audience(self) -> Iterable[AudienceMember]:
        """Read participating roster parties; messaging owns delivery and read checks."""

        membership_model = apps.get_model("spaces", "Membership")
        rows = (
            membership_model.system_queryset()
            .confirmed()
            .filter(
                group_id=self.pk,
                role__in=(
                    membership_model.MembershipRole.OWNER,
                    membership_model.MembershipRole.MODERATOR,
                    membership_model.MembershipRole.MEMBER,
                ),
            )
            .only("party_id", "notification_policy", "subtype_keys")
            .order_by("pk")
        )
        for row in rows.iterator():
            yield AudienceMember(
                party_id=row.party_id,
                notification_policy=NotificationPolicy(row.notification_policy),
                subtype_keys=tuple(row.subtype_keys),
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Persist the group with a unique slug."""

        with transaction.atomic(using=kwargs.get("using") or router.db_for_write(type(self), instance=self)):
            if not self.slug:
                self.slug = self._available_slug()
                update_fields = kwargs.get("update_fields")
                if update_fields is not None:
                    kwargs["update_fields"] = tuple(dict.fromkeys((*update_fields, "slug")))
            super().save(*args, **kwargs)

    def _available_slug(self) -> str:
        """Return the first name-derived slug unused in the shared Group table."""

        slug_field = type(self).slug.field
        max_length = slug_field.max_length or 50
        base = slugify(self.name)[:max_length] or "group"
        owner_model = slug_field.model
        assert issubclass(owner_model, Group)
        candidates = owner_model.system_queryset(lock=("self",))
        if self.pk is not None:
            candidates = candidates.exclude(pk=self.pk)

        candidate = base
        suffix = 1
        while candidates.filter(slug=candidate).exists():
            suffix += 1
            ending = f"-{suffix}"
            candidate = f"{base[: max_length - len(ending)]}{ending}"
        return candidate


class Membership(AuditMixin, HistoryMixin, AngeeDataModel, concrete=True):
    """One party's role-bearing roster row in a shared group.

    A row is a suggestion until someone who manages the group confirms or
    dismisses it (``status``); a source's ``confidence`` in a suggestion stays as
    it asserted it. Only a confirmed row grants its role, resolved live through
    the canonical ``Person.user`` identity link. External parties without
    platform users remain roster rows but grant no REBAC access.
    """

    system_written = ('create', 'update', 'delete')
    system_write_reasons = (
        "spaces.membership.create",
        "spaces.membership.delete",
        "spaces.membership.confirm",
        "spaces.membership.add_confirmed",
        "spaces.membership.dismiss",
        "spaces.membership.role",
        "spaces.membership.set_notifications",
        "merge",
    )
    binding_fields = ("group_id", "party_id")
    # A party merge moves its memberships; groups never merge.
    binding_move_reasons = {"group_id": ("changeset.revert",), "party_id": ("merge", "changeset.revert")}

    sqid_prefix = "mbr_"

    class MembershipRole(models.TextChoices):
        """The access role a confirmed roster row grants on its group."""

        OWNER = "owner", "Owner"
        MODERATOR = "moderator", "Moderator"
        MEMBER = "member", "Member"
        VIEWER = "viewer", "Viewer"

    class MembershipStatus(models.TextChoices):
        """Where a roster row stands in review: suggested, confirmed or dismissed."""

        SUGGESTED = "suggested", "Suggested"
        CONFIRMED = "confirmed", "Confirmed"
        DISMISSED = "dismissed", "Dismissed"

    group = models.ForeignKey(
        "spaces.Group",
        on_delete=models.CASCADE,
        related_name="memberships",
    )
    party = models.ForeignKey(
        "parties.Party",
        on_delete=models.CASCADE,
        related_name="space_memberships",
    )
    role = StateField(choices_enum=MembershipRole, default=MembershipRole.MEMBER)
    status = StateField(choices_enum=MembershipStatus, default=MembershipStatus.SUGGESTED)
    confidence = models.FloatField(default=1.0, validators=(MinValueValidator(0), MaxValueValidator(1)))
    notification_policy = StateField(
        choices_enum=NotificationPolicy,
        default=NotificationPolicy.INBOX,
        db_index=False,
    )
    subtype_keys = models.JSONField(blank=True, default=list)
    objects = MembershipManager()

    def confirm(self) -> None:
        """Confirm this seat: an authorized roster decision, recorded under its audited writer.

        The decision writes only ``status``; the source's ``confidence`` stays as asserted.
        """

        self._decide(self.MembershipStatus.CONFIRMED, reason="spaces.membership.confirm")

    @transaction.atomic
    def dismiss(self) -> None:
        """Dismiss this seat, then end follows whose team read disappears with it."""

        self._decide(self.MembershipStatus.DISMISSED, reason="spaces.membership.dismiss")
        apps.get_model("messaging", "ThreadFollower").objects.end_unreadable_for_party(self.party)

    def _decide(self, status: Membership.MembershipStatus, *, reason: str) -> None:
        """Write ``status`` as the actor's roster decision, which needs ``write__status``."""

        self.require_access("write__status")
        with system_context(reason=reason), transaction.atomic():
            try:
                self.sudo(reason=reason)
                self.status = status
                self.save(update_fields=("status", "updated_at"))
            finally:
                self.unsudo()

    def set_role(self, role: Any) -> Self:
        """Change a roster role with today's row and field permissions."""

        with transaction.atomic():
            locked = type(self).system_queryset(lock=("self",)).get(pk=self.pk)
            locked.require_access("write", instance_actor(self))
            if locked.role != role:
                locked.require_access("write__role")
                locked.role = role
                locked.full_clean(validate_unique=False, validate_constraints=False)
                with system_context(reason="spaces.membership.role"):
                    locked.sudo(reason="spaces.membership.role").save(update_fields=("role", "updated_at"))
                    locked.unsudo()
            return locked

    @transaction.atomic
    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        """Apply the same read cleanup when removing the seat altogether."""

        party = self.party
        result = super().delete(*args, **kwargs)
        apps.get_model("messaging", "ThreadFollower").objects.end_unreadable_for_party(party)
        return result

    class Meta:
        """Django options for the canonical group roster edge."""

        abstract = True
        ordering = ("group", "role", "sqid")
        rebac_resource_type = "spaces/membership"
        constraints = (
            models.UniqueConstraint(
                fields=("group", "party"),
                name="uq_%(app_label)s_membership_group_party",
            ),
        )

    def __str__(self) -> str:
        """Return a readable membership description for Django displays."""

        return f"{self.party_id}∈{self.group_id} ({self.role})"

    def set_notifications(self, policy: NotificationPolicy, subtype_keys: Sequence[str]) -> Self:
        """Set this holder's preference after checking its live identity under a row lock."""

        actor = self.actor() or current_actor()
        if actor is None:
            raise PermissionDenied("An acting user is required to set notification preferences.")
        with transaction.atomic():
            locked = type(self).system_queryset(lock=("self",)).get(pk=self.pk).with_actor(actor)
            if not type(self).system_queryset().held_by(actor).filter(pk=locked.pk).exists():
                raise PermissionDenied("Only the membership holder can set notification preferences.")
            locked.notification_policy = policy
            locked.subtype_keys = list(subtype_keys)
            locked.full_clean(validate_unique=False, validate_constraints=False)
            if any(not isinstance(key, str) or not key for key in locked.subtype_keys):
                raise ValidationError({"subtype_keys": "Select nonempty message subtype keys."})
            keys = set(locked.subtype_keys)
            if len(keys) != len(locked.subtype_keys):
                raise ValidationError({"subtype_keys": "Select each message subtype only once."})
            subtype_model = apps.get_model("messaging", "MessageSubtype")
            declared = set(subtype_model.builtin_options())
            declared.update(
                subtype_model.system_queryset().filter(key__in=keys).values_list("key", flat=True),
            )
            if keys - declared:
                raise ValidationError({"subtype_keys": "Select declared message subtype keys."})
            locked.sudo(reason="spaces.membership.set_notifications").save(
                update_fields=["notification_policy", "subtype_keys", "updated_at"],
            )
            self.refresh_from_db()
        return self


class ThreadSpace(Composable, extends="messaging.Thread"):
    """Group audience contributed onto ``messaging.Thread`` as a same-row field.

    ``Thread.spaces`` is the separately named manager carrying the Spaces thread
    selections; ``Thread.objects`` stays the thread's default manager.
    """

    spaces = ThreadSpaceManager()

    groups = models.ManyToManyField(
        "spaces.Group",
        blank=True,
        related_name="threads",
    )

    class Meta:
        """Abstract same-row extension composed into ``messaging.Thread``."""

        abstract = True


class ChannelSpace(Composable, extends="messaging.Channel"):
    """Bind a messaging channel to a team through its integration parent."""

    hasura_readable_fields: ClassVar[tuple[str, ...]] = ("team",)
    hasura_filterable_fields: ClassVar[tuple[str, ...]] = hasura_readable_fields
    hasura_insertable_fields: ClassVar[tuple[str, ...]] = hasura_readable_fields
    hasura_updatable_fields: ClassVar[tuple[str, ...]] = hasura_readable_fields

    team = models.ForeignKey(
        "spaces.Group",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="channels",
    )

    class Meta:
        """Same-row contribution owned by the addon that knows channels and teams."""

        abstract = True


class VaultSpace(Composable, extends="knowledge.Vault"):
    """Bind a knowledge vault's access to the roster of an optional team.

    The column is the one record of the binding: the roster reads the vault
    through the group's ``post`` and writes it through ``write``; rebinding the
    team is gated by the vault's ``share``, because it hands the vault to another
    roster. Group viewers and public readers gain nothing through it.
    """

    hasura_readable_fields: ClassVar[tuple[str, ...]] = ("team",)
    hasura_filterable_fields: ClassVar[tuple[str, ...]] = hasura_readable_fields
    hasura_insertable_fields: ClassVar[tuple[str, ...]] = hasura_readable_fields
    hasura_updatable_fields: ClassVar[tuple[str, ...]] = hasura_readable_fields

    team = models.ForeignKey(
        "spaces.Group",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="vaults",
    )

    class Meta:
        """Same-row contribution owned by the addon that knows vaults and teams."""

        abstract = True
