"""Source models for identity: users and the groups they belong to."""

from __future__ import annotations

from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import UserManager
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.db import models
from django.utils import timezone
from django_compose.models import Composable
from rebac import (
    PermissionDenied,
    RelationshipTuple,
    delete_relationship,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.permissions_mixin import RebacPermissionsMixin

from angee.base.models import AngeeDataModel, SqidMixin


class User(SqidMixin, AbstractBaseUser, RebacPermissionsMixin, Composable, concrete=True):
    """The account a person signs in with.

    It carries Django's usual account fields but not Django's groups and
    permission tables: membership and access are relationships, through
    :class:`Group` and each model's ``permissions.zed``.

    User rows are not permission-scoped yet. Nothing lists them through the
    API; sign-in reads them through Django's authentication backend.
    """

    sqid_prefix = "usr_"

    username = models.CharField(max_length=150, unique=True, validators=[UnicodeUsernameValidator()])
    email = models.EmailField(blank=True)
    first_name = models.CharField(max_length=150, blank=True)
    last_name = models.CharField(max_length=150, blank=True)
    is_staff = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    date_joined = models.DateTimeField(default=timezone.now)

    objects = UserManager()

    EMAIL_FIELD = "email"
    USERNAME_FIELD = "username"
    REQUIRED_FIELDS = ("email",)

    class Meta:
        abstract = True
        swappable = "AUTH_USER_MODEL"


class Group(AngeeDataModel, concrete=True):
    """A named set of users that can be granted access as one subject.

    Membership is a relationship, not a table of its own: a schema grants a
    group with ``auth/group#member``, and every member holds that grant.
    Platform admins manage groups; members can see the groups they are in.
    """

    sqid_prefix = "igr_"

    name = models.CharField(max_length=150, unique=True)
    description = models.TextField(blank=True, default="")

    class Meta:
        abstract = True
        ordering = ("name",)
        rebac_resource_type = "auth/group"
        rebac_subject_relation = "member"

    def __str__(self) -> str:
        return self.name

    def add_member(self, user: models.Model) -> None:
        """Make ``user`` a member. Adding an existing member changes nothing."""

        write_relationships([self._membership(user)])

    def remove_member(self, user: models.Model) -> None:
        """End ``user``'s membership. Removing a non-member changes nothing."""

        delete_relationship(self._membership(user))

    def _membership(self, user: models.Model) -> RelationshipTuple:
        """Return the membership relationship, refusing an actor who may not change this group."""

        if not self.has_access("write"):
            raise PermissionDenied("Write access to the group is required to change its members.")
        return RelationshipTuple(resource=to_object_ref(self), relation="member", subject=to_subject_ref(user))
