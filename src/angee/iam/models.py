"""IAM models."""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import UserManager as DjangoUserManager
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone
from rebac import RebacPermissionsMixin

from angee.base.fields import StateField
from angee.base.managers import AngeeManager
from angee.base.models.base import AngeeDataModel
from angee.base.querysets import AngeeQuerySet


class Group(AngeeDataModel, concrete=True):
    """A named set of users."""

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


class UserKind(models.TextChoices):
    PERSON = "person", "Person"
    SERVICE = "service", "Service"


class UserAudience(models.TextChoices):
    """Members reach `iam/audience:member`; guests get only what is shared with them."""

    MEMBER = "member", "Member"
    GUEST = "guest", "Guest"


class UserQuerySet(AngeeQuerySet):
    def people(self) -> UserQuerySet:
        return self.filter(kind=UserKind.PERSON)

    def active_people(self) -> UserQuerySet:
        return self.people().filter(is_active=True)


class UserManager(AngeeManager.from_queryset(UserQuerySet), DjangoUserManager):
    """Angee's permission-scoped manager with Django's create_user and create_superuser."""

    def create_superuser(self, username: str, email: str | None = None, password: str | None = None, **extra: Any):
        extra.setdefault("audience", UserAudience.MEMBER)  # a superuser cannot be a guest
        return super().create_superuser(username, email, password, **extra)


class User(AbstractBaseUser, RebacPermissionsMixin, AngeeDataModel, concrete=True):
    """The site's user."""

    sqid_prefix = "usr_"

    username = models.CharField(max_length=150, unique=True, validators=[UnicodeUsernameValidator()])
    first_name = models.CharField(max_length=150, blank=True)
    last_name = models.CharField(max_length=150, blank=True)
    email = models.EmailField(blank=True)
    kind = StateField(choices_enum=UserKind, default=UserKind.PERSON, db_index=True)
    audience = StateField(
        choices_enum=UserAudience, default=UserAudience.GUEST, db_default=UserAudience.GUEST, db_index=True
    )
    is_staff = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    date_joined = models.DateTimeField(default=timezone.now)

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
        ]

    @property
    def is_person(self) -> bool:
        return self.kind == UserKind.PERSON

    def __str__(self) -> str:
        return self.get_full_name() or self.username

    def get_full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    def get_short_name(self) -> str:
        return self.first_name
