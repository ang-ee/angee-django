"""Source models for Angee identity.

Pure identity: the swappable ``User`` and its manager. Its account actions are
an open set (``User.account_actions``); ``iam_messaging`` adds the emailed
sign-in link. The OAuth connection
substrate (``OAuthClient``/``ExternalAccount``/``Credential``) is owned by
``integrate``; OIDC login fields are contributed onto that OAuth client by
``iam_integrate_oidc``. User rows and fields are policy-scoped. The member-only
people picker excludes guests, then applies active-human filtering, search,
ordering and limits. References to unreadable people use shared redaction.
"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import copy
from functools import partial
from typing import Any, ClassVar, Self, cast

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.base_user import AbstractBaseUser, BaseUserManager
from django.contrib.auth.hashers import UNUSABLE_PASSWORD_PREFIX
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.validators import UnicodeUsernameValidator
from django.core import checks
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, router, transaction
from django.db.models import Exists, F, OuterRef, Q, TextField
from django.db.models.functions import Cast
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.debug import sensitive_variables
from rebac import (
    ObjectRef,
    PermissionDenied,
    RelationshipTuple,
    SubjectRef,
    app_settings,
    check_new,
    current_actor,
    model_identities,
    resolve_subjects,
    system_context,
    to_object_ref,
    to_subject_ref,
    user_subject_type,
)
from rebac.actors import is_sudo
from rebac.errors import MissingActorError
from rebac.managers import RebacQuerySet
from rebac.models import active_relationship_model
from rebac.permissions_mixin import RebacPermissionsMixin
from rebac.resources import model_resource_type
from rebac.roles import ROLE_RELATION

from angee.base.email_addresses import ADDRESS_WHITESPACE, normalize_local_part, require_unpadded_address
from angee.base.exceptions import DomainError
from angee.base.fields.state import StateField
from angee.base.grants import move_subject_grants, write_grants
from angee.base.identity import canonical_subject_ref
from angee.base.managers import AngeeManager, MergeableUnscopedManager
from angee.base.models.base import AngeeDataModel
from angee.base.models.identity import PublicIdentity, instance_from_public_id
from angee.base.models.locks import OptimisticLockMixin
from angee.base.models.merge import MERGE_REASON, MergeableMixin
from angee.base.models.roles import role_anchor
from angee.base.querysets import AngeeQuerySet, MergeableUnscopedQuerySet, by_key
from angee.base.signals import publish_change
from angee.iam.events import person_created
from angee.iam.identity import user_label
from angee.iam.roles import platform_admin_role, protected_account_holders, require_guest_eligible, subject_has_role

VISIBLE_PEOPLE_DEFAULT_LIMIT = 20
"""Default page size for member-facing people surfaces."""

VISIBLE_PEOPLE_MAX_LIMIT = 100
"""Upper bound a people-surface caller's ``limit`` is clamped to."""

VIEWABLE_PEOPLE_MAX_LIMIT = 25
"""Maximum preview results after SQL admission."""

IAMProtected = role_anchor("iam/protected", name="IAMProtected")

PROTECTED_ACCOUNT_MESSAGE = "This account is protected: it is your own, staff, a superuser, or holds an elevated role."
"""Refusal for account operations that retain full protected-account restrictions."""

logger = logging.getLogger(__name__)


def bounded_limit(limit: int, *, maximum: int = VISIBLE_PEOPLE_MAX_LIMIT) -> int:
    """Clamp a people-picker limit to IAM's supported range."""

    return max(1, min(int(limit), maximum))


def _require_confirmed(confirmed: bool, message: str) -> None:
    """Refuse an account action its caller did not explicitly confirm."""

    if confirmed is not True:
        raise ValidationError({"confirmed": message})


class Group(AngeeDataModel, concrete=True):
    """Named IAM principal set materialized into composed runtimes."""

    sqid_prefix = "igr_"

    name = models.CharField(max_length=150, unique=True)
    description = models.TextField(blank=True, default="")

    class Meta:
        """Native group identity and default membership subject set."""

        abstract = True
        rebac_resource_type = "auth/group"
        rebac_id_attr = "pk"
        rebac_subject_relation = "member"

    def __str__(self) -> str:
        """Return the group name used by subject-label resolution."""

        return self.name

    def member_rows(self) -> models.QuerySet[Any]:
        """Select this group's direct membership tuples, ordered by subject."""

        ref = to_object_ref(self)
        return active_relationship_model().objects.filter(
            resource_type=ref.resource_type, resource_id=ref.resource_id, relation=ROLE_RELATION,
        ).order_by_subject()

    def binding_rows(self) -> models.QuerySet[Any]:
        """Select the tuples bound to this group's member subject set, ordered by resource."""

        subject = to_subject_ref(self)
        return active_relationship_model().objects.filter(
            subject_type=subject.subject_type, subject_id=subject.subject_id,
            optional_subject_relation=subject.optional_relation,
        ).order_by_resource()

    @staticmethod
    def member_subject(value: str, *, require_existing: bool = True) -> SubjectRef:
        """Validate one canonical user subject accepted by group membership."""

        subject = canonical_subject_ref(value)
        if subject.subject_type != user_subject_type() or subject.optional_relation:
            raise ValueError(f"Group members must use canonical '{user_subject_type()}:<id>' subjects.")
        if require_existing and subject not in resolve_subjects((subject,)):
            raise ValueError(f"Group member {value!r} was not found.")
        return subject

    def add_member(
        self,
        subject: str,
        *,
        caveat_name: str = "",
        caveat_context: Mapping[str, Any] | None = None,
    ) -> None:
        """Grant one existing user direct membership in this group."""

        if not self.has_access("write"):
            raise PermissionDenied("Write access to the IAM group is required.")
        with transaction.atomic():
            write_grants(origin="iam.group.add_member", grants=[RelationshipTuple(
                subject=self.member_subject(subject),
                resource=to_object_ref(self),
                relation=ROLE_RELATION,
                caveat_name=caveat_name,
                caveat_context=dict(caveat_context or {}),
            )])
            publish_change(self, action="update", update_fields=())

    def remove_member(self, subject: str, *, caveat_name: str = "") -> bool:
        """Revoke an exact direct membership, allowing a stale user subject."""

        if not self.has_access("write"):
            raise PermissionDenied("Write access to the IAM group is required.")
        with transaction.atomic():
            removed = write_grants(origin="iam.group.remove_member", revocations=[RelationshipTuple(
                subject=self.member_subject(subject, require_existing=False),
                resource=to_object_ref(self),
                relation=ROLE_RELATION,
                caveat_name=caveat_name,
            )])
            if removed:
                publish_change(self, action="update", update_fields=())
            return bool(removed)


class UserKind(models.TextChoices):
    """Kind of IAM principal stored in the swappable user table."""

    PERSON = "person", "Person"
    SERVICE = "service", "Service"


class UserAudience(models.TextChoices):
    """Workspace tier, independent of whether an account is a person or service."""

    MEMBER = "member", "Member"
    GUEST = "guest", "Guest"


class UserAccountAction(models.TextChoices):
    """IAM's own account actions, each named by its Zed permission; ``User.account_actions`` offers them."""

    SET_ACTIVE = "set_active", "Set active"
    RENAME = "rename", "Rename"
    RESET_PASSWORD = "reset_password", "Reset password"
    ISSUE_PASSWORD = "issue_password", "Issue password"
    SET_PASSWORD = "set_password", "Set password"


class AccountExists(DomainError):
    """A person email is already claimed; never carries an account's details."""

    code = "ACCOUNT_EXISTS"


class AmbiguousAccountEmail(DomainError):
    """Multiple person accounts claim one email; carries no account details."""

    code = "ACCOUNT_EMAIL_AMBIGUOUS"


class _AudienceWritesQuerySet[UserT: User](models.QuerySet[UserT]):
    """Apply the account's audience invariant through both native managers."""

    def update(self, **kwargs: Any) -> int:
        if not {"audience", "is_superuser"}.intersection(kwargs):
            return super().update(**kwargs)
        actor, bypass = (
            self.effective_actor(strict=True) if isinstance(self, RebacQuerySet) else (current_actor(), is_sudo())
        )
        expressions = {
            f"_next_{name}": value if isinstance(value, (models.expressions.BaseExpression, F)) else models.Value(value)
            for name, value in kwargs.items() if name in {"audience", "is_superuser"}
        }
        self._for_write = True
        with transaction.atomic(using=self.db):
            rows = self.with_action("write").scoped() if isinstance(self, RebacQuerySet) else self
            ids = []
            for user in rows.order_by("pk").select_for_update().annotate(**expressions):
                previous = user.audience
                user.is_superuser = getattr(user, "_next_is_superuser", user.is_superuser)
                user.validate_audience(
                    getattr(user, "_next_audience", previous), previous=previous, actor=actor, bypass=bypass,
                )
                ids.append(user.pk)
            written = sum(super(_AudienceWritesQuerySet, batch).update(**kwargs) for batch in by_key(self, ids))
            self._result_cache = None
            return written

    def bulk_create(
        self, objs: Iterable[UserT], batch_size: int | None = None, ignore_conflicts: bool = False,
        update_conflicts: bool = False, update_fields: Iterable[str] | None = None,
        unique_fields: Iterable[str] | None = None,
    ) -> list[UserT]:
        candidates = list(objs)
        fields = tuple(update_fields) if update_fields is not None else None
        unique = tuple(unique_fields) if unique_fields is not None else None
        if update_conflicts and {"audience", "is_superuser"}.intersection(fields or ()):
            raise ValidationError("Account conflict updates require checked instance saves.")
        actor, bypass = (
            self.effective_actor(strict=True) if isinstance(self, RebacQuerySet) else (current_actor(), is_sudo())
        )
        self._for_write = True
        with transaction.atomic(using=self.db):
            for user in candidates:
                user.validate_audience(user.audience, previous=None, actor=actor, bypass=bypass)
            return super().bulk_create(
                candidates, batch_size=batch_size, ignore_conflicts=ignore_conflicts,
                update_conflicts=update_conflicts, update_fields=fields, unique_fields=unique,
            )


class UserUnscopedQuerySet[UserT: User](_AudienceWritesQuerySet[UserT], MergeableUnscopedQuerySet[UserT]):
    """Unfiltered account reads and merge redirects with the same audience write guard."""


_UserUnscopedManagerBase = MergeableUnscopedManager.from_queryset(UserUnscopedQuerySet)


class UserUnscopedManager[UserT: User](_UserUnscopedManagerBase[UserT]):
    """Native base manager retaining account invariants."""


class UserQuerySet[UserT: User](_AudienceWritesQuerySet[UserT], AngeeQuerySet[UserT]):
    """Queryset vocabulary for user-row surfaces."""

    def people(self) -> Self:
        """Return login-capable human users, excluding service-account rows."""

        return self.filter(kind=UserKind.PERSON)

    def active_people(self) -> Self:
        """Return active human user rows.

        Activity is a restricted field (``read__is_active``). Pickers offer
        only accounts whose readable activity value is true.
        """

        actor, unscoped = self.effective_actor()
        return self.people().exclude(self.inactive_condition(None if unscoped else actor))

    def inactive_condition(self, actor: Any = None) -> Q:
        """Match inactive or undisclosed accounts; system callers use the column."""

        if actor is None:
            return Q(is_active=False)
        accounts = self.model._default_manager.with_actor(actor)
        active = accounts.alias(_iam_active=accounts.readable("is_active")).filter(_iam_active=True)
        return ~Q(pk__in=active.values("pk"))

    def search_users(self, search: str) -> Self:
        """Filter users by the fields exposed by IAM identity pickers.

        The restricted sign-in name and email match only where the actor reads
        them, so a search never probes a field the actor cannot see.
        """

        term = search.strip()
        if not term:
            return cast(Self, self)
        return cast(
            Self,
            self.alias(
                _iam_search_username=self.readable("username"),
                _iam_search_email=self.readable("email"),
            ).filter(
                Q(_iam_search_username__icontains=term)
                | Q(first_name__icontains=term)
                | Q(last_name__icontains=term)
                | Q(_iam_search_email__icontains=term)
            ),
        )

    def ordered_users(self) -> Self:
        """Order by sign-in name where the actor reads it, then by name and primary key."""

        return cast(
            Self,
            self.alias(_iam_order_username=self.readable("username")).order_by(
                F("_iam_order_username").asc(nulls_last=True),
                "first_name",
                "last_name",
                "pk",
            ),
        )

    def picker(self, search: str) -> Self:
        """Apply the common active-person search and ordering pipeline."""

        return self.active_people().search_users(search).ordered_users()

    def protection_condition(self, actor: Any = None) -> Q:
        """Match accounts whose authority others must not act on or assume.

        Staff, superusers and effective members of IAM's ``iam/protected`` Zed
        set — platform admins plus every elevated role a consumer unions into
        its ``member`` permission — are protected from every actor; an actor's
        own account is protected from that actor. Generic updates and Set password
        admit administrators (Set password still refuses self); the other account
        actions and view-as refuse every protected account. Staff is
        a restricted field (``read__is_staff``): an actor must read a false
        staff value before an account can be unprotected. A system caller
        reads the column directly.
        """

        if actor is None:
            condition = Q(is_staff=True)
        else:
            accounts = self.model._default_manager.with_actor(actor)
            nonstaff = accounts.alias(_iam_staff=accounts.readable("is_staff")).filter(_iam_staff=False)
            condition = ~Q(pk__in=nonstaff.values("pk"))
        condition |= Q(is_superuser=True)
        holders = protected_account_holders()
        if holders is None:
            condition |= Q(pk__isnull=False)
        elif holders:
            condition |= Q(pk__in=sorted(holders))
        own = self.own_account_condition(actor)
        return condition | own if own is not None else condition

    def own_account_condition(self, actor: Any = None) -> Q | None:
        """Match a concrete user's account; ``None`` means the subject is not a user."""

        subject = to_subject_ref(actor) if actor is not None else None
        if (
            subject is not None
            and subject.subject_type == model_resource_type(self.model)
            and not subject.optional_relation
            and subject.subject_id not in {"", "*"}
        ):
            return Q(pk=subject.subject_id)
        return None

    def unprotected(self, actor: Any = None) -> Self:
        """Exclude the accounts :meth:`protection_condition` protects from ``actor``."""

        return cast(Self, self.exclude(self.protection_condition(actor)))

    def preview_candidates(self, actor: Any) -> Self:
        """Return the active, unprotected people ``actor`` may assume in a preview."""

        return self.active_people().unprotected(actor)

    def directory(self, actor: Any) -> Self:
        """Return accounts through the closed ``auth/user#read`` permission."""

        return cast(Self, self.with_actor(actor).with_action('read'))

    def colleagues(self, actor: Any) -> Self:
        """Offer readable members to an active member; guests have no directory.

        Holding access to a record never lends access to a person's account.
        References outside this directory use the shared redaction renderer.
        """

        own = self.own_account_condition(actor)
        if own is None:
            return self.none()
        rows = self.with_actor(actor).filter(audience=UserAudience.MEMBER)
        if not self.model.system_queryset().filter(
            own, audience=UserAudience.MEMBER, is_active=True,
        ).exists():
            return rows.none()
        return cast(Self, rows)

    def view_as_queryset(self, actor: Any) -> Self:
        """The single admission scope used by the picker and header lookup."""

        subject = to_subject_ref(actor)
        return cast(Self, self.with_actor(subject).with_action('manage')).preview_candidates(subject)

    def without_direct_roles(self, grant_rows: Any, role_resource_types: set[str]) -> Self:
        """Return users without direct role memberships in the installed schema."""

        user_grants = grant_rows.filter(
            resource_type__in=role_resource_types,
            relation=ROLE_RELATION,
            subject_type=model_resource_type(self.model),
            optional_subject_relation="",
        )
        pk = self.model._meta.pk
        subject_lookup = pk.name if pk is not None else "pk"
        users = self.annotate(_iam_subject_id=Cast(subject_lookup, output_field=TextField()))
        assigned = user_grants.filter(subject_id=OuterRef("_iam_subject_id"))
        return cast(Self, users.annotate(_iam_has_role=Exists(assigned)).filter(_iam_has_role=False))


_UserManagerBase = AngeeManager.from_queryset(UserQuerySet)


class UserManager[UserT: User](_UserManagerBase[UserT], BaseUserManager[UserT]):
    """Manager for Angee's composed user model."""

    use_in_migrations = True

    @classmethod
    def normalize_email(cls, email: str | None) -> str:
        """Return the account's email key, for every account kind: what is stored, looked up and mailed to.

        The address trimmed of ASCII whitespace only (``angee.base.email_addresses.ADDRESS_WHITESPACE``), its local
        part in the case a handle's spelling key reads it too (``normalize_local_part`` there: lower-cased, but the
        Kelvin sign is no ``k`` and ``İ`` stays ``İ``, so no account takes another mailbox's ASCII letter) and its
        domain lower-cased; a value with no ``@`` is cased as a local part. Unlike Django, which lower-cases only
        the domain: the platform matches addresses case-insensitively. A non-ASCII space at either end stays, so a
        value it pads keys as no account's plain address; :meth:`User.save` refuses to store one. The domain is
        lower-cased, never read through IDNA as a handle's is, so ``bücher.example`` and its punycode are two
        accounts' domains. The stored email is the key, with no SQL transform; a change of what this returns needs a
        data step for the stored addresses. ``bulk_create`` and queryset ``update()`` bypass normalization; callers
        writing emails through them must normalize first.
        """

        address = (email or "").strip(ADDRESS_WHITESPACE)
        local, at, domain = address.rpartition("@")
        return f"{normalize_local_part(local)}@{domain.lower()}" if at else normalize_local_part(address)

    def _person_email_matches(self, *emails: str | None, domains: Iterable[str] = ()) -> UserQuerySet[UserT]:
        keys = sorted({key for email in emails if (key := self.normalize_email(email))})
        people = self.system_context(reason="iam.person.email_lookup").people()
        if not keys:
            return people.none()
        matches = Q(email__in=keys)
        for domain in sorted(set(domains)):
            matches |= Q(email__endswith=f"@{domain}")
        return people.filter(matches)

    def person_for_email(self, email: str) -> UserT | None:
        """Look up one person by email, including inactive and staff accounts.

        This is a system identity lookup, never a public directory surface.
        No match returns None; ambiguous legacy matches raise a detail-free
        domain refusal so callers cannot confuse ambiguity with absence.
        """

        matches = list(self._person_email_matches(email).order_by("pk")[:2])
        if len(matches) > 1:
            raise AmbiguousAccountEmail
        return matches[0] if matches else None

    def sign_in_addresses(self, emails: Iterable[str], *, key: Callable[[str], str] | None = None) -> set[str]:
        """Return the given addresses a person account signs in with, each as given; decide nothing.

        An address compares by :meth:`normalize_email`, the key
        :meth:`person_for_email` reads, so inactive and staff accounts count
        whether or not the account has a Person yet; a service account or an
        empty address signs in as nobody. ``key`` is a caller's own comparison
        of addresses, which may also collapse spellings that one keeps apart (a
        provider's local-part rules): an account whose address shares a given
        address's ``key`` signs in with it too, read among the person accounts
        at the given addresses' domains. A system identity lookup in one query:
        the caller gates what it reveals.
        """

        given = {email: self.normalize_email(email) for email in emails}
        if not any(given.values()):
            return set()
        domains = {address.rpartition("@")[2] for address in given.values() if "@" in address} if key else set()
        found = set(self._person_email_matches(*given, domains=domains).values_list("email", flat=True))
        keyed = {key(address) for address in found} if key else set()
        return {email for email, address in given.items() if address in found or (key and key(email) in keyed)}

    def get_by_natural_key(self, username: str | None) -> UserT:
        """Return a user for credential checks without row-scope filtering."""

        return self.system_context(reason="iam.credentials").get(**{self.model.USERNAME_FIELD: username})

    def get_for_session(self, user_id: Any) -> UserT:
        """Return the session user through the named Django-auth reload seam."""

        return self.system_context(reason="iam.session").get(pk=user_id)

    async def aget_by_natural_key(self, username: str | None) -> UserT:
        """Async sibling of ``get_by_natural_key``."""

        return await self.system_context(reason="iam.credentials").aget(**{self.model.USERNAME_FIELD: username})

    def create_person(
        self,
        username: str,
        email: str | None = None,
        password: str | None = None,
        *,
        first_name: str = "",
        last_name: str = "",
        audience: str = UserAudience.MEMBER,
    ) -> UserT:
        """Create a non-staff person for the actor authorized by ``create``.

        The person event and its dependent identity link commit with the account.
        Omitting the password creates an account with no usable password.
        """

        actor, _ = self.effective_actor(strict=True)
        resource_type = model_resource_type(self.model)
        if actor is None:
            raise MissingActorError(f"Creating {resource_type or self.model._meta.label_lower} requires an actor.")
        if (
            resource_type is None
            or not check_new(
                subject=actor,
                action="create",
                resource_type=resource_type,
            ).allowed
        ):
            raise PermissionDenied(f"Denied: {actor} cannot create {resource_type or self.model._meta.label_lower}")
        return self._create_person(
            username,
            email,
            password,
            first_name=first_name,
            last_name=last_name,
            audience=audience,
            actor=actor,
            reason="iam.person.create",
        )

    def create_person_as_system(
        self, username: str, email: str, *, audience: str, reason: str, identity: Any = None,
    ) -> UserT:
        """Create a passwordless person for a channel-authorized system ingress.

        The channel owner must require channel write and account create when
        enabling this ingress. The caller supplies its named reason. Nested
        writes and the person event run in the library's system context.
        ``identity`` is an existing identity record the ingress already resolved
        for this person (an imported contact); the person event carries it so
        the identity owner links it instead of creating another.
        """

        if not reason.strip():
            raise ValueError("System person creation requires a named reason.")
        if not self.normalize_email(email):
            raise ValidationError({"email": ["An email address is required."]})
        with system_context(reason=reason):
            user = self._create_person(
                username,
                email,
                None,
                first_name="",
                last_name="",
                audience=audience,
                actor=None,
                reason=reason,
                identity=identity,
            )
        logger.info("Created person account %s as system: %s", user.pk, reason)
        return user

    def _create_person(
        self,
        username: str,
        email: str | None,
        password: str | None,
        *,
        first_name: str,
        last_name: str,
        audience: str,
        actor: SubjectRef | None,
        reason: str,
        identity: Any = None,
    ) -> UserT:
        """Own validation, uniqueness, persistence and the transactional event.

        An email a non-ASCII space pads is refused first, as the one ``email`` error: a username derived from it
        would otherwise add one of its own.
        """

        require_unpadded_address(self.normalize_email(email), key="email")
        with transaction.atomic():
            if self._person_email_matches(email).exists():
                raise AccountExists
            user = self.model(
                username=self.model.normalize_username(username),
                email=self.normalize_email(email),
                first_name=first_name,
                last_name=last_name,
                kind=UserKind.PERSON,
                audience=audience,
                is_staff=False,
                is_superuser=False,
                is_active=True,
            )
            if actor is not None and password is not None:
                user._set_validated_password(password)
            else:
                user.set_password(password)
            try:
                with transaction.atomic():
                    with system_context(reason="iam.person.validate"):
                        user.full_clean()
                    user.sudo(reason=reason).save()
            except IntegrityError, ValidationError:
                if self._person_email_matches(email).exists():
                    raise AccountExists from None
                raise
            if actor is not None:
                user.with_actor(actor)
            else:
                user.unsudo()
            person_created.send(sender=self.model, instance=user, identity=identity)
        return user

    def create_user(
        self,
        username: str,
        email: str | None = None,
        password: str | None = None,
        **extra_fields: Any,
    ) -> UserT:
        """Create a user for trusted system paths such as bootstrap and OIDC.

        Actor-requested accounts use ``create_person`` and its creation gate.
        Superusers default to member; other accounts default to guest. An explicit
        audience is preserved and validated by the account's invariant.
        """

        extra_fields.setdefault("is_staff", False)
        extra_fields.setdefault("is_superuser", False)
        extra_fields.setdefault("audience", UserAudience.MEMBER if extra_fields["is_superuser"] else UserAudience.GUEST)

        return self._create_user(username, email, password, **extra_fields)

    def create_user_from_seed(
        self,
        seed: str,
        *,
        fallback: str,
        email: str = "",
        first_name: str = "",
        last_name: str = "",
        audience: str = UserAudience.GUEST,
    ) -> UserT:
        """Create a passwordless person from a trusted identity's proposed name.

        A trusted, elevated system path (like :meth:`create_user`): the identity's
        protocol admits it and handles a lost race. This factory owns username
        sanitation, length and the first free numeric suffix, and never grants
        staff or superuser flags.
        """

        maximum = cast(int, self.model._meta.get_field("username").max_length)
        # The name as it will be stored (NFKC), so the free-name check and the save agree.
        base = re.sub(r"[^\w.@+-]", "-", self.model.normalize_username(seed)).strip("-")[: maximum - 10] or fallback
        candidate = base
        suffix = 1
        while self.filter(username=candidate).exists():
            suffix_text = f"-{suffix}"
            candidate = f"{base[: maximum - len(suffix_text)]}{suffix_text}"
            suffix += 1
        return self.create_user(
            candidate, email=email, password=None, first_name=first_name, last_name=last_name,
            is_staff=False, is_superuser=False, audience=audience,
        )

    def create_superuser(
        self,
        username: str,
        email: str | None = None,
        password: str | None = None,
        **extra_fields: Any,
    ) -> UserT:
        """Create and save a superuser."""

        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("audience", UserAudience.MEMBER)
        if extra_fields["audience"] != UserAudience.MEMBER:
            raise ValueError("Superuser must have audience=member.")
        if extra_fields.get("is_staff") is not True:
            raise ValueError("Superuser must have is_staff=True.")
        if extra_fields.get("is_superuser") is not True:
            raise ValueError("Superuser must have is_superuser=True.")

        return self._create_user(username, email, password, **extra_fields)

    def ensure_service_user(self, *, username: str, name: str, user_id: Any = None) -> UserT:
        """Create or relabel a saved owner's stable, non-login principal.

        The owner calls this after its own write admission and keeps its
        foreign key and stable username; this factory owns every user write.
        """

        with system_context(reason="iam.service_user.sync"), transaction.atomic():
            if user_id is None:
                user, created = self.get_or_create(
                    username=username, defaults={
                        **self.model.service_identity_values(username=username, name=name),
                        "audience": UserAudience.MEMBER,
                    },
                )
                if created:
                    return user
            else:
                user = self.get(pk=user_id)
            user.update_service_identity(username=username, name=name)
            return user

    def ensure_bootstrap_admin(
        self,
        username: str,
        *,
        email: str | None = None,
        password: str | None = None,
    ) -> tuple[UserT, bool]:
        """Atomically create or promote the initial admin and grant its platform role.

        Existing usable passwords and non-empty emails survive repeated
        provisioning. A new account requires a password; an existing
        passwordless account receives one only when supplied.
        """

        if not username:
            raise ValueError("bootstrap_admin requires a username.")
        role = app_settings.REBAC_UNIVERSAL_ADMIN_ROLE
        if not role:
            raise ValueError("bootstrap_admin requires REBAC_UNIVERSAL_ADMIN_ROLE.")
        with system_context(reason="iam.bootstrap_admin"), transaction.atomic():
            try:
                user = self.system_context(reason="iam.bootstrap_admin").get(
                    **{self.model.USERNAME_FIELD: username},
                )
            except self.model.DoesNotExist:
                if not password:
                    raise ValueError(
                        "bootstrap_admin needs ANGEE_BOOTSTRAP_ADMIN_PASSWORD "
                        "or --password when creating a new admin."
                    )
                user = self.create_superuser(username=username, email=email, password=password)
                created = True
            else:
                created = False
                update_fields = set()
                if user.audience != UserAudience.MEMBER:
                    user.audience = UserAudience.MEMBER
                    update_fields.add("audience")
                if email and not user.email:
                    user.email = self.normalize_email(email)
                    update_fields.add("email")
                for field in ("is_active", "is_staff", "is_superuser"):
                    if getattr(user, field) is not True:
                        setattr(user, field, True)
                        update_fields.add(field)
                if password and not user.has_usable_password():
                    user.set_password(password)
                    update_fields.add("password")
                if update_fields:
                    user.save(update_fields=sorted(update_fields))
            write_grants(origin="iam.bootstrap_admin", grants=[RelationshipTuple(
                resource=ObjectRef.parse(role), relation=ROLE_RELATION, subject=to_subject_ref(user),
            )])
        return user, created

    def _create_user(
        self,
        username: str,
        email: str | None,
        password: str | None,
        **extra_fields: Any,
    ) -> UserT:
        """Build, password-hash, and save one user."""

        if not username:
            raise ValueError("The given username must be set")
        user = self.model(
            username=self.model.normalize_username(username),
            email=self.normalize_email(email),
            **extra_fields,
        )
        user.set_password(password)
        actor = current_actor()
        user.sudo(reason="iam.user.create")
        user.save(using=self._db)
        if actor is not None:
            user.with_actor(actor)
        else:
            user.unsudo()
        return user

    def visible_people(
        self,
        actor: Any,
        *,
        search: str = "",
        limit: int = VISIBLE_PEOPLE_DEFAULT_LIMIT,
    ) -> list[UserT]:
        """Return ``actor``'s active colleagues after search, ordering, and cap."""

        if actor is None:
            return []
        rows = self.colleagues(actor).picker(search)
        return list(rows[: bounded_limit(limit)])

    def viewable_people(
        self,
        actor: Any,
        *,
        search: str = "",
        limit: int = VISIBLE_PEOPLE_DEFAULT_LIMIT,
    ) -> list[UserT]:
        """Return permitted preview targets, applying admission before the cap."""

        bounded = bounded_limit(limit, maximum=VIEWABLE_PEOPLE_MAX_LIMIT)
        return [copy(person) for person in self.view_as_queryset(actor).search_users(search).ordered_users()[:bounded]]

    def admit_view_as(self, actor: Any, public_id: str) -> UserT | None:
        """Admit a preview identity for both the picker and GraphQL header.

        Admission uses an actor-scoped candidate. REBAC's native copy contract
        strips its instance actor/elevation before it becomes a request identity;
        subsequent instance checks therefore follow the preview's ambient actor.
        """

        candidate = instance_from_public_id(
            self.model,
            str(public_id),
            queryset=self.view_as_queryset(actor),
        )
        return copy(candidate) if candidate is not None else None


class User(
    AbstractBaseUser, RebacPermissionsMixin, OptimisticLockMixin, MergeableMixin, AngeeDataModel, concrete=True,
):
    """Abstract swappable user model composed into Angee runtimes.

    ``kind=service`` rows are non-login principals for agents and automation:
    the same row owns authorization, audit stamps, and revision authorship
    without widening password/OIDC login surfaces. Every instance save counts
    a revision, so account actions and administrative updates refuse a stale
    expected revision.

    One person's second account merges into the account they keep through the
    shared merge (:meth:`~angee.base.models.merge.MergeableMixin.merge`, the
    ``merge_records`` verb): what the merged account owns, its credentials,
    its stances and its roles move to the kept one, and the merged account
    stays as an inactive redirect (:meth:`retire_merged`). Only platform
    administrators merge accounts (``write`` on the kept one, ``delete`` on
    each merged one).
    """

    retains_merged = True
    """A merged account stays as the redirect its history and append-only rows still name."""

    sqid_prefix = "usr_"

    username_validator = UnicodeUsernameValidator()

    username = models.CharField(
        max_length=150,
        unique=True,
        validators=(username_validator,),
    )
    first_name = models.CharField(max_length=150, blank=True)
    last_name = models.CharField(max_length=150, blank=True)
    email = models.EmailField(blank=True)
    kind = StateField(choices_enum=UserKind, default=UserKind.PERSON, db_index=True)
    audience = models.CharField(
        max_length=6, choices=UserAudience, default=UserAudience.GUEST, db_default=UserAudience.GUEST, db_index=True,
    )
    is_staff = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    date_joined = models.DateTimeField(default=timezone.now)
    preferences = models.JSONField(default=dict, blank=True)
    # The user save counter is stored as ``account_revision``; GraphQL exposes it as ``revision``.
    revision = None
    account_revision = models.PositiveIntegerField(default=1, editable=False)
    REVISION_FIELD = "account_revision"

    objects = UserManager()
    _angee_base = UserUnscopedManager()

    EMAIL_FIELD = "email"
    USERNAME_FIELD = "username"
    REQUIRED_FIELDS = ["email"]

    @property
    def is_person(self) -> bool:
        """Whether this principal represents a human, independently of activity."""

        return self.kind == UserKind.PERSON

    class Meta:
        """Django model options for the IAM user source."""

        abstract = True
        swappable = "AUTH_USER_MODEL"
        rebac_resource_type = "auth/user"
        rebac_display_fields = ('id',)
        constraints = [
            models.UniqueConstraint(
                fields=["email"],
                condition=Q(kind=UserKind.PERSON) & ~Q(email=""),
                name="iam_user_person_email_unique",
            ),
        ]

    def clean(self) -> None:
        """Normalize username and email before validation; an email a non-ASCII space pads is an ``email`` error."""

        super().clean()
        self.email = type(self).objects.normalize_email(self.email)
        require_unpadded_address(self.email, key="email")

    @classmethod
    def extra_member_only_roles(cls) -> tuple[tuple[ObjectRef, str], ...]:
        """Additional ``(resource, permission)`` scopes that a guest must never hold.

        A composed donor extends through ``super()``. For company roles it returns
        each company's object ref with its member/manager relation or permission.
        IAM always adds the platform-admin role; this hook cannot remove it.
        Both grant writes and audience changes ask native REBAC for effective
        membership. Field-backed scopes also need a guard on their owning model writes.
        """

        return ()

    def validate_audience(
        self, value: str, *, previous: str | None, actor: SubjectRef | None, bypass: bool,
    ) -> None:
        """Admit an audience change, retaining protected-account and platform-admin gates."""

        if value not in UserAudience.values:
            raise ValidationError({"audience": "Choose member or guest."})
        if value == UserAudience.GUEST and self.is_superuser:
            raise ValidationError({"audience": "A superuser cannot be a guest."})
        if value == previous:
            return
        if not bypass and (previous is not None or value != UserAudience.GUEST):
            role = platform_admin_role()
            if role is None or not subject_has_role(actor, role):
                raise PermissionDenied("Only a platform administrator may change account audience.")
            if (
                previous is not None and self.protected_against(actor)
                and not copy(self).with_actor(actor).has_access('manage')
            ):
                raise ValidationError(PROTECTED_ACCOUNT_MESSAGE)
        if value == UserAudience.GUEST and self.pk is not None:
            require_guest_eligible((self.pk,))

    def save_base(
        self, raw: bool = False, force_insert: Any = False, force_update: bool = False,
        using: str | None = None, update_fields: Iterable[str] | None = None,
    ) -> None:
        """Guard direct and ordinary saves, including system demotions and partial saves."""

        update_fields = frozenset(update_fields) if update_fields is not None else None
        if update_fields is not None and not {"audience", "is_superuser"}.intersection(update_fields):
            return super().save_base(
                raw=raw, force_insert=force_insert, force_update=force_update, using=using, update_fields=update_fields,
            )
        actor, bypass = self.effective_actor(strict=True)
        using = using or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using):
            previous = None
            candidate = self
            if self.pk is not None:
                stored = type(self)._base_manager.using(using).select_for_update().filter(pk=self.pk).values(
                    "audience", "is_superuser",
                ).first()
                if stored is not None:
                    previous = stored["audience"]
                    # A partial save validates the resulting row, not unsaved changes on this instance.
                    candidate = copy(self)
                    for name in ("audience", "is_superuser"):
                        if update_fields is not None and name not in update_fields:
                            setattr(candidate, name, stored[name])
            candidate.validate_audience(candidate.audience, previous=previous, actor=actor, bypass=bypass)
            super().save_base(
                raw=raw, force_insert=force_insert, force_update=force_update, using=using, update_fields=update_fields,
            )

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Normalize email only when saving it, refusing one a non-ASCII space pads; keep service principals
        passwordless.

        Partial saves excluding email neither load, rewrite nor refuse that field.
        ``bulk_create`` and queryset ``update()`` bypass this normalization;
        callers writing emails through them must normalize first.
        """

        update_fields = kwargs.get("update_fields")
        update_field_names = None
        if update_fields is not None:
            update_field_names = {update_fields} if isinstance(update_fields, str) else set(update_fields)
            kwargs["update_fields"] = update_field_names
        if update_field_names is None or "email" in update_field_names:
            self.email = type(self).objects.normalize_email(self.email)
            require_unpadded_address(self.email, key="email")
        if str(self.kind) == str(UserKind.SERVICE) and self.has_usable_password():
            self.set_unusable_password()
            if update_field_names is not None:
                update_field_names.add("password")
                kwargs["update_fields"] = update_field_names
        super().save(*args, **kwargs)

    @classmethod
    def account_actions(cls) -> tuple[str, ...]:
        """The account actions, in offer order, each named by its Zed permission on ``auth/user``.

        A donor that adds an action extends this and :meth:`account_action_blockers`
        through ``super()``, and runs it under :meth:`lock_for_account_action`.
        """

        return tuple(UserAccountAction.values)

    @classmethod
    def account_action_blockers(
        cls, action: str, protection: Q, inactive: Q, own: Q | None, *, system: bool,
    ) -> tuple[tuple[Q, str], ...]:
        """Return the target conditions refusing ``action`` beyond IAM's own, each with its refusal.

        The conditions come from the acting subject's ``protection_condition``,
        ``inactive_condition`` and ``own_account_condition``. Every account action
        first meets IAM's person-kind and protected-account blockers, which no
        override can drop (:func:`account_action_refusals`); this hook adds what
        one action refuses besides, and a donor extends it through ``super()``.
        The locked actions and the batched ``account_actions`` projection share
        the conditions, so a control is offered exactly when its action admits it.
        """

        usable_password = ~Q(password__startswith=UNUSABLE_PASSWORD_PREFIX)
        blockers: list[tuple[Q, str]] = []
        if action in {UserAccountAction.RESET_PASSWORD, UserAccountAction.ISSUE_PASSWORD}:
            blockers.append((inactive, "Only active accounts can receive a password."))
        if action == UserAccountAction.RESET_PASSWORD:
            blockers.append((~usable_password, "This account has no password to reset; give it access instead."))
        if action == UserAccountAction.ISSUE_PASSWORD:
            blockers.append((usable_password, "This account already has a usable password."))
        return tuple(blockers)

    @classmethod
    def account_action_annotations(cls, actor: Any) -> dict[str, models.expressions.BaseExpression]:
        """Batch every account action's permission and eligibility for one actor's rows.

        Keys are the actions :meth:`account_actions` names. Without an actor nothing is allowed.
        IAM's own, which a donor never overrides: overriding it removes protection,
        and nothing reports it. A donor extends :meth:`account_action_blockers`
        through ``super()``, the one extension point.
        """

        if actor is None:
            return {action: models.Value(False) for action in cls.account_actions()}
        protection = cls.objects.protection_condition(actor)
        inactive = cls.objects.inactive_condition(actor)
        own = cls.objects.own_account_condition(actor)
        annotations: dict[str, models.expressions.BaseExpression] = {}
        for action in cls.account_actions():
            rows = cls.objects.with_actor(actor).with_action("manage").scoped_for_aggregate()
            for condition, _error in account_action_refusals(cls, action, protection, inactive, own, system=False):
                rows = rows.exclude(condition)
            annotations[action] = models.Exists(rows.filter(pk=models.OuterRef("pk")))
        return annotations

    def account_actions_for(self, actor: Any) -> list[str]:
        """Return the account actions ``actor`` may run on this row, in :meth:`account_actions` order.

        IAM's own, which a donor never overrides: overriding it removes protection,
        and nothing reports it. A donor extends :meth:`account_action_blockers`
        through ``super()``, the one extension point.
        """

        if actor is None:
            return []
        annotations = type(self).account_action_annotations(actor)
        allowed = (
            type(self)
            .objects.system_context(reason="iam.account.actions")
            .filter(pk=self.pk)
            .annotate(**{f"_iam_{name}": expression for name, expression in annotations.items()})
            .values(*(f"_iam_{name}" for name in annotations))
            .first()
        ) or {}
        return [action for action in type(self).account_actions() if allowed.get(f"_iam_{action}")]

    def protected_against(self, actor: Any) -> bool:
        """Whether this account needs protected-account admission; see ``protection_condition``."""

        users = type(self).objects
        return bool(
            users.system_context(reason="iam.account.protection")
            .filter(pk=self.pk)
            .filter(users.protection_condition(actor))
            .exists()
        )

    def account_action_error(self, action: str, actor: Any) -> str | None:
        """Return the first refusal of ``action`` on this stored row for ``actor``, or None.

        IAM's own, which a donor never overrides: overriding it removes protection,
        and nothing reports it. A donor extends :meth:`account_action_blockers`
        through ``super()``, the one extension point.
        """

        users = type(self).objects
        rows = users.system_context(reason="iam.account.eligibility").filter(pk=self.pk)
        blockers = account_action_refusals(
            type(self),
            action,
            users.protection_condition(actor),
            users.inactive_condition(actor),
            users.own_account_condition(actor),
            system=actor is None,
        )
        for condition, error in blockers:
            if rows.filter(condition).exists():
                return error
        return None

    def lock_for_account_action(self, action: str, *, expected_revision: int | None) -> Self:
        """Lock this account and admit account action ``action`` for the instance's actor under the lock.

        Every account action, a donor's included, runs under this: the locked row
        must pass ``action``'s Zed permission, the expected revision and
        :func:`account_action_refusals`. Actor presence is required before
        locking. System callers bypass the permission by the REBAC library's
        contract but still meet eligibility; protection then excludes staff,
        superusers and elevated accounts only.

        The returned row deliberately retains instance sudo for an actorless
        system caller, so its admitted account action can finish under the lock.
        An acting caller receives the row bound to that actor instead.

        IAM's own, which a donor never overrides: overriding it removes protection,
        and nothing reports it. A donor extends :meth:`account_action_blockers`
        through ``super()``, the one extension point.
        """

        actor, bypass = self.effective_actor(strict=True)
        user = type(self).objects.system_context(reason=f"iam.account.{action}").lock_if_supported().get(pk=self.pk)
        if actor is not None:
            user.with_actor(actor)
        elif bypass:
            user.sudo(reason=f"iam.account.{action}")
        if not user.has_access("manage"):
            raise PermissionDenied("The manage permission on this account is required.")
        if expected_revision is not None:
            user.require_revision(expected_revision)
        if error := user.account_action_error(action, actor):
            raise ValidationError(error)
        return cast(Self, user)

    def _store_new_password(self, user: Any, *, reason: str, expected_revision: int | None) -> str:
        """Hash a fresh random secret onto the locked ``user`` and return it once."""

        password = secrets.token_urlsafe(24)
        user.set_password(password)
        user.sudo(reason=reason).save(update_fields=["password", "updated_at"], expected_revision=expected_revision)
        self.password = user.password
        self.account_revision = user.account_revision
        return password

    def issue_password(self) -> str:
        """Set and return one random credential for a passwordless, unprotected active person.

        Permission and eligibility are checked on the locked row. Only the hash
        is stored; later calls refuse, including calls through a stale instance.
        """

        with transaction.atomic():
            user = self.lock_for_account_action(str(UserAccountAction.ISSUE_PASSWORD), expected_revision=None)
            return self._store_new_password(user, reason="iam.password.issue", expected_revision=None)

    def reset_password(self, *, confirmed: bool, expected_revision: int) -> str:
        """Replace an active, unprotected person's usable password and return the new secret once.

        The previous password stops working and existing sessions lose their
        authentication hash. Only the new hash is stored.
        """

        _require_confirmed(confirmed, "Confirm resetting this account's password.")
        with transaction.atomic():
            action = str(UserAccountAction.RESET_PASSWORD)
            user = self.lock_for_account_action(action, expected_revision=expected_revision)
            return self._store_new_password(user, reason="iam.password.reset", expected_revision=expected_revision)

    def set_active(self, active: bool, *, confirmed: bool, expected_revision: int) -> None:
        """Deactivate or reactivate an unprotected person account.

        A deactivated account can no longer sign in, its sessions stop loading
        and it leaves the active-people pickers. Setting the current state is a
        no-op that still checks the expected revision.
        """

        _require_confirmed(confirmed, "Confirm changing this account's access.")
        with transaction.atomic():
            user = self.lock_for_account_action(str(UserAccountAction.SET_ACTIVE), expected_revision=expected_revision)
            if user.is_active != active:
                user.is_active = active
                user.sudo(reason="iam.account.set_active").save(
                    update_fields=["is_active", "updated_at"],
                    expected_revision=expected_revision,
                )
            self.is_active, self.account_revision = user.is_active, user.account_revision

    def rename(self, *, first_name: str, last_name: str, confirmed: bool, expected_revision: int) -> None:
        """Change only an unprotected person's name fields; username and email never change here."""

        _require_confirmed(confirmed, "Confirm renaming this account.")
        first_name, last_name = " ".join(first_name.split()), " ".join(last_name.split())
        if not (first_name or last_name):
            raise ValidationError({"first_name": "Enter a first or last name."})
        with transaction.atomic():
            user = self.lock_for_account_action(str(UserAccountAction.RENAME), expected_revision=expected_revision)
            user.first_name, user.last_name = first_name, last_name
            user.clean_fields(
                exclude=[field.name for field in user._meta.fields if field.name not in {"first_name", "last_name"}]
            )
            user.sudo(reason="iam.account.rename").save(
                update_fields=["first_name", "last_name", "updated_at"],
                expected_revision=expected_revision,
            )
            self.first_name, self.last_name = user.first_name, user.last_name
            self.account_revision = user.account_revision

    @sensitive_variables("current_password", "new_password")
    def change_password(self, request: Any, *, current_password: str, new_password: str) -> None:
        """Change the actor's password after the request's one throttled authentication attempt.

        Authentication precedes the row lock. The locked hash must still match
        the authenticated one, so concurrent password changes cannot be overwritten.
        The session caller refreshes its auth hash after this succeeds.
        """

        # Django's backend module resolves AUTH_USER_MODEL at import time.
        from angee.iam.auth import authenticate_once

        actor, _bypass = self.effective_actor(strict=True)
        if actor is None or to_subject_ref(actor) != to_subject_ref(self):
            raise PermissionDenied("You can change only your own password.")
        if not self.has_usable_password():
            raise ValidationError({"current_password": "This account has no password; use its sign-in method."})
        with system_context(reason="iam.password.authenticate"):
            authenticated = authenticate_once(request, username=self.username, password=current_password)
        if authenticated is None or to_subject_ref(authenticated) != actor:
            raise ValidationError({"current_password": "The current password could not be verified."})
        with transaction.atomic(), system_context(reason="iam.password.change"):
            user = type(self).objects.lock_if_supported().get(pk=self.pk)
            if not constant_time_compare(user.password, authenticated.password):
                raise ValidationError({"current_password": "The password changed; try again."})
            if current_password == new_password:
                raise ValidationError({"new_password": "Choose a password different from the current password."})
            user._set_validated_password(new_password, field="new_password")
            user.save(update_fields=["password", "updated_at"])
            self.password, self.account_revision = user.password, user.account_revision

    @sensitive_variables("password")
    def _set_validated_password(self, password: str, *, field: str = "password") -> None:
        """Validate and hash an actor-typed password after its caller's admission; do not save."""

        try:
            if not password:
                raise ValidationError("A password is required.")
            # This source class composes into django-stubs' configured runtime user.
            validate_password(password, cast(Any, self))
        except ValidationError as error:
            raise ValidationError({field: error.messages}) from None
        self.set_password(password)

    @sensitive_variables("password")
    def set_account_password(self, password: str, *, expected_revision: int) -> None:
        """Set another person's password through the revision-checked administration and write gates."""

        with transaction.atomic():
            user = self.lock_for_account_action(
                str(UserAccountAction.SET_PASSWORD), expected_revision=expected_revision,
            )
            actor, _bypass = user.effective_actor(strict=True)
            user._set_validated_password(password)
            user.sudo(reason="iam.password.set").save(
                update_fields=["password", "updated_at"], expected_revision=expected_revision,
            )
            self.password, self.account_revision = user.password, user.account_revision
            transaction.on_commit(partial(
                logger.info,
                "Account password set.",
                extra={
                    "verb": str(UserAccountAction.SET_PASSWORD),
                    "actor_public_id": type(self).public_id_from_pk(actor.subject_id) if actor is not None else None,
                    "target_public_id": user.public_id,
                },
            ))

    @transaction.atomic
    def update_account(
        self,
        changes: Mapping[str, Any],
        *,
        expected_revision: int | None = None,
    ) -> None:
        """Apply an administrative patch through the instance actor's ``write`` and field gates.

        Only changed fields are saved, so each ``write__<field>`` gate guards a
        real change. A protected account accepts the patch only from an actor
        holding ``administer`` on it: a consumer's ``write`` grant never edits
        an elevated account, the actor's own included. Passwords change only
        through ``set_account_password`` or self-service ``change_password``.
        """

        actor, _bypass = self.effective_actor(strict=True)
        self.require_access("write")
        if expected_revision is not None:
            self.require_revision(expected_revision)
        if actor is not None and self.protected_against(actor) and not self.has_access('manage'):
            raise ValidationError(PROTECTED_ACCOUNT_MESSAGE)
        update_fields = {field for field, value in changes.items() if getattr(self, field) != value}
        for field in update_fields:
            setattr(self, field, changes[field])
        self.full_clean()
        if update_fields:
            self.save(update_fields=[*sorted(update_fields), "updated_at"], expected_revision=expected_revision)

    @staticmethod
    def service_identity_values(*, username: str, name: str) -> dict[str, Any]:
        """Return the user facts a service owner's identity and label determine."""

        return {"username": username, "first_name": name, "last_name": "", "email": "", "kind": UserKind.SERVICE}

    def update_service_identity(self, *, username: str, name: str) -> None:
        """Save only the service identity facts that changed."""

        values = self.service_identity_values(username=username, name=name)
        changed = {field for field, value in values.items() if getattr(self, field) != value}
        for field in changed:
            setattr(self, field, values[field])
        if changed:
            self.save(update_fields=changed)

    def deactivate_service(self) -> None:
        """Keep a deleted service owner's principal for attribution while it can no longer act."""

        if self.kind != UserKind.SERVICE:
            raise ValidationError("Only service accounts are deactivated by their service owner.")
        if self.is_active:
            self.is_active = False
            self.save(update_fields={"is_active"})

    def validate_merge(self, merged: Sequence[Self]) -> None:
        """Keep a person account and merge away only accounts the actor could deactivate.

        A merged account ends inactive, so each meets deactivation's refusals
        (:meth:`account_action_error`): a service principal, a protected account
        (staff, a superuser, an elevated role holder) and the actor's own account
        are never merged away. A protected account may be the one kept.
        """

        super().validate_merge(merged)
        if not self.is_person:
            raise ValidationError("Only person accounts can be merged.")
        actor, _bypass = self.effective_actor()
        for row in merged:
            if error := row.account_action_error(UserAccountAction.SET_ACTIVE, actor):
                raise ValidationError(error)

    def merge_fields(self, merged: Sequence[Self], **options: Any) -> None:
        """Keep this account's identity; it becomes a member when a merged account was one.

        A member's roles move with its relationships, and a guest never holds a
        member-only role. Name, username and email stay the kept account's own.
        """

        super().merge_fields(merged, **options)
        if self.audience != UserAudience.MEMBER and any(row.audience == UserAudience.MEMBER for row in merged):
            self.audience = UserAudience.MEMBER
            self.save(update_fields=["audience", "updated_at"])

    def move_merged_grants(self, merged: Self) -> None:
        """Move the merged account's memberships, roles and direct grants here, each with its lifecycle claims.

        Grants on the merged account itself (who may manage it) stay with it.
        """

        try:
            move_subject_grants(
                to_subject_ref(merged), to_subject_ref(self),
                origin=MERGE_REASON, keep=model_identities(type(merged), merged),
            )
        except ValueError as error:
            raise ValidationError(
                "Both accounts hold the same grant on different terms; resolve that before merging."
            ) from error

    def retire_merged(self, merged: Self) -> None:
        """Keep the merged account as an inactive redirect that signs nobody in and frees its sign-in names.

        It is deactivated (its sessions stop loading and its sign-in links are
        retired) and its password becomes unusable. Its username becomes
        ``merged-<public id>`` and its email is cleared, so the kept account can
        take either over afterwards through :meth:`update_account`. This is the
        one deactivation outside the account actions: the merge has admitted it
        under deactivation's refusals (:meth:`validate_merge`) and its own locks.
        """

        username = f"merged-{merged.public_id}"
        if type(self)._base_manager.filter(username=username).exists():
            raise ValidationError(f"Another account is already named {username}; rename it before merging.")
        super().retire_merged(merged)
        merged.is_active = False
        merged.username = username
        merged.email = ""
        merged.set_unusable_password()
        merged.sudo(reason="iam.account.merge").save(
            update_fields=["is_active", "username", "email", "password", "updated_at"],
        )

    def update_preferences(self, preferences: Mapping[str, Any]) -> None:
        """Replace this user's private UI preference object."""

        if not isinstance(preferences, Mapping):
            raise ValueError("preferences must be a JSON object")

        with system_context(reason="iam.preferences.update"), transaction.atomic():
            self.preferences = dict(preferences)
            self.save(update_fields=["preferences"])

    def __str__(self) -> str:
        """Use IAM's human label for person and service-user references alike."""

        return user_label(self)

    def get_full_name(self) -> str:
        """Return first and last name joined with a space."""

        return f"{self.first_name} {self.last_name}".strip()

    def get_short_name(self) -> str:
        """Return the user's short display name."""

        return self.first_name


def account_action_refusals(
    model: Any, action: str, protection: Q, inactive: Q, own: Q | None, *, system: bool,
) -> tuple[tuple[Q, str], ...]:
    """Return every condition refusing account action ``action``, IAM's mandatory ones first.

    Every action meets the person-kind blocker and then the protected-account
    blocker before ``model.account_action_blockers`` adds its own, so a donor
    that drops ``super()`` or filters its result still refuses protected
    accounts. Set password is the one exception: outside system work it refuses
    the actor's own account instead, and other subjects without a concrete user,
    since its sealed permission caps the audience at platform admins with both
    write gates. Only ``actor is None`` denotes system work, which retains the
    full protected-account refusal.
    """

    mandatory = [(~Q(kind=UserKind.PERSON), "Only person accounts can be managed.")]
    if action == UserAccountAction.SET_PASSWORD and not system:
        if own is None:
            mandatory.append((Q(pk__isnull=False), "Only a concrete user can set another person's password."))
        else:
            mandatory.append((own, "Use Change password for your own account; it requires your current password "
                              "and keeps this session signed in."))
    else:
        mandatory.append((protection, PROTECTED_ACCOUNT_MESSAGE))
    return (*mandatory, *model.account_action_blockers(action, protection, inactive, own, system=system))


class ServiceUserMixin(PublicIdentity, models.Model):
    """A row that acts through its own stable, non-login user.

    The row declares ``service_user_prefix`` and its ``user`` relation: a
    nullable, protected one-to-one to the user model whose reverse name the row
    chooses (a mixin-owned relation would deconstruct a templated reverse name
    and alter every stored schema). Its user is named ``<prefix>-<public id>``
    and labelled with the row's ``str()``. Call :meth:`sync_service_user` after
    the row's own write and :meth:`deactivate_service_user` from its delete
    receivers.
    """

    service_user_prefix: ClassVar[str]

    class Meta:
        abstract = True

    @classmethod
    def check(cls, **kwargs: Any) -> list[checks.CheckMessage]:
        """Require the participant's ``user`` relation: a one-to-one to the user model."""

        errors = super().check(**kwargs)
        if cls._meta.abstract:
            return errors
        field = next((field for field in cls._meta.get_fields() if field.name == "user"), None)
        if isinstance(field, models.OneToOneField) and field.related_model is get_user_model():
            return errors
        errors.append(
            checks.Error(
                f"{cls._meta.label} composes ServiceUserMixin without a user one-to-one to {settings.AUTH_USER_MODEL}.",
                hint="Declare user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, "
                "null=True, blank=True, related_name=...).",
                obj=cls,
                id="angee.iam.E002",
            )
        )
        return errors

    def sync_service_user(self) -> Any:
        """Create or relabel this saved row's user and link it."""

        if self.pk is None:
            raise ValueError("The service owner must be saved before syncing its user.")
        owner: Any = self  # check() requires the participant's ``user`` relation.
        with transaction.atomic():
            user = get_user_model().objects.ensure_service_user(
                username=f"{self.service_user_prefix}-{self.public_id}", name=str(self), user_id=owner.user_id,
            )
            if owner.user_id != user.pk:
                type(owner)._base_manager.filter(pk=self.pk).update(user_id=user.pk)
            owner.user = user
        return user

    def deactivate_service_user(self) -> None:
        """Keep this deleted row's user for attribution while it can no longer act."""

        owner: Any = self  # check() requires the participant's ``user`` relation.
        if owner.user_id is None:
            return
        with system_context(reason="iam.service_user.deactivate"):
            get_user_model()._base_manager.get(pk=owner.user_id).deactivate_service()
