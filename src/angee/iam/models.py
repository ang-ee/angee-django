from __future__ import annotations

import logging
import secrets
from collections.abc import Iterable
from copy import copy
from functools import partial
from typing import Any, ClassVar

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.hashers import UNUSABLE_PASSWORD_PREFIX, make_password
from django.contrib.auth.models import UserManager as DjangoUserManager
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models, transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Lower
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables
from rebac import ObjectRef, RebacPermissionsMixin, SubjectRef, check_new, roles, system_context, to_subject_ref
from rebac import backend as rebac_backend
from rebac.resources import model_for_resource_type, model_resource_type

from angee.base.fields import StateField
from angee.base.managers import AngeeManager
from angee.base.models import AngeeDataModel, AngeeModel, RevisionMixin
from angee.base.querysets import AngeeQuerySet

logger = logging.getLogger(__name__)


class IAMProtected(AngeeModel, concrete=True):
    """Table-less rebac type for `iam/protected`: accounts no one may manage."""

    id = models.CharField(max_length=64, primary_key=True)

    class Meta:
        abstract = True
        managed = False
        rebac_resource_type = "iam/protected"


class Role(AngeeModel, concrete=True):
    """Table-less rebac type for `angee/role`: a role's holders live in zed."""

    id = models.CharField(max_length=64, primary_key=True)

    class Meta:
        abstract = True
        managed = False
        rebac_resource_type = "angee/role"


# The subjects a role or a people picker names: a person, or a group's members.
SUBJECT_KINDS = (("auth/user", ""), ("auth/group", "member"))


def admin_role() -> ObjectRef:
    return ObjectRef.parse(settings.REBAC_UNIVERSAL_ADMIN_ROLE)


class Group(AngeeDataModel, concrete=True):
    sqid_prefix = "igr_"

    name = models.CharField(max_length=150, unique=True)
    description = models.TextField(blank=True, default="")
    members = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="groups")

    class Meta:
        abstract = True
        rebac_resource_type = "auth/group"
        rebac_subject_relation = "member"

    def __str__(self) -> str:
        return self.name

    def member_list(self) -> list[Any]:
        """Members by username. Whoever may read the group sees all of them."""
        with system_context(reason="iam.group.members"):
            return list(self.members.order_by("username"))


class UserKind(models.TextChoices):
    PERSON = "person", "Person"
    SERVICE = "service", "Service"


class UserAudience(models.TextChoices):
    """Members reach `iam/audience:member`; guests get only what is shared with them."""

    MEMBER = "member", "Member"
    GUEST = "guest", "Guest"


class UserAccountAction(models.TextChoices):
    """IAM's own actions on another person's account; `User.account_actions` offers them."""

    SET_ACTIVE = "set_active", "Set active"
    RENAME = "rename", "Rename"
    ISSUE_PASSWORD = "issue_password", "Issue password"
    RESET_PASSWORD = "reset_password", "Reset password"
    SET_PASSWORD = "set_password", "Set password"


class UserQuerySet(AngeeQuerySet):
    def people(self) -> UserQuerySet:
        return self.filter(kind=UserKind.PERSON)

    def active_people(self) -> UserQuerySet:
        return self.people().filter(is_active=True)

    def manageable_by(self, actor: Any) -> UserQuerySet:
        """People whose account actions `actor` may run: never a protected account.

        Protected: staff, superusers, members of `iam/protected:main` (admins, and
        roles other addons add there), and the actor's own account. System code has no
        actor, so only the last rule does not apply to it.
        """
        protected = Q(is_staff=True) | Q(is_superuser=True)
        holders = rebac_backend().lookup_subjects(
            resource=ObjectRef("iam/protected", "main"), action="member", subject_type="auth/user"
        )
        ids = {subject.subject_id for subject in holders}
        if "*" in ids:
            return self.none()
        protected |= Q(pk__in=ids)
        if actor is not None and (subject := to_subject_ref(actor)).subject_type == "auth/user":
            protected |= Q(pk=subject.subject_id)
        return self.people().exclude(protected)

    def may_run(self, action: str, actor: Any) -> Exists:
        """Per-row SQL flag: `actor` holds `action` on the row, the account is manageable and nothing blocks it."""
        rows = self.with_actor(actor).with_action(action).manageable_by(actor)
        for condition, _message in self.model.account_action_blockers(action):
            rows = rows.exclude(condition)
        return Exists(rows.filter(pk=OuterRef("pk")))

    def viewable_by(self, actor: Any) -> UserQuerySet:
        """People `actor` may view the app as: active, and never a protected account."""
        people = self.with_actor(actor).with_action("view_as").manageable_by(actor).filter(is_active=True)
        return people.order_by("first_name", "last_name", "username")

    def colleagues_of(self, viewer: Any) -> UserQuerySet:
        """Active members `viewer` may read, by name. A guest has no colleagues."""
        if viewer.audience != UserAudience.MEMBER:
            return self.none()
        members = self.with_actor(viewer).active_people().filter(audience=UserAudience.MEMBER)
        return members.order_by("first_name", "last_name", "username")


class UserManager(AngeeManager.from_queryset(UserQuerySet), DjangoUserManager):
    def create_superuser(self, username: str, email: str | None = None, password: str | None = None, **extra: Any):
        """Create a superuser who also holds the admin role: rebac ignores `is_superuser`."""
        extra.setdefault("audience", UserAudience.MEMBER)
        with transaction.atomic():
            user = super().create_superuser(username, email, password, **extra)
            roles.grant(actor=user, role=settings.REBAC_UNIVERSAL_ADMIN_ROLE)
        return user

    def has_admin(self) -> bool:
        """Whether anyone holds the admin role, directly or through a group, even if deactivated."""
        holders = rebac_backend().lookup_subjects(resource=admin_role(), action="holder", subject_type="auth/user")
        return any(holders)

    def upsert_service_account(self, *, username: str, name: str, user_id: Any = None) -> User:
        """Create an owner's service account, or rename the one it has; it is a member that cannot sign in."""
        identity = {"username": username, "first_name": name, "last_name": "", "email": "", "kind": UserKind.SERVICE}
        with system_context(reason="iam.service_account"), transaction.atomic():
            if user_id is None:
                user, created = self.get_or_create(
                    username=username, defaults={**identity, "audience": UserAudience.MEMBER}
                )
                if created:
                    return user
            else:
                user = self.get(pk=user_id)
            changed = [field for field, value in identity.items() if getattr(user, field) != value]
            for field in changed:
                setattr(user, field, identity[field])
            if changed:
                user.save(update_fields=[*changed, "updated_at"])
            return user

    def get_for_session(self, user_id: Any) -> User:
        """Load a signed-in user by id, before any actor is known."""
        return self.system_context(reason="iam.session").get(pk=user_id)

    def admit_view_as(self, actor: Any, public_id: str) -> User | None:
        """The person `actor` asks to view the app as, or None to refuse. GraphQL's view-as calls this."""
        person = self.viewable_by(actor).filter(sqid=public_id).first()
        # rebac's copy drops the actor the row was read with, so the preview has only the person's own rights.
        return copy(person) if person is not None else None

    def subject_labels(self, viewer: Any, subjects: Iterable[str]) -> dict[str, str]:
        """Names of saved `auth/user:…` and `auth/group:…#member` choices that `viewer` may read."""
        refs = {value: ref for value in subjects if (ref := self.parse_subject(value)) is not None}
        group_rows = apps.get_model("iam", "Group").objects.with_actor(viewer)
        names = {
            "auth/user": self._names_by_id(self.with_actor(viewer), refs, "auth/user"),
            "auth/group": self._names_by_id(group_rows, refs, "auth/group"),
        }
        labels = {}
        for value, ref in refs.items():
            if ref.subject_id in names[ref.subject_type]:
                labels[value] = names[ref.subject_type][ref.subject_id]
        return labels

    def parse_subject(self, value: str) -> SubjectRef | None:
        """`auth/user:<id>` or `auth/group:<id>#member`, as one of SUBJECT_KINDS; anything else is None."""
        try:
            ref = SubjectRef.parse(value)
        except ValueError:
            return None
        if (ref.subject_type, ref.optional_relation) not in SUBJECT_KINDS:
            return None
        pk = model_for_resource_type(ref.subject_type).pk_from_public_id(ref.subject_id)
        return SubjectRef.of(ref.subject_type, str(pk), ref.optional_relation) if pk is not None else None

    def public_subject(self, ref: SubjectRef) -> SubjectRef:
        """The client form of a SUBJECT_KINDS ref: the model's public id in place of the primary key."""
        model = model_for_resource_type(ref.subject_type)
        row = model(pk=model._meta.pk.to_python(ref.subject_id))
        return SubjectRef.of(ref.subject_type, row.public_id, ref.optional_relation)

    @staticmethod
    def _names_by_id(rows: models.QuerySet[Any], refs: dict[str, SubjectRef], subject_type: str) -> dict[str, str]:
        ids = [ref.subject_id for ref in refs.values() if ref.subject_type == subject_type]
        return {str(row.pk): str(row) for row in rows.filter(pk__in=ids)}


def no_password() -> str:
    return make_password(None)


class ServiceUserMixin(models.Model):
    """An owner that acts through its own service account, such as a workflow or an agent.

    The owner declares `service_user_prefix` and a nullable, protected one-to-one `user` to the user
    model. It calls `sync_service_user()` after its own save and `deactivate_service_user()` when deleted.
    """

    service_user_prefix: ClassVar[str]
    public_id: str
    user: Any
    user_id: Any

    class Meta:
        abstract = True

    def sync_service_user(self) -> User:
        if self.pk is None:
            raise ValueError("Save the owner before syncing its service account.")
        user = get_user_model().objects.upsert_service_account(
            username=f"{self.service_user_prefix}-{self.public_id}", name=str(self), user_id=self.user_id
        )
        if self.user_id != user.pk:
            type(self)._base_manager.filter(pk=self.pk).update(user_id=user.pk)
        self.user = user
        return user

    def deactivate_service_user(self) -> None:
        """Switch the account off but keep it, so old records still name it."""
        if self.user_id is not None:
            with system_context(reason="iam.service_account"):
                get_user_model().objects.get(pk=self.user_id).deactivate_service()


class User(AbstractBaseUser, RebacPermissionsMixin, RevisionMixin, AngeeDataModel, concrete=True):
    sqid_prefix = "usr_"

    username = models.CharField(max_length=150, unique=True, validators=[UnicodeUsernameValidator()])
    first_name = models.CharField(max_length=150, blank=True)
    last_name = models.CharField(max_length=150, blank=True)
    email = models.EmailField(blank=True)
    password = models.CharField(max_length=128, default=no_password)
    kind = StateField(choices_enum=UserKind, default=UserKind.PERSON, db_index=True)
    audience = StateField(
        choices_enum=UserAudience, default=UserAudience.GUEST, db_default=UserAudience.GUEST, db_index=True
    )
    is_staff = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    date_joined = models.DateTimeField(default=timezone.now)
    preferences = models.JSONField(default=dict, blank=True)

    objects = UserManager()

    EMAIL_FIELD = "email"
    USERNAME_FIELD = "username"
    REQUIRED_FIELDS = ["email"]

    class Meta:
        abstract = True
        swappable = "AUTH_USER_MODEL"
        rebac_resource_type = "auth/user"
        rebac_display_fields = ("id",)
        constraints = [
            models.CheckConstraint(
                condition=~Q(is_superuser=True, audience=UserAudience.GUEST),
                name="iam_user_superuser_not_guest",
            ),
            models.UniqueConstraint(
                Lower("email"),
                condition=Q(kind=UserKind.PERSON) & ~Q(email=""),
                name="iam_user_person_email_unique",
                violation_error_message="An account with this email already exists.",
            ),
            models.CheckConstraint(
                condition=~Q(kind=UserKind.SERVICE) | Q(password__startswith=UNUSABLE_PASSWORD_PREFIX),
                name="iam_user_service_has_no_password",
            ),
        ]

    @property
    def is_person(self) -> bool:
        return self.kind == UserKind.PERSON

    def __str__(self) -> str:
        return self.get_full_name() or self.username

    def permitted(self, refs: Iterable[str]) -> list[str]:
        """The `<app_label.Model>#<permission>` refs this person holds on new rows of that model.

        It only answers what roles give, without any particular row, so the app can hide menus. An
        unknown model or permission raises ValueError, so a misspelt menu fails loudly.
        """
        targets = {ref: self._permission_target(ref) for ref in dict.fromkeys(refs)}
        return [ref for ref, target in targets.items() if self._holds_on_new_rows(*target)]

    @staticmethod
    def _permission_target(ref: str) -> tuple[str, str]:
        """Turn `iam.User#create` into rebac's `("auth/user", "create")`, or raise ValueError."""
        label, _, permission = ref.partition("#")
        try:
            resource_type = model_resource_type(apps.get_model(label))
        except LookupError, ValueError:
            resource_type = None
        if resource_type is None or rebac_backend().schema().get_permission(resource_type, permission) is None:
            raise ValueError(f"Unknown permission {ref!r}; expected '<app_label.Model>#<permission>'.")
        return resource_type, permission

    def _holds_on_new_rows(self, resource_type: str, permission: str) -> bool:
        return check_new(subject=to_subject_ref(self), action=permission, resource_type=resource_type).allowed

    def update_preferences(self, preferences: dict[str, Any]) -> None:
        # An update, not save(): the person's own settings must not make an admin's open edit stale.
        with system_context(reason="iam.preferences"):
            type(self).objects.filter(pk=self.pk).update(preferences=preferences)
        self.preferences = preferences

    @classmethod
    def account_actions(cls) -> tuple[str, ...]:
        """The actions offered on an account, each named by its zed permission on auth/user.

        An addon adds one by extending this through `super()`, and runs it under
        `lock_for_account_action`.
        """
        return tuple(UserAccountAction.values)

    @classmethod
    def account_action_blockers(cls, action: str) -> tuple[tuple[Q, str], ...]:
        """Account states that refuse `action`, each with the message the caller sees.

        An addon adds its own through `super()`. Protected accounts are not listed
        here: `manageable_by` refuses them first, whatever this returns.
        """
        inactive = (Q(is_active=False), "Only active accounts can receive a password.")
        no_password = Q(password__startswith=UNUSABLE_PASSWORD_PREFIX)
        if action == UserAccountAction.ISSUE_PASSWORD:
            return (inactive, (~no_password, "This account already has a password; reset it instead."))
        if action == UserAccountAction.RESET_PASSWORD:
            return (inactive, (no_password, "This account has no password to reset; issue one instead."))
        if action == UserAccountAction.SET_PASSWORD:
            return (inactive,)
        return ()

    def set_active(self, active: bool, *, expected_revision: int) -> None:
        with transaction.atomic():
            user = self.lock_for_account_action(UserAccountAction.SET_ACTIVE, expected_revision)
            user.is_active = active
            self._save_action(user, UserAccountAction.SET_ACTIVE, ["is_active"])

    def rename(self, *, first_name: str, last_name: str, expected_revision: int) -> None:
        with transaction.atomic():
            user = self.lock_for_account_action(UserAccountAction.RENAME, expected_revision)
            user.first_name, user.last_name = first_name, last_name
            self._save_action(user, UserAccountAction.RENAME, ["first_name", "last_name"])

    @sensitive_variables("password")
    def issue_password(self) -> str:
        """Give a person without a password a random one, and return it this once."""
        password = secrets.token_urlsafe(24)
        self._replace_password(UserAccountAction.ISSUE_PASSWORD, password, expected_revision=None)
        return password

    @sensitive_variables("password")
    def reset_password(self, *, expected_revision: int) -> str:
        """Replace a person's password with a random one, and return it this once."""
        password = secrets.token_urlsafe(24)
        self._replace_password(UserAccountAction.RESET_PASSWORD, password, expected_revision=expected_revision)
        return password

    @sensitive_variables("password")
    def set_account_password(self, password: str, *, expected_revision: int) -> None:
        """Give another person the password an admin typed; the caller checks its strength."""
        self._replace_password(UserAccountAction.SET_PASSWORD, password, expected_revision=expected_revision)

    @sensitive_variables("password")
    def _replace_password(self, action: str, password: str, *, expected_revision: int | None) -> None:
        with transaction.atomic():
            user = self.lock_for_account_action(action, expected_revision)
            user.set_password(password)
            self._save_action(user, action, ["password"])

    @sensitive_variables("password")
    def change_password(self, password: str) -> None:
        """Replace the person's own password; the caller has checked the current one and the new one's strength.

        Refused as stale if the account changed since this instance was loaded, such as by an admin's reset.
        """
        if not self.has_access("change_password"):
            raise PermissionDenied("You can change only your own password.")
        with transaction.atomic():
            with system_context(reason="iam.account.change_password"):
                user = type(self).objects.select_for_update().get(pk=self.pk)
            user.require_revision(self.revision)
            user.set_password(password)
            self._save_action(user, "change_password", ["password"])

    def lock_for_account_action(self, action: str, expected_revision: int | None) -> User:
        """Lock this account for `action`.

        rebac decides who, `manageable_by` which accounts, `account_action_blockers` in which state.
        """
        if not self.has_access(action):
            raise PermissionDenied(f"You may not {action} this account.")
        actor, _bypass = self.effective_actor(strict=True)
        with system_context(reason=f"iam.account.{action}"):
            users = type(self).objects
            user = users.manageable_by(actor).select_for_update().filter(pk=self.pk).first()
            if user is None:
                raise ValidationError("Only unprotected person accounts can be changed here.")
            if expected_revision is not None:
                user.require_revision(expected_revision)
            for condition, message in self.account_action_blockers(action):
                if users.filter(condition, pk=self.pk).exists():
                    raise ValidationError(message)
        return user

    def _save_action(self, user: User, action: str, fields: list[str]) -> None:
        with system_context(reason=f"iam.account.{action}"):
            user.save(update_fields=fields)
        for field in [*fields, "revision"]:
            setattr(self, field, getattr(user, field))
        actor, _bypass = self.effective_actor(strict=True)
        target = to_subject_ref(user)
        transaction.on_commit(
            partial(logger.info, "IAM account action: action=%s actor=%s target=%s", action, actor, target)
        )

    @property
    def is_admin(self) -> bool:
        """Whether this person holds the admin role, directly or through a group."""
        return (
            rebac_backend().check_access(subject=to_subject_ref(self), action="holder", resource=admin_role()).allowed
        )

    def may_hold(self, role: ObjectRef) -> bool:
        """Whether granting `role` makes sense: zed gives a guest no admin power, so the grant would only mislead."""
        return role != admin_role() or self.audience == UserAudience.MEMBER

    def deactivate_service(self) -> None:
        if self.kind != UserKind.SERVICE:
            raise ValidationError("Only service accounts are switched off by their owner.")
        if self.is_active:
            self.is_active = False
            self.save(update_fields=["is_active", "updated_at"])

    def get_full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    def get_short_name(self) -> str:
        return self.first_name
