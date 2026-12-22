"""Source models for Angee's integration runtime primitives.

This addon owns the integration layer end to end. The connection substrate — the
``OAuthClient`` registration, the user's ``ExternalAccount`` at a provider, and the
per-user ``Credential`` material — authenticates everything above it. On top of
that sit the third-party ``Vendor`` catalogue, the first-class ``Integration``
an integration runs over, addon-owned concrete child integration kinds, and
outbound ``WebhookSubscription``.

This addon connects *out* to external systems and never authenticates a
session. It owns OIDC metadata (issuer, JWKS) and ID-token verification, which
identify a connected account; OIDC login policy lives one level up in
``iam_integrate_oidc``, which extends this OAuth base and composes the ``iam``
user. Concrete capabilities and their implementation selectors live in their
owning addons; this addon never imports them.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from copy import copy, deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from enum import StrEnum
from itertools import batched, groupby
from typing import TYPE_CHECKING, Any, ClassVar, Self, cast
from urllib.parse import urlsplit, urlunsplit

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core import checks
from django.core.exceptions import ImproperlyConfigured, ObjectDoesNotExist, ValidationError
from django.db import connection, models, transaction
from django.db.models import (
    BooleanField,
    Case,
    Count,
    Exists,
    ExpressionWrapper,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce, Concat, JSONObject, NullIf
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.views.decorators.debug import sensitive_variables
from django_compose.models import Composable
from rebac import (
    PermissionDenied,
    SubjectRef,
    check_permission,
    system_context,
    to_subject_ref,
)
from rebac.actors import is_sudo
from rebac.mixins import RebacModelBase
from simple_history.signals import post_create_historical_record
from strawberry_django.descriptors import model_property

from angee.base.fields.encrypted import EncryptedField
from angee.base.fields.implementation import ImplClassField
from angee.base.fields.state import StateField
from angee.base.fields.text import DiagnosticTextField
from angee.base.lineage import concrete_child, concrete_child_accessor, concrete_child_models
from angee.base.locks import (
    LockKey,
    record_lock_key,
    task_lock,
    task_lock_is_held,
    task_locks_are_cross_process,
    task_locks_held,
)
from angee.base.models.audit import AuditMixin
from angee.base.models.base import AngeeDataModel, AngeeModel, record_display_label
from angee.base.models.implementations import ImplDefaultsMixin
from angee.base.models.locks import ImmutableFieldsMixin
from angee.base.models.merge_references import ForeignKeyReference, MergePolicy, references
from angee.base.models.ownership import OwnerMixin, OwnerQuerySet
from angee.base.models.refs import RecordRefMixin
from angee.base.models.rules import system_write_reason
from angee.base.models.transitions import StateTransitions, save_state, transition
from angee.base.permissions import actor_user_id, instance_actor, require_rebac_queryset, require_save_allowed
from angee.base.prefetch import ReaderBatch, ReaderMemo
from angee.base.querysets import row_lock_queryset
from angee.base.refs import generic_pointer_model, generic_pointer_target
from angee.base.serialization import canonical_json, canonical_json_sha256, json_equal
from angee.graphql.capabilities import held_permissions
from angee.graphql.mixins import ImplementationChoicesMixin
from angee.integrate import fields as credential_fields
from angee.integrate.constants import DISCOVERY_ATTEMPT_LIMIT, DISCOVERY_TASK, DISCOVERY_TASK_EXPIRES, SYNC_BRIDGE_TASK
from angee.integrate.credentials import CredentialKind, CredentialKindHandler, credential_liveness
from angee.integrate.discovery import ConnectionDiscovery, DerivedCredential
from angee.integrate.errors import (
    INTEGRATION_FAILURE_MESSAGE,
    IntegrationError,
    IntegrationFailure,
    is_transient_failure,
    safe_integration_failure,
    transient_retry_delay,
)
from angee.integrate.events import EventKind
from angee.integrate.fields import OAuthClientIdField, OAuthClientSecretField
from angee.integrate.impl import BridgeImpl, HttpApiImpl, IntegrationImpl, LiveBridgeImpl, OAuthConnectIntent
from angee.integrate.live import PairingProjection, PairingState, armed_material_key
from angee.integrate.mixins import SyncStateMixin
from angee.integrate.net import parse_http_url, validate_public_url
from angee.integrate.oauth.client import OAuthClientProtocol
from angee.integrate.oauth.discovery import discovery_document as oidc_metadata_document
from angee.integrate.oauth.errors import (
    ACCOUNT_ALREADY_LINKED,
    ACCOUNT_SWITCH_REFUSED,
    CLIENT_NOT_CONFIGURED,
    CONSENT_REQUIRED,
    INVALID_STATE,
    OAUTH_CLIENT_NOT_CONNECTABLE,
    SCOPE_NOT_GRANTED,
    SCOPE_NOT_IN_CATALOGUE,
    OAuthFlowError,
)
from angee.integrate.oauth.errors import public_message as oauth_public_message
from angee.integrate.oauth.providers import OAuthProviderType
from angee.integrate.oauth.registrations import operation_registrations
from angee.integrate.oauth.state import StateFlow
from angee.integrate.registry import models_with
from angee.integrate.signals import discovery_finished
from angee.integrate.states import (
    EXTERNAL_KEY_LENGTH,
    UNSET,
    ConflictKeep,
    LinkStatus,
    OutboxState,
    StreamDefinition,
    StreamDirection,
    StreamKind,
    StreamPhase,
    StreamState,
    SyncFailure,
    SyncFailureKind,
    SyncFailureStatus,
    discovery_exempt,
    exempt_from_discovery,
)
from angee.integrate.streams import (
    PushPreview,
    begin_stream_cycle,
    preview_push,
    push_candidates,
    push_stream,
    read_stream_keys,
    sync_bridge,
)
from angee.integrate.sync import SyncDispatch, progress_bridge_context
from angee.integrate.webhooks import PinnedWebhookClient, WebhookDeliveryError
from angee.jobs.enqueue import enqueue_task
from angee.provenance.context import current_changeset
from angee.provenance.contrib.angee.history import HistoryMixin, ModelHistory
from angee.provenance.contrib.angee.managers import AngeeHistoryManager, AngeeHistoryUnscopedManager
from angee.provenance.contrib.angee.querysets import AngeeHistoryQuerySet
from angee.provenance.history import ModelHistory as CaptureHistory
from angee.provenance.querysets import model_history
from angee.provenance.statements import (
    SourceKind,
    Statement,
    StatementLinkMixin,
    StatementSourceMixin,
)
from angee.resources.mixins import ResourceLoadMixin

logger = logging.getLogger(__name__)

# Renew an access token this far ahead of its expiry, so a consumer about to use it
# (e.g. provisioning) gets a token with life left rather than one about to lapse. A
# minted token renews at the earlier of this margin and half its lifetime.
_TOKEN_RENEWAL_MARGIN = timedelta(minutes=5)
# A minted token whose response omits ``expires_in`` is assumed to live five minutes:
# short enough that, renewed at half its lifetime, it is replaced after 150 seconds,
# well inside the shortest lifetimes token endpoints issue, so an unknown expiry is
# never outlived; long enough that a steady consumer still mints only every few minutes.
_DEFAULT_TOKEN_LIFETIME = timedelta(minutes=5)
# The material key under which a kind that mints per scope set caches its tokens.
_SCOPED_TOKENS = "scoped_tokens"
_UNSET = object()
_CHOOSER_REFUSAL = "Only this integration's owner chooses what it signs in with."
_INTEGRATION_FAILURE_MESSAGE = INTEGRATION_FAILURE_MESSAGE
_WEBHOOK_FAILURE_MESSAGE = "Webhook delivery failed."
_DISCOVERY_RETRY_EXHAUSTED_MESSAGE = "Connection discovery exhausted its retries; retry discovery to continue."
_DISCOVERY_REQUIRED_MESSAGE = "Connection discovery must finish before syncing."
_RECONNECT_REQUIRED_MESSAGE = "Reconnect this account before syncing."
_CREDENTIAL_RECONNECT_MESSAGE = "This account's sign-in has expired; connect it again."
_DISCOVERY_FAILED_MESSAGE = "Connection discovery did not succeed; retry discovery to continue."
_DISCOVERY_ON_RECONNECT_MESSAGE = "Connection discovery runs when this integration is connected again."
# Times the served integrations and their credential are locked again before the set must settle.
_SERVED_LOCK_ATTEMPTS = 3


class AccountStatus(models.TextChoices):
    """Connection lifecycle for a linked external account.

    Pure connection health — does the account's credential still work. The
    integration implementation health lives on ``Integration``, not here.
    """

    ACTIVE = "active", "Active"
    EXPIRED = "expired", "Expired"
    REVOKED = "revoked", "Revoked"


class TokenEndpointAuthMethod(models.TextChoices):
    """How a confidential OAuth client authenticates its token requests (RFC 7591 names)."""

    CLIENT_SECRET_POST = "client_secret_post", "Client secret in the request body"
    CLIENT_SECRET_BASIC = "client_secret_basic", "HTTP Basic"


class CredentialStatus(models.TextChoices):
    """Lifecycle state for per-user credential material."""

    ACTIVE = "active", "Active"
    EXPIRED = "expired", "Expired"
    REVOKED = "revoked", "Revoked"


class OAuthClientQuerySet[OAuthClientT: OAuthClient](AngeeHistoryQuerySet[OAuthClientT]):
    """REBAC-scoped reads for OAuth client registration."""

    def preferred(self, *, environment: str = "prod") -> Self:
        """Select the first registration per slug under a deterministic priority.

        Choose the environment before testing readiness: a disabled production
        registration must not silently fall back to a development registration.
        """

        alternatives = (
            self.model.objects.sudo(reason="integrate.oauth.environment_preference")
            .filter(
                slug=OuterRef("slug"),
            )
            .order_by(
                models.Case(models.When(environment=environment, then=0), default=1),
                "environment",
                "pk",
            )
        )
        return self.filter(pk=Subquery(alternatives.values("pk")[:1]))

    def ready_registrations(self) -> tuple[OAuthClientT, ...]:
        """Apply the model's readiness rule to each slug's preferred registration, without secrets."""

        return tuple(
            row for row in self.preferred().only(*self.model.readiness_fields) if row.configuration_state == "ready"
        )

    def connectable(self) -> Self:
        """Use the model's readiness rule for the public connection picker."""

        public = self.system_context(reason="integrate.graphql.connectable")
        return public.filter(pk__in=[row.pk for row in public.ready_registrations()])

    def enabled_for_slug(self, slug: str, *, environment: str = "prod") -> OAuthClientT | None:
        """Resolve the same ready registration the picker and projection offer."""

        client = self.filter(slug=slug).preferred(environment=environment).first()
        return client if client is not None and client.configuration_state == "ready" else None


_OAuthClientManagerBase = AngeeHistoryManager.from_queryset(OAuthClientQuerySet)


class OAuthClientManager[OAuthClientT: OAuthClient](_OAuthClientManagerBase[OAuthClientT]):
    """Manager for settings-sourced OAuth client registration.

    Settings entries carry the OAuth base fields, OIDC metadata included. Login
    policy is owned by the ``iam_integrate_oidc`` addon and seeded there, never
    from here.
    """

    seed_fields = frozenset(
        {
            "display_name",
            "provider_type",
            "icon",
            "client_id",
            "discovery_url",
            "issuer",
            "jwks_uri",
            "authorize_endpoint",
            "token_endpoint",
            "revoke_endpoint",
            "token_request_format",
            "token_endpoint_auth_method",
            "is_enabled",
            "scopes_catalogue",
            "default_scopes",
            "supports_refresh",
            "refresh_rotates",
            "supports_pkce",
            "max_refresh_age_seconds",
            "authorize_params",
            "token_params",
            "manual_redirect_uri",
            "loopback_redirect_path",
            "token_identity_keys",
        }
    )
    setting_fields = seed_fields | frozenset({"slug", "environment", "client_secret"})
    required_setting_fields = frozenset({"slug", "display_name", "client_id"})

    def sync_from_settings(
        self, entries: Iterable[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]] | None = None
    ) -> tuple[Any, ...]:
        """Create or update OAuth clients declared in ``settings.ANGEE_INTEGRATE_OAUTH_CLIENTS``.

        The host owns reading environment variables. Integrate reads only Django
        settings and keeps secrets out of resource files.
        """

        synced: list[Any] = []
        with system_context(reason="integrate.oauth_clients.seed"), transaction.atomic():
            for index, entry in enumerate(self._setting_entries(entries), start=1):
                synced.append(self._sync_setting_entry(index, entry))
        return tuple(synced)

    def _setting_entries(
        self,
        entries: Iterable[Mapping[str, Any]] | Mapping[str, Mapping[str, Any]] | None,
    ) -> tuple[Mapping[str, Any], ...]:
        """Return normalized setting entries from an explicit value or settings."""

        raw_entries = settings.ANGEE_INTEGRATE_OAUTH_CLIENTS if entries is None else entries
        if not raw_entries:
            return ()
        if isinstance(raw_entries, Mapping):
            values = tuple(raw_entries.values())
        elif isinstance(raw_entries, Iterable) and not isinstance(raw_entries, str | bytes):
            values = tuple(raw_entries)
        else:
            raise ValueError("ANGEE_INTEGRATE_OAUTH_CLIENTS must be a sequence or mapping of OAuth client entries.")
        for index, entry in enumerate(values, start=1):
            if not isinstance(entry, Mapping):
                raise ValueError(f"ANGEE_INTEGRATE_OAUTH_CLIENTS entry {index} must be a mapping.")
        return values

    def _sync_setting_entry(self, index: int, entry: Mapping[str, Any]) -> Any:
        """Upsert one settings-authored OAuth client."""

        self._validate_setting_entry(index, entry)
        slug = str(entry["slug"])
        environment = str(entry.get("environment") or "prod")
        defaults = {field: entry[field] for field in sorted(self.seed_fields) if field in entry}
        if "client_secret" in entry:
            defaults["client_secret"] = str(entry.get("client_secret") or "")
        oauth_client, _created = self.update_or_create(
            slug=slug,
            environment=environment,
            defaults=defaults,
        )
        return oauth_client

    def _validate_setting_entry(self, index: int, entry: Mapping[str, Any]) -> None:
        """Raise a clear error for malformed OAuth client seed settings."""

        unknown = set(entry) - self.setting_fields
        if unknown:
            names = ", ".join(sorted(str(name) for name in unknown))
            raise ValueError(f"ANGEE_INTEGRATE_OAUTH_CLIENTS entry {index} has unknown field(s): {names}")
        missing = {field for field in self.required_setting_fields if not entry.get(field)}
        if missing:
            names = ", ".join(sorted(missing))
            raise ValueError(f"ANGEE_INTEGRATE_OAUTH_CLIENTS entry {index} is missing required field(s): {names}")


class OAuthClient(ImplementationChoicesMixin, ImplDefaultsMixin, AuditMixin, AngeeDataModel, concrete=True):
    """OAuth2 client registration for connecting an external account.

    The base of the connection substrate: enough to run the authorization-code and
    refresh flows, act against a provider's API (Gemini, Grok, Anthropic) and
    verify the ID token that identifies the connected account. It carries no login
    policy itself — a provider that also authenticates a *login* gains direct
    fields from the ``iam_integrate_oidc`` extension when that addon is installed.

    Self-describing: ``slug`` is its own connect-client key and ``icon``/
    ``display_name`` its own button branding. The third-party catalogue is
    ``integrate.Vendor``; that ``slug`` is a deliberately independent namespace,
    not a foreign key into this one.
    """


    sqid_prefix = "clt_"
    slug = models.SlugField()
    provider_type = ImplClassField(
        OAuthProviderType,
        default="generic_oauth2",
    )
    """Provider preset key whose defaults seed this OAuth client."""
    icon = models.CharField(max_length=128, blank=True)
    environment = models.CharField(max_length=32, default="prod")
    display_name = models.CharField(max_length=128)
    client_id = OAuthClientIdField(max_length=255, blank=True)
    """The provider's identifier for this client, ``VSCHAR`` only (:class:`OAuthClientIdField`)."""
    client_secret = OAuthClientSecretField(blank=True)
    """The client's secret, encrypted at rest, ``VSCHAR`` only (:class:`OAuthClientSecretField`)."""
    discovery_url = models.URLField(blank=True)
    issuer = models.URLField(blank=True)
    """OIDC issuer an ID token must name; blank is filled from discovery."""
    jwks_uri = models.URLField(blank=True)
    """JWK set that signs this provider's ID tokens; blank is filled from discovery."""
    authorize_endpoint = models.URLField(blank=True)
    token_endpoint = models.URLField(blank=True)
    revoke_endpoint = models.URLField(blank=True)
    userinfo_endpoint = models.URLField(blank=True)
    """Access-token-protected profile endpoint used to label a connected account
    (read through the claim mappings below). Plain OAuth, not OIDC: a connect-only
    provider populates its ``ExternalAccount`` from here without any ID token."""
    token_request_format = models.CharField(max_length=16, default="form", blank=True)
    token_endpoint_auth_method = models.CharField(
        max_length=32,
        choices=TokenEndpointAuthMethod.choices,
        default=TokenEndpointAuthMethod.CLIENT_SECRET_POST,
    )
    is_enabled = models.BooleanField(default=True, db_index=True)
    scopes_catalogue = models.JSONField(default=list, blank=True)
    default_scopes = models.JSONField(default=list, blank=True)
    supports_refresh = models.BooleanField(default=True)
    refresh_rotates = models.BooleanField(default=False)
    supports_pkce = models.BooleanField(default=True)
    max_refresh_age_seconds = models.PositiveIntegerField(null=True, blank=True)
    authorize_params = models.JSONField(default=dict, blank=True)
    token_params = models.JSONField(default=dict, blank=True)
    # Fixed manual-paste callback for fixed public clients (e.g. Anthropic) whose
    # allow-list we cannot extend. When set, connect uses a localhost loopback redirect
    # when the console runs on localhost, else this manual page (see resolve_connect_redirect).
    manual_redirect_uri = models.URLField(blank=True)
    # The bare loopback path the same fixed public client's allow-list registers for
    # native-app localhost connect (RFC 8252 §7.3 — any port, exact path). Anthropic's
    # public client allows ``/callback`` only, not the console's own callback path, so on
    # localhost connect must redirect to ``{origin}{loopback_redirect_path}``. The browser
    # mounts a matching route at this path (see the frontend ``CONNECT_CALLBACK_LOOPBACK_PATH``).
    # Connect-flow only: ``resolve_connect_redirect`` is shared with OIDC login via
    # ``issue_flow``, so a login-capable client must leave this blank or its login redirect
    # would be rewritten to the connect loopback.
    loopback_redirect_path = models.CharField(max_length=255, blank=True)
    # Claim mapping: how to read a stable subject/email/label/avatar out of this
    # provider's profile (userinfo or, for OIDC, the verified ID token). Connect uses
    # it to label the account; OIDC login reuses it to identify the user.
    external_id_claim = models.CharField(max_length=128, default="sub", blank=True)
    email_claim = models.CharField(max_length=128, default="email", blank=True)
    token_identity_keys = models.JSONField(default=list, blank=True)
    """Non-secret token-response keys connect reads the claims from when userinfo
    cannot identify the account."""
    display_name_claim = models.CharField(max_length=128, blank=True)
    avatar_url_claim = models.CharField(max_length=128, blank=True)

    objects = OAuthClientManager()

    class Meta:
        """Django model options for OAuth clients."""

        abstract = True
        ordering = ("slug", "environment")
        rebac_resource_type = "integrate/oauth_client"
        rebac_display_fields = ('id',)
        constraints = (
            models.UniqueConstraint(
                fields=("slug", "environment"),
                name="uniq_integrate_oauth_client_slug_environment",
            ),
        )

    @classmethod
    def include_impl_choice(cls, field_name: str, implementation: type[object]) -> bool:
        """Keep retired provider keys out of the provider picker."""

        if field_name == "provider_type" and issubclass(implementation, OAuthProviderType):
            return not implementation.retired
        return super().include_impl_choice(field_name, implementation)

    def __str__(self) -> str:
        """Return the configured OAuth client display name or slug environment."""

        if self.display_name:
            return self.display_name
        return f"{self.slug or '?'} ({self.environment})"

    @property
    def is_public_client(self) -> bool:
        """The fixed manual callback declares a public, PKCE-authenticated client."""

        return bool(self.manual_redirect_uri)

    readiness_fields = (
        "sqid", "slug", "is_enabled", "client_id", "discovery_url", "authorize_endpoint", "token_endpoint",
        "provider_type",
    )
    """Public facts the single connection readiness rule reads, the provider that says which capability it serves,
    and the public id a connect picker names it by.

    A registration is read with these alone (``OAuthClientQuerySet.ready_registrations``),
    so readiness never loads a secret; ``Integration.served_by`` asks the provider.
    """

    def client_credential_problem(self, *, secret: bool = True) -> str | None:
        """Why this client's stored ID or secret cannot authenticate it, the ID first; ``None`` when they can.

        The columns' own rule (``angee.integrate.fields.client_credential_problem``)
        applied to what the row holds: a row written before the rule may hold what
        it now refuses, which a write leaving it unchanged keeps. ``secret=False``
        judges the public client ID alone, as readiness does, which never reads a
        secret. A public client (:attr:`is_public_client`) has no secret to judge,
        and a secret this deployment's key cannot decrypt must be entered again
        too. A flow start (:meth:`require_configured`) and every token request
        (``OAuthClientProtocol``) refuse on it. The answer never quotes a value.
        """

        if problem := credential_fields.client_credential_problem(
            OAuthClientIdField.credential_label, str(self.client_id or ""),
        ):
            return problem
        if not secret or self.is_public_client:
            return None
        try:
            client_secret = str(self.client_secret or "")
        except ImproperlyConfigured:
            label = OAuthClientSecretField.credential_label
            return f"The {label} cannot be decrypted with this deployment's key: re-enter it."
        return credential_fields.client_credential_problem(OAuthClientSecretField.credential_label, client_secret)

    @property
    def configuration_state(self) -> str:
        """Return this OAuth client's operator-facing configuration readiness.

        A client ID no provider can take reads as ``needs_client``, as a missing
        one does. Readiness reads public fields only; the secret is judged where a
        flow starts and before a token request (:meth:`require_configured`,
        ``OAuthClientProtocol``).
        """

        if not self.is_enabled:
            return "disabled"
        if not self.client_id or self.client_credential_problem(secret=False) is not None:
            return "needs_client"
        # A discovery URL resolves the transport endpoints at flow time
        # (``discover_endpoints``), so it satisfies the endpoint requirement.
        if not self.discovery_url and not (self.authorize_endpoint and self.token_endpoint):
            return "needs_endpoints"
        return "ready"

    def require_configured(self) -> None:
        """Refuse protocol startup through the registration's readiness rule and its credential rule.

        A client ID or secret no provider can take (:meth:`client_credential_problem`)
        is refused with the reason before the provider is asked, so a pasted
        bullet never reaches it as ``invalid_client``. The reason is the error's
        detail; callers show its public message.
        """

        state = self.configuration_state
        problem = None if state == "disabled" else self.client_credential_problem()
        if state != "ready" or problem is not None:
            raise OAuthFlowError(
                CLIENT_NOT_CONFIGURED, 400, problem or f"OAuth client is not fully configured ({state}).",
            )

    def refine_grant(self, protocol: OAuthClientProtocol, tokens: dict[str, Any]) -> dict[str, Any]:
        """Let the selected provider refine the grant before credential persistence."""

        return self.provider.refine_grant(protocol, tokens)

    @property
    def provider(self) -> type[OAuthProviderType]:
        """Resolve the selected provider preset through its implementation field."""

        return type(self).provider_type.field.resolve_for(self)

    def userinfo_params(self, protocol: OAuthClientProtocol, access_token: str) -> Mapping[str, str]:
        """Ask the selected preset for profile-request parameters."""

        return self.provider.userinfo_params(protocol, access_token)

    @property
    def default_scope_values(self) -> list[str]:
        """Return the configured default OAuth scopes as strings."""

        return self._string_list(self.default_scopes)

    @property
    def token_identity_key_values(self) -> list[str]:
        """Return the declared token-response identity keys as strings."""

        return self._string_list(self.token_identity_keys)

    @property
    def scopes_catalogue_values(self) -> list[str]:
        """Return the advertised OAuth scopes as strings."""

        return self._string_list(self.scopes_catalogue)

    def scope_label(self, scope: str) -> str:
        """Name ``scope`` as a person grants it: its provider preset's label (``scope_labels``), else the scope."""

        return self.provider.scope_labels.get(scope, scope)

    def requested_scopes(self, oauth_scopes: Iterable[str] = (), *, granted: Iterable[str] = ()) -> list[str]:
        """Return this client's default scopes followed by a consumer's ``oauth_scopes``.

        One registration serves every consumer of a provider (``OAuthConnectIntent``).
        A consumer may ask only for scopes the registration offers in
        ``scopes_catalogue``; anything else is refused before the provider redirect.
        ``granted`` are scopes to keep asking for without requiring them: those the
        account's current grant holds, or for an account connect those the user's
        grants at this client serve; the offered ones are asked for again, so one
        consumer never narrows another's grant.
        """

        defaults = self.default_scope_values
        requested = list(dict.fromkeys([*defaults, *oauth_scopes]))
        offered = {*defaults, *self.scopes_catalogue_values}
        if missing := [scope for scope in requested if scope not in offered]:
            raise OAuthFlowError(
                SCOPE_NOT_IN_CATALOGUE, 400, f"{self.slug} does not offer scope(s): {', '.join(missing)}",
            )
        return list(dict.fromkeys([*requested, *(scope for scope in granted if scope in offered)]))

    @property
    def authorize_param_values(self) -> dict[str, str]:
        """Return configured provider-specific authorize parameters."""

        return self._string_mapping(self.authorize_params)

    def asks_consent_again(self, flow: StateFlow) -> bool:
        """Whether this provider can be asked for consent again on ``flow``, so restarting with consent helps."""

        configured = self.authorize_param_values
        return self.provider.authorize_params(flow, configured, consent=True) != self.provider.authorize_params(
            flow, configured, consent=False,
        )

    @property
    def token_param_values(self) -> dict[str, Any]:
        """Return provider token parameters while preserving JSON scalar types."""

        if not isinstance(self.token_params, Mapping):
            return {}
        return {str(key): item for key, item in self.token_params.items() if item is not None}

    def resolve_connect_redirect(self, proposed_redirect_uri: str) -> tuple[str, str]:
        """Return the ``(redirect_uri, mode)`` this client uses to connect from a browser.

        ``mode`` is ``"auto"`` (the provider redirects back to the returned redirect)
        or ``"manual"`` (the user copies the code the provider displays and pastes it
        back). A client with no ``manual_redirect_uri`` always redirects back to the
        browser-proposed redirect. A fixed public client (``manual_redirect_uri`` set)
        has an allow-list we cannot extend: on ``localhost`` it can round-trip only to
        the loopback path its allow-list registers, so the proposed redirect's path is
        replaced with ``loopback_redirect_path`` (origin preserved); off-localhost — or
        with no loopback path declared — its allow-list rejects the redirect and the
        cross-origin callback would drop the session, so it falls back to manual paste.
        """

        if not self.manual_redirect_uri:
            return proposed_redirect_uri, "auto"
        parts = urlsplit(proposed_redirect_uri)
        host = (parts.hostname or "").lower()
        if self.loopback_redirect_path and parts.scheme in {"http", "https"} and host == "localhost":
            # Rebuild the origin from validated parts only — never echo userinfo or host
            # casing from the proposed URL into the redirect we hand the provider, which
            # exact-matches it again at token exchange.
            netloc = f"{host}:{parts.port}" if parts.port else host
            loopback = urlunsplit((parts.scheme, netloc, self.loopback_redirect_path, "", ""))
            return loopback, "auto"
        return self.manual_redirect_uri, "manual"

    @property
    def token_request_format_value(self) -> str:
        """Return the configured token request body format."""

        value = str(self.token_request_format or "form").strip().lower()
        if value in {"form", "json"}:
            return value
        return "form"

    def _string_list(self, value: object) -> list[str]:
        """Return one JSON-backed column value as a string list."""

        if not isinstance(value, (list, tuple)):
            return []
        return [str(item) for item in value]

    def _string_mapping(self, value: object) -> dict[str, str]:
        """Return one JSON-backed column value as string query/form params."""

        if not isinstance(value, Mapping):
            return {}
        return {str(key): str(item) for key, item in value.items() if item is not None}

    def external_id_from_claims(self, claims: Mapping[str, Any]) -> str:
        """Return this provider account's stable external id from profile claims."""

        return self._claim_string(claims, self.external_id_claim)

    def email_from_claims(self, claims: Mapping[str, Any]) -> str:
        """Return this provider account's email from profile claims."""

        return self._claim_string(claims, self.email_claim)

    def display_name_from_claims(self, claims: Mapping[str, Any], email: str) -> str:
        """Return this provider account's display label from profile claims."""

        configured = self._claim_string(claims, self.display_name_claim)
        if configured:
            return configured
        return ExternalAccount.display_name_from_claims(claims, email)

    def avatar_url_from_claims(self, claims: Mapping[str, Any]) -> str:
        """Return this provider account's avatar URL from profile claims."""

        return self._claim_string(claims, self.avatar_url_claim)

    def _claim_string(self, claims: Mapping[str, Any], claim_name: str | None) -> str:
        """Return a flat or dotted-path claim value as a string."""

        name = str(claim_name or "").strip()
        if not name:
            return ""
        if name in claims:
            return self._string_claim_value(claims.get(name))
        value: Any = claims
        for part in name.split("."):
            if not isinstance(value, Mapping):
                return ""
            value = value.get(part)
            if value in (None, ""):
                return ""
        return self._string_claim_value(value)

    def _string_claim_value(self, value: Any) -> str:
        """Return scalar identity claim values only."""

        if value in (None, ""):
            return ""
        if isinstance(value, Mapping | list | tuple | set):
            return ""
        return str(value)

    # OIDC discovery key -> the blank field this client fills from it: transport and
    # userinfo endpoints, and the issuer and JWKS URI that verify an ID token.
    # Discovery fills only blanks, so explicit configuration is never overwritten.
    DISCOVERY_ENDPOINT_FIELDS = {
        "authorize_endpoint": "authorization_endpoint",
        "token_endpoint": "token_endpoint",
        "revoke_endpoint": "revocation_endpoint",
        "userinfo_endpoint": "userinfo_endpoint",
        "issuer": "issuer",
        "jwks_uri": "jwks_uri",
    }

    def fill_endpoints_from_discovery(self, discovery: Mapping[str, Any]) -> bool:
        """Fill this client's blank endpoints from a discovery document; return whether changed.

        The client owns projecting a discovery document onto its own endpoint
        fields, so a caller (the OIDC protocol/discovery action) never reaches in to
        set them by name.
        """

        changed = False
        for field, key in self.DISCOVERY_ENDPOINT_FIELDS.items():
            if getattr(self, field, ""):
                continue
            value = discovery.get(key)
            if value:
                setattr(self, field, str(value))
                changed = True
        return changed

    def discover_endpoints(self, *, persist: bool = False) -> Mapping[str, Any]:
        """Fetch OIDC metadata and fill blank endpoints, issuer and JWKS URI on this row.

        A protocol fills the row in memory for its current request and treats a
        row without a discovery URL as explicitly configured. ``persist`` is the
        operator's discovery action: it refuses a row without a discovery URL with
        ``ValidationError`` and saves the filled endpoints under the caller's authority.
        """

        if not self.discovery_url:
            if persist:
                raise ValidationError("Set an OIDC metadata discovery URL first.")
            return {}
        discovery = oidc_metadata_document(self.discovery_url)
        before = {field: getattr(self, field, "") for field in self.DISCOVERY_ENDPOINT_FIELDS}
        if self.fill_endpoints_from_discovery(discovery) and persist:
            filled = [field for field, value in before.items() if getattr(self, field, "") != value]
            self.save(update_fields=[*filled, "updated_at"])
        return discovery


class ExternalAccountQuerySet[ExternalAccountT: ExternalAccount](
    OwnerQuerySet[ExternalAccountT], AngeeHistoryQuerySet[ExternalAccountT]
):
    """REBAC-scoped reads and verb-authorized ownership release for external accounts."""

    def console_external_accounts(self) -> Self:
        """Return admin-visible external accounts with guarded FK joins."""

        return self.rebac_select_related("oauth_client", "credential")


_ExternalAccountManagerBase = AngeeHistoryManager.from_queryset(ExternalAccountQuerySet)


class ExternalAccountManager[ExternalAccountT: ExternalAccount](_ExternalAccountManagerBase[ExternalAccountT]):
    """Manager for idempotent external account linking.

    Actor-less framework writes run under ``system_context``; update paths do not maintain ``updated_by``.
    """

    caller_fields = frozenset(
        {
            "email",
            "display_name",
            "avatar_url",
            "status",
            "identity_claims",
            "last_error",
            "last_error_at",
        }
    )

    def connect_oauth(
        self,
        oauth_client: Any,
        *,
        user: Any,
        external_id: str,
        tokens: dict[str, Any],
        claims: dict[str, Any],
        reason: str = "integrate.oauth.connect",
        require_refresh_token: bool = False,
        required_scopes: Iterable[str] = (),
    ) -> ExternalAccountT:
        """Link ``user``'s verified provider identity and store its OAuth credential in one transaction.

        The account is labelled from the provider claims; its credential is the
        ``(user, provider, account)`` upsert, so a reconnect replaces that account's
        grant in place and never touches another account's. Raises
        ``ValidationError`` (``account_already_linked``) when another user owns the
        identity. ``require_refresh_token`` and ``required_scopes`` are the
        upsert's grant checks; a refusal links nothing.
        """

        email = oauth_client.email_from_claims(claims) or ""
        with system_context(reason=reason), transaction.atomic():
            account = self.link(
                oauth_client,
                external_id,
                owner=user,
                email=email,
                identity_claims=claims,
                display_name=oauth_client.display_name_from_claims(claims, email),
                avatar_url=oauth_client.avatar_url_from_claims(claims),
            )
            account.credential = apps.get_model("integrate", "Credential").objects.upsert_for_user(
                user,
                oauth_client,
                CredentialKind.OAUTH,
                tokens,
                external_account=account,
                require_refresh_token=require_refresh_token,
                required_scopes=required_scopes,
            )
            account.save(update_fields=["credential", "updated_at"])
        return account

    def link(
        self,
        oauth_client: Any,
        external_id: str,
        *,
        owner: Any | None = None,
        **identity: Any,
    ) -> Any:
        """Create or update one ``(oauth_client, external_id)`` external account.

        ``owner`` owns a new account and claims an unowned one: the caller has
        verified that the user controls the identity. An account claimed by another
        owner is refused before any identity update.
        """

        reason = "integrate.connections.link"
        update_values = _validated_manager_values(
            self.model,
            identity,
            allowed=self.caller_fields,
        )
        create_values = {
            "email": "",
            "display_name": "",
            "avatar_url": "",
            "status": AccountStatus.ACTIVE,
            "identity_claims": {},
            "last_error": "",
            "last_error_at": None,
            "last_used_at": None,
            "owner": owner,
            **update_values,
        }
        with system_context(reason=reason), transaction.atomic():
            instance, created = self.select_for_update().get_or_create(
                oauth_client_id=oauth_client.pk,
                external_id=external_id,
                defaults=create_values,
            )
            if owner is not None and instance.owner_id not in (None, owner.pk):
                raise ValidationError(
                    "This external account is already linked to another user.", code=ACCOUNT_ALREADY_LINKED,
                )
            if not created:
                for name, value in update_values.items():
                    setattr(instance, name, value)
                if owner is not None and instance.owner_id is None:
                    instance.owner = owner
                    update_values["owner"] = owner
                if update_values:
                    instance.save(update_fields=[*update_values, "updated_at"])

        return instance


class ExternalAccount(OwnerMixin, AngeeDataModel, concrete=True):
    """A user's identity at a provider, owned by the user it belongs to.

    Connection identity only: which client minted it (``oauth_client``), which
    external subject (``external_id``), and the credential that authenticates as
    it. The integration that *runs over* a connection lives in
    ``integrate.Integration``, which owns implementation health.
    """


    sqid_prefix = "eac_"
    oauth_client = models.ForeignKey(
        "integrate.OAuthClient",
        on_delete=models.PROTECT,
        related_name="external_accounts",
    )
    external_id = models.CharField(max_length=255)
    email = models.EmailField(blank=True)
    display_name = models.CharField(max_length=255, blank=True)
    avatar_url = models.URLField(blank=True)
    credential = models.ForeignKey(
        "integrate.Credential",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    status = StateField(choices_enum=AccountStatus, default=AccountStatus.ACTIVE)
    identity_claims = models.JSONField(default=dict, blank=True)
    last_error = DiagnosticTextField(blank=True)
    last_error_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    objects = ExternalAccountManager()

    class Meta:
        """Django model options for external accounts."""

        abstract = True
        ordering = ("-updated_at",)
        rebac_resource_type = "integrate/external_account"
        constraints = (
            models.UniqueConstraint(
                fields=("oauth_client", "external_id"),
                name="uniq_integrate_external_account_oauth_client_external_id",
            ),
        )

    def insert_owner_default(self) -> Any:
        """Leave the identity unowned unless its linking verb names its user.

        OIDC sign-in resolves an identity to its owner, so neither the creator
        nor the acting user is ever implied.
        """

        return None

    def __str__(self) -> str:
        """Return a stable provider-qualified account label."""

        client_slug = "?" if self.oauth_client_id is None else self.oauth_client.slug
        return f"{client_slug}:{self.external_id}"

    @property
    def credential_status(self) -> str:
        """Return the current OAuth credential status, if this account has one."""

        credential = self.credential
        return "" if credential is None else str(credential.status)

    @property
    def account_label(self) -> str:
        """Return the account's human subject: its email, display name, or external id."""

        return self.email or self.display_name or self.external_id

    @property
    def provider_identity(self) -> tuple[str, str]:
        """Identify the person behind this account: the client's OIDC issuer, or the client, and the subject.

        Two clients of one issuer share the identity of one subject, so a
        connection may move between them; without an issuer, subjects compare
        within one client only.
        """

        return type(self).identity_from(self.oauth_client.issuer, self.oauth_client_id, self.external_id)

    @staticmethod
    def identity_from(issuer: str | None, oauth_client_id: Any, external_id: str) -> tuple[str, str]:
        """Return :attr:`provider_identity` from its facts: the client's issuer and id, and the subject.

        The one rule, for a caller that reads those columns alone (``Integration.bound_identity``).
        """

        return (issuer or f"oauth_client:{oauth_client_id}", external_id)

    @property
    def provider_slug(self) -> str:
        """Return the originating OAuth client's slug."""

        return self.oauth_client.slug

    @property
    def provider_environment(self) -> str:
        """Return the originating OAuth client's environment."""

        return self.oauth_client.environment

    @property
    def provider_label(self) -> str:
        """Return the originating OAuth client's display label."""

        return self.oauth_client.display_name

    @property
    def provider_icon(self) -> str:
        """Return the originating OAuth client's branding icon."""

        return self.oauth_client.icon

    @staticmethod
    def display_name_from_claims(claims: Mapping[str, Any], email: str) -> str:
        """Return the best display label from verified identity claims."""

        for key in ("name", "preferred_username", "given_name"):
            value = claims.get(key)
            if value:
                return str(value)
        return email


def _records_permanent_refusal(error: Exception) -> bool:
    """Return whether a renewal refusal marks the credential failed: any refusal that is not transient.

    A refusal of the client's own configuration (``CLIENT_NOT_CONFIGURED``: a
    client ID or secret no provider can take, ``OAuthClient.client_credential_problem``)
    is the deployment's fault, not the grant's: it marks nothing, so re-entering
    the client's secret heals every grant at its next refresh.
    """

    if isinstance(error, OAuthFlowError) and error.code == CLIENT_NOT_CONFIGURED:
        return False
    return not is_transient_failure(error)


def _refuses_grant(error: Exception) -> bool:
    """Return whether a refresh refusal refuses the grant itself (:attr:`OAuthFlowError.refuses_grant`)."""

    return isinstance(error, OAuthFlowError) and error.refuses_grant


class CredentialQuerySet[CredentialT: Credential](AngeeHistoryQuerySet[CredentialT]):
    """REBAC-scoped reads for credential health and connected accounts."""

    def connection_health(self) -> Self:
        """Load current health and refresh evidence for an integration-owned projection.

        Native prefetch hints batch non-secret facts. Only an expired OAuth row
        that needs refreshability loads its deferred material through its handler.
        """

        return (
            self.sudo(reason="integrate.connection.health")
            .select_related("oauth_client")
            .only(
                "status",
                "expires_at",
                "last_refresh_status",
                "granted_scopes",
                "kind",
                "oauth_client__supports_refresh",
                "oauth_client__provider_type",
            )
        )

    def owned_by(self, user: Any) -> Self:
        """Return ``user``'s own credentials: the rows whose ``user`` is them, whatever their kind.

        A verb that takes one of the caller's credentials looks it up here, so an
        unknown id and another user's fail alike.
        """

        return self.filter(user=user)

    def connected_for(self, user: Any) -> Self:
        """Return ``user``'s external-account-backed credentials (:meth:`owned_by`, with an account).

        Each row is a credential whose ``external_account`` (and that account's
        ``credential``) is preloaded under the ambient actor's scope. Owns the
        "what counts as a connected account" predicate for the self-service
        connected-accounts surface.
        """

        return self.owned_by(user).filter(
            external_account__isnull=False,
        ).rebac_select_related("external_account", "external_account__credential")

    def console_credentials(self) -> Self:
        """Return admin-visible credential health with guarded FK joins."""

        return self.rebac_select_related(
            "oauth_client",
            "external_account",
        )


_CredentialManagerBase = AngeeHistoryManager.from_queryset(CredentialQuerySet)


class CredentialManager[CredentialT: Credential](_CredentialManagerBase[CredentialT]):
    """Manager for idempotent per-user credential writes.

    Actor-less framework writes run under ``system_context``; update paths do not maintain ``updated_by``.
    """

    caller_fields = frozenset(
        {
            "external_account",
            "status",
            "expires_at",
            "granted_scopes",
            "last_refresh_at",
            "last_refresh_status",
        }
    )
    operation_fields = frozenset({"kind", "material"})

    _REASON = "integrate.connections.credential"

    def disconnect_account(self, user: Any, external_account_sqid: str) -> bool:
        """Release this user's account and delete its credential in one admitted transaction.

        :meth:`retire` owns vetoes, derived releases, after-commit remote
        revocation and the delete; the account's native owner release runs between
        them. An absent user/account link is false. The account row locks first,
        as an OAuth connect takes it (``ExternalAccountManager.link``), then the
        credential as its deletion does (:meth:`Credential.lock_for_delete`).
        """

        with system_context(reason="integrate.credential.disconnect"), transaction.atomic():
            found = self.filter(user=user, external_account__sqid=external_account_sqid).first()
            if found is None:
                return False
            apps.get_model("integrate", "ExternalAccount").objects.filter(
                sqid=external_account_sqid,
            ).lock_if_supported().first()
            credential = found.lock_for_delete()
            if credential is None:
                return False
            account = credential.external_account
            assert account is not None
            return self.retire(
                credential,
                rows=self.with_action("delete"),
                before_delete=lambda: type(account).objects.filter(pk=account.pk).release(user),
            )

    def retire(
        self,
        credential: Any,
        *,
        rows: models.QuerySet[Any] | None = None,
        before_delete: Callable[[], object] | None = None,
    ) -> bool:
        """Retire one credential: prepare its disconnect, then delete it; return whether a row went.

        The verb a credential's owner retires it through (an account disconnect, an
        integration's purge of what it held). :meth:`prepare_disconnect` owns vetoes,
        derived releases and after-commit remote revocation; ``before_delete`` runs
        the caller's own release between the two (an account's), and ``rows`` scopes
        the delete (an actor's ``with_action("delete")``). A credential an
        integration still attaches directly keeps its ``PROTECT``: detach it first,
        or use :meth:`retire_unattached`. Two other paths delete a credential
        without it: the admin delete preview (``credentials_delete``), which runs
        :meth:`prepare_disconnect` itself, and :meth:`delete_unattached_derived`,
        which drops discovery-created material without a remote revocation.
        """

        with system_context(reason="integrate.credential.retire"), transaction.atomic():
            self.prepare_disconnect(credential)
            if before_delete is not None:
                before_delete()
            deleted, _details = (rows if rows is not None else self.all()).filter(pk=credential.pk).delete()
        return deleted > 0

    def prepare_disconnect(self, credential: Any) -> None:
        """Validate a disconnect and schedule remote revocation after commit.

        The caller holds one transaction through this preparation and deletion,
        preserving any locks taken by the credential's disconnect guard.
        """

        credential.check_disconnect()
        # Revoking the source grant also releases the resource-specific material
        # it discovered. Direct attachments retain their existing PROTECT policy.
        integrations = (
            apps.get_model("integrate", "Integration")
            .objects.filter(
                discovery_credential=credential,
            )
            .exclude(credential=credential)
            .order_by("pk")
        )
        for integration in integrations:
            target = integration.concrete_capability()
            target.set_lifecycle(IntegrationLifecycle.DISCONNECTED)
            target.attach_credential(None)
        transaction.on_commit(copy(credential).revoke_remote, robust=True)

    def unattached(self) -> models.QuerySet[Any]:
        """Return the credentials nothing holds: no live row's foreign key points at them, and they name no account.

        What holds a credential is derived from the model's own reverse relations
        (:func:`~angee.base.models.merge_references.references`, each foreign key
        under its own live policy, so history holds nothing): an integration's
        credential or discovery grant, an account's credential, and whatever
        another addon declares (an agent's inference credential, an MCP server's).
        An account binds one either way round (``Credential.external_account``, or
        ``ExternalAccount.credential``): only the account's own disconnect
        (:meth:`disconnect_account`) retires such a credential, so an integration
        that borrowed it (one reading with the user's connected account) never
        retires it when it lets go.
        """

        rows = self.filter(external_account__isnull=True)
        for reference in references(self.model):
            if isinstance(reference, ForeignKeyReference):
                rows = rows.exclude(reference.live_pointing(self.model))
        return rows

    def retire_unattached(self, credential: Any) -> bool:
        """Retire ``credential`` once nothing attaches it (:meth:`retire`); return whether it went.

        A credential shared by several integrations (two subscriptions to one feed
        keep one) stays while any of them still attaches it, and one an account is
        bound to stays for the account's own disconnect (:meth:`unattached`). The
        credential row is
        locked first, inside the caller's transaction, so two callers that each
        detach one sharer serialize here: the second waits, sees both detaches, and
        retires it. An attach takes the same row's key-share lock, so it serializes
        with this check too.
        """

        if not connection.in_atomic_block:
            raise RuntimeError("Retiring an unattached credential requires the caller's transaction.")
        with system_context(reason="integrate.credential.retire_unattached"):
            if self.filter(pk=credential.pk).lock_if_supported().first() is None:
                return False
            if not self.unattached().filter(pk=credential.pk).exists():
                return False
        return self.retire(credential)

    def delete_unattached_derived(self, credential_pk: int | None) -> None:
        """Dispose of discovery-created material after its last attachment releases it.

        The credential is locked before nothing-holds-it is decided, inside the
        caller's transaction (as :meth:`retire_unattached` does): an attachment
        takes the row's key-share lock, so one racing this waits, or is seen. The
        caller holds the integrations first, the integrate lock order.
        """

        if credential_pk is None:
            return
        if self.filter(pk=credential_pk).lock_if_supported().first() is not None:
            self.unattached().filter(pk=credential_pk).delete()

    def served_integrations(self, *credential_pks: int) -> models.QuerySet[Any]:
        """Return the integrations ``credential_pks`` serve, in lock order.

        An integration serves the credential it attaches and the grant its
        discovered material derives from (``Integration.discovery_credential``).
        The read is structural: every such row, whoever asks.
        """

        return (
            apps.get_model("integrate", "Integration")
            ._base_manager.filter(Q(credential_id__in=credential_pks) | Q(discovery_credential_id__in=credential_pks))
            .order_by("pk")
        )

    @staticmethod
    def scopes_served(integrations: Iterable[Any], oauth_client: Any) -> set[str]:
        """Return the scopes ``integrations`` need from ``oauth_client`` (``Integration.oauth_scopes_for``)."""

        return set().union(*(integration.oauth_scopes_for(oauth_client) or () for integration in integrations))

    def any_reconnect_required(self, user: Any, oauth_client: Any) -> bool:
        """Whether a grant ``user`` holds at ``oauth_client`` :attr:`Credential.is_reconnect_required`."""

        with system_context(reason="integrate.connections.reconnect_required"):
            rows = self.filter(user=user, oauth_client=oauth_client).select_related("oauth_client")
            return any(row.is_reconnect_required for row in rows)

    def scopes_to_renew(self, user: Any, oauth_client: Any) -> set[str]:
        """Return what a new consent at ``oauth_client`` asks for so ``user``'s grants there keep serving.

        The scopes the integrations served by every credential ``user`` holds at
        that client need (:meth:`scopes_served`): an account connect does not know
        which account the person picks, and :meth:`upsert_for_user` requires the
        chosen credential's own needs, so one renewal restores every connection on
        it. They are asked for, never required of another account.
        """

        with system_context(reason="integrate.connections.renewal_scopes"):
            credential_pks = self.filter(user=user, oauth_client=oauth_client).values_list("pk", flat=True)
            return self.scopes_served(self.served_integrations(*credential_pks), oauth_client)

    def lock_with_served_integrations(self, credential_pk: int) -> tuple[Any, list[Any]]:
        """Lock the integrations ``credential_pk`` serves, then the credential; return both, locked.

        The one place these locks are taken, in integrate's lock order (the
        README's "Lock order"): each integration's capability rows
        (``Integration.lock_capability``), in primary-key order, then the
        credential. Once the credential is locked no attachment can commit (its
        foreign-key check needs the row), so the integrations it serves are read
        again: when that read differs (one attached meanwhile, or let go), or one
        was deleted between the first read and its lock, every lock is released
        to a savepoint and taken again in the same order, so none is taken after
        the credential and none that no longer serves it is returned. After
        ``_SERVED_LOCK_ATTEMPTS`` changed sets it gives up with a transient
        ``IntegrationError``. Runs inside the caller's transaction.
        """

        if not connection.in_atomic_block:
            raise RuntimeError("Locking a credential and the integrations it serves requires the caller's transaction.")
        for _attempt in range(_SERVED_LOCK_ATTEMPTS):
            served = list(self.served_integrations(credential_pk))
            savepoint = transaction.savepoint_create()
            try:
                integrations = [integration.lock_capability() for integration in served]
            except ObjectDoesNotExist:
                transaction.savepoint_rollback(savepoint)
                continue
            credential = self.lock_if_supported().get(pk=credential_pk)
            if list(self.served_integrations(credential_pk).values_list("pk", flat=True)) == [row.pk for row in served]:
                transaction.savepoint_commit(savepoint)
                return credential, integrations
            transaction.savepoint_rollback(savepoint)
        raise IntegrationError("The integrations using this credential kept changing; try again.", transient=True)

    @contextmanager
    def reenter_secret(self, credential_pk: int) -> Iterator[Any]:
        """Hold one re-entry of ``credential_pk``'s secret; yield the credential, locked, to write it.

        Runs inside the caller's transaction, the integrations the credential
        serves locked before it (:meth:`lock_with_served_integrations`). A
        credential one of them attaches as material its discovery derived
        (:attr:`Integration.derived_credential_id`, read on the locked rows) is
        refused: its own grant is re-entered instead, or the integration is
        connected again once that grant is gone. Once the caller's write is
        done, a re-entry that changed the row's kind or decrypted material is
        admitted again by every integration it serves
        (:meth:`Integration.admit_credential`, the rule attachment and
        the connect picker use; a refusal rolls the re-entry back), and each
        whose capability requires connection discovery awaits it again
        (:meth:`Integration.await_discovery`): a new secret may read another
        remote account than the one discovery found. An unchanged re-entry
        changes nothing: the kind and its own secret fields
        (:meth:`CredentialKindHandler.secret_material_fields`) are compared, not
        a transient answer stored beside them or the tokens minted from them.
        Only a keyed digest of them is held across the caller's write.
        """

        @sensitive_variables("material", "secret")
        def entered(row: Any) -> str:
            material = row.reveal()
            secret = {field: material.get(field) for field in row.handler.secret_material_fields()}
            return salted_hmac(
                "angee.integrate.reenter_secret", canonical_json({"kind": row.kind, "secret": secret}),
                algorithm="sha256",
            ).hexdigest()

        credential, integrations = self.lock_with_served_integrations(credential_pk)
        if any(integration.derived_credential_id == credential_pk for integration in integrations):
            raise ValidationError(
                "Connection discovery derived this credential; re-enter the credential it was derived from, "
                "or connect the integration again if that one is gone."
            )
        before = entered(credential)
        yield credential
        credential.refresh_from_db()
        if entered(credential) == before:
            return
        for integration in integrations:
            integration.admit_credential(credential)
        for integration in integrations:
            if integration.requires_connection_discovery:
                integration.await_discovery()

    def live_oauth_for_user(
        self, user: Any, oauth_client: Any, *, external_account: Any, oauth_scopes: Iterable[str] = (),
    ) -> Any | None:
        """Return the account's OAuth credential when it needs no fresh consent and holds ``oauth_scopes``.

        The consumer's scopes are checked against the scopes the provider reported granting.
        """

        with system_context(reason="integrate.connections.credential.live"):
            row = self.filter(
                user=user, oauth_client=oauth_client, external_account=external_account, kind=CredentialKind.OAUTH,
            ).first()
        if row is None or row.is_reconnect_required:
            return None
        return row if row.grants(oauth_scopes) else None

    def upsert_for_user(
        self,
        user: Any,
        oauth_client: Any,
        kind: str,
        material: dict[str, Any],
        /,
        *,
        external_account: Any | None = None,
        reconnect: bool = True,
        require_refresh_token: bool = False,
        required_scopes: Iterable[str] = (),
        **fields: Any,
    ) -> Any:
        """Create or update one ``(user, oauth_client, external_account)`` credential (connect/login flow).

        Each account a user connects at a provider has its own credential, so a
        second account never replaces the first. A row stored without an account
        (before credentials were per account) is adopted by the first account that
        connects, never orphaned beside a new one. The row is updated under its own
        lock with what the kind carries forward over its stored material
        (:meth:`CredentialKindHandler.carry_forward`: an OAuth grant without a
        refresh token keeps the stored one, except a reconnect over an inactive
        grant, which keeps nothing of it). ``require_refresh_token`` refuses
        (``consent_required``) a grant that would leave a refreshable client's
        credential without one. A grant that reports its scopes must cover
        ``required_scopes`` and those of every integration the credential serves
        (``scope_not_granted``, naming what is missing by :meth:`OAuthClient.scope_label`).
        A refusal writes nothing. A reconnect re-attaches the integrations whose
        discovered material derives from the replaced grant.
        """

        handler = CredentialKind(kind).handler
        material, update_values = self._assemble_values(handler, material, fields)
        account_id = None if external_account is None else external_account.pk
        create_values = {
            "external_account_id": account_id,
            **self._blank_create_values(),
            "kind": handler.kind,
            # A callable default is encoded only when the row is created; an existing
            # row stores what the kind carries forward over its own material.
            "material": lambda: self.model.encode_material(material),
            **update_values,
        }
        # Give the credential a human label on create (OAuth rows carry no name of their
        # own). Create-only so an admin rename, and token refreshes, are preserved.
        if not str(create_values.get("name") or ""):
            create_values["name"] = self._oauth_credential_name(oauth_client, external_account)
        identity = {"user_id": user.pk, "oauth_client_id": oauth_client.pk, "external_account_id": account_id}
        with system_context(reason=self._REASON), transaction.atomic():
            if account_id is not None and not self.filter(**identity).exists():
                self._adopt_unlinked(user, oauth_client, external_account)
            instance, created = self.get_or_create(**identity, defaults=create_values)
            integrations: list[Any] = []
            stored = material
            if not created:
                # A reconnect locks the integrations it serves before the credential, as
                # Retry/Resume do. Refresh-only writes never touch integrations and may
                # already hold the credential lock.
                if reconnect:
                    instance, integrations = self.lock_with_served_integrations(instance.pk)
                else:
                    instance = self.lock_if_supported().get(pk=instance.pk)
                # An inactive grant (its refresh token expired or was revoked) carries
                # nothing forward into its re-consent: the new grant must bring its own.
                lapsed = reconnect and instance.status != CredentialStatus.ACTIVE
                stored = handler.carry_forward(material, {} if lapsed else instance.reveal())
                values = {"kind": handler.kind, "material": self.model.encode_material(stored), **update_values}
                for name, value in values.items():
                    setattr(instance, name, value)
                instance.save(update_fields=[*values, "updated_at"])
            refreshable_client = handler.kind == CredentialKind.OAUTH and oauth_client.supports_refresh
            if require_refresh_token and refreshable_client and not stored.get("refresh_token"):
                raise OAuthFlowError(CONSENT_REQUIRED, 409)
            if "granted_scopes" in update_values:
                if any(not integration.served_by(oauth_client) for integration in integrations):
                    raise OAuthFlowError(OAUTH_CLIENT_NOT_CONNECTABLE, 409)
                needed = set(required_scopes) | self.scopes_served(integrations, oauth_client)
                if missing := sorted(needed - set(update_values["granted_scopes"])):
                    labels = ", ".join(dict.fromkeys(oauth_client.scope_label(scope) for scope in missing))
                    raise OAuthFlowError(
                        SCOPE_NOT_GRANTED, 409, f"Scope(s) not granted: {', '.join(missing)}",
                        detail=f"Not granted: {labels}.",
                    )
            if reconnect and not created:
                for integration in integrations:
                    if integration.credential_id == instance.pk:
                        continue
                    # Re-consent invalidates resource tokens derived from the old grant.
                    integration.attach_connection(instance, connect_disconnected=False)
        return instance

    def _adopt_unlinked(self, user: Any, oauth_client: Any, external_account: Any) -> None:
        """Give the user's account-less credential at this client to its first connected account.

        Such a row predates per-account credentials; the integrations attaching
        it without a binding bind to that account too. The account and the
        tokens it brings are new to every integration attaching the row, so each
        whose capability requires connection discovery awaits it again; the
        reconnect of an account already bound keeps discovery. They lock before
        the credential (:meth:`lock_with_served_integrations`); saves keep their history.
        """

        legacy = self.filter(user_id=user.pk, oauth_client_id=oauth_client.pk, external_account__isnull=True).first()
        if legacy is None:
            return
        legacy, integrations = self.lock_with_served_integrations(legacy.pk)
        if legacy.external_account_id is not None:
            return
        legacy.external_account = external_account
        legacy.save(update_fields=["external_account", "updated_at"])
        for integration in integrations:
            if integration.credential_id != legacy.pk:
                continue
            if integration.account_id is None:
                integration.account = external_account
                integration.save(update_fields=["account", "updated_at"])
            if integration.requires_connection_discovery:
                integration.await_discovery()

    @staticmethod
    def _oauth_credential_name(oauth_client: OAuthClient, external_account: ExternalAccount | None) -> str:
        """Return a default label for an OAuth credential: the provider, plus its subject."""

        label = oauth_client.display_name or oauth_client.slug or "OAuth"
        subject = "" if external_account is None else external_account.account_label
        return f"{label} ({subject})" if subject else label

    def create_local_credential(
        self,
        user: Any,
        *,
        kind: str,
        name: str,
        material: dict[str, Any],
        **fields: Any,
    ) -> Any:
        """Create or update one provider-less (static/ssh) credential, keyed by ``(user, name)``.

        The provider-less counterpart to :meth:`upsert_for_user`: ``oauth_client`` is
        ``NULL`` (the kind/provider invariant forbids one), and ``name`` is the
        credential's identity. OAuth credentials are minted by the connect/login flow only.
        An existing name re-enters that credential's secret, and may change its
        kind: its material is replaced through :meth:`reenter_secret`, so the
        integrations it serves discover again.
        """

        values, create_values = self._local_credential_values(kind=kind, name=name, material=material, fields=fields)
        with system_context(reason=self._REASON), transaction.atomic():
            identity = {"user_id": user.pk, "name": name, "oauth_client": None}
            instance, created = self.get_or_create(**identity, defaults=create_values)
            if not created:
                with self.reenter_secret(instance.pk) as instance:
                    for field, value in values.items():
                        setattr(instance, field, value)
                    instance.save(update_fields=[*values, "updated_at"])
        return instance

    def store_derived(self, user: Any, derived: DerivedCredential) -> Any:
        """Create or update the provider-less credential ``derived`` names for ``user``, keyed like a local one.

        :meth:`Integration.finish_discovery` stores what a discovery derived
        through this, never through :meth:`create_local_credential`: the material
        comes from the discovery that is settling, not from a re-entered secret, so
        the integrations already using a credential of that name are not sent to
        discover again (two that derive one name would rediscover each other).
        It overwrites a credential of that name that nothing holds (one left from
        before integrations removed theirs on delete, say) or that another
        integration attaches as derived (:attr:`Integration.derived_credential_id`),
        decided on the locked row; one something else holds (an integration's direct
        attachment, an account, an agent) is refused, so the discovery fails with
        a message naming the credential to rename.
        """

        values, create_values = self._local_credential_values(
            kind=derived.kind, name=derived.name, material=dict(derived.material), fields={},
        )
        with system_context(reason=self._REASON), transaction.atomic():
            identity = {"user_id": user.pk, "name": derived.name, "oauth_client": None}
            instance, created = self.get_or_create(**identity, defaults=create_values)
            if not created:
                instance = self.lock_if_supported().get(pk=instance.pk)
                if not (
                    any(row.derived_credential_id == instance.pk for row in self.served_integrations(instance.pk))
                    or self.unattached().filter(pk=instance.pk).exists()
                ):
                    raise IntegrationError(
                        f'A credential named "{derived.name}" already exists and is in use other than as '
                        "discovered material; rename that credential, then retry discovery."
                    )
                for field, value in values.items():
                    setattr(instance, field, value)
                instance.save(update_fields=[*values, "updated_at"])
        return instance

    def prepare_local_credential(
        self,
        user: Any,
        *,
        kind: str,
        name: str,
        material: dict[str, Any],
        **fields: Any,
    ) -> Any:
        """Return a validated, unsaved provider-less credential for external preflight."""

        _values, create_values = self._local_credential_values(kind=kind, name=name, material=material, fields=fields)
        return self.model(user=user, name=name, oauth_client=None, **create_values)

    def _local_credential_values(
        self,
        *,
        kind: str,
        name: str,
        material: dict[str, Any],
        fields: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Validate one local credential; return the values an update stores and those a create stores."""

        handler = CredentialKind(kind).handler
        if handler.kind == CredentialKind.OAUTH:
            raise ValueError("OAuth credentials are minted by the connect/login flow, not create_local_credential().")
        if not name:
            raise ValidationError({"name": "This field is required."})
        material, update_values = self._assemble_values(handler, material, fields)
        values = {"kind": handler.kind, "material": self.model.encode_material(material), **update_values}
        return values, {"external_account": None, **self._blank_create_values(), **values}

    def _assemble_values(
        self,
        handler: Any,
        material: dict[str, Any],
        fields: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Return the handler's cleaned material and the update values both create paths store beside it."""

        material = handler.clean(material)
        if owned := self.operation_fields & fields.keys():
            names = ", ".join(sorted(owned))
            raise ValueError(f"Credential field(s) are owned by the manager: {names}")
        update_values = handler.upsert_fields(material)
        update_values.update(_validated_manager_values(self.model, fields, allowed=self.caller_fields))
        update_values["status"] = CredentialStatus.ACTIVE
        return material, update_values

    @staticmethod
    def _blank_create_values() -> dict[str, Any]:
        """Return the inactive-refresh defaults a fresh credential row starts from."""

        return {
            "status": CredentialStatus.ACTIVE,
            "expires_at": None,
            "granted_scopes": [],
            "last_refresh_at": None,
            "last_refresh_status": "",
        }


class Credential(AuditMixin, AngeeDataModel, concrete=True):
    """Per-user credential material for acting against a vendor OAuth client."""


    def check_disconnect(self) -> None:
        """Validate inside the caller's disconnect transaction, held through deletion.

        Contributions may lock admission facts and raise a coded ``ValidationError``.
        """

    def lock_for_delete(self, *, queryset: models.QuerySet[models.Model] | None = None) -> Self | None:
        """Lock the integrations this credential serves, then the row, in integrate's lock order.

        Its disconnect releases the integrations whose material derives from it
        (:meth:`CredentialManager.prepare_disconnect`), so they lock first, as an
        attachment takes them (:meth:`CredentialManager.lock_with_served_integrations`).
        """

        with system_context(reason="integrate.credential.lock_for_delete"):
            try:
                type(self).objects.lock_with_served_integrations(self.pk)
            except type(self).DoesNotExist:
                return None
        return super().lock_for_delete(queryset=queryset)

    def revoke_remote(self) -> None:
        """Revoke this credential's OAuth token when its provider supports it."""

        oauth_client = self.oauth_client
        if oauth_client is None or not oauth_client.revoke_endpoint:
            return
        token = str(self.reveal().get("access_token") or "")
        if not token:
            return
        OAuthClientProtocol(oauth_client).revoke_token(token)

    sqid_prefix = "crd_"
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="credentials",
    )
    oauth_client = models.ForeignKey(
        "integrate.OAuthClient",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="oauth_credentials",
    )
    """The provider this credential authenticates to — required for ``oauth`` (its
    identity is the provider account), optional for local kinds
    (``static_token``/``ssh_key``), which may be created without one."""
    external_account = models.ForeignKey(
        "integrate.ExternalAccount",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="credentials",
    )
    name = models.CharField(max_length=255, blank=True)
    """Human credential label; provider-backed rows are named on create, local
    rows use it as their per-user identity."""
    kind = StateField(choices_enum=CredentialKind)
    material = EncryptedField()
    status = StateField(choices_enum=CredentialStatus, default=CredentialStatus.ACTIVE)
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    granted_scopes = models.JSONField(default=list, blank=True)
    last_refresh_at = models.DateTimeField(null=True, blank=True)
    last_refresh_status = models.CharField(max_length=32, blank=True)

    @property
    def refreshable(self) -> bool:
        """Derive refreshability from the current client and this grant's material."""

        return (
            self.kind == CredentialKind.OAUTH
            and self.oauth_client is not None
            and self.oauth_client.supports_refresh
            and bool(self.reveal().get("refresh_token"))
        )

    def grants(self, scopes: Iterable[str]) -> bool:
        """Whether this grant covers every scope in ``scopes``, as the provider reported granting them."""

        return set(scopes) <= set(self.granted_scopes or ())

    @property
    def delegated(self) -> bool:
        """Whether this credential acts for another principal: a signing key whose assertions name a ``subject``.

        A ``jwt_bearer`` key with a stored ``subject`` mints tokens as that delegated
        user (domain-wide delegation), not as its own service account.
        """

        return self.kind == CredentialKind.JWT_BEARER and bool(self.reveal().get("subject"))

    @property
    def is_reconnect_required(self) -> bool:
        """Require new consent or key material only for an inactive credential, a failed refresh or
        mint (``last_refresh_status="failed"``), or an unrenewable expired grant."""

        return (
            self.status != CredentialStatus.ACTIVE
            or self.last_refresh_status == "failed"
            or (self.expires_at is not None and self.expires_at <= timezone.now() and not self.refreshable)
        )

    objects = CredentialManager()

    class Meta:
        """Django model options for credentials."""

        abstract = True
        ordering = ("-updated_at",)
        rebac_resource_type = "integrate/credential"
        constraints = (
            # Provider identity: one credential per (user, provider, external
            # account), so one user connects several accounts through one client.
            # NULLs are distinct in SQL unique, so a provider row without an
            # account and provider-less kinds need their own arms.
            models.UniqueConstraint(
                fields=("user", "oauth_client", "external_account"),
                condition=Q(oauth_client__isnull=False, external_account__isnull=False),
                name="uniq_integrate_credential_user_oauth_client_account",
            ),
            models.UniqueConstraint(
                fields=("user", "oauth_client"),
                condition=Q(oauth_client__isnull=False, external_account__isnull=True),
                name="uniq_integrate_credential_user_oauth_client_unlinked",
            ),
            # Provider-less identity: one named credential per user (named local
            # credentials; provider-bearing rows use the arm above).
            models.UniqueConstraint(
                fields=("user", "name"),
                condition=Q(oauth_client__isnull=True) & ~Q(name=""),
                name="uniq_integrate_credential_user_name_local",
            ),
            # A provider is required only for ``oauth`` (its identity is the
            # provider account); local kinds may omit it.
            models.CheckConstraint(
                condition=~Q(kind=CredentialKind.OAUTH) | Q(oauth_client__isnull=False),
                name="integrate_credential_oauth_requires_provider",
            ),
            # The mirror of the unique arm above: a provider-less credential is
            # identified by a non-blank name, so the DB (not just the factory) owns
            # "every local credential is named".
            models.CheckConstraint(
                condition=Q(oauth_client__isnull=False) | ~Q(name=""),
                name="integrate_credential_local_requires_name",
            ),
        )

    @property
    def handler(self) -> CredentialKindHandler:
        """Return the behavior owned by this credential kind."""

        return CredentialKind(self.kind).handler

    @property
    def editable_fields(self) -> list[str]:
        """The manual label; expiry is reported health, never a manual validity limit."""

        return [] if self.kind == CredentialKind.OAUTH else ["name"]

    @property
    def replacement_fields(self) -> list[str]:
        """Write-only inputs for manual secret replacement; OAuth uses its connection flow."""

        return [] if self.kind == CredentialKind.OAUTH else list(self.handler.input_material_fields())

    def validate_details(self, changes: Mapping[str, Any]) -> None:
        """Refuse manual edits of exchange-owned metadata before the native resource update."""

        if refused := (changes.keys() & {"name"}) - set(self.editable_fields):
            raise ValidationError({field: "OAuth manages this field; reconnect the account instead."
                                   for field in sorted(refused)})

    @sensitive_variables("material")
    def replace_secret(self, material: Mapping[str, Any], *, confirmed: bool) -> None:
        """Confirm a non-OAuth manual replacement, preserving write gates and kind validation.

        The Zed permission composes the administrator and write gates. Other
        capability owners continue to compose ``replace_material`` after their
        own admission, such as the IMAP connection's credential edit.
        """

        self.require_access('manage')
        if confirmed is not True:
            raise ValidationError({"confirmed": "Confirm replacing this credential's secret."})
        if not self.replacement_fields:
            raise ValidationError("OAuth secrets are managed by the connection flow; reconnect the account instead.")
        self.replace_material(material)

    def reveal(self) -> dict[str, Any]:
        """Decode this row's decrypted JSON material."""

        return json.loads(self.material or "{}")

    @staticmethod
    def encode_material(material: Mapping[str, Any]) -> str:
        """Encode credential material into its deterministic encrypted-field payload."""

        return canonical_json(dict(material))

    @sensitive_variables("changes", "material")
    def update_material(self, **changes: Any) -> None:
        """Merge encrypted material changes under a row lock; ``None`` deletes.

        Credential material may be edited concurrently by operator and worker
        processes holding separately-loaded instances. Re-read the row under the
        same authoritative lock canon as :meth:`Bridge.merge_subscription_state`
        so one key's consume-once edit cannot clobber another writer's material.
        Kind handlers validate required keys at credential creation; transient
        extra keys remain permitted here. A transient key (an answer a live
        session consumes) is not the kind's secret, so the integrations this
        credential serves keep their discovery. The fields the kind stores as its
        own secret (:meth:`CredentialKindHandler.secret_material_fields`) are
        refused, judged by the kind of the locked row it merges into: the secret
        is re-entered through :meth:`replace_material`, which sends them to
        discover again.
        """

        with system_context(reason="integrate.credential.material"):
            with transaction.atomic():
                row: Credential = type(self).objects.lock_if_supported().get(pk=self.pk)
                if secret := sorted(changes.keys() & set(row.handler.secret_material_fields())):
                    raise ValueError(f"Re-enter {', '.join(secret)} through replace_material(), not update_material().")
                material = dict(row.reveal())
                for key, value in changes.items():
                    if value is None:
                        material.pop(key, None)
                    else:
                        material[key] = value
                # EncryptedField's descriptor is not modeled by django-stubs.
                row.material = self.encode_material(material)
                row.save(update_fields=["material", "updated_at"])
            self.refresh_from_db(fields=["material", "updated_at", "kind"])

    @sensitive_variables("material", "replacement")
    def replace_material(self, material: Mapping[str, Any]) -> None:
        """Re-enter this credential's secret(s) under the kind handler's validation.

        The operator's "the password changed" path: ``material`` carries the
        kind's own input fields (the handler names them), is cleaned exactly
        as at creation, then replaces under the row lock with the fields the handler
        derives from it (:meth:`CredentialKindHandler.upsert_fields`) in the same
        save — the row, its kind, and its owner stay as they are, so every
        integration attached to it keeps its attachment. The handler is the
        locked row's, so a kind changed meanwhile validates the input. Only
        material the handler explicitly carries forward survives replacement. In
        the same transaction the integrations it serves discover again
        (:meth:`CredentialManager.reenter_secret`).
        """

        with system_context(reason="integrate.credential.replace"), transaction.atomic():
            with type(self).objects.reenter_secret(self.pk) as row:
                handler = row.handler
                handler.validate_replacement(material)
                replacement = handler.clean(material)
                assigned = handler.upsert_fields(replacement)
                row.material = self.encode_material(handler.carry_forward(replacement, row.reveal()))
                for name, value in assigned.items():
                    setattr(row, name, value)
                updated = ["material", *assigned, "updated_at"]
                row.save(update_fields=updated)
            self.refresh_from_db(fields=[*updated, "kind"])

    def auth_headers(self, *, scopes: Collection[str] = ()) -> dict[str, str]:
        """Return authorization headers through the kind handler.

        ``scopes`` names the access a consumer needs from a kind that mints one
        token per scope set (:meth:`scoped_access_token`); a kind whose token was
        fixed when it was granted ignores it.
        """

        return self.handler.auth_headers(self, scopes=scopes)

    def scoped_access_token(self, scopes: Collection[str]) -> str:
        """Return a live access token for ``scopes`` from a kind that mints one per scope set.

        ``scopes`` is a collection of scope names; each element is split on
        whitespace (RFC 6749 §3.3), order and repeats do not matter, and one bare
        string is refused. Tokens are cached in the encrypted material, one per
        scope set, and renewed at the earlier of ``_TOKEN_RENEWAL_MARGIN`` and half
        their lifetime before expiry. The call needs autocommit, cached or not,
        because a miss mints over the network; a kind that does not mint is refused
        before any request. An inactive credential fails closed: it serves no token,
        cached or minted (:meth:`require_active`), judged on this instance, on the
        row re-read under the lock, and again after a mint.
        Concurrent consumers serialize in :meth:`_renew_locked`: one mints and the
        others adopt its persisted token. A refusal the kind handler attributes to
        the key or identity (:meth:`CredentialKindHandler.records_failure`) records
        ``last_refresh_status="failed"``, so :attr:`is_reconnect_required` asks
        for a new key; every refusal is raised, and an empty token is never returned.
        """

        if isinstance(scopes, str):
            raise TypeError("Pass the scopes as a collection of scope names, not one string.")
        handler = self.handler
        if not handler.mints_per_scope:
            raise ValueError(f"{self.kind} credentials do not mint access tokens per scope set.")
        if connection.in_atomic_block:
            raise RuntimeError("A scoped access token requires autocommit.")
        scope = " ".join(sorted({part for item in scopes for part in str(item).split()}))
        if not scope:
            raise ValueError("A scoped access token needs at least one scope.")
        self.require_active()
        if token := self._scoped_token(scope):
            return token
        live = ""

        def due(current: Self) -> bool:
            nonlocal live
            current.require_active()
            live = current._scoped_token(scope)
            return not live

        minted = self._renew_locked(
            due=due,
            exchange=lambda current: handler.mint_access_token(current, scope),
            apply=lambda locked, response: locked._store_scoped_token(scope, response),
            records_failure=handler.records_failure,
        )
        if minted is None:
            return live
        # A key edit, reconnect or deactivation during the exchange keeps the minted
        # token out of the cache; the caller still receives it while the row is active.
        self.require_active()
        return str(minted["access_token"])

    def require_active(self) -> None:
        """Refuse a credential that is not active: no scoped token, cached or minted, and no internal MCP key."""

        if self.status != CredentialStatus.ACTIVE:
            raise ValueError("This credential is not active, so it serves no tokens.")

    def _scoped_token(self, scope: str) -> str:
        """Return the cached token for ``scope`` until its renewal time, else ``""``."""

        entry = self.reveal().get(_SCOPED_TOKENS, {}).get(scope)
        if entry is None or entry["renew_at"] <= timezone.now().timestamp():
            return ""
        return str(entry["access_token"])

    def _store_scoped_token(self, scope: str, response: Mapping[str, Any]) -> None:
        """Cache one minted token on this locked row, pruning expired scope sets, and record success.

        The renewal time is the earlier of ``_TOKEN_RENEWAL_MARGIN`` and half the
        token's lifetime before expiry; a response without a positive ``expires_in``
        is given ``_DEFAULT_TOKEN_LIFETIME``.
        """

        now = timezone.now()
        issued = now.timestamp()
        expires_in = response["expires_in"]
        positive = expires_in is not None and expires_in > 0
        lifetime = float(expires_in) if positive else _DEFAULT_TOKEN_LIFETIME.total_seconds()
        margin = min(_TOKEN_RENEWAL_MARGIN.total_seconds(), lifetime / 2)
        material = self.reveal()
        cached = {key: entry for key, entry in material.get(_SCOPED_TOKENS, {}).items() if entry["expires_at"] > issued}
        material[_SCOPED_TOKENS] = {
            **cached,
            scope: {
                "access_token": response["access_token"],
                "scope": response["scope"],
                "expires_at": int(issued + lifetime),
                "renew_at": int(issued + lifetime - margin),
            },
        }
        self.material = self.encode_material(material)
        self.last_refresh_at = now
        self.last_refresh_status = "ok"
        with system_context(reason="integrate.credential.mint"):
            self.save(update_fields=["material", "last_refresh_at", "last_refresh_status", "updated_at"])

    def secret_value(self) -> str:
        """Return the primary secret value through the kind handler."""

        return str(self.handler.secret_value(self))

    @model_property(
        only=["name", "oauth_client_id", "external_account_id"],
    )
    def display_name(self) -> str:
        """Return a human label for lists, headers, and relation pickers."""

        if self.name:
            return str(self.name)
        client = self.oauth_client
        if client is not None:
            provider = client.slug or client.display_name or "credential"
            account = self.external_account
            subject = "" if account is None else account.external_id
            return f"{provider}: {subject}" if subject else provider
        return "credential"

    @property
    def connected_display_name(self) -> str:
        """Return a public-safe label for the current user's connected account."""

        if self.name:
            return str(self.name)
        account = self.external_account
        return (account.account_label if account is not None else "") or "credential"

    def ensure_fresh(self) -> None:
        """Renew this credential's token in place when it is near expiry and can refresh.

        A best-effort freshening hook for a server-side consumer about to *use* the secret
        (e.g. syncing it into a provisioned agent): an OAuth credential whose access token
        is near expiry is renewed through its provider refresh grant; every other case — a
        non-expiring local token, a still-valid token, or a credential with no refresh
        grant — is a no-op. Concurrent consumers serialize in :meth:`_refresh_locked`:
        one exchanges the grant and the others adopt its persisted token. A permanent
        refresh refusal records ``last_refresh_status="failed"`` and leaves the existing
        token for the consumer to try; a refusal of the grant itself
        (:attr:`OAuthFlowError.refuses_grant`, an expired or revoked ``invalid_grant``)
        also marks the credential ``EXPIRED``, so it is exchanged and logged once and
        waits for new consent (:meth:`CredentialManager.upsert_for_user`), which
        reactivates it. Transient refusals propagate so its retry owner can
        reschedule without prompting for consent once the access token has expired.
        Before expiry the existing token remains usable. Unexpected errors also propagate.
        A refresh it must run inside ``transaction.atomic`` raises ``RuntimeError``: the
        provider exchange is network I/O, so call it in autocommit.
        """

        if self.expires_at is None or self.expires_at > timezone.now() + _TOKEN_RENEWAL_MARGIN:
            return
        if not self.refreshable:
            return
        try:
            self._refresh_locked()
        except (IntegrationError, ValueError) as error:
            if (
                isinstance(error, IntegrationError)
                and error.transient
                and self.expires_at is not None
                and self.expires_at <= timezone.now()
            ):
                raise
            logger.warning(
                "Credential %s refresh failed (%s); using the existing token.",
                self.pk,
                type(error).__name__,
            )

    def refresh_now(self) -> None:
        """Force a provider refresh now for an interactive caller, raising on failure.

        The explicit counterpart to :meth:`ensure_fresh`: a console refresh action
        renews the token regardless of how much life it has left and surfaces the
        outcome instead of swallowing it. Requires an active credential, a
        refresh-capable provider and a stored refresh token — an expired *access* token
        still refreshes, since the grant uses the refresh token; otherwise raises
        ``ValueError`` telling the caller to reconnect. A provider rejecting the grant
        records ``last_refresh_status`` as ``"failed"`` and re-raises (``OAuthFlowError``)
        so the caller can report it.
        Serialized with :meth:`ensure_fresh` in :meth:`_refresh_locked`.
        """

        if not self.refreshable:
            raise ValueError("This credential cannot be refreshed; reconnect the account.")
        self._refresh_locked(force=True)

    @property
    def refresh_fence(self) -> tuple[Any, ...]:
        """Identify the exact grant whose exchange may update this row."""

        return (
            self.material,
            self.status,
            self.oauth_client_id,
            self.external_account_id,
            self.user_id,
            self.last_refresh_at,
        )

    def _refresh_locked(self, *, force: bool = False) -> None:
        """Exchange the refresh grant through :meth:`_renew_locked`, so a rotated refresh token is never replayed.

        ``force`` renews regardless of expiry for an explicit refresh, and raises
        ``ValueError`` when the row it reads is inactive or cannot refresh; the lazy
        path leaves an inactive row's token alone, so a grant the provider refused
        (marked ``EXPIRED``) is exchanged once, not on every use.
        """

        def due(current: Self) -> bool:
            stale = current.expires_at is not None and current.expires_at <= timezone.now() + _TOKEN_RENEWAL_MARGIN
            active = current.status == CredentialStatus.ACTIVE
            if not (force or (active and stale)):
                return False
            if not (active and current.refreshable):
                raise ValueError("This credential cannot be refreshed; reconnect the account.")
            return True

        def exchange(current: Self) -> dict[str, Any]:
            refresh_value = str(current.reveal().get("refresh_token") or "")
            oauth_client = current.oauth_client
            assert oauth_client is not None  # ``refreshable`` requires the OAuth client.
            client = OAuthClientProtocol(oauth_client)
            if require_live := credential_liveness.get():
                require_live()
            tokens = client.refresh_token(refresh_token=refresh_value)
            # The response fully describes the new token; the upsert keeps the stored
            # refresh token when a provider does not rotate it.
            return dict(tokens)

        def apply(locked: Self, renewed: dict[str, Any]) -> None:
            type(self).objects.upsert_for_user(
                locked.user,
                locked.oauth_client,
                CredentialKind.OAUTH,
                renewed,
                external_account=locked.external_account,
                reconnect=False,
            )

        self._renew_locked(due=due, exchange=exchange, apply=apply, expires_grant=_refuses_grant)

    def _renew_locked[T](
        self,
        *,
        due: Callable[[Self], bool],
        exchange: Callable[[Self], T],
        apply: Callable[[Self, T], None],
        records_failure: Callable[[Exception], bool] = _records_permanent_refusal,
        expires_grant: Callable[[Exception], bool] = lambda error: False,
    ) -> T | None:
        """Run one grant exchange outside any transaction, then persist it under a fence.

        The shared renewal skeleton of the OAuth refresh and the scoped mint. A
        blocking advisory lock serializes exchanges across workers: a second
        consumer waits for the holder, re-reads the row and adopts what it
        persisted, so no grant is exchanged twice. ``due`` decides on that re-read
        row and may raise to refuse. The ``exchange`` holds no transaction; a short
        row lock then runs ``apply``, or records a refusal ``records_failure``
        admits (by default every refusal that is not transient) as
        ``last_refresh_status="failed"``, only while :attr:`refresh_fence` still
        names the material that was exchanged, so a reconnect, revocation or
        material edit during the exchange wins. A recorded refusal ``expires_grant``
        admits also marks the credential ``EXPIRED``. Every refusal propagates. The
        instance reloads the persisted row either way. Returns the exchange
        result, or ``None`` when the re-read row was no longer due.
        """

        if connection.in_atomic_block:
            raise RuntimeError("Credential renewal requires autocommit.")
        rows = type(self).objects.sudo(reason="integrate.credential.renewal")
        with task_lock(record_lock_key(self._meta.label_lower, self.pk, "refresh"), blocking=True):
            require_live = credential_liveness.get()
            if require_live is not None:
                require_live()
            current = rows.select_related("oauth_client").get(pk=self.pk)
            if require_live is not None:
                require_live()
            if not due(current):
                self.refresh_from_db()
                return None
            fence = current.refresh_fence
            try:
                result = exchange(current)
            except (IntegrationError, ValueError) as error:
                if records_failure(error):
                    with system_context(reason="integrate.credential.renewal.failed"), transaction.atomic():
                        locked = rows.lock_if_supported().get(pk=self.pk)
                        if locked.refresh_fence == fence:
                            locked.last_refresh_status = "failed"
                            fields = ["last_refresh_status", "updated_at"]
                            if expires_grant(error):
                                locked.status = CredentialStatus.EXPIRED
                                fields.append("status")
                            locked.save(update_fields=fields)
                self.refresh_from_db()
                raise
            with transaction.atomic():
                locked = rows.lock_if_supported().get(pk=self.pk)
                if locked.refresh_fence == fence:
                    apply(locked, result)
        self.refresh_from_db()
        return result


def _validated_manager_values(
    model: type[models.Model],
    values: dict[str, Any],
    *,
    allowed: frozenset[str],
) -> dict[str, Any]:
    """Return caller values validated against one manager-owned field set."""

    unknown = set(values) - allowed
    if unknown:
        names = ", ".join(sorted(unknown))
        raise ValueError(f"Unknown {model.__name__} field(s): {names}")
    result = dict(values)
    if "status" in result:
        status_field = model._meta.get_field("status")
        assert isinstance(status_field, models.Field)
        result["status"] = status_field.to_python(result["status"])
    return result


class VendorManager[VendorT: Vendor](AngeeHistoryManager[VendorT]):
    """Manager for the resource-seeded third-party catalogue."""

    def seeded(self, slug: str) -> Any:
        """Return the seeded vendor named by ``slug`` or raise with load guidance."""

        try:
            return self.get(slug=slug)
        except self.model.DoesNotExist as error:
            raise ImproperlyConfigured(
                f"Vendor {slug!r} is missing. Run `manage.py resources load` before "
                "connecting integrations that use it."
            ) from error


class Vendor(ResourceLoadMixin, AuditMixin, AngeeDataModel, concrete=True):
    """Admin-managed third-party catalogue (GitHub, Google, Slack, …).

    The single source of truth for "what is this third party" — branding and
    reference metadata only. New integration addons add their own row via an
    master-tier resource seed (``adopt: slug``). The connect-side ``OAuthClient``
    carries its own ``slug``; that is a deliberately independent namespace, not a
    foreign key into this catalogue.
    """

    catalogue = True
    catalogue_tier = "master"

    sqid_prefix = "vnd_"
    slug = models.SlugField(unique=True)
    display_name = models.CharField(max_length=128)
    website_url = models.URLField(blank=True)
    icon = models.CharField(max_length=128, blank=True)
    description = models.TextField(blank=True)

    objects = VendorManager()

    class Meta:
        """Django model options for integration vendors."""

        abstract = True
        ordering = ("slug",)
        rebac_resource_type = "integrate/vendor"
        rebac_display_fields = ('id',)

    def __str__(self) -> str:
        """Return the display label used by Django surfaces."""

        return self.display_name or self.slug


class IntegrationLifecycle(models.TextChoices):
    """Durable connection lifecycle shared by every integration."""

    DISCONNECTED = "disconnected", "Disconnected"
    CONNECTED = "connected", "Connected"
    PAUSED = "paused", "Paused"

    @classmethod
    def from_value(cls, value: IntegrationLifecycle | str) -> IntegrationLifecycle:
        """Return the member for one string or enum integration-lifecycle value."""

        raw = str(value).strip()
        member = cls.__members__.get(raw)
        if member is not None:
            return cast(IntegrationLifecycle, member)
        try:
            return cast(IntegrationLifecycle, cls(raw))
        except ValueError as error:
            raise ValueError(f"Unsupported integration lifecycle: {raw}") from error


class IntegrationRuntimeStatus(models.TextChoices):
    """Observed runtime health for one integration implementation."""

    OK = "ok", "OK"
    ERROR = "error", "Error"
    PENDING = "pending", "Pending"

    @classmethod
    def from_value(cls, value: IntegrationRuntimeStatus | str) -> IntegrationRuntimeStatus:
        """Return the member for one string or enum runtime-status value."""

        raw = str(value).strip()
        member = cls.__members__.get(raw)
        if member is not None:
            return cast(IntegrationRuntimeStatus, member)
        try:
            return cast(IntegrationRuntimeStatus, cls(raw))
        except ValueError as error:
            raise ValueError(f"Unsupported integration runtime status: {raw}") from error


class IntegrationQuerySet[IntegrationT: Integration](AngeeHistoryQuerySet[IntegrationT]):
    """Chainable collection scopes for integration and bridge rows."""

    def of_concrete_type(self) -> Self:
        """Keep rows whose declared final MTI kind is this queryset's model."""

        return self.filter(concrete_type=ContentType.objects.get_for_model(self.model))

    def ready_for_work(self) -> Self:
        """Exclude pending or unsuccessful discovery through one admission predicate."""

        return self.filter(discovery_retry_at__isnull=True).filter(
            Q(discovery_generation=0) | Q(discovery_completed_at__isnull=False),
        )

    def due_for_enqueue(self, *, timestamp: datetime, stale_before: datetime) -> Self:
        """Return bridge rows due for a new queue attempt or stale recovery."""

        queued = Q(sync_stage=Bridge.SyncStage.QUEUED)
        syncing = Q(sync_stage=Bridge.SyncStage.SYNCING)
        # A missing JSON key is SQL NULL. Ordinary polling bridges have no desired state.
        polling = Q(subscription_state__desired__isnull=True) | ~Q(subscription_state__desired=Bridge.LiveState.LIVE)
        recovery = Q(sync_run_id__isnull=True, updated_at__lte=stale_before) & (queued | syncing)
        due = Q(next_sync_at__lte=timestamp) & ~(queued | syncing)
        continuation = Q(sync_stage=Bridge.SyncStage.COMPLETED, sync_progress__has_key="continuation")
        paused_request = Q(lifecycle=IntegrationLifecycle.PAUSED, sync_progress__requested=True)
        return self.ready_for_work().filter(
            polling,
            (Q(lifecycle=IntegrationLifecycle.CONNECTED) & (due | recovery))
            | (paused_request & ((due & continuation) | recovery)),
        )

    def pending_discoveries(self, *, now: datetime) -> Self:
        """Select due connection discovery, including paused rows."""

        return (
            self.filter(discovery_retry_at__lte=now)
            .exclude(
                lifecycle=IntegrationLifecycle.DISCONNECTED,
            )
            .order_by("pk")
        )

    def live_session_candidates(self, *, now: datetime) -> Self:
        """Select connected, healthy, ready rows whose selected backend hosts a live session.

        A transiently failed session waits until its ``live_retry_at``
        (``Bridge.record_live_session_failure``); a known-broken handshake stays
        out through ``runtime_status`` until the operator repairs it.
        """

        model = cast("type[Bridge]", self.model)
        field = model.live_implementation_field()
        keys = model.live_implementation_keys()
        if field is None or not keys:
            return self.none()
        return (
            self.of_concrete_type()
            .ready_for_work()
            .filter(
                Q(live_retry_at__isnull=True) | Q(live_retry_at__lte=now),
                **{f"{field.name}__in": keys},
                lifecycle=IntegrationLifecycle.CONNECTED,
                runtime_status=IntegrationRuntimeStatus.OK,
            )
            .order_by("pk")
        )

    def live_account_owners(
        self,
        bridge: Any,
        impl_key: str,
        external_id: str,
        *,
        identity_key: str,
    ) -> Self:
        """Return other rows retaining the same backend account claim."""

        return (
            self.filter(
                **{
                    bridge.live_impl_field: impl_key,
                    f"subscription_state__{identity_key}": external_id,
                    "lifecycle__in": (str(bridge.Lifecycle.CONNECTED), str(bridge.Lifecycle.PAUSED)),
                }
            )
            .exclude(pk=bridge.pk)
            .order_by("pk")
        )

    def with_concrete_children(self, *, actor: Any, exposed_model_labels: set[str]) -> Self:
        """Prefetch installed and actor-readable MTI descendants in fixed queries."""

        prefetches: list[Prefetch] = []

        def add_children(parent_model: type[Integration], prefix: str = "") -> None:
            for child_model in concrete_child_models(parent_model):
                accessor = concrete_child_accessor(parent_model, child_model)
                path = f"{prefix}__{accessor}" if prefix else accessor
                integrity_attr = self.model.concrete_child_cache_attr(child_model, authorized=False)
                prefetches.append(
                    Prefetch(
                        path,
                        queryset=child_model.objects.sudo(reason="integrate.integration.child_integrity"),
                        to_attr=integrity_attr,
                    )
                )
                if child_model._meta.label in exposed_model_labels:
                    prefetches.append(
                        Prefetch(
                            path,
                            queryset=child_model.objects.with_actor(actor),
                            to_attr=self.model.concrete_child_cache_attr(child_model, authorized=True),
                        )
                    )
                add_children(child_model, f"{prefix}__{integrity_attr}" if prefix else integrity_attr)

        add_children(self.model)
        return self.prefetch_related(*prefetches)


_IntegrationManagerBase = AngeeHistoryManager.from_queryset(IntegrationQuerySet)


class IntegrationManager[IntegrationT: Integration](_IntegrationManagerBase[IntegrationT]):
    """Keep a stable import identity for integration and bridge collection scopes."""

    def attach_completed_connect(
        self, integration_sqid: str, user: Any, credential: Any, *, exposed_model_labels: set[str],
    ) -> None:
        """Attach completed OAuth state only to its one owned, exposed concrete capability.

        ``attach_connection`` refuses another account than the one the target is
        bound to; the new account's credential stays connected for the user.
        """

        if not integration_sqid:
            return
        with system_context(reason="integrate.integration.connect.complete"):
            integration = self.filter(sqid=integration_sqid).first()
        if integration is None or integration.owner_id != user.pk:
            raise OAuthFlowError(INVALID_STATE, 400)
        if credential.user_id != user.pk:
            raise PermissionDenied("Credential does not belong to the current user.")
        integrity, _authorized = integration.concrete_children(actor=user, exposed_model_labels=exposed_model_labels)
        if len(integrity) != 1 or integrity[0]._meta.label not in exposed_model_labels:
            raise OAuthFlowError(INVALID_STATE, 400)
        child = integrity[0]
        try:
            # Keep the caller's ambient native write-query scope; OAuth state
            # ownership must not replace the request actor's read admission.
            target = type(child).objects.for_write().filter(pk=child.pk).first()
            if target is None or target.owner_id != user.pk:
                raise OAuthFlowError(INVALID_STATE, 400)
        except (PermissionDenied, ValueError) as error:
            raise OAuthFlowError(INVALID_STATE, 400) from error
        if credential.pk != target.credential_id or target.lifecycle == IntegrationLifecycle.DISCONNECTED:
            # The owner is judged again on the row the attachment locks: a transfer since these reads stands.
            target.attach_credential(credential, chooser=user)

    def build(self, *, impl_defaults: bool = True, **fields: Any) -> IntegrationT:
        """Return an unsaved capability row of ``fields``, as a saved one would answer before anything is created.

        It carries the effective actor when there is one, its implementation's
        defaults (its vendor among them, ``ImplDefaultsMixin.prepare_impl_defaults``;
        an unknown implementation key prepares nothing, and its field refuses it
        when the row is validated or inserted) and the account of
        its credential, unless ``fields`` name one. A connect verb or a connect
        query builds one to ask what the capability reads with
        (:meth:`Integration.connectable_credentials`) or connects through
        (:meth:`Integration.ready_oauth_client`); :meth:`create_capability` saves one.
        ``impl_defaults=False`` leaves the implementation's defaults out, and
        out of the row's save too.
        """

        instance = self.model(**fields)
        actor, _sudo = self.effective_actor()
        if actor is not None:
            instance.with_actor(actor)
        if impl_defaults:
            instance.prepare_impl_defaults()
        else:
            instance.mark_impl_provided_fields(field.name for field in instance._meta.concrete_fields)
        credential = instance.credential
        if "account" not in fields and "account_id" not in fields and credential is not None:
            instance.account = credential.external_account
        return instance

    def create_capability(self, **fields: Any) -> IntegrationT:
        """Insert the row :meth:`build` prepares once its create is allowed, after native validation.

        An actor (or sudo) is required. The create is decided first
        (:func:`~angee.base.permissions.require_save_allowed`), as the insert's
        actor, which :meth:`build` carries, so a caller the create gate refuses
        runs none of the row's field validators and learns nothing of the
        implementation key or a missing seeded default: when :meth:`build`
        cannot seed a default, the row is decided without its implementation's
        defaults before that configuration error answers. The rule's limit:
        validation a model performs in its own ``save()``, before the save gate,
        runs before the decision, as config validation does here.
        """

        self.effective_actor(strict=True)
        try:
            instance = self.build(**fields)
        except ImproperlyConfigured:
            require_save_allowed(self.build(impl_defaults=False, **fields))
            raise
        require_save_allowed(instance)
        instance.full_clean()
        return self.get_queryset().insert(instance)


def _save_lifecycle(instance: Integration, source: Any, target: Any, **kwargs: Any) -> None:
    """Acquire the final capability before the transition primitive locks its caller."""

    instance.lock_capability()
    save_state(instance, source, target, **kwargs)


def _save_connected(instance: Integration, source: Any, target: Any, **kwargs: Any) -> None:
    """The connected transition owns discovery and the resulting first poll."""

    _save_lifecycle(instance, source, target, **kwargs)
    instance.await_discovery()
    instance.refresh_from_db()


class Integration(StatementSourceMixin, ImplDefaultsMixin, OwnerMixin, AngeeDataModel, concrete=True):
    """A product/workspace integration to a vendor account.

    The first-class "what we're connected to and what runs over it": it draws a
    ``credential`` (and optionally an ``account``) from the connection substrate to
    authenticate, points at a catalogue ``vendor``, and stores the implementation
    capability. Domain-specific behavior, state, and config live on concrete child
    models. ``owner`` is the user owning a personal connection; a platform-managed
    install is inserted with ``save(ownerless=True)`` and keeps no owner.
    """

    rebac_grantable = {'viewer': 'share', 'commenter': 'share', 'editor': 'share', 'manager': 'share'}
    integration_create_mode: ClassVar[IntegrationCreateMode | None] = None

    Lifecycle = IntegrationLifecycle
    """Expose the lifecycle vocabulary off the row for callers that cannot import this module."""

    sqid_prefix = "int_"
    # Operator-given label (the connect flow sets it); blank falls back to the
    # vendor-derived :attr:`display_label`. The one human name for every child
    # (directory, channel, …), so it is not re-buried in each child's config.
    display_name = models.CharField(max_length=255, blank=True, default="")
    concrete_type = models.ForeignKey(ContentType, on_delete=models.PROTECT, null=True, editable=False)
    """Concrete MTI model identity used for server-side grouping."""

    def declared_concrete_model(self) -> type[Integration] | None:
        """Resolve the saved final MTI kind through Django's ContentType cache."""

        if self.concrete_type_id is None:
            return None
        model = ContentType.objects.get_for_id(self.concrete_type_id).model_class()
        if model is not None:
            assert issubclass(model, Integration)
        return model

    @property
    def source_kind(self) -> SourceKind | None:
        """The capability child owns classification of this persisted principal."""

        model = self.declared_concrete_model()
        if model is None or model is type(self):
            return super().source_kind
        # The declared kind may sit several MTI levels down (an Odoo instance is a
        # Channel, a Channel an Integration): resolve it along the parent chain.
        child = self._concrete_child(model, actor=None, authorized=False)
        return child.source_kind if child is not None else None

    @classmethod
    def check(cls, **kwargs: Any) -> list[Any]:
        """Require one unambiguous primary-key path for each capability child."""

        errors = super().check(**kwargs)
        for child in (model for model in cls._meta.apps.get_models() if model is not cls and issubclass(model, cls)):
            if len(child._meta.parents) > 1:
                errors.append(
                    checks.Error(
                        f"{child._meta.label} has more than one Integration parent path.",
                        hint="Declare one primary-key MTI parent for a routed capability.",
                        obj=child,
                        id="integrate.E004",
                    )
                )
        return errors

    @classmethod
    def concrete_child_models(cls) -> tuple[type[Self], ...]:
        """Return installed direct children in stable model-label order."""

        return concrete_child_models(cls)

    @classmethod
    def concrete_child_cache_attr(cls, child_model: type[Integration], *, authorized: bool) -> str:
        """Return the private per-query cache name for one concrete child type."""

        scope = "authorized" if authorized else "integrity"
        return f"_angee_integration_child_{scope}_{child_model._meta.app_label}_{child_model._meta.model_name}"

    def _concrete_child[ChildT: Integration](
        self, model: type[ChildT], *, actor: Any, authorized: bool
    ) -> ChildT | None:
        """Return one child from this row's collection cache or scoped storage."""

        queryset = (
            model.objects.with_actor(actor)
            if authorized
            else model.objects.sudo(reason="integrate.integration.child_integrity")
        )
        if type(self) not in model._meta.parents:
            parent_model = next(iter(model._meta.parents))
            assert issubclass(parent_model, Integration)
            parent = self._concrete_child(parent_model, actor=actor, authorized=False)
            if parent is None:
                return None
            return concrete_child(
                parent,
                model,
                queryset=queryset,
                cache_attr=type(self).concrete_child_cache_attr(model, authorized=authorized),
            )
        return concrete_child(
            self,
            model,
            queryset=queryset,
            cache_attr=type(self).concrete_child_cache_attr(model, authorized=authorized),
        )

    def concrete_children(
        self, *, actor: Any, exposed_model_labels: set[str]
    ) -> tuple[list[Integration], list[Integration]]:
        """Return installed and actor-readable child rows without leaking denied siblings."""

        integrity: list[Integration] = []
        authorized: list[Integration] = []
        declared = self.declared_concrete_model()
        for child_model in type(self).concrete_child_models():
            if declared is not None and declared is not child_model and issubclass(declared, child_model):
                child_model = cast(type[Integration], declared)
            child = self._concrete_child(child_model, actor=actor, authorized=False)
            if child is None:
                continue
            integrity.append(child)
            if child_model._meta.label in exposed_model_labels:
                visible = self._concrete_child(child_model, actor=actor, authorized=True)
                if visible is not None:
                    authorized.append(visible)
        return integrity, authorized

    @classmethod
    def capability_impl_field(cls) -> ImplClassField:
        """Use the nearest capability's selector, including MTI refinements."""

        for owner in (cls, *cls._meta.get_parent_list()):
            fields = [field for field in owner._meta.local_fields if isinstance(field, ImplClassField)]
            if len(fields) == 1:
                return fields[0]
            if fields:
                raise ImproperlyConfigured(
                    f"{owner._meta.label} must declare one capability implementation field; found {len(fields)}."
                )
        raise ImproperlyConfigured(f"{cls._meta.label} has no capability implementation field.")

    @property
    def capability_impl_class(self) -> type[OAuthConnectIntent]:
        """Resolve the selected implementation without opening its transport.

        Every capability implementation base composes ``OAuthConnectIntent``.
        """

        model = self.declared_concrete_model() or type(self)
        field = model.capability_impl_field()
        key = self.__dict__.get("_connection_impl_key")
        impl = field.resolve_class(key) if key is not None else field.resolve_for(self.concrete_capability())
        # The selector is create-only: later reads of this instance resolve the same class without a query.
        self.__dict__.setdefault("_connection_impl_key", field.key_for(impl.key))
        return cast("type[OAuthConnectIntent]", impl)

    @property
    def capability_impl(self) -> Any:
        """Construct the runtime selected by this concrete capability."""

        return cast(Any, self.capability_impl_class)(self)

    @property
    def oauth_client_hint(self) -> str:
        """Select connection intent without constructing the capability runtime."""

        return self.capability_impl_class.oauth_client

    @property
    def has_capability(self) -> bool:
        """Whether this row is a capability's (a concrete child, or declared as one), not a bare ``Integration``.

        A row without a capability needs no scopes, connects through no OAuth
        client and admits any credential.
        """

        return (self.declared_concrete_model() or type(self)) is not apps.get_model("integrate", "Integration")

    def oauth_scopes_for(self, oauth_client: OAuthClient | None) -> tuple[str, ...] | None:
        """Return the scopes this capability needs from ``oauth_client`` beyond its defaults.

        ``None`` when that client cannot serve the capability at all (:meth:`served_by`);
        the implementation decides (``OAuthConnectIntent.oauth_scopes_for``). A row
        without a capability needs none.
        """

        if not self.has_capability:
            return ()
        scopes = self.capability_impl_class.oauth_scopes_for(oauth_client)
        return None if scopes is None else tuple(scopes)

    def served_by(self, oauth_client: OAuthClient) -> bool:
        """Whether ``oauth_client`` can serve this capability at all (:meth:`oauth_scopes_for` is not ``None``).

        The one predicate the connect gate (``connect_integration_target``), the
        readiness projection (:meth:`is_oauth_connectable`), the account picker
        (``ConnectWithAccount``) and a grant's persistence
        (``CredentialManager.upsert_for_user``) read, so none offers what another refuses.
        """

        return self.oauth_scopes_for(oauth_client) is not None

    @property
    def lacks_oauth_scopes(self) -> bool:
        """Whether the attached grant misses scopes this capability needs, so Connect can add them.

        The scopes are those it needs from the grant's client
        (:meth:`oauth_scopes_for`); a credential no client issued needs what the
        capability asks of no client, and a client that cannot serve it at all
        lacks nothing Connect could add.
        """

        credential = self._credential_health()
        if credential is None:
            return False
        scopes = self.oauth_scopes_for(credential.oauth_client)
        return scopes is not None and not credential.grants(scopes)

    def bound_account(self, oauth_client_pk: int) -> ExternalAccount | None:
        """Return the external account this integration is connected as at one OAuth client."""

        if self.account_id is None:
            return None
        with system_context(reason="integrate.integration.bound_account"):
            return cast(
                "ExternalAccount | None",
                apps.get_model("integrate", "ExternalAccount")
                .objects.filter(pk=self.account_id, oauth_client_id=oauth_client_pk)
                .first(),
            )

    def connection_oauth_slug(self, owner_label: str = "") -> str:
        """Expand this capability's declared OAuth registration hint with its vendor slug."""

        hint = str(self.oauth_client_hint or "").strip()
        if not hint:
            raise OAuthFlowError(
                OAUTH_CLIENT_NOT_CONNECTABLE,
                400,
                f"{owner_label or self._meta.label} has no OAuth client.",
            )
        return hint.format(vendor=self.connection_vendor_slug())

    def connect_oauth_client(self, owner_label: str) -> Any:
        """Resolve the complete enabled registration for this capability's OAuth flow."""

        slug = self.connection_oauth_slug(owner_label)
        with system_context(reason="integrate.integration.connect_oauth_client"):
            oauth_client = apps.get_model("integrate", "OAuthClient").objects.enabled_for_slug(slug)
        if oauth_client is None:
            raise OAuthFlowError(OAUTH_CLIENT_NOT_CONNECTABLE, 400, f"{owner_label} has no enabled OAuth client.")
        return oauth_client

    def ready_oauth_client(self) -> Any | None:
        """Return the enabled OAuth registration another account connects through, or ``None`` while there is none.

        The registration :meth:`connect_oauth_client` resolves, read from the
        operation's readiness snapshot (``operation_registrations``) with its
        readiness facts alone; no registration hint, or none ready, is ``None``.
        """

        try:
            slug = self.connection_oauth_slug()
        except OAuthFlowError:
            return None
        return operation_registrations().get(slug)

    def reads_with(self, credential: Credential) -> bool:
        """Whether this capability reads with ``credential`` (:meth:`readable_credentials`)."""

        return bool(self.readable_credentials([credential]))

    def readable_credentials(self, credentials: Iterable[Credential]) -> list[Credential]:
        """Return those of ``credentials`` this capability reads with: OAuth grants of its client covering its scopes.

        Only an OAuth credential of the registration this capability connects
        through (:meth:`connection_oauth_slug`) qualifies, so one vendor's token is
        never sent to another's API, and only when its grant covers the scopes the
        capability needs from that client (:meth:`oauth_scopes_for`). A
        capability without an OAuth client reads with none. One pass answers
        every credential, elevating nothing: the slug once, the scopes once per client. A
        capability whose reads need such a grant composes this rule in its
        credential admission; :meth:`connectable_credentials` offers the accounts
        it holds for.
        """

        grants = [credential for credential in credentials if credential.kind == CredentialKind.OAUTH]
        if not grants:
            return []
        try:
            oauth_slug = self.connection_oauth_slug()
        except OAuthFlowError:
            return []
        readable: list[Credential] = []
        scopes_by_client: dict[int, tuple[str, ...] | None] = {}
        for credential in grants:
            # A credential's client is read through Django's base manager, as any relation's target.
            client = credential.oauth_client
            if client is None or client.slug != oauth_slug:
                continue
            if client.pk not in scopes_by_client:
                scopes_by_client[client.pk] = self.oauth_scopes_for(client)
            scopes = scopes_by_client[client.pk]
            if scopes is not None and credential.grants(scopes):
                readable.append(credential)
        return readable

    def connectable_credentials(self, user: Any) -> list[Credential]:
        """Return ``user``'s connected accounts this capability reads with (:meth:`readable_credentials`), by id.

        A capability offers them before it exists through an unsaved row of it
        (:meth:`IntegrationManager.build`). One read of the accounts, with their
        external account and client, however many the user holds; the grant's
        scopes are judged in Python, since JSON containment is not portable to SQLite.
        """

        credential_model = apps.get_model("integrate", "Credential")
        accounts = (
            credential_model.objects.connected_for(user).filter(kind=CredentialKind.OAUTH)
            .select_related("external_account__oauth_client", "oauth_client")
            # The picker reads who each account is and whose grant it holds, never its tokens or a client secret;
            # ``connected_for`` also joins the account's own credential, the same tokens.
            .defer(
                "material", "oauth_client__client_secret", "external_account__oauth_client__client_secret",
                "external_account__credential__material",
            )
            .order_by("pk")
        )
        return self.readable_credentials(accounts)

    @classmethod
    def credential_projection_expressions(cls) -> dict[str, Any]:
        """Public health scalars from a protected credential, without a joined object."""

        credential = (
            apps.get_model("integrate", "Credential")
            .objects.sudo(
                reason="integrate.connection.public_health",
            )
            .filter(pk=OuterRef("credential_id"))
        )
        return {
            f"_connection_{name}": Subquery(credential.values(name)[:1])
            for name in ("status", "expires_at", "last_refresh_status", "granted_scopes")
        }

    @classmethod
    def oauth_projection_expressions(cls) -> dict[str, Any]:
        """Project public vendor branding and the nearest concrete selector.

        Branding carries only the slug and display name; it grants no access to
        the admin-only Vendor catalogue. One subquery carries both brand fields.
        """

        vendor = (
            apps.get_model("integrate", "Vendor")
            .objects.sudo(
                reason="integrate.connection.public_vendor",
            )
            .filter(pk=OuterRef("vendor_id"))
        )
        selectors = []
        base = apps.get_model("integrate", "Integration")
        for model in sorted(apps.get_models(), key=lambda model: model._meta.label_lower):
            if model is base or not issubclass(model, base):
                continue
            if not any(isinstance(field, ImplClassField) for field in model._meta.fields):
                continue
            field = model.capability_impl_field()
            rows = model.objects.sudo(reason="integrate.connection.public_selector").filter(pk=OuterRef("pk"))
            selectors.append(
                models.When(
                    concrete_type_id=ContentType.objects.get_for_model(model).pk,
                    then=Subquery(rows.values(field.name)[:1]),
                )
            )
        return {
            "_connection_vendor_branding": Subquery(
                vendor.values(branding=JSONObject(slug="slug", display_name="display_name"))[:1],
            ),
            "_connection_impl_key": models.Case(*selectors, default=models.Value(""), output_field=models.CharField()),
        }

    def connection_vendor_branding(self) -> dict[str, str]:
        """Read public connection branding without requiring Vendor read.

        GraphQL supplies the projection; other callers cache both fields after
        one elevated read per instance without loading the protected related object.
        """

        if "_connection_vendor_branding" in self.__dict__:
            return cast(dict[str, str], self.__dict__["_connection_vendor_branding"])
        if type(self).vendor.field.is_cached(self):
            # A row that holds its vendor (an unsaved row ``IntegrationManager.build`` made) reads nothing.
            held = self.vendor
            self.__dict__["_connection_vendor_branding"] = {"slug": held.slug, "display_name": held.display_name}
            return cast(dict[str, str], self.__dict__["_connection_vendor_branding"])
        vendor = apps.get_model("integrate", "Vendor")
        branding = (
            vendor.objects.sudo(reason="integrate.connection.public_vendor")
            .values("slug", "display_name")
            .get(pk=self.vendor_id)
        )
        self.__dict__["_connection_vendor_branding"] = branding
        return cast(dict[str, str], branding)

    def connection_vendor_slug(self) -> str:
        """Read the public branding slug used by connection selection."""

        return self.connection_vendor_branding()["slug"]

    def is_oauth_connectable(self, *, ready: Mapping[str, OAuthClient] | None = None) -> bool:
        """Whether this capability's registration is ready and serves it (:meth:`served_by`), loading no secret.

        ``ready`` is a caller's readiness snapshot of registrations by slug, such
        as the GraphQL operation's; without one, this capability's registration is
        read once.
        """

        if not self.has_capability:
            return False
        try:
            slug = self.connection_oauth_slug()
        except OAuthFlowError:
            return False
        if ready is None:
            with system_context(reason="integrate.oauth.public_readiness"):
                registrations = apps.get_model("integrate", "OAuthClient").objects.filter(slug=slug)
                ready = {row.slug: row for row in registrations.ready_registrations()}
        registration = ready.get(slug)
        return registration is not None and self.served_by(registration)

    def can_connect(
        self,
        actor: Any = None,
        *,
        write_access: bool | None = None,
        ready: Mapping[str, OAuthClient] | None = None,
    ) -> bool:
        """OAuth Connect requires the owner's choice of credential, a ready registration and a consent need.

        Consent is needed without a credential, when the grant needs renewed
        consent, or when it lacks scopes the capability now declares. A healthy
        grant with failed discovery is repaired by Retry, so that row never offers
        both Retry and Connect.
        """

        return (
            self.can_choose_credential(actor, write_access=write_access)
            and (self.credential_id is None or self.is_reconnect_required or self.lacks_oauth_scopes)
            and self.is_oauth_connectable(ready=ready)
        )

    def can_choose_credential(self, actor: Any = None, *, write_access: bool | None = None) -> bool:
        """Whether ``actor`` chooses what this integration signs in with: its owner, holding ``write``.

        OAuth Connect composes it (:meth:`can_connect`), and so does a capability
        verb that points the integration at another of the owner's credentials.
        """

        subject = to_subject_ref(actor) if actor is not None else instance_actor(self)
        return self.owner_id == actor_user_id(subject) and (
            check_permission("write", self, actor=actor).allowed if write_access is None else write_access
        )

    def require_choose_credential(self, actor: Any) -> None:
        """Enforce :meth:`can_choose_credential`, after the row's own ``write`` check.

        A caller's early, fast refusal on the row it read; the attachment judges
        the rule again on the row it locks (:meth:`lock_for_credential_choice`).
        """

        self.require_access("write", actor)
        if not self.can_choose_credential(actor):
            raise PermissionDenied(_CHOOSER_REFUSAL)

    def lock_for_credential_choice(self, actor: Any, credential: Credential | None = None) -> Self:
        """Lock this capability (:meth:`lock_capability`) and judge, on the locked row, that ``actor`` chooses for it.

        Call inside an atomic block. :meth:`can_choose_credential` is judged on the
        row read under its lock, so an ownership transfer committed after the
        caller's own read (which released the previous owner's sign-in) stands;
        ``credential``, when given, must be ``actor``'s own. Nothing is pinned on
        the returned row: its writes keep the caller's authority. Every verb that
        attaches what a person chose composes it: OAuth Connect's reuse and its
        completion (through :meth:`attach_connection`'s ``chooser``) and a
        capability's own sign-in verbs.
        """

        row = self.lock_capability()
        chooser = actor_user_id(to_subject_ref(actor))
        if not row.can_choose_credential(actor) or (credential is not None and credential.user_id != chooser):
            raise PermissionDenied(_CHOOSER_REFUSAL)
        return row

    def require_connect(self, actor: Any) -> None:
        """Enforce the same OAuth admission projected to the record client."""

        self.require_access("write", actor)
        if not self.can_connect(actor):
            raise PermissionDenied("Integration OAuth Connect is unavailable to the current user.")

    def transfer_ownership(self, user: Any) -> Self:
        """Transfer ownership and release the previous owner's connection, so the new owner connects their own.

        In the same transaction an integration running on the previous owner's
        credential is detached from it and disconnected, and the account binding
        is released, so that account no longer constrains Connect nor hints it.
        The release runs on the locked capability row (:meth:`lock_capability`),
        not on this instance: an owner transferring their own integration lost
        write with the row, and the actor pinned here would outrank the system context.
        """

        previous_owner_id = self.owner_id
        with transaction.atomic():
            super().transfer_ownership(user)
            if self.owner_id != previous_owner_id:
                with system_context(reason="integrate.integration.transfer.release_connection"):
                    target = self.lock_capability()
                    credential = target.load_connection_credential()
                    if credential is not None and credential.user_id == previous_owner_id:
                        target.attach_connection(None)
                        target.set_lifecycle(IntegrationLifecycle.DISCONNECTED)
                    row = target.lock_capability()
                    if row.account_id is not None:
                        row.account = None
                        row.save(update_fields=["account", "updated_at"])
                self.refresh_from_db()
        return self

    def can_pause(self) -> bool:
        """Whether the guarded Pause verb is eligible for this row."""

        return self.lifecycle_transitions.can_run(self, "pause")

    def can_disconnect(self) -> bool:
        """Whether the guarded Disconnect verb is eligible for this row."""

        return self.lifecycle_transitions.can_run(self, "disconnect")

    def can_resume(self) -> bool:
        """Operator Resume reuses an attached grant and never substitutes for consent.

        A grant that needs reconnecting or lacks scopes the capability needs is
        offered Connect instead (:meth:`can_connect`), so a row never offers both.
        """

        return (
            "write"
            in held_permissions(
                self,
                ('write',),
                model=apps.get_model("integrate", "Integration"),
            )
            and not self.is_reconnect_required
            and not self.lacks_oauth_scopes
            and (
                self.lifecycle == IntegrationLifecycle.PAUSED
                or (self.lifecycle == IntegrationLifecycle.DISCONNECTED and self.credential_id is not None)
            )
        )

    def can_retry_discovery(self) -> bool:
        """Retry only failed, settled discovery with an attached healthy grant."""

        return (
            "write"
            in held_permissions(
                self,
                ('write',),
                model=apps.get_model("integrate", "Integration"),
            )
            and self.lifecycle
            in (
                IntegrationLifecycle.CONNECTED,
                IntegrationLifecycle.PAUSED,
            )
            and self.credential_id is not None
            and not self.is_reconnect_required
            and not self.discovery_ready
            and not self.discovery_pending
        )

    def lock_capability(self) -> Self:
        """Lock the final MTI row and its ancestors in the same order as bridge work.

        Call inside an atomic block. Parent-addressed verbs resolve the child
        before acquiring any row lock, so they cannot invert the worker order.
        """

        # The physical lock target is an integrity fact, independent of whether
        # the caller can read the child. The locked queryset retains its scope.
        target = self
        if self.declared_concrete_model() is not type(self):
            target = copy(self).sudo(reason="integrate.connection.lock_target").concrete_capability()
        return type(target).objects.lock_if_supported().get(pk=self.pk)

    def lock_for_record_access(self) -> Self:
        """Lock as bridge work does, the concrete row then its ancestors (:meth:`lock_capability`); reload this row.

        A grant or an ownership transfer then takes integrate's lock order; the
        reload keeps this row's own type, the resource its relations name.
        """

        with system_context(reason="integrate.integration.lock_for_record_access"):
            self.lock_capability()
        return super().lock_for_record_access()

    def lock_for_delete(self, *, queryset: models.QuerySet[models.Model] | None = None) -> Self | None:
        """Lock as bridge work does (:meth:`lock_capability`), then reload this row for its delete; ``None`` when gone.

        The base delete lock takes the row with its ancestors in one statement;
        the capability lock first keeps a delete in integrate's lock order on
        every delete path (``integrate.signals.lock_integration_for_delete``).
        """

        with system_context(reason="integrate.integration.lock_for_delete"):
            try:
                self.lock_capability()
            except ObjectDoesNotExist:
                return None
        return super().lock_for_delete(queryset=queryset)

    def sync_lock_key(self) -> LockKey:
        """Return the advisory task lock held by this capability's sync, live session and discovery work."""

        return record_lock_key(self._meta.label_lower, self.pk, "sync")

    @contextmanager
    def sync_lock(self) -> Iterator[bool]:
        """Try to hold this capability's advisory lock for sync, discovery or a live session."""

        if self.pk is None:
            yield False
            return
        with task_lock(self.sync_lock_key()) as acquired:
            yield acquired

    def sync_is_locked(self) -> bool:
        """Whether this capability's live sync lock is currently held."""

        return self.pk is not None and task_lock_is_held(self.sync_lock_key())

    def live_session_host_lock_key(self) -> LockKey:
        """Deduplicate process hosts without borrowing the child's store lock."""

        return record_lock_key(self._meta.label_lower, self.pk, "live-host")

    def session_is_hosted(self) -> bool:
        """Whether a process host owns startup, execution or child reaping."""

        return self.pk is not None and task_lock_is_held(self.live_session_host_lock_key())

    def resume(self) -> None:
        """Recheck Resume admission under the integration lock before connecting."""

        actor = instance_actor(self)
        with transaction.atomic():
            with system_context(reason="integrate.connection.resume"):
                row = self.lock_capability()
            if actor is not None:
                row.with_actor(actor)
            if not row.can_resume():
                raise ValidationError("This integration cannot resume in its current state.")
            row.connect()
        self.refresh_from_db()

    def _credential_health(self) -> Credential | None:
        """Consume optimized public facts, or fetch the same narrow elevated projection."""

        if self.credential_id is None:
            return None
        model = apps.get_model("integrate", "Credential")
        if "_connection_credential" in self.__dict__:
            return cast(Credential | None, self.__dict__["_connection_credential"])
        fields = ("status", "expires_at", "last_refresh_status", "granted_scopes")
        if all(f"_connection_{field}" in self.__dict__ for field in fields):
            values = {field: self.__dict__[f"_connection_{field}"] for field in fields}
            if values["status"] is None:
                return None
            if values["expires_at"] is None or values["expires_at"] > timezone.now():
                return cast(Credential, model(**values))
        return model.objects.connection_health().get(pk=self.credential_id)

    @property
    def is_reconnect_required(self) -> bool:
        """Delegate consent health to the credential owner's non-secret predicate."""

        credential = self._credential_health()
        return credential is not None and credential.is_reconnect_required

    @property
    def credential_status(self) -> str:
        """Expose credential health without granting read access to its protected row."""

        if "_connection_status" in self.__dict__:
            return str(self.__dict__["_connection_status"] or "")
        credential = self._credential_health()
        return "" if credential is None else str(credential.status)

    @property
    def credential_inactive(self) -> bool:
        """Whether the attached credential is no longer active: its grant expired or was revoked.

        Nothing that needs the grant runs until new consent reactivates it; an
        active credential whose last refresh failed for another reason keeps
        retrying, since fixing the deployment heals it.
        """

        return self.credential_status not in ("", CredentialStatus.ACTIVE)

    def load_connection_credential(self) -> Credential | None:
        """Load the attached credential with its OAuth client in one query, keeping Django's relation cache."""

        field = self._meta.get_field("credential")
        if not field.is_cached(self):
            if self.credential_id is None:
                return None
            field.set_cached_value(
                self,
                field.related_model._base_manager.select_related("oauth_client").get(pk=self.credential_id),
            )
        return cast(Credential | None, self.credential)

    def fresh_credential(self) -> Credential | None:
        """Reload the attached credential, including changes to its FK or material.

        An unsaved row (a connect's preflight, ``attach_connection`` on a row
        ``IntegrationManager.build`` made) has nothing stored and answers the
        credential attached to it in memory.
        """

        if self.pk is None:
            return cast(Credential | None, self.credential)
        # Workers must observe credential rotation or repointing between operations.
        self.refresh_from_db(fields=["credential"])
        return cast(Credential | None, self.credential)

    _capabilities = ReaderBatch("prepare_capabilities")
    _capability_answers = ReaderMemo("_integration_capabilities")

    def capability_models(self) -> tuple[type[Self], ...]:
        """Candidate types in the same precedence used by detail and page reads."""

        declared = self.declared_concrete_model()
        if declared is not None and declared is not type(self) and issubclass(declared, type(self)):
            return (declared,)
        return type(self).concrete_child_models()

    @classmethod
    def prepare_capabilities(cls, integrations: Sequence[Integration], actor: Any) -> None:
        """Read the concrete capability once per candidate type, through the reader."""

        candidates = {row.pk: row.capability_models() for row in integrations}
        models_to_read = {model for choices in candidates.values() for model in choices}
        children = {
            model: model.objects.with_actor(actor).filter(
                pk__in=[pk for pk, choices in candidates.items() if model in choices],
            ).in_bulk()
            for model in sorted(models_to_read, key=lambda model: model._meta.label_lower)
        }
        for row in integrations:
            child = next((children[model][row.pk] for model in candidates[row.pk] if row.pk in children[model]), row)
            cls._capability_answers.remember(row, "capability", actor, child)

    @classmethod
    def capabilities_prefetch(cls, actor: Any) -> Prefetch:
        """Prime only actor-readable capabilities; no integrity or elevated reads."""

        return Prefetch(
            "_capabilities", queryset=require_rebac_queryset(cls, actor=actor), to_attr="_capabilities_read",
        )

    def concrete_capability(self) -> Self:
        """Return the installed concrete child row for this integration, or itself.

        A parent-addressed action (the console targets ``integrate.Integration``
        by public id) reaches the capability's own behavior through this: the
        child row is the same primary key with the subtype's methods. A row no
        installed child claims stays the neutral parent.
        """

        if self.pk is None:
            # An unsaved row (``IntegrationManager.build``) has no stored children to find.
            return self
        actor, unscoped = self.effective_actor(strict=True)
        remembered = self._capability_answers.get(self, "capability", actor)
        if remembered is not None:
            return remembered
        for child_model in self.capability_models():
            child = self._concrete_child(child_model, actor=actor, authorized=not unscoped)
            if child is not None:
                return child
        return self

    def probe_credential(self) -> str:
        """Prove the attached credential is usable; raise :class:`IntegrationError` when not.

        The credential-only connection test: no vendor round-trip. It fails closed for
        every kind: a credential that needs reconnecting
        (:attr:`Credential.is_reconnect_required`) is refused before the kind handler's
        :meth:`~CredentialKindHandler.probe` proves its material. Returns the operator
        message.
        """

        credential = self.credential
        if credential is None:
            raise IntegrationError("No credential is attached.")
        if credential.is_reconnect_required:
            raise IntegrationError("Reconnect this account.")
        try:
            credential.handler.probe(credential)
        except Exception as error:  # noqa: BLE001 — handler diagnostics stay outside the operator message.
            raise IntegrationError("Credential is not usable.") from error
        return "Credential is usable."

    def preview_push(self) -> tuple[tuple[SyncStream, PushPreview], ...]:
        """Preview each current stream's push through one capability adapter, writing nothing.

        Streams are read from the current epoch of every partition this
        integration recorded, so a partition its adapter no longer declares still
        previews its unsent local edits. The adapter is closed afterwards.
        """

        adapter = self.concrete_capability().capability_impl
        try:
            streams = apps.get_model("integrate", "SyncStream").objects.current_for_bridge(self)
            return tuple((stream, preview_push(stream, adapter)) for stream in streams)
        finally:
            adapter.close()

    def request_sync(self, *, now: datetime | None = None) -> int:
        """Request a sync of every bridge capability of this integration; return how many queued.

        A capability whose sync a live worker or a retained run already owns
        declines (:meth:`Bridge.request_sync`) and is not counted.
        """

        timestamp = now or timezone.now()
        queued = 0
        for model in models_with(base=Bridge):
            for capability in model._default_manager.of_concrete_type().filter(pk=self.pk).order_by("pk"):
                queued += capability.request_sync(now=timestamp)
        return queued

    def test_connection(self) -> str:
        """Exercise this integration's connection and return the operator message.

        The parent proves only its credential; a capability child that owns a
        transport (a channel backend, a directory backend) overrides this to
        perform the vendor's real handshake. Failures raise
        :class:`IntegrationError` with the operator-safe reason.
        """

        return self.probe_credential()

    vendor = models.ForeignKey("integrate.Vendor", on_delete=models.PROTECT, related_name="integrations")
    # PROTECT: a present credential is the integration's authentication. It may
    # belong to a principal other than ``owner`` (an org/app-install credential), so
    # deleting a credential still in use is refused rather than silently breaking
    # the integration. Disconnected integrations may leave it empty.
    credential = models.ForeignKey(
        "integrate.Credential",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="integrations",
    )
    account = models.ForeignKey(
        "integrate.ExternalAccount",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="integrations",
    )
    lifecycle = StateField(choices_enum=IntegrationLifecycle, default=IntegrationLifecycle.DISCONNECTED)
    """Declared connection intent for this integration.

    Connected means configured and enabled, paused retains configuration while
    intentionally stopped, and disconnected releases the connection. Runtime
    health lives separately on ``runtime_status``.
    """
    runtime_status = StateField(
        choices_enum=IntegrationRuntimeStatus,
        default=IntegrationRuntimeStatus.OK,
        status_display="dot",
    )
    """Observed health for the integration's last runtime interaction.

    ``PENDING`` marks discovery in flight; ``OK`` and ``ERROR`` describe the
    last credential/sync/use outcome. None moves the lifecycle journey.
    """
    last_used_at = models.DateTimeField(null=True, blank=True)
    last_used_status = models.CharField(max_length=64, blank=True)
    use_count_24h = models.PositiveIntegerField(default=0)
    error_count_24h = models.PositiveIntegerField(default=0)
    last_error = DiagnosticTextField(blank=True)
    last_error_at = models.DateTimeField(null=True, blank=True)
    discovery_credential = models.ForeignKey(
        "integrate.Credential",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="discovered_integrations",
    )
    """The original grant retained when discovery attaches a derived credential."""
    discovery_retry_at = models.DateTimeField(null=True, blank=True, editable=False, db_index=True)
    """Durable pending discovery and the earliest provider retry deadline."""
    discovery_completed_at = models.DateTimeField(null=True, blank=True, editable=False)
    """Evidence that this connection generation applied successfully."""
    discovery_generation = models.PositiveIntegerField(default=0, editable=False)
    """Fence older callbacks when OAuth rotates material on the same credential row."""

    discovery_attempts = models.PositiveIntegerField(default=0, editable=False)
    """Remote attempts in this generation; lock contention does not consume one."""

    lifecycle_transitions = StateTransitions(
        lifecycle,
        {
            IntegrationLifecycle.DISCONNECTED: [IntegrationLifecycle.CONNECTED],
            IntegrationLifecycle.CONNECTED: [
                IntegrationLifecycle.PAUSED,
                IntegrationLifecycle.DISCONNECTED,
            ],
            IntegrationLifecycle.PAUSED: [
                IntegrationLifecycle.CONNECTED,
                IntegrationLifecycle.DISCONNECTED,
            ],
        },
    )

    objects = IntegrationManager()
    unscoped_objects = AngeeHistoryUnscopedManager()

    class Meta:
        """Django model options for integrations."""

        abstract = True
        base_manager_name = "unscoped_objects"
        ordering = ("-updated_at",)
        rebac_resource_type = "integrate/integration"

    def __str__(self) -> str:
        """Return a stable vendor-qualified integration label."""

        return f"{self.connection_vendor_slug()}:{self.public_id}"

    def prepare_patch(self, fields: Mapping[str, Any]) -> dict[str, Any]:
        """Apply connection/state/ownership verbs before ordinary native field updates.

        Values are Django-native field assignments, including FK attnames. The
        write boundary resolves public references before dispatching here. The
        caller holds the capability lock and an atomic transaction.
        """

        fields = dict(fields)
        credential_id = fields.pop("credential_id", _UNSET)
        account_id = fields.pop("account_id", None)
        if credential_id is not _UNSET or account_id is not None:
            # The account binding follows the credential; only ``attach_connection``
            # changes it, and a null account keeps it (``transfer_ownership`` releases it).
            actor = instance_actor(self)
            credentials = apps.get_model("integrate", "Credential").objects.for_write()
            accounts = apps.get_model("integrate", "ExternalAccount").objects.for_write()
            if actor is not None:
                credentials = credentials.with_actor(actor)
                accounts = accounts.with_actor(actor)
            if credential_id is _UNSET:
                credential = self.load_connection_credential()
            else:
                credential = None if credential_id is None else credentials.get(pk=credential_id)
            account = _UNSET if account_id is None else accounts.get(pk=account_id)
            self.concrete_capability().attach_connection(credential, account=account)
            self.refresh_from_db()
        if "lifecycle" in fields:
            self.set_lifecycle(fields.pop("lifecycle"))
        owner_id = fields.pop("owner_id", _UNSET)
        if owner_id is not _UNSET:
            owner = None if owner_id is None else get_user_model().objects.get(pk=owner_id)
            self.transfer_ownership(owner)
        if "config" in fields:
            for name in self.apply_config_patch(fields.pop("config")):
                fields[name] = cast(models.Field, self._meta.get_field(name)).value_from_object(self)
        return fields

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Keep the grouping content type aligned with the row's concrete model."""

        if self.concrete_type_id is None or type(self) is not self._meta.apps.get_model("integrate", "Integration"):
            content_type = ContentType.objects.get_for_model(type(self))
            changed = self.concrete_type_id != content_type.pk
            self.concrete_type = content_type
            update_fields = kwargs.get("update_fields")
            if changed and update_fields is not None:
                kwargs["update_fields"] = {*update_fields, "concrete_type"}
        adding = self._state.adding
        super().save(*args, **kwargs)
        if adding and self.credential_id is not None and self.requires_connection_discovery:
            self.await_discovery()

    @property
    def display_label(self) -> str:
        """Return the operator label, or a vendor-derived one when none was given.

        Headers, lists, and relation pickers read this so a named integration shows
        its name and an unnamed one still reads as ``Vendor (lifecycle)``.
        """

        if self.display_name:
            return str(self.display_name)
        branding = self.connection_vendor_branding()
        return f"{branding['display_name'] or branding['slug']} ({self.lifecycle})"

    @property
    def record_display_label(self) -> str:
        """Use the same operator label as the Integration GraphQL record."""

        return self.display_label

    @transition(
        lifecycle,
        source=[IntegrationLifecycle.DISCONNECTED, IntegrationLifecycle.PAUSED],
        target=IntegrationLifecycle.CONNECTED,
        on_success=_save_connected,
    )
    def connect(self, *, credential: Any = _UNSET, account: Any = _UNSET) -> None:
        """Mark this integration connected, optionally attaching connection rows."""

        self.transition_fields = self._set_connection_fields(credential=credential, account=account)

    def _set_connection_fields(self, *, credential: Any = _UNSET, account: Any = _UNSET) -> set[str]:
        """Attach connection rows and reset health, returning the fields changed."""

        fields: set[str] = set()
        for name, value, field in (
            ("credential", credential, type(self).credential.field),
            ("account", account, type(self).account.field),
        ):
            if value is _UNSET:
                continue
            if value is not None and value._state.adding:
                setattr(self, name, value)
            else:
                setattr(self, field.attname, None if value is None else value.pk)
                if field.is_cached(self):
                    field.delete_cached_value(self)
            fields.add(name)
            if name == "credential":
                self.discovery_credential_id = None if value is None else value.pk
                fields.add("discovery_credential")
        self.runtime_status = cast(IntegrationRuntimeStatus, IntegrationRuntimeStatus.OK)
        self.last_error = ""
        self.last_error_at = None
        fields.update({"last_error", "last_error_at", "runtime_status"})
        return fields

    def attach_connection(
        self,
        credential: Any | None,
        *,
        account: Any = _UNSET,
        connect_disconnected: bool = True,
        discovery_generation: int | None = None,
        chooser: Any = None,
    ) -> None:
        """Own every credential attachment, including a fenced derived credential.

        ``chooser`` is the person whose choice the attachment carries (OAuth
        Connect's user): the row is then locked and judged for them
        (:meth:`lock_for_credential_choice`), not on a copy read before the lock.

        The row stays bound to the provider identity it was connected as: under
        the row lock, a credential or ``account`` of another identity (issuer, or
        client without one, plus subject) is refused with ``account_switch_refused``.
        Detaching, attaching a credential that names no account, or an explicit
        ``account=None`` keeps the binding; only ownership transfer releases it.
        ``discovery_generation`` is reserved for the apply step already holding
        this row's lock. Ordinary callers always enter connection discovery. The
        capability admits every credential first (:meth:`admit_credential`).
        """

        resolved_account: Any = _UNSET if account is None else account
        if resolved_account is _UNSET and credential is not None and credential.external_account_id is not None:
            resolved_account = credential.external_account
        if self.pk is None:
            if credential is not None:
                self.admit_credential(credential)
            self._set_connection_fields(credential=credential, account=resolved_account)
            if credential is not None and connect_disconnected and self.lifecycle == IntegrationLifecycle.DISCONNECTED:
                self.lifecycle_transitions.force_state(
                    self,
                    IntegrationLifecycle.CONNECTED,
                    reason="unsaved integration attachment declares initial connection intent",
                )
            return
        with system_context(reason="integrate.connection.attach"), transaction.atomic():
            row = (
                self.lock_for_credential_choice(chooser, credential) if chooser is not None else self.lock_capability()
            )
            if credential is not None:
                row.admit_credential(credential)
            if resolved_account is not _UNSET and row.account_binding_blocker(resolved_account) is not None:
                raise OAuthFlowError(ACCOUNT_SWITCH_REFUSED, 409)
            derived_pk = row.derived_credential_id
            if discovery_generation is not None:
                if row.discovery_generation != discovery_generation or not row.discovery_pending:
                    raise IntegrationError("Connection discovery has been superseded.")
                original_grant_id = row.discovery_credential_id
                fields = row._set_connection_fields(credential=credential, account=resolved_account)
                row.discovery_credential_id = original_grant_id
                row.save(update_fields={*fields, "updated_at"})
            elif credential is not None and connect_disconnected and row.lifecycle == IntegrationLifecycle.DISCONNECTED:
                row.connect(credential=credential, account=resolved_account)
            else:
                fields = row._set_connection_fields(credential=credential, account=resolved_account)
                row.save(update_fields={*fields, "updated_at"})
                row.await_discovery()
            apps.get_model("integrate", "Credential").objects.delete_unattached_derived(derived_pk)
        self.refresh_from_db()

    def account_binding_blocker(self, account: ExternalAccount | None) -> str | None:
        """Return why this row cannot sign in as ``account``, or ``None``: it stays bound to the identity it first had.

        A saved row bound to an account refuses another provider identity
        (issuer, or client without one, plus subject); :meth:`attach_connection`
        raises it as ``account_switch_refused`` under the row lock, and the connect
        picker lists it beside each account (:meth:`credential_blockers`). Only
        ownership transfer releases the binding.
        """

        return self._binding_refusal(account, self.bound_identity())

    def bound_identity(self) -> tuple[str, str] | None:
        """Return the provider identity of the account this row is bound to, or ``None`` while it is bound to none.

        Read narrowly, structurally: the account's subject and its client's issuer
        and id, never the client's secret (``ExternalAccount.identity_from``).
        """

        if self.account_id is None:
            return None
        external_account = apps.get_model("integrate", "ExternalAccount")
        facts = (
            external_account._base_manager.filter(pk=self.account_id)
            .values_list("oauth_client__issuer", "oauth_client_id", "external_id").first()
        )
        return None if facts is None else external_account.identity_from(*facts)

    def _binding_refusal(self, account: ExternalAccount | None, bound: tuple[str, str] | None) -> str | None:
        """Refuse ``account`` when this row is bound to another identity, ``bound`` (:meth:`bound_identity`)."""

        if account is None or bound is None or account.pk == self.account_id:
            return None
        if bound == account.provider_identity:
            return None
        return oauth_public_message(ACCOUNT_SWITCH_REFUSED)

    def credential_blocker(self, credential: Credential) -> str | None:
        """Return :meth:`credential_blockers`' answer for one credential."""

        return self.credential_blockers([credential])[0]

    def credential_blockers(self, credentials: Sequence[Credential]) -> list[str | None]:
        """Return the refusal of each of ``credentials`` to sign this row in, in order, or ``None`` where admitted.

        The row's account binding first (:meth:`account_binding_blocker`), then a
        grant that :attr:`Credential.is_reconnect_required` (chosen as it is, it
        would sign in with a dead grant; connecting the account again renews it),
        then the capability's admission (``OAuthConnectIntent.credential_blockers``,
        in one pass): the connect picker shows it beside each account the user could
        choose (``ConnectWithAccount``), so an account that cannot be chosen is
        listed as refused rather than refused only once picked. A row without a
        capability admits any other credential.
        """

        admitted = (
            cast("list[str | None]", self.capability_impl.credential_blockers(credentials))
            if self.has_capability else [None] * len(credentials)
        )
        bound = self.bound_identity()
        return [
            self._binding_refusal(credential.external_account, bound)
            or (_CREDENTIAL_RECONNECT_MESSAGE if credential.is_reconnect_required else None)
            or reason
            for credential, reason in zip(credentials, admitted, strict=True)
        ]

    def admit_credential(self, credential: Credential) -> None:
        """Refuse ``credential`` before it attaches to this capability, raising ``ValidationError`` on ``credential``.

        :meth:`attach_connection` asks the capability row on every attachment, so
        no path (connect, the console's credential patch, a reconnect) skips it.
        The implementation raises its admission answer, under a lock where its
        rule needs one (``IntegrationImpl.admit_credential``); the account binding is
        :meth:`attach_connection`'s own. A grant that :attr:`Credential.is_reconnect_required`
        is refused first, as the picker lists it (:meth:`credential_blockers`): new
        consent renews it before it attaches.
        """

        if credential.is_reconnect_required:
            raise ValidationError({"credential": _CREDENTIAL_RECONNECT_MESSAGE})
        if not self.has_capability:
            return
        self.capability_impl.admit_credential(credential)

    @transition(
        lifecycle,
        source=IntegrationLifecycle.CONNECTED,
        target=IntegrationLifecycle.PAUSED,
        on_success=_save_lifecycle,
    )
    def pause(self) -> None:
        """Pause this connected integration without changing its runtime health."""

    @transition(
        lifecycle,
        source=[IntegrationLifecycle.CONNECTED, IntegrationLifecycle.PAUSED],
        target=IntegrationLifecycle.DISCONNECTED,
        on_success=_save_lifecycle,
    )
    def disconnect(self) -> None:
        """Disconnect this integration without changing its runtime health."""

        self.discovery_retry_at = None
        self.transition_fields = {"discovery_retry_at"}

    def set_lifecycle(self, lifecycle: IntegrationLifecycle | str) -> None:
        """Move to one declared lifecycle state using this model's transition methods."""

        target = IntegrationLifecycle.from_value(lifecycle)
        if str(self.lifecycle) == target.value:
            return
        if target == IntegrationLifecycle.CONNECTED:
            self.connect()
        elif target == IntegrationLifecycle.PAUSED:
            self.pause()
        elif target == IntegrationLifecycle.DISCONNECTED:
            self.disconnect()
        else:
            self.lifecycle_transitions.not_allowed(self.lifecycle, target)

    @property
    def requires_connection_discovery(self) -> bool:
        """Credential-only capabilities settle attachment without a worker."""

        return False

    @property
    def discovery_pending(self) -> bool:
        """Whether this connection generation is awaiting discovery or a retry."""

        return self.discovery_retry_at is not None

    @property
    def derived_credential_id(self) -> int | None:
        """The credential this row attaches as material its discovery derived, or ``None``.

        Discovery attaches it beside the grant it derived from
        (``discovery_credential``). A row whose grant was deleted still attaches
        it: every attachment since discovery existed records its grant, so a
        discovered generation with no grant left holds derived material. A row
        attached before then holds its credential directly. The one rule for
        derived material: the credential manager's re-entry refusal and
        ``store_derived``'s overwrite read it on the rows a credential serves.
        """

        if self.credential_id is None or self.discovery_credential_id == self.credential_id:
            return None
        if self.discovery_credential_id is None and self.discovery_generation == 0:
            return None
        return self.credential_id

    @property
    def discovery_ready(self) -> bool:
        """One admission rule for sync, workflow dispatch and outbound delivery.

        Generation zero preserves established integrations until their next
        attachment or Resume. Every new generation needs successful discovery.
        """

        return not self.discovery_pending and (
            self.discovery_generation == 0 or self.discovery_completed_at is not None
        )

    discovery_readiness_fields: ClassVar[tuple[str, ...]] = (
        "discovery_retry_at", "discovery_generation", "discovery_completed_at", "lifecycle", "last_error",
    )
    """The columns :meth:`require_discovery_ready` reads, so a check loads only them."""

    def require_stored_discovery_ready(self) -> None:
        """Ask :meth:`require_discovery_ready` of this row as stored now, re-reading only the columns it uses.

        For a check just before a remote effect, under the lock that effect holds
        (a send, a workflow step's IO), so a secret re-entered while that work
        waited for its lock holds it back. The re-read updates this instance.
        """

        self.refresh_from_db(fields=self.discovery_readiness_fields)
        self.require_discovery_ready()

    def require_discovery_ready(self) -> None:
        """Stop work already admitted once :attr:`discovery_ready` no longer holds.

        A secret re-entered or a credential attached since a run was admitted
        leaves discovery pending, so what the run read is on facts discovery has
        not confirmed. A pending discovery refuses transiently: the next run
        waits for it. So does a disconnected integration's: its discovery runs
        when it is connected again (``connect`` awaits it), which is not a
        failure. A discovery that finished without success refuses
        permanently with its own operator message (``last_error``), since only
        an operator clears it. Every stream commit resting on remote facts asks
        it under the stream lock (:meth:`SyncStreamManager.lock_current`), the
        stream driver asks it on a freshly read row before each remote write and
        each reset, conflict resolution before it reads, and delivery before it
        sends. The row is read, never locked: a page holds its stream lock, and
        epoch changes lock the integration before the stream.
        """

        if self.discovery_ready:
            return
        if self.discovery_pending:
            raise IntegrationError(_DISCOVERY_REQUIRED_MESSAGE, transient=True)
        if self.lifecycle == IntegrationLifecycle.DISCONNECTED:
            raise IntegrationError(_DISCOVERY_ON_RECONNECT_MESSAGE, transient=True)
        raise IntegrationError(self.last_error or _DISCOVERY_FAILED_MESSAGE)

    def prepare_connection_discovery(self) -> None:
        """Database-only preparation; concrete capabilities may suspend their work."""

    def connection_discovery_finished(self, *, succeeded: bool) -> None:
        """Database-only completion; concrete capabilities may arm their work."""

    def await_discovery(self) -> None:
        """Invalidate the previous result and dispatch one durable discovery attempt."""

        with system_context(reason="integrate.connection.await"), transaction.atomic():
            row = self.lock_capability()
            source_lost = (
                row.discovery_generation > 0 and row.discovery_credential_id is None and row.credential_id is not None
            )
            if row.discovery_credential_id is not None and row.credential_id != row.discovery_credential_id:
                derived_pk = row.credential_id
                credential = apps.get_model("integrate", "Credential").objects.get(pk=row.discovery_credential_id)
                fields = row._set_connection_fields(credential=credential, account=row.account)
                row.save(update_fields={*fields, "updated_at"})
                type(credential).objects.delete_unattached_derived(derived_pk)
            if row.discovery_credential_id is None and not source_lost:
                row.discovery_credential_id = row.credential_id
            row.discovery_generation += 1
            row.discovery_attempts = 0
            row.discovery_completed_at = None
            row.discovery_retry_at = timezone.now()
            row.prepare_connection_discovery()
            row.save(
                update_fields=[
                    "discovery_generation",
                    "discovery_attempts",
                    "discovery_completed_at",
                    "discovery_retry_at",
                    "discovery_credential",
                    "updated_at",
                ]
            )
            if source_lost:
                row.finish_discovery(
                    credential_pk=row.credential_id,
                    generation=row.discovery_generation,
                    error=IntegrationFailure("The source credential for connection discovery is no longer available."),
                )
            elif row.requires_connection_discovery and row.lifecycle == IntegrationLifecycle.DISCONNECTED:
                row.discovery_retry_at = None
                row.save(update_fields=["discovery_retry_at", "updated_at"])
            elif not row.requires_connection_discovery:
                row.finish_discovery(credential_pk=row.credential_id, generation=row.discovery_generation)
            elif row.credential_id is None:
                row.finish_discovery(
                    credential_pk=None,
                    generation=row.discovery_generation,
                    error=IntegrationFailure("No credential is attached."),
                )
            else:
                row.report_status(cast(IntegrationRuntimeStatus, IntegrationRuntimeStatus.PENDING))
                enqueue_task(
                    DISCOVERY_TASK,
                    kwargs={
                        "integration_pk": row.pk,
                        "credential_pk": row.credential_id,
                        "generation": row.discovery_generation,
                    },
                    expires=DISCOVERY_TASK_EXPIRES,
                    robust=True,
                )
        self.refresh_from_db()

    def retry_discovery(self) -> None:
        """Retry connection discovery, resetting the bounded attempt budget."""

        actor = instance_actor(self)
        with transaction.atomic():
            with system_context(reason="integrate.connection.retry"):
                row = self.lock_capability()
            if actor is not None:
                row.with_actor(actor)
            if not row.can_retry_discovery():
                raise ValidationError("This integration cannot retry discovery in its current state.")
            row.await_discovery()
        self.refresh_from_db()

    def discovery_is_pending(self, credential_pk: int | None, *, generation: int) -> bool:
        """Fence both credential replacement and rotation on the same credential row."""

        return (
            self.discovery_pending and self.credential_id == credential_pk and self.discovery_generation == generation
        )

    def defer_discovery(self, *, credential_pk: int, generation: int, retry_after: timedelta) -> bool:
        """Retain a provider deadline unless this generation exhausted its attempts."""

        with system_context(reason="integrate.connection.defer"), transaction.atomic():
            row = self.lock_capability()
            if not row.discovery_is_pending(credential_pk, generation=generation):
                return False
            if row.discovery_attempts >= DISCOVERY_ATTEMPT_LIMIT:
                row.finish_discovery(
                    credential_pk=credential_pk,
                    generation=generation,
                    error=IntegrationFailure(_DISCOVERY_RETRY_EXHAUSTED_MESSAGE),
                )
            else:
                assert row.discovery_retry_at is not None  # discovery_is_pending checked the persisted deadline.
                row.discovery_retry_at = max(row.discovery_retry_at, timezone.now() + retry_after)
                row.save(update_fields=["discovery_retry_at", "updated_at"])
        self.refresh_from_db()
        return True

    def apply_discovery(self, discovery: ConnectionDiscovery) -> None:
        """Apply a credential-only result; bridges add domain database work."""

        if discovery.data or discovery.credential is not None:
            raise IntegrationError("This integration does not accept external resource discovery.")

    def finish_discovery(
        self,
        *,
        credential_pk: int | None,
        generation: int,
        discovery: ConnectionDiscovery | None = None,
        error: IntegrationFailure | None = None,
    ) -> bool:
        """Apply remote results only after validating the task's original fence.

        The adapter receives the freshly locked integration. Derived material
        lands through the credential manager and ``attach_connection`` here,
        never in the adapter's network phase.
        """

        with system_context(reason="integrate.connection.finish"), transaction.atomic():
            row = self.lock_capability()
            if not row.discovery_is_pending(credential_pk, generation=generation):
                return False
            if error is None:
                result = discovery or ConnectionDiscovery()
                row.apply_discovery(result)
                if result.credential is not None:
                    if credential_pk is None:
                        raise IntegrationError("No credential is attached.")
                    source = apps.get_model("integrate", "Credential").objects.get(pk=credential_pk)
                    credential = type(source).objects.store_derived(source.user, result.credential)
                    row.attach_connection(
                        credential,
                        account=source.external_account,
                        connect_disconnected=False,
                        discovery_generation=generation,
                    )
            row.discovery_retry_at = None
            row.discovery_completed_at = timezone.now() if error is None else None
            row.save(update_fields=["discovery_retry_at", "discovery_completed_at", "updated_at"])
            status = IntegrationRuntimeStatus.ERROR if error else IntegrationRuntimeStatus.OK
            row.report_status(cast(IntegrationRuntimeStatus, status), error or "")
            row.connection_discovery_finished(succeeded=error is None)
            if error is None:
                transaction.on_commit(
                    lambda: discovery_finished.send(sender=type(row), instance=row),
                    robust=True,
                )
        self.refresh_from_db()
        return True

    def attach_credential(self, credential: Any | None, *, chooser: Any = None) -> None:
        """Route parent-addressed attachment through the concrete capability owner, judged for ``chooser`` if given."""

        with system_context(reason="integrate.integration.attach_credential"), transaction.atomic():
            self.concrete_capability().attach_connection(credential, chooser=chooser)
        self.refresh_from_db()

    def run_discovery(self, *, credential_pk: int | None, generation: int) -> dict[str, Any]:
        """Discover in autocommit under the sync lock, then apply under the row fence."""

        if connection.in_atomic_block:
            raise RuntimeError("Connection discovery requires autocommit.")
        target = self.concrete_capability()
        with target.sync_lock() as acquired:
            if not acquired:
                return {"ok": False, "reason": "locked"}
            with transaction.atomic():
                row = target.lock_capability()
                if not row.discovery_is_pending(credential_pk, generation=generation):
                    return {"ok": False, "reason": "stale-discovery"}
                assert row.discovery_retry_at is not None  # discovery_is_pending checked the persisted deadline.
                if row.discovery_retry_at > timezone.now():
                    return {"ok": False, "reason": "deferred"}
                if row.discovery_attempts >= DISCOVERY_ATTEMPT_LIMIT:
                    row.finish_discovery(
                        credential_pk=credential_pk,
                        generation=generation,
                        error=IntegrationFailure(_DISCOVERY_RETRY_EXHAUSTED_MESSAGE),
                    )
                    return {"ok": False, "reason": "attempt-limit"}
                row.discovery_attempts += 1
                row.save(update_fields=["discovery_attempts", "updated_at"])
            target = row
            try:
                credential = row.credential
                if credential_pk is None or credential is None:
                    raise IntegrationError("No credential is attached.")
                discovery = target.discover_connection(credential)
                if not isinstance(discovery, ConnectionDiscovery):
                    raise IntegrationError("The adapter returned an invalid connection discovery result.")
                applied = target.finish_discovery(
                    credential_pk=credential_pk,
                    generation=generation,
                    discovery=discovery,
                )
                self.refresh_from_db()
                return {"ok": applied, "reason": "applied" if applied else "stale-discovery"}
            except Exception as error:  # noqa: BLE001 — provider diagnostics never become public telemetry.
                if not isinstance(error, IntegrationError):
                    logger.exception("Connection discovery failed for integration %s.", target.pk)
                if is_transient_failure(error) and credential_pk is not None:
                    target.defer_discovery(
                        credential_pk=credential_pk,
                        generation=generation,
                        retry_after=transient_retry_delay(error, target.discovery_attempts, cap=timedelta(hours=1)),
                    )
                    self.refresh_from_db()
                    return {"ok": False, "reason": "deferred" if target.discovery_pending else "attempt-limit"}
                target.finish_discovery(
                    credential_pk=credential_pk,
                    generation=generation,
                    error=safe_integration_failure(error),
                )
                self.refresh_from_db()
                return {"ok": False, "reason": "discovery-failed"}

    def discover_connection(self, credential: Credential) -> ConnectionDiscovery:
        """Credential-only discovery is synchronous and has no external resource."""

        return ConnectionDiscovery()

    def report_status(self, status: IntegrationRuntimeStatus | str, error: str | IntegrationFailure = "") -> None:
        """Record implementation status telemetry and persist this integration.

        ``status`` is a runtime status, resolved by member name (``ERROR`` — the
        shape GraphQL serializes) or stored value (``error``); anything else
        fails at the vocabulary that could not read it. Only the runtime axis is
        written — ``lifecycle`` is the operator's to declare, and a status report
        is not the operator. ``last_used_status`` keeps what was reported
        verbatim.
        """

        raw_status = str(status).strip()
        normalized = IntegrationRuntimeStatus.from_value(status)
        reported_at = timezone.now()
        self.runtime_status = normalized
        usage_fields: list[str] = []
        if normalized != IntegrationRuntimeStatus.PENDING:
            self.last_used_at = reported_at
            self.last_used_status = raw_status or normalized.value
            usage_fields = ["last_used_at", "last_used_status"]
        self.last_error = (
            error.message if isinstance(error, IntegrationFailure) else (_INTEGRATION_FAILURE_MESSAGE if error else "")
        )
        self.last_error_at = reported_at if error else None

        if self.pk is None:
            return

        with system_context(reason="integrate.integration.status"), transaction.atomic():
            self.save(
                update_fields=[
                    "last_error",
                    "last_error_at",
                    *usage_fields,
                    "runtime_status",
                    "updated_at",
                ],
            )


def merge_json_state(
    instance: Integration,
    field_name: str,
    values: Mapping[str, Any],
    *,
    path: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Merge keys at a JSON path under the row lock, preserving sibling owners.

    Each supplied value replaces its key; omitted keys survive. This is shared by
    subscription state and cursor slices. Full opaque cursor replacement belongs
    to SyncStreamManager.advance. The instance receives the committed document.
    """

    if not isinstance(instance._meta.get_field(field_name), models.JSONField):
        raise TypeError("JSON state merge requires a JSONField.")
    with system_context(reason="integrate.json_state.merge"), transaction.atomic():
        row = instance.lock_capability()
        value = getattr(row, field_name)
        document = deepcopy(value) if isinstance(value, dict) else {}
        node = document
        for key in path:
            if not isinstance(node.get(key), dict):
                node[key] = {}
            node = node[key]
        node.update(deepcopy(values))
        setattr(row, field_name, document)
        row.save(update_fields=[field_name, "updated_at"])
    setattr(instance, field_name, document)
    return document


class IntegrationCreateMode(StrEnum):
    """How the console starts creation of a concrete integration."""

    FORM = "form"
    CONNECT = "connect"


class Bridge(Composable, metaclass=RebacModelBase, demands="integrate.Integration"):
    """Abstract base for child models that synchronize or subscribe to vendor data.

    Pure bridge state and behavior. A materialized bridge extends
    ``integrate.Integration`` so common identity, credential, status, and audit
    fields stay on the integration parent row while bridge-specific settings stay
    on the child.
    """


    if TYPE_CHECKING:
        @property
        def capability_impl(self) -> BridgeImpl:
            """The integration parent's read-only selected bridge implementation."""
            ...

    class SyncStage(models.TextChoices):
        """Generic lifecycle stage for bridge sync jobs."""

        IDLE = "idle", "Idle"
        QUEUED = "queued", "Queued"
        DISCOVERING = "discovering", "Discovering"
        SYNCING = "syncing", "Syncing"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"

    class SyncStatus(models.TextChoices):
        """Read-time status across batches and the current stream epochs."""

        DISCONNECTED = "disconnected", "Disconnected"
        PAUSED = "paused", "Paused"
        QUEUED = "queued", "Sync queued"
        RUN_ACTIVE = "run_active", "Sync run active"
        SYNCING = "syncing", "Syncing"
        IMPORTING = "importing", "Initial import in progress"
        SYNCING_CHANGES = "syncing_changes", "Syncing changes"
        FAILED = "failed", "Sync failed"
        WAITING_TO_RESUME_IMPORT = "waiting_to_resume_import", "Initial import waiting to resume"
        WAITING_TO_RESUME = "waiting_to_resume", "Waiting to resume"
        IMPORT_INCOMPLETE = "import_incomplete", "Initial import incomplete"
        SYNC_INCOMPLETE = "sync_incomplete", "Sync incomplete"
        CAUGHT_UP = "caught_up", "Caught up"
        COMPLETE_WITH_ISSUES = "complete_with_issues", "Completed with issues"
        COMPLETE = "complete", "Last sync complete"
        NOT_STARTED = "not_started", "Sync not started"

    class LiveState(models.TextChoices):
        """Desired live-ingest state persisted in ``subscription_state["desired"]``.

        The base owns this vocabulary: bridge start/stop methods write it, and a
        live implementation's session loop and reconciler read it. Stopping is
        cooperative - a running session notices ``STOPPED`` and exits.
        """

        LIVE = "live", "Live"
        STOPPED = "stopped", "Stopped"

    live_impl_field: ClassVar[str | None] = None
    """Name the ImplClassField that may select a long-lived session implementation.

    Periodic-only bridges leave this unset. Their periodic sync remains in the due
    scheduler, but the live-session reconciler does not inspect or dispatch them.
    """

    config = models.JSONField(default=dict, blank=True)
    """Bridge-scoped settings interpreted by the selected backend."""
    poll_interval = models.PositiveIntegerField(default=300)
    subscription_state = models.JSONField(default=dict, blank=True)
    """Live-session state and the connection facts a capability learned at discovery (an account or workspace id)."""
    live_retry_at = models.DateTimeField(null=True, blank=True)
    """Earliest time the reconciler may restart a transiently failed live session.

    NULL means no deferral. :meth:`record_live_session_failure` sets it; pairing
    (:meth:`clear_sync_error`), the generic repair verbs and an explicit start
    (:meth:`end_live_retry`) end the streak. An operator's start is never
    deferred by it."""
    live_retry_attempts = models.PositiveIntegerField(default=0)
    """Transient live-session failures since the streak began; sets the backoff."""
    last_sync_started_at = models.DateTimeField(null=True, blank=True)
    last_sync_completed_at = models.DateTimeField(null=True, blank=True)
    last_sync_items = models.PositiveIntegerField(default=0)
    sync_stage = StateField(choices_enum=SyncStage, max_length=32, default=SyncStage.IDLE, db_index=True)
    sync_error = DiagnosticTextField(blank=True, default="")
    sync_run_id = models.PositiveBigIntegerField(null=True, blank=True, editable=False)
    """Opaque execution-owner run identity, retained after terminal settlement."""
    sync_progress = models.JSONField(default=dict, blank=True)
    last_sync_summary = models.JSONField(default=dict, blank=True)
    next_sync_at = models.DateTimeField(null=True, blank=True, db_index=True)
    """Next poll or unfinished sync continuation. Paused requests claim no interval."""

    class Meta:
        """Django model options for abstract bridge inheritance."""

        abstract = True

    def source_url(self, link: Any) -> str | None:
        """Delegate a retained remote identity URL to the selected connector."""

        return self.capability_impl.source_url(link)

    def source_label(self, link: Any) -> str:
        """Delegate the remote label to the selected connector."""

        return self.capability_impl.source_label(link)

    @property
    def _open_sync_epochs(self) -> list[SyncStream]:
        """Read current, open epochs through the integration's stream relation."""
        streams = getattr(self, "open_sync_streams", None)
        return streams if streams is not None else list(self.sync_streams.open_epochs())

    @property
    def open_failure_count(self) -> int:
        """Unresolved failures of current epochs, independent of the last run's completion."""
        return sum(len(stream.sync_failures(open_only=True)) for stream in self._open_sync_epochs)

    @property
    def _counted_sync_epochs(self) -> Iterable[SyncStream]:
        """Open replica epochs annotated with retained identity counts."""
        streams = getattr(self, "counted_sync_streams", None)
        return streams if streams is not None else self.sync_streams.open_epochs().with_record_link_counts()

    @property
    def sync_observed_count(self) -> int | None:
        """Count retained replica observations, including unresolved records."""
        counts = [stream.observed_record_count for stream in self._counted_sync_epochs]
        return sum(counts) if counts else None

    @property
    def sync_record_count(self) -> int | None:
        """Count current replica link identities, once each across batches and retries."""
        counts = [stream.current_record_count for stream in self._counted_sync_epochs]
        return sum(counts) if counts else None

    @property
    def sync_status(self) -> SyncStatus:
        """Combine connection intent and stream completion with effective worker state."""
        status = self.SyncStatus
        if self.lifecycle == IntegrationLifecycle.DISCONNECTED:
            return status.DISCONNECTED
        stage = self.effective_sync_stage
        if stage == self.SyncStage.QUEUED:
            return status.QUEUED
        running = stage in self.LIVE_SYNC_STAGES
        if not running and self.lifecycle == IntegrationLifecycle.PAUSED:
            return status.PAUSED
        if stage == self.SyncStage.FAILED:
            return status.FAILED
        if self.sync_is_dispatched:
            return status.RUN_ACTIVE

        streams = self._open_sync_epochs
        needs_baseline = any(stream.phase == StreamPhase.BASELINE or stream.resync_required for stream in streams)
        if running:
            if needs_baseline:
                return status.IMPORTING
            return status.SYNCING_CHANGES if streams else status.SYNCING

        if needs_baseline or self.sync_budget_exhausted:
            if self.next_sync_at is not None:
                return status.WAITING_TO_RESUME_IMPORT if needs_baseline else status.WAITING_TO_RESUME
            return status.IMPORT_INCOMPLETE if needs_baseline else status.SYNC_INCOMPLETE
        if stage == self.SyncStage.COMPLETED:
            if self.open_failure_count:
                return status.COMPLETE_WITH_ISSUES
            return status.CAUGHT_UP if streams else status.COMPLETE
        return status.NOT_STARTED

    @property
    def sync_budget_exhausted(self) -> bool:
        """Whether the retained attempt stopped early at its time budget or a worker drain, its work unfinished."""
        details = self._sync_activity.get("details")
        return isinstance(details, Mapping) and details.get("budget_exhausted") is True

    def _sync_checkpoint(self) -> str | None:
        """Fingerprint durable positions at a budget stop, even when discovery opened no streams.

        A page can repeat a count or touch last_advanced_at without moving the cursor.
        A bridge that enforces progress itself can return None.
        """

        positions = self.sync_streams.model.objects.current_for_bridge(self).values_list(
            "pk", "phase", "state", "cursor", "reconcile_state"
        )
        return canonical_json_sha256(chunks=(canonical_json(position) for position in positions.iterator()))

    @property
    def _sync_activity(self) -> Mapping[str, Any]:
        """The latest report if it belongs to the attempt whose marker is retained."""
        progress = self.sync_progress if isinstance(self.sync_progress, Mapping) else {}
        if progress.get("activity_started_at", progress.get("started_at")) != progress.get("started_at"):
            return {}
        return progress

    @property
    def sync_activity(self) -> str | None:
        """Operator-facing activity while work is active; settled reports remain in diagnostics."""
        if (
            self.lifecycle == IntegrationLifecycle.DISCONNECTED
            or self.effective_sync_stage not in self.LIVE_SYNC_STAGES
        ):
            return None
        message = self._sync_activity.get("message")
        return message if isinstance(message, str) and message else None

    @property
    def scheduled_sync_at(self) -> datetime | None:
        """When an idle connected bridge will next be polled."""
        if self.lifecycle == IntegrationLifecycle.CONNECTED and self.effective_sync_stage not in (
            self.SyncStage.QUEUED, *self.LIVE_SYNC_STAGES,
        ):
            return self.next_sync_at
        return None

    @classmethod
    def live_implementation_field(cls) -> ImplClassField | None:
        """Return this bridge's explicitly declared live implementation field."""

        field_name = cls.live_impl_field
        if field_name is None:
            return None
        field = cls._meta.get_field(field_name)
        if not isinstance(field, ImplClassField):
            raise ImproperlyConfigured(
                f"{cls._meta.label}.{field_name} must be an ImplClassField to select live implementations."
            )
        return field

    @classmethod
    def live_implementation_keys(cls) -> tuple[str, ...]:
        """Return the registered implementation keys that can host a live session."""

        return tuple(cls.live_implementations())

    @classmethod
    def live_implementations(cls) -> dict[str, type[LiveBridgeImpl]]:
        """Resolve live backends for session scheduling and queue checks without reading rows."""
        field = cls.live_implementation_field()
        if field is None:
            return {}
        implementations = {}
        for key in field.registered_keys():
            try:
                impl_class = field.resolve_class(key)
            except AttributeError, ImportError, ImproperlyConfigured:
                logger.exception("Skipping unresolvable %s live implementation key %r.", cls._meta.label_lower, key)
                continue
            if issubclass(impl_class, LiveBridgeImpl):
                implementations[key] = impl_class
        return implementations

    def reconcile_live_session(self, *, cross_process: bool) -> str | None:
        """Dispatch a missing session; return its queue when the queue looks starved.

        ``None`` means nothing was dispatched: the selected backend has no live
        session, or a worker already holds or hosts it. The live desire is
        written only when it disagrees, because ``start_live`` publishes without
        a dirty check. ``""`` means dispatched with no starvation signal; a queue
        name means the row already shows an active stage with no running session.
        """

        impl = self.live_impl
        if not isinstance(impl, LiveBridgeImpl):
            return None
        if cross_process and (self.sync_is_locked() or self.session_is_hosted()):
            return None
        if self.subscription_state.get("desired") != self.LiveState.LIVE:
            self.start_live()
        else:
            impl.start_live()
        return impl.session_queue if cross_process and self.sync_stage in self.LIVE_SYNC_STAGES else ""

    @property
    def live_impl(self) -> IntegrationImpl:
        """Return this bridge's selected runtime implementation."""

        field = type(self).live_implementation_field()
        if field is None:
            raise TypeError(f"{self._meta.label} is a periodic-only bridge.")
        impl_class = cast(type[IntegrationImpl], field.resolve_for(self))
        return impl_class(self)

    @property
    def is_syncing(self) -> bool:
        """Return whether a worker currently holds this bridge's live sync lock."""

        return self.sync_is_locked()

    _sync_locks = ReaderBatch("prepare_sync_locks")
    _sync_lock_answers = ReaderMemo("_integration_sync_locks")

    @classmethod
    def prepare_sync_locks(cls, bridges: list[Any], actor: Any) -> None:
        """Snapshot the listed bridges' sync locks once for this reader."""
        keys = {bridge.pk: bridge.sync_lock_key() for bridge in bridges}
        held = task_locks_held(keys.values())
        for bridge in bridges:
            cls._sync_lock_answers.remember(bridge, "held", actor, keys[bridge.pk] in held)

    @staticmethod
    def sync_locks_prefetch(actor: Any) -> models.Prefetch:
        """Use the shared integration queryset to carry the batch reader."""
        return models.Prefetch(
            "_sync_locks", queryset=require_rebac_queryset(apps.get_model("integrate", "Integration"), actor=actor),
            to_attr="_read_sync_locks",
        )

    def is_syncing_for(self, actor: Any) -> bool:
        """Return the reader's page snapshot, or probe this bridge on a standalone read."""
        answer = self._sync_lock_answers.get(self, "held", actor)
        return self.is_syncing if answer is None else answer

    def live_account_lock_key(self, impl_key: str, external_id: str) -> LockKey:
        """Return the cross-worker lock for one backend-normalized account id."""

        if not external_id:
            raise ValueError("A live bridge account id is required.")
        return LockKey(f"{impl_key}-account", (external_id,))

    def live_account_lock(self, impl_key: str, external_id: str) -> Any:
        """Try to hold the account-scoped ownership lock."""

        return task_lock(self.live_account_lock_key(impl_key, external_id))

    def live_account_owners(
        self,
        impl_key: str,
        external_id: str,
        *,
        identity_key: str,
        queryset: Any | None = None,
    ) -> Any:
        """Return other rows that retain the same durable live-account claim."""

        scope = queryset if queryset is not None else type(self).objects.all()
        return scope.live_account_owners(
            self,
            impl_key,
            external_id,
            identity_key=identity_key,
        )

    def claim_live_account(self, impl_key: str, external_id: str, *, identity_key: str) -> bool:
        """Persist this row's account claim when no live sibling owns it."""

        if not external_id:
            raise ValueError("A live bridge account id is required.")
        model = type(self)
        with system_context(reason="integrate.live.account.claim"), transaction.atomic():
            row = model.objects.sudo(reason="integrate.live.account.claim.row").lock_if_supported().get(pk=self.pk)
            owners = row.live_account_owners(
                impl_key,
                external_id,
                identity_key=identity_key,
                queryset=model.objects.sudo(reason="integrate.live.account.claim.owner"),
            )
            if owners.exists():
                return False
            state = dict(row.subscription_state)
            state[identity_key] = external_id
            row.subscription_state = state
            row.save(update_fields=["subscription_state", "updated_at"])
        self.refresh_from_db()
        return True

    def update_live_state(
        self,
        *,
        identity_key: str,
        drop_identity: bool = False,
        drop_pairing_report: bool = False,
        desired: LiveState | str | None = None,
    ) -> None:
        """Apply durable live-session state changes and save only changed fields."""

        fields: list[str] = []
        state = dict(self.subscription_state)
        if drop_identity:
            state.pop(identity_key, None)
        if desired is not None:
            state["desired"] = str(desired)
        if state != self.subscription_state:
            self.subscription_state = state
            fields.append("subscription_state")
        if drop_pairing_report:
            progress = self._progress_without_pairing(self.sync_progress)
            if progress != self.sync_progress:
                self.sync_progress = progress
                fields.append("sync_progress")
        if fields:
            self.save(update_fields=[*fields, "updated_at"])

    def disconnect_live_account(self, *, identity_key: str, clear_identity: bool) -> None:
        """Disconnect under a row lock and optionally clear claim and pairing state."""

        model = type(self)
        with system_context(reason="integrate.live.account.disconnect"), transaction.atomic():
            row = model.objects.sudo(reason="integrate.live.account.disconnect.row").lock_if_supported().get(pk=self.pk)
            row.set_lifecycle(type(row).Lifecycle.DISCONNECTED)
            if clear_identity:
                row.update_live_state(identity_key=identity_key, drop_identity=True, drop_pairing_report=True)
        self.refresh_from_db()

    def release_live_account(self, *, identity_key: str, desired: LiveState | str) -> None:
        """Clear a void account claim without changing operator-owned lifecycle."""

        model = type(self)
        with system_context(reason="integrate.live.account.release"), transaction.atomic():
            row = model.objects.sudo(reason="integrate.live.account.release.row").lock_if_supported().get(pk=self.pk)
            row.update_live_state(identity_key=identity_key, drop_identity=True, desired=desired)
        self.refresh_from_db()

    def live_pairing(self, impl: Any, *, include_duplicate: bool = True) -> PairingProjection:
        """Project pairing from durable row facts; detail reads also resolve a duplicate account's row."""

        progress: Mapping[str, Any] = self.sync_progress if isinstance(self.sync_progress, Mapping) else {}
        details_value = progress.get("details")
        details: Mapping[str, Any] = details_value if isinstance(details_value, Mapping) else {}
        report_value = details.get("pairing")
        report: Mapping[str, Any] = report_value if isinstance(report_value, Mapping) else {}
        reported = PairingState.from_report(report.get("state"))
        raw_identity = self.subscription_state.get(impl.state_identity_key) or report.get("own_id") or ""
        own_id = impl.normalize_account_id(str(raw_identity))
        lifecycle = type(self).Lifecycle.from_value(self.lifecycle)
        if lifecycle is type(self).Lifecycle.PAUSED:
            state = PairingState.PAUSED
        elif lifecycle is type(self).Lifecycle.DISCONNECTED:
            state = PairingState.STOPPED
        elif reported in (PairingState.AWAITING_PASSWORD, PairingState.LOGGED_OUT, PairingState.DUPLICATE_ACCOUNT):
            state = reported
        elif own_id:
            state = PairingState.PAIRED
        elif self.subscription_state.get("desired") != self.LiveState.LIVE:
            state = PairingState.STOPPED
        elif reported is PairingState.AWAITING_SCAN:
            state = PairingState.AWAITING_SCAN
        else:
            state = PairingState.STARTING
        duplicate = None
        if include_duplicate and own_id and state is PairingState.DUPLICATE_ACCOUNT:
            duplicate = self.live_account_owners(
                impl.key,
                own_id,
                identity_key=impl.state_identity_key,
            ).first()
        return PairingProjection(
            state=state,
            qr=str(report.get("qr") or "") if state is PairingState.AWAITING_SCAN else "",
            message=str(report.get("message") or "") if state is PairingState.AWAITING_PASSWORD else "",
            can_skip=(
                bool(report.get("can_skip")) and bool(armed_material_key(self.subscription_state))
                if state is PairingState.AWAITING_PASSWORD
                else False
            ),
            own_id=own_id,
            account_label=impl.account_label(own_id) if own_id else "",
            duplicate_channel_id="" if duplicate is None else str(duplicate.sqid),
            duplicate_channel_name="" if duplicate is None else str(duplicate.display_name),
        )

    # Direct syncs hold their advisory lock; dispatched syncs retain a run pointer
    # until their execution owner durably reports the terminal outcome.
    LIVE_SYNC_STAGES: ClassVar[tuple[SyncStage, ...]] = (
        SyncStage.DISCOVERING,
        SyncStage.SYNCING,
    )

    @property
    def effective_sync_stage(self) -> SyncStage:
        """Reconcile direct workers against their lock; dispatched runs settle durably.

        Queued work has not acquired a lock yet. A retained dispatch is owned by
        its execution engine until terminal delivery. Process-local locks cannot
        prove another worker's liveness, so that backend trusts the stored stage.
        """

        stage = self.SyncStage(self.sync_stage)
        if (
            stage in self.LIVE_SYNC_STAGES
            and not self.sync_is_dispatched
            and task_locks_are_cross_process()
            and not self.is_syncing
        ):
            return self.SyncStage.FAILED
        return stage

    @property
    def sync_is_dispatched(self) -> bool:
        """Whether a retained run owns terminal reporting for this bridge."""

        return self.sync_run_id is not None and self.sync_stage in (self.SyncStage.QUEUED, *self.LIVE_SYNC_STAGES)

    def claim_dispatch(self, run_id: int, *, now: datetime | None = None) -> bool:
        """Claim a run only while the caller's observed execution owner is current.

        Admission owns run eligibility. This compare-and-set may replace a
        terminal run awaiting delivery, but never a concurrently claimed run.
        Repeating a busy claim leaves its start time and telemetry intact. A
        settled run may reclaim the bridge when its execution owner retries it.
        """

        if type(run_id) is not int or run_id <= 0:
            raise ValueError("A positive run identity is required.")
        expected_run_id = self.sync_run_id
        with system_context(reason="integrate.bridge.claim_dispatch"), transaction.atomic():
            row = self.lock_capability()
            if not row.discovery_ready:
                return False
            if row.sync_run_id != expected_run_id or (row.sync_run_id == run_id and row.sync_is_dispatched):
                return False
            row.sync_run_id = run_id
            row.next_sync_at = None
            row.mark_sync_started(now=now or timezone.now())
            row.save(update_fields=["sync_run_id", "next_sync_at", "updated_at"])
        self.refresh_from_db()
        return True

    def settle_dispatch(
        self,
        run_id: int,
        *,
        result: int = 0,
        error: Exception | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Settle the expected busy dispatch once, retaining its inspection ID."""

        with system_context(reason="integrate.bridge.settle_dispatch"), transaction.atomic():
            row = self.lock_capability()
            if row.sync_run_id != run_id or not row.sync_is_dispatched:
                return False
            at = now or timezone.now()
            if error is None:
                row.record_sync(result, now=at)
            else:
                row.record_sync_error(error, now=at)
        self.refresh_from_db()
        return True

    LIVE_RETRY_BACKOFF_CAP: ClassVar[timedelta] = timedelta(hours=1)
    """Longest wait between automatic restarts of a transiently failing live session."""

    def record_live_session_failure(self, error: Exception, *, now: datetime) -> None:
        """Record a failed live session: latch a broken handshake, defer a transient one.

        The one policy owner for every live-session failure, raised or reported.
        A non-transient outcome is a known-broken handshake:
        :meth:`record_sync_error` latches ``runtime_status`` and the reconciler
        waits for the operator's repair verb. A transient failure
        (:func:`~angee.integrate.errors.is_transient_failure`) — a dropped
        connection, a DNS or resource error, a crashed session process — is not
        evidence the account needs repair: runtime health is left as it is, the
        failure is shown on the sync axis without the dead session's pairing
        report, and :attr:`live_retry_at` defers the reconciler's restart by a
        doubling backoff that an error's ``retry_after`` can only lengthen.

        The caller holds the bridge lock after the session ended. A terminal
        outcome or an operator stop that landed first is left intact.
        """

        if not is_transient_failure(error):
            self.record_sync_error(error, now=now)
            return
        with system_context(reason="integrate.live.retry"), transaction.atomic():
            row = self.lock_capability()
            if (
                row.lifecycle != row.Lifecycle.CONNECTED
                or row.runtime_status != IntegrationRuntimeStatus.OK
                or row.subscription_state.get("desired") != row.LiveState.LIVE
            ):
                return
            row.live_retry_attempts += 1
            delay = transient_retry_delay(error, row.live_retry_attempts, cap=self.LIVE_RETRY_BACKOFF_CAP)
            row.live_retry_at = now + delay
            row._mark_sync_failed(error)
            row.sync_progress = row._progress_without_pairing(row.sync_progress)
            row.save(
                update_fields=[
                    "live_retry_at",
                    "live_retry_attempts",
                    "sync_error",
                    "sync_progress",
                    "sync_stage",
                    "updated_at",
                ],
            )
        logger.warning(
            "Live session for %s %s failed transiently (attempt %s); the reconciler retries after %s.",
            self._meta.label_lower,
            self.pk,
            row.live_retry_attempts,
            delay,
        )

    def end_live_retry(self) -> None:
        """End a transient-failure streak because the operator asked for the session now."""

        if self.live_retry_at is None and not self.live_retry_attempts:
            return
        with system_context(reason="integrate.live.retry.end"), transaction.atomic():
            row = self.lock_capability()
            fields = row._reset_live_retry()
            if fields:
                row.save(update_fields=[*fields, "updated_at"])
        self.live_retry_at = None
        self.live_retry_attempts = 0

    def _reset_live_retry(self) -> list[str]:
        """Clear the retry deferral in memory; return the fields that changed."""

        fields = []
        if self.live_retry_at is not None:
            self.live_retry_at = None
            fields.append("live_retry_at")
        if self.live_retry_attempts:
            self.live_retry_attempts = 0
            fields.append("live_retry_attempts")
        return fields

    def _set_connection_fields(self, *, credential: Any = _UNSET, account: Any = _UNSET) -> set[str]:
        """The generic repair verbs reset health, so they also end a retry streak."""

        fields = super()._set_connection_fields(credential=credential, account=account)
        return {*fields, *self._reset_live_retry()}

    def _mark_sync_failed(self, error: Exception) -> IntegrationFailure:
        """Set the failed stage and the operator-safe message on this row, unsaved."""

        failure = safe_integration_failure(error)
        self.sync_stage = self.SyncStage.FAILED
        self.sync_error = failure.message
        self.sync_progress = self._sync_marker(error=failure.message)
        self.sync_progress.pop("continuation", None)
        return failure

    @staticmethod
    def _progress_without_pairing(progress: Any) -> dict[str, Any]:
        """Return ``sync_progress`` without a live session's pairing report."""

        progress = dict(progress) if isinstance(progress, Mapping) else {}
        details = progress.get("details")
        if isinstance(details, Mapping) and "pairing" in details:
            progress["details"] = {key: value for key, value in details.items() if key != "pairing"}
        return progress

    _SYNC_OUTCOME_KEYS = ("error", "items", "completed_at", "interrupted_at")
    """Marker keys that describe one run's outcome; a new marker starts without them."""

    def report_progress(
        self,
        stage: str,
        *,
        message: str = "",
        details: Mapping[str, Any] | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        """Merge telemetry under a row lock; supplied details replace prior details.

        ``stage`` is a :class:`SyncStage` value that moves :attr:`sync_stage`; a
        progress report preserves a queued stage until work starts. Dispatch
        identity belongs to :attr:`sync_run_id`, independently of this payload.
        """

        sync_stage = self.SyncStage(str(stage))
        with transaction.atomic():
            row = type(self).objects.sudo(reason="integrate.bridge.progress").lock_if_supported().get(pk=self.pk)
            existing = row.sync_progress if isinstance(row.sync_progress, Mapping) else {}
            # ``sync_stage`` owns the stage; drop the copy rows written before kept here.
            payload = {key: value for key, value in existing.items() if key != "stage"}
            queue_pending = str(row.sync_stage) == str(row.SyncStage.QUEUED)
            if message:
                payload["message"] = message
            elif "message" in payload:
                payload.pop("message")
            if details is not None:
                payload["details"] = dict(details)
            payload.update(extra)
            payload["activity_started_at"] = payload.get("started_at")

            row.sync_progress = payload
            update_fields = ["sync_progress", "updated_at"]
            if not queue_pending:
                row.sync_stage = sync_stage
                update_fields.append("sync_stage")
            row.save(update_fields=update_fields)
        self.sync_progress = payload
        self.sync_stage = row.sync_stage
        return payload

    def _sync_marker(self, **values: Any) -> dict[str, Any]:
        """Return ``sync_progress`` with this run's marker keys set, others kept.

        ``sync_progress`` has disjoint owners: the scheduler writes the lifecycle
        marker (``queued_at``/``started_at`` and the run's outcome),
        while :meth:`report_progress` writes ``details`` — a live session's pairing
        report lives there, and it is the QR the operator is currently looking
        at. Replacing the whole dict drops it, so a marker merges the way
        :meth:`report_progress` already does and
        sets only the keys it owns. A previous run's outcome is the marker's own
        to drop: a failed run's ``error`` must not ride into the next run's
        ``completed`` marker. The stage is :attr:`sync_stage` alone; a marker
        drops the ``stage`` copy rows written before still carry.
        """

        existing = self.sync_progress if isinstance(self.sync_progress, Mapping) else {}
        kept = {key: value for key, value in existing.items() if key not in (*self._SYNC_OUTCOME_KEYS, "stage")}
        return {**kept, **values}

    def mark_sync_started(self, *, now: datetime) -> bool:
        """Admit one attempt under the connection gate, preserving repeated starts.

        A task queued before its credential became inactive is refused here.
        """

        fields = ["last_sync_started_at", "sync_error", "sync_progress", "sync_stage"]
        with system_context(reason="integrate.bridge.start"), transaction.atomic():
            row = self.lock_capability()
            if not row.discovery_ready:
                return False
            if row.credential_inactive:
                raise IntegrationError(_RECONNECT_REQUIRED_MESSAGE)
            if row.sync_stage == row.SyncStage.SYNCING and row.last_sync_started_at == now:
                return True
            row.last_sync_started_at = now
            row.sync_stage = row.SyncStage.SYNCING
            row.sync_error = ""
            row.sync_progress = row._sync_marker(started_at=now.isoformat(), activity_started_at=None)
            row.save(update_fields=[*fields, "updated_at"])
        self.refresh_from_db(fields=fields)
        return True

    def claim_sync(self, *, now: datetime) -> bool:
        """Claim the next interval only after the connection is ready for work."""

        with system_context(reason="integrate.bridge.claim"), transaction.atomic():
            row = self.lock_capability()
            if not row.discovery_ready:
                return False
            row.next_sync_at = row._next_sync_at(now=now)
            row.save(update_fields=["next_sync_at", "updated_at"])
        self.next_sync_at = row.next_sync_at
        return True

    def request_sync(self, *, now: datetime | None = None, persist: bool = True) -> bool:
        """Send one admitted sync task; return false when an execution already owns this sync.

        ``persist=False`` sends the token a caller already admitted through
        :meth:`admit_due_sync` under its own row lock (the due scheduler).
        """

        if self.pk is None:
            raise ValueError("Cannot queue an unsaved bridge.")
        timestamp = now or timezone.now()
        if persist and not self.mark_sync_queued(now=timestamp):
            return False
        enqueue_task(
            SYNC_BRIDGE_TASK,
            kwargs={
                "model_label": self._meta.label_lower,
                "pk": self.pk,
                "timestamp": timestamp.isoformat(),
            },
        )
        return True

    def mark_sync_queued(self, *, now: datetime) -> bool:
        """Admit a queued task unless a live worker or retained run owns this sync."""

        with system_context(reason="integrate.bridge.queue"), transaction.atomic():
            row = self.lock_capability()
            admitted = row._queue_sync(now=now) is not None
        self.sync_stage, self.sync_error, self.sync_progress = row.sync_stage, row.sync_error, row.sync_progress
        self.sync_run_id = row.sync_run_id
        return admitted

    def _queue_sync(self, *, now: datetime, scheduled: bool = False) -> datetime | None:
        """Return the occurrence to publish from this locked row, or None if owned or waiting for consent.

        A sync needs the attached grant: while it is :attr:`credential_inactive`, a
        requested sync is refused and a scheduled one is not admitted
        (:meth:`_await_consent`). New consent reactivates the credential
        (:meth:`CredentialManager.upsert_for_user`) and the next interval syncs again.
        """

        if not self.discovery_ready:
            raise IntegrationError(_DISCOVERY_REQUIRED_MESSAGE)
        if self.credential_inactive:
            if not scheduled:
                raise IntegrationError(_RECONNECT_REQUIRED_MESSAGE)
            self._await_consent(now=now)
            return None
        resend = scheduled and self.sync_stage == self.SyncStage.QUEUED
        interrupted = scheduled and self.sync_stage == self.SyncStage.SYNCING
        continuing = scheduled and self.sync_stage == self.SyncStage.COMPLETED and "continuation" in self.sync_progress
        if scheduled and self.lifecycle == IntegrationLifecycle.PAUSED:
            if not (continuing or interrupted or resend) or self.sync_progress.get("requested") is not True:
                return None
        owned = self.sync_is_dispatched or self.is_syncing
        fields: list[str] = []
        if scheduled and not (resend or interrupted):
            if owned and continuing:
                # A tick can see the completion before the worker releases its lock.
                return None
            self.next_sync_at = self._next_sync_at(now=now)
            fields.append("next_sync_at")
        if owned:
            if fields:
                self.save(update_fields=[*fields, "updated_at"])
            return None

        if resend and (token := self.sync_queue_occurrence):
            # The original may still be waiting in the broker. Any copy can win.
            self.save(update_fields=["updated_at"])
            return datetime.fromisoformat(token)

        self.sync_stage = self.SyncStage.QUEUED
        self.sync_error = ""
        self.sync_run_id = None
        self.sync_progress = self._sync_marker(queued_at=now.isoformat())
        if not (continuing or interrupted or resend):
            self.sync_progress.pop("continuation", None)
            self.sync_progress["requested"] = not scheduled
        if interrupted:
            self.sync_progress["interrupted_at"] = now.isoformat()
        self.save(update_fields=[*fields, "sync_error", "sync_run_id", "sync_progress", "sync_stage", "updated_at"])
        return now

    def _await_consent(self, *, now: datetime) -> None:
        """Keep a scheduled sync off this locked row's inactive credential, quietly.

        Its interval advances without a run, a failure or a log line (a paused row
        keeps its unscheduled interval), and a queue claim no worker holds is
        settled, so stale-queue recovery does not keep selecting it.
        """

        fields: list[str] = []
        if self.lifecycle != IntegrationLifecycle.PAUSED:
            self.next_sync_at = self._next_sync_at(now=now)
            fields.append("next_sync_at")
        claimed = self.sync_stage in (self.SyncStage.QUEUED, self.SyncStage.SYNCING)
        if claimed and not (self.sync_is_dispatched or self.is_syncing):
            self.sync_stage = self.SyncStage.COMPLETED if self.last_sync_completed_at else self.SyncStage.IDLE
            self.sync_progress = {
                key: value for key, value in self._sync_marker().items()
                if key not in ("queued_at", "started_at", "requested", "continuation")
            }
            fields += ["sync_stage", "sync_progress"]
        if fields:
            self.save(update_fields=[*fields, "updated_at"])

    def admit_due_sync(self, *, now: datetime) -> datetime | None:
        """Admit from the scheduler's locked row, preserving the interval on recovery."""

        return self._queue_sync(now=now, scheduled=True)

    def reset_sync_queue(self, *, now: datetime) -> None:
        """Make a failed queue dispatch due again for the next scheduler pass."""

        # A paused request has no periodic poll. Leave its token for stale recovery.
        if self.lifecycle == IntegrationLifecycle.PAUSED:
            return
        self.next_sync_at = now
        self.sync_stage = self.SyncStage.IDLE
        self.sync_progress = {}
        with transaction.atomic():
            self.save(update_fields=["next_sync_at", "sync_progress", "sync_stage", "updated_at"])

    @property
    def sync_queue_occurrence(self) -> str | None:
        """Return the queued timestamp token; a dispatched run keeps it for replay."""

        if not isinstance(self.sync_progress, Mapping):
            return None
        token = self.sync_progress.get("queued_at")
        return token if isinstance(token, str) and token else None

    def sync_queue_token_matches(self, timestamp: datetime) -> bool:
        """Return whether a queued task payload still matches this bridge row."""

        return self.sync_stage == self.SyncStage.QUEUED and self.sync_queue_occurrence == timestamp.isoformat()

    def release_sync_queue(self, *, now: datetime) -> bool:
        """Release a queue claim this run declined; return whether it was still ours.

        A declined run is terminal for its queue token — the work is not happening.
        Leaving the row ``QUEUED`` makes the stale-queue recovery in
        ``angee.integrate.scheduler`` re-queue it every ``_QUEUED_RECOVERY_SECONDS``
        forever, because that recovery exists to repair a *lost* enqueue and cannot
        tell one from a declined run. So the task that declines the work is the one
        that clears the claim.

        Guarded by the queue token and re-read under a row lock: whoever holds the
        sync lock may already have moved this row on (a concurrent
        :meth:`mark_sync_started`), and the decliner must never overwrite the
        holder's stage. Mirrors :meth:`merge_subscription_state`.
        """

        with system_context(reason="integrate.bridge.release_sync_queue"), transaction.atomic():
            row = self.lock_capability()
            if not row.sync_queue_token_matches(now):
                return False
            row.sync_stage = row.SyncStage.IDLE
            row.save(update_fields=["sync_stage", "updated_at"])
        self.sync_stage = self.SyncStage.IDLE
        return True

    @property
    def requires_connection_discovery(self) -> bool:
        """Whether the selected implementation declares asynchronous discovery."""

        if not any(isinstance(field, ImplClassField) for field in self._meta.fields):
            return False
        impl = self.capability_impl_class
        return issubclass(impl, IntegrationImpl) and impl.requires_connection_discovery

    def discover_connection(self, credential: Credential) -> ConnectionDiscovery:
        """Invoke the adapter's read-only remote hook outside a transaction."""

        adapter = self.capability_impl
        try:
            return adapter.discover_connection(credential)
        finally:
            adapter.close()

    def apply_discovery(self, discovery: ConnectionDiscovery) -> None:
        """Compose the domain's database apply hook under the integration-owned fence."""

        if not self.requires_connection_discovery:
            if discovery.data or discovery.credential is not None:
                raise IntegrationError("This bridge does not accept connection discovery results.")
            return
        adapter = self.capability_impl
        try:
            adapter.apply_discovery(discovery)
        finally:
            adapter.close()

    def prepare_connection_discovery(self) -> None:
        """Suspend polling and cooperatively stop a live session without changing sync ownership."""

        self.next_sync_at = None
        self.save(update_fields=["next_sync_at", "updated_at"])
        if not self.requires_connection_discovery:
            return
        impl = self.capability_impl_class
        if issubclass(impl, LiveBridgeImpl):
            self.update_live_state(identity_key=impl.state_identity_key, desired=self.LiveState.STOPPED)

    def connection_discovery_finished(self, *, succeeded: bool) -> None:
        """Arm the first eligible poll; retained workflow runs keep their scheduling claim."""

        now = timezone.now()
        self.next_sync_at = now if succeeded and not self.sync_is_dispatched and self._next_sync_at(now=now) else None
        self.save(update_fields=["next_sync_at", "updated_at"])

    def record_sync(self, result: int, *, now: datetime) -> None:
        """Settle a healthy attempt, including work interrupted at a shutdown or budget boundary."""

        self.last_sync_completed_at = now
        self.last_sync_items = result
        self.sync_stage = self.SyncStage.COMPLETED
        self.sync_error = ""
        self.sync_progress = self._sync_marker(items=result, completed_at=now.isoformat())
        self.last_sync_summary = {
            "status": "ok",
            "items": result,
            "completed_at": now.isoformat(),
        }
        with transaction.atomic():
            # Credential attachment may have started discovery during extraction.
            self.lock_capability()
            self.refresh_from_db(
                fields=[
                    "discovery_retry_at",
                    "discovery_generation",
                    "discovery_completed_at",
                    "lifecycle",
                ]
            )
            previous = self.sync_progress.pop("continuation", None)
            self.next_sync_at = self._next_sync_at(now=now)
            if self.sync_budget_exhausted and self.discovery_ready:
                # A stalled shutdown is healthy, but cannot keep a paused request running.
                paused_request = (
                    self.lifecycle == IntegrationLifecycle.PAUSED
                    and self.sync_progress.get("requested") is True
                    and not self._sync_activity["details"].get("stalled")
                )
                if self.lifecycle == IntegrationLifecycle.CONNECTED or paused_request:
                    checkpoint = self._sync_checkpoint()
                    if checkpoint is None or checkpoint != previous:
                        self.sync_progress["continuation"] = checkpoint
                        self.next_sync_at = now
            if self.discovery_ready:
                self.report_status(status=IntegrationRuntimeStatus.OK)
            self.save(
                update_fields=[
                    "last_sync_summary",
                    "last_sync_completed_at",
                    "last_sync_items",
                    "next_sync_at",
                    "sync_error",
                    "sync_progress",
                    "sync_stage",
                    "updated_at",
                ],
            )

    def record_sync_error(self, error: Exception, *, now: datetime) -> None:
        """Persist one failed sync result and, unless a live session owns the outcome, an error status report.

        A live-desired bridge's runtime health is its live session's
        (:meth:`record_live_session_failure`): a transient failure leaves health
        as it is, so the session's runner can still defer the restart instead of
        finding the account latched broken.
        """

        failure = self._mark_sync_failed(error)
        with transaction.atomic():
            self.lock_capability()
            self.refresh_from_db(
                fields=[
                    "discovery_retry_at",
                    "discovery_generation",
                    "discovery_completed_at",
                    "lifecycle",
                    "subscription_state",
                ]
            )
            self.next_sync_at = self._next_sync_at(now=now)
            if self.next_sync_at is not None and isinstance(error, IntegrationError) and error.retry_after is not None:
                self.next_sync_at = max(self.next_sync_at, max(now, timezone.now()) + error.retry_after)
            live = self.subscription_state.get("desired") == self.LiveState.LIVE
            if self.discovery_ready and not (live and is_transient_failure(error)):
                self.report_status(status=IntegrationRuntimeStatus.ERROR, error=failure)
            self.save(
                update_fields=[
                    "next_sync_at",
                    "sync_error",
                    "sync_progress",
                    "sync_stage",
                    "updated_at",
                ],
            )

    def clear_sync_error(self) -> None:
        """Clear a stale failure once a live session proves the account healthy.

        The mirror of :meth:`_mark_sync_failed` — the only writer of
        ``sync_error``, ``sync_stage == FAILED`` and the ``error`` outcome key,
        for scheduler syncs and live sessions alike — and only the poll
        scheduler's start/finish markers drop them again. A live-desired bridge never enters the poll loop
        (:meth:`Channel._next_sync_at` returns ``None`` while ``desired`` is
        ``live``), so a months-old failure would otherwise outlive a successful
        reconnect forever. :meth:`LiveSession._mark_paired` calls this the moment
        it reports ``OK``: reaching ``PAIRED`` is the proof the failure is no
        longer true, and resume/start is not — a failure stays true until the
        session actually pairs.

        Re-reads under a row lock because the session's pairing report
        (:meth:`report_progress`) is the concurrent
        writer of the same ``sync_progress`` dict: the pairing ``details`` (the QR
        the operator is looking at) and the scheduler's ``stage``/``queued_at``
        markers must survive. Dropping the failure is exactly :meth:`_sync_marker`
        with no new values — it keeps everything but this run's outcome keys. The
        same proof ends a transient-failure streak
        (:meth:`record_live_session_failure`): its deferral and attempt count
        reset. A row with nothing to clear is left untouched so a healthy
        reconnect writes nothing to the change feed.
        """

        with system_context(reason="integrate.bridge.clear_sync_error"), transaction.atomic():
            row = self.lock_capability()
            progress = row.sync_progress if isinstance(row.sync_progress, Mapping) else {}
            retry_fields = row._reset_live_retry()
            if (
                not row.sync_error
                and row.sync_stage != row.SyncStage.FAILED
                and "error" not in progress
                and not retry_fields
            ):
                return
            row.sync_stage = row.SyncStage.COMPLETED if row.last_sync_completed_at else row.SyncStage.IDLE
            row.sync_error = ""
            row.sync_progress = row._sync_marker()
            row.save(update_fields=[*retry_fields, "sync_stage", "sync_error", "sync_progress", "updated_at"])
        self.sync_stage = row.sync_stage
        self.sync_error = row.sync_error
        self.sync_progress = row.sync_progress
        self.live_retry_at = row.live_retry_at
        self.live_retry_attempts = row.live_retry_attempts

    def run_sync(self, *, now: datetime) -> int | SyncDispatch:
        """Run one sync attempt and persist its lifecycle telemetry."""

        if self.sync_is_dispatched:
            return SyncDispatch.DISPATCHED
        if not self.mark_sync_started(now=now):
            raise IntegrationError(_DISCOVERY_REQUIRED_MESSAGE)
        try:
            with progress_bridge_context(self):
                result = self.sync()
            if result is SyncDispatch.DISPATCHED:
                return result
            # Partitioned syncs report through thread-local Bridge instances.
            # Re-read their last merged payload before this parent writes the
            # terminal marker, or its stale in-memory value drops budget/cursor
            # detail. The scheduler timestamp identifies the attempt; completion
            # is when the external work actually finished.
            self.refresh_from_db(fields=["sync_progress"])
            self.record_sync(result, now=timezone.now())
        except Exception as error:  # noqa: BLE001 — sync failure is telemetry, then caller policy.
            self.refresh_from_db(fields=["sync_progress"])
            self.record_sync_error(error, now=timezone.now())
            raise
        return result

    def sync(self) -> int | SyncDispatch:
        """Drive backend streams; concrete bridges may override this sync seam."""

        return sync_bridge(self)

    def handle_webhook(self, payload: Any) -> None:
        """Apply one verified inbound webhook payload to this bridge."""

        raise NotImplementedError("Bridge subclasses must implement handle_webhook().")

    def verify_webhook(self, request: Any) -> bool:
        """Return whether an inbound webhook request is authentic for this bridge."""

        raise NotImplementedError("Bridge subclasses must implement verify_webhook().")

    def dispatch_inbound(self, request_or_payload: Any) -> bool:
        """Land an authentic webhook under the polling and settlement lock.

        False refuses verification; contention raises a transient refusal so
        the verified delivery can retry. Call outside atomic blocks: the session
        advisory lock must cover the concrete capability's committed landing.
        """

        if connection.in_atomic_block:
            raise IntegrationError("Inbound dispatch requires autocommit.")
        with system_context(reason="integrate.inbound.capability"):
            capability = self.concrete_capability()
        if not capability.verify_webhook(request_or_payload):
            return False
        with capability.sync_lock() as acquired:
            if not acquired:
                raise IntegrationError("The bridge is busy; retry inbound delivery.", transient=True)
            capability.handle_webhook(request_or_payload)
        return True

    def start_live(self) -> None:
        """Start or renew this bridge's live vendor subscription."""

        raise NotImplementedError("Bridge subclasses must implement start_live().")

    def stop_live(self) -> None:
        """Stop this bridge's live vendor subscription."""

        raise NotImplementedError("Bridge subclasses must implement stop_live().")

    def merge_subscription_state(self, **values: Any) -> dict[str, Any]:
        """Merge sub-keys into ``subscription_state`` under a row lock; return it.

        This method merges only — a key can never be removed; consumed markers
        settle to a sentinel value defined by their owning flow.
        ``subscription_state`` has disjoint owners — the operator writes
        ``desired`` (start/stop), a live session writes its own pairing facts,
        discovery's apply hook writes the connection facts it learned —
        that may write concurrently from separately-loaded instances. A full
        read-modify-write from a stale instance would clobber the other owner's
        key, so this re-reads the row locked, merges only the given keys, and
        saves through the shared nested-JSON owner.
        """

        return merge_json_state(self, "subscription_state", values)

    def _next_sync_at(self, *, now: datetime) -> datetime | None:
        """Return the next polling timestamp from this bridge's interval.

        ``None`` keeps paused/disconnected bridges unscheduled after an explicit
        one-shot sync. A push-mode child (a live chat channel) may also override
        this to stay out of the poll loop while its live ingest owns delivery.
        """

        if (
            IntegrationLifecycle.from_value(self.lifecycle) is not IntegrationLifecycle.CONNECTED
            or not self.discovery_ready
        ):
            return None
        return now + timedelta(seconds=int(self.poll_interval))


class WebhookSubscriptionManager[WebhookSubscriptionT: WebhookSubscription](AngeeHistoryManager[WebhookSubscriptionT]):
    """Manager for webhook subscriptions."""

    def enqueue_event(
        self,
        *,
        kind: EventKind,
        payload: Any,
        impl_app: str = "",
        integration: Integration | None = None,
    ) -> None:
        """Queue one event fan-out after the current transaction commits."""

        kind_value = str(kind)
        body = self._event_body(payload)
        integration_pk = integration.pk if integration is not None else None
        transaction.on_commit(
            lambda: self._deliver_event_body(
                kind=kind_value, body=body, impl_app=impl_app, integration_pk=integration_pk
            ),
        )

    def deliver_event(
        self,
        *,
        kind: EventKind,
        payload: Any,
        impl_app: str = "",
        integration: Integration | None = None,
    ) -> dict[str, int]:
        """Deliver one integration event to every matching enabled subscription.

        Actor-less framework fan-out: it reads subscriptions across all owners, so
        it runs under ``system_context``. Each subscription matches and delivers
        itself; this method only owns the row-set loop and the success/error tally.
        """

        return self._deliver_event_body(
            kind=str(kind),
            body=self._event_body(payload),
            impl_app=impl_app,
            integration_pk=integration.pk if integration is not None else None,
        )

    @staticmethod
    def _event_body(payload: Any) -> bytes:
        """Return the canonical webhook JSON body for an event payload."""

        return canonical_json(payload).encode("utf-8")

    def _deliver_event_body(
        self,
        *,
        kind: str,
        body: bytes,
        impl_app: str,
        integration_pk: Any | None,
    ) -> dict[str, int]:
        """Deliver a pre-serialized event body to matching enabled subscriptions."""

        delivered = 0
        errors = 0
        with system_context(reason="integrate.webhooks.deliver"):
            for subscription in self._matching_queryset(
                kind=kind, impl_app=impl_app, integration_pk=integration_pk
            ).iterator():
                if not subscription.matches(kind=kind, impl_app=impl_app, integration_pk=integration_pk):
                    continue
                ok, _message = subscription.deliver_recorded(body)
                if ok:
                    delivered += 1
                else:
                    errors += 1
        return {"delivered": delivered, "errors": errors}

    def _matching_queryset(self, *, kind: str, impl_app: str, integration_pk: Any | None) -> Any:
        """Return the narrowest portable candidate queryset for one webhook event."""

        queryset = self.filter(enabled=True)
        if integration_pk is None:
            queryset = queryset.filter(integration_filter__isnull=True)
        else:
            queryset = queryset.filter(Q(integration_filter__isnull=True) | Q(integration_filter_id=integration_pk))
        if connection.features.supports_json_field_contains:
            queryset = queryset.filter(event_kinds__contains=[kind])
            queryset = queryset.filter(Q(impl_app_filter=[]) | Q(impl_app_filter__contains=[impl_app]))
        return queryset.order_by("pk")


class WebhookSubscription(OwnerMixin, AngeeDataModel, concrete=True):
    """Outbound webhook endpoint owned by one user."""


    sqid_prefix = "whs_"
    target_url = models.URLField(max_length=2048, validators=(validate_public_url,))
    secret = EncryptedField()
    event_kinds = models.JSONField(default=list, blank=True)
    impl_app_filter = models.JSONField(default=list, blank=True)
    integration_filter = models.ForeignKey(
        "integrate.Integration",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
    )
    enabled = models.BooleanField(default=True, db_index=True)
    last_delivery_at = models.DateTimeField(null=True, blank=True)
    last_delivery_status = models.CharField(max_length=64, blank=True, default="")
    last_error = DiagnosticTextField(blank=True, default="")
    consecutive_failures = models.PositiveIntegerField(default=0)

    objects = WebhookSubscriptionManager()

    class Meta:
        """Django model options for webhook subscriptions."""

        abstract = True
        rebac_resource_type = "integrate/webhook_subscription"

    _delivery_update_fields = (
        "consecutive_failures",
        "last_delivery_at",
        "last_delivery_status",
        "last_error",
        "updated_at",
    )

    def matches(
        self,
        *,
        kind: str,
        impl_app: str,
        integration: Integration | None = None,
        integration_pk: Any | None = None,
    ) -> bool:
        """Return whether this subscription should receive one event."""

        if kind not in {str(value) for value in self.event_kinds or ()}:
            return False
        impl_app_filter = tuple(str(value) for value in self.impl_app_filter or ())
        if impl_app_filter and impl_app not in impl_app_filter:
            return False
        if self.integration_filter_id is None:
            return True
        if integration_pk is None and integration is not None:
            integration_pk = integration.pk
        return self.integration_filter_id == integration_pk

    def deliver(self, body: bytes) -> str:
        """POST one signed event body to this subscription's pinned target; raise on non-2xx."""

        return PinnedWebhookClient(str(self.target_url)).post(secret=str(self.secret), body=body)

    def deliver_recorded(self, body: bytes) -> tuple[bool, str]:
        """Deliver one body, persist telemetry, and return ``(ok, status_or_error)``."""

        try:
            status = self.deliver(body)
        except Exception as exc:  # noqa: BLE001 — delivery failure is telemetry, not a caller exception.
            logger.error(
                "Webhook delivery failed for subscription %s (%s).",
                self.public_id,
                type(exc).__name__,
            )
            message = self._delivery_error_message(exc)
            self.record_delivery_failure(status=self._delivery_failure_status(exc), error=message)
            return False, message
        self.record_delivery(status)
        return True, status

    def deliver_test(self) -> tuple[bool, str]:
        """Send a test event, persist telemetry, and return an action result tuple."""

        body = canonical_json({"type": "test", "subscription": self.public_id}).encode("utf-8")
        ok, result = self.deliver_recorded(body)
        return (True, f"Delivered (status {result}).") if ok else (False, f"Delivery failed: {result}")

    @staticmethod
    def _delivery_failure_status(exc: Exception) -> str:
        """Return an HTTP status string from a delivery exception when available."""

        if isinstance(exc, WebhookDeliveryError):
            return exc.status
        return ""

    @staticmethod
    def _delivery_error_message(exc: Exception) -> str:
        """Return a compact telemetry message for a delivery exception."""

        if isinstance(exc, WebhookDeliveryError) and exc.status:
            return f"Webhook returned HTTP {exc.status}."
        if isinstance(exc, ValidationError):
            return "Webhook target is invalid."
        return _WEBHOOK_FAILURE_MESSAGE

    def rotate_secret(self) -> str:
        """Generate a new signing secret, persist it, and return the plaintext once.

        The subscription owns its signing material: a console action calls this to
        roll the secret. The plaintext is returned only here (for one-time display);
        reads never expose it.
        """

        new_secret = secrets.token_urlsafe(32)
        self.secret = new_secret
        self.save(update_fields=["secret", "updated_at"])
        return new_secret

    def record_delivery(self, status: str) -> None:
        """Persist success telemetry for one delivery attempt (mirrors ``Bridge.record_sync``)."""

        self.last_delivery_at = timezone.now()
        self.last_delivery_status = status
        self.last_error = ""
        self.consecutive_failures = 0
        self.save(update_fields=self._delivery_update_fields)

    def record_delivery_failure(self, *, status: str, error: str) -> None:
        """Persist failure telemetry for one delivery attempt (mirrors ``Bridge.record_sync_error``).

        Takes the already-classified ``status``/``error``: the delivery layer
        owns turning a delivery exception into those strings.
        """

        self.last_delivery_at = timezone.now()
        self.last_delivery_status = status
        self.last_error = error
        # Atomic add so concurrent fan-outs to the same subscription don't lose an
        # increment — this counter is the thing failure policy gates on.
        self.consecutive_failures = models.F("consecutive_failures") + 1
        self.save(update_fields=self._delivery_update_fields)
        self.refresh_from_db(fields=("consecutive_failures",))


class SyncStreamQuerySet[SyncStreamT: SyncStream](AngeeHistoryQuerySet[SyncStreamT]):
    """Chainable reads over stream epochs."""

    def current_for_bridge(self, bridge: models.Model, key: str | None = None) -> Self:
        """Return one current epoch per partition of the bridge's named stream, or of every stream.

        Without ``key`` this is one query over every (key, partition) the bridge
        has opened, so a caller resolving across streams reads them once.
        """

        rows = self.sudo(reason="integrate.stream.current_for_bridge").filter(integration_id=bridge.pk)
        if key is not None:
            rows = rows.filter(key=key)
        return rows.latest_generations().order_by("key", "partition")

    def latest_generations(self) -> Self:
        """Keep each selected partition's current epoch, whatever its state."""

        latest = (
            self.model._base_manager.filter(
                integration_id=OuterRef("integration_id"), key=OuterRef("key"), partition=OuterRef("partition")
            )
            .order_by("-generation")
            .values("generation")[:1]
        )
        return self.filter(generation=Subquery(latest))

    def open_epochs(self) -> Self:
        """The open current generation of each partition."""
        return self.filter(state=StreamState.OPEN).latest_generations()

    def with_record_link_counts(self) -> Self:
        """Count observed and current replica links without loading their payloads."""
        observing = RecordLinkQuerySet.observing_rule("links__")
        return self.filter(kind=StreamKind.RECORD_REPLICA).annotate(
            observed_record_count=Count("links", filter=observing),
            current_record_count=Count("links", filter=observing & Q(links__status=LinkStatus.CURRENT)),
        )

    def in_lock_order(self) -> Self:
        """Order streams as integrate locks them: roots, then contained streams, by key, partition and generation.

        A page or push locks its stream, then the child streams it retires
        (:meth:`SyncStreamManager.retire_children`). A caller locking several streams
        of a bridge at once (a purge) takes them in this order, so it never waits on
        such a page holding them the other way round. A contained stream holds no
        containers (:meth:`SyncStreamManager.current`), so this is parents before
        their children at every depth.
        """

        contained = ExpressionWrapper(Q(container__isnull=False), output_field=BooleanField())
        return self.order_by(contained, "key", "partition", "generation")

    def retiring(self, stream: models.Model) -> Self:
        """The current child streams of ``stream`` with a pending retirement pass and a container still gone.

        A container that observes again pauses its child's pass, which the child's
        reopening drops (:meth:`SyncStreamManager.bump_generation`).
        """

        return (
            self.filter(container__stream=stream, state=StreamState.RETIRED)
            .exclude(reconcile_state={})
            .exclude(RecordLinkQuerySet.observing_rule("container__"))
            .latest_generations()
            .order_by("key", "partition")
        )


_SyncStreamManagerBase = AngeeHistoryManager.from_queryset(SyncStreamQuerySet)


class SyncStreamManager[SyncStreamT: SyncStream](_SyncStreamManagerBase[SyncStreamT]):
    """Serialize stream discovery and epoch changes on the integration row."""

    def lock_current(self, stream: Any, *, fenced_to: Any = None) -> Any:
        """Fence one page against epoch changes inside the caller's transaction.

        The stream row lock is shared with epoch changes. A stale extracted
        page must fail before any domain records or cursor state are applied.
        Every commit to a stream or its links passes here (a page, a push's
        reflection, a sweep, an absence, a conflict decision, a retained
        failure), so here too it stops while the stream's integration is not
        discovery-ready (:meth:`Integration.require_discovery_ready`), unless
        the caller declared its commit exempt (:func:`~angee.integrate.states.exempt_from_discovery`).
        The integration is read with the stream in one statement, never locked:
        epoch changes lock it before the stream. Only the columns the check
        uses are read (``Integration.discovery_readiness_fields``).
        """

        if not connection.in_atomic_block:
            raise RuntimeError("Locking a stream requires the page transaction.")
        integration = self.model._meta.get_field("integration").related_model
        unread = [
            f"integration__{field.name}"
            for field in integration._meta.concrete_fields
            if not field.primary_key and field.name not in integration.discovery_readiness_fields
        ]
        with system_context(reason="integrate.stream.lock_current"):
            locked = self.filter(pk=stream.pk).select_related("integration").defer(*unread).lock_if_supported().get()
            if self.filter(
                integration_id=locked.integration_id,
                key=locked.key,
                partition=locked.partition,
                generation__gt=locked.generation,
            ).exists():
                raise RuntimeError("The extracted page belongs to a superseded stream generation.")
            if fenced_to is not None and not json_equal(locked.operation_fence, fenced_to.operation_fence):
                raise RuntimeError("Stream state changed during external work; retry the operation.")
            if not discovery_exempt():
                locked.integration.require_discovery_ready()
            return locked

    def current(
        self,
        bridge: models.Model,
        definition: StreamDefinition,
    ) -> Any:
        """Return the latest epoch, creating its baseline once per partition.

        Cursor and policy arguments seed only the first epoch; subsequent calls
        preserve persisted progress and policy, except an unset reconcile interval
        adopts a newly declared interval. Changing snapshot mode takes the new
        mode's declared cadence, so a withdrawal can close. Kind is immutable; direction or
        snapshot changes start a new baseline generation with the persisted policy.
        A newer mapping version also starts one baseline: its persisted version
        makes repeated opens idempotent and revisits already-applied identities.
        A lower declaration preserves progress but becomes the active mapping,
        so a rollback never stamps old output with a newer version. Returning to
        the newer declaration then replays any output the rollback may have written.
        An unknown version is seeded from the oldest applied link mapping, or
        the declaration when no applied links exist, so deployment alone never replays
        records already applied at the declared version.
        A composed mapping (``StreamDefinition.mapping_contributions``) has no
        declared version: the generation retains the ordered list it ran with the
        version it assigned it, and any other list, or a list that no longer names
        the stream's version, opens one baseline under a version none of the
        stream's records was applied with (``_mapping_identity``), so its version
        never lowers.
        ``authoritative`` is the declaration's fact: a changed declaration flips the
        current generation through :meth:`set_authoritative`, so an adapter never
        flips it from inside a page.
        A child stream's ``container`` is a live container link
        (:meth:`RecordLinkQuerySet.live_containers`) of a stream of the same bridge,
        whose external key is the partition, and holds no containers of its own. A
        stream declared before containers existed adopts it once; otherwise it never
        changes. A retired generation is reopened by :meth:`bump_generation`.
        """

        if definition.absence_threshold < 1:
            raise ValidationError("A stream absence threshold must be positive.")
        declared = definition.mapping_parts()
        if definition.container is not None and definition.holds_containers:
            # Containers nest one level (a source's address books or calendars, then their records):
            # ``SyncStreamQuerySet.in_lock_order``'s roots-then-contained order is then a depth order.
            raise ValidationError("A contained stream cannot hold containers of its own.")
        integration_model = self.model.integration.field.related_model
        if bridge._meta.proxy or integration_model not in bridge._meta.get_parent_list():
            raise ValidationError("A stream bridge must be a concrete Integration child.")
        container = definition.container
        links = self.model.container.field.related_model.objects
        with system_context(reason="integrate.stream.current"), transaction.atomic():
            cast(Any, bridge).lock_capability()
            if container is not None and not links.filter(
                pk=container.pk, external_key=definition.partition, stream__integration_id=bridge.pk
            ).live_containers().exists():
                raise ValidationError(
                    "A child stream's partition is the external key of a live container link of its bridge."
                )
            identity = {
                "integration_id": bridge.pk,
                "key": definition.key,
                "partition": definition.partition,
            }
            stream = self.filter(**identity).order_by("-generation").first()
            if stream is None:
                version, composed = self._mapping_identity(definition, declared)
                fields = replace(definition, mapping_version=version).stream_fields()
                return self.create(integration_id=bridge.pk, **fields, mapping_contributions=composed)
            if stream.kind != definition.kind:
                raise ValidationError("A stream's kind cannot change between declarations.")
            if stream.reconcile_interval is None and definition.reconcile_interval is not None:
                stream.reconcile_interval = definition.reconcile_interval
                stream.save(update_fields=["reconcile_interval", "updated_at"])
            if container is not None and stream.container_id is None:
                stream.container = container
                stream.allow_immutable_save("container_id")
                stream.save(update_fields=["container", "updated_at"])
            if stream.container_id != (container.pk if container is not None else None):
                raise ValidationError("A stream's container cannot change between declarations.")
            # One read of the applied stamps: the lowest seeds an unknown version, the highest floors a stream
            # that composes with no list its version ran. The list is read before the seed, so it trusts none.
            retained = stream.retained_contributions
            stamps: dict[str, int | None] = {"lowest": None, "highest": None}
            if stream.mapping_version is None or (not retained and (declared or retained is None)):
                stamps = stream.links.filter(applied_at__isnull=False).aggregate(
                    lowest=models.Min("mapping_version"), highest=models.Max("mapping_version")
                )
            if stream.mapping_version is None:
                stream.mapping_version = definition.mapping_version if stamps["lowest"] is None else stamps["lowest"]
                stream.save(update_fields=["mapping_version", "updated_at"])
            version, composed = self._mapping_identity(
                definition, declared, stream.mapping_version, retained, stamps["highest"]
            )
            snapshot_changed = stream.snapshot != definition.snapshot
            if (
                stream.direction != definition.direction
                or snapshot_changed
                or version > stream.mapping_version
                or stream.state == StreamState.RETIRED
            ):
                stream = self.bump_generation(
                    stream,
                    direction=definition.direction,
                    snapshot=definition.snapshot,
                    mapping_version=version,
                    mapping_contributions=composed,
                )
                if snapshot_changed and stream.reconcile_interval != definition.reconcile_interval:
                    stream.reconcile_interval = definition.reconcile_interval
                    stream.save(update_fields=["reconcile_interval", "updated_at"])
            elif stream.mapping_version != version:
                stream.mapping_version = version
                stream.save(update_fields=["mapping_version", "updated_at"])
            if stream.holds_containers != definition.holds_containers:
                stream.holds_containers = definition.holds_containers
                stream.save(update_fields=["holds_containers", "updated_at"])
            change_authority = stream.authoritative != definition.authoritative
        return self.set_authoritative(stream, definition.authoritative) if change_authority else stream

    @staticmethod
    def _mapping_identity(
        definition: StreamDefinition,
        declared: tuple[tuple[str, int], ...],
        stream_version: int | None = None,
        retained: tuple[tuple[str, int], ...] | None = (),
        stamped: int | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Return the version ``definition`` runs under after its stream, and the composed mapping to retain.

        ``declared`` is the definition's ordered contributions
        (:meth:`StreamDefinition.mapping_parts`). For an existing stream,
        ``stream_version`` is its known or seeded version, ``retained`` its list
        (:attr:`SyncStream.retained_contributions`) and ``stamped`` the highest
        version its applied links carry, read only when it composes with no
        list its version ran; a new stream passes none. A plain declaration on
        a stream that never composed keeps its declared version, rollback
        included. Otherwise the ordered contributions are the identity: the list
        the stream's version ran keeps that version, and any other list (added,
        removed, exchanged, reordered or re-versioned) takes a version at least
        the contributions' sum and above the stream's. With no list its version
        ran (a stream that first composes, or one whose retained list no longer
        names its version) the version also goes above every version its applied
        links carry: a plain rollback, the lowest-stamp seed or a release before
        the retained list can leave records stamped above the stream's version,
        while a composed stream's version is otherwise at least every stamp. A
        plain version on a stream that composed reads as the one contribution
        under the empty key, which no declared contribution may use, so the
        stream never lowers its version onto one it stamped with another list's
        output. The composed mapping is JSON-native, as
        :attr:`SyncStream.mapping_contributions` stores it.
        """

        if not declared and retained == ():
            return definition.mapping_version, {}
        declared = declared or (("", definition.mapping_version),)
        version = sum(part for _key, part in declared)
        if stream_version is not None:
            unchanged = declared == retained
            version = stream_version if unchanged else max(version, stream_version + 1, (stamped or 0) + 1)
        return version, {"version": version, "parts": [[key, part] for key, part in declared]}

    def bump_generation(
        self,
        stream: Any,
        *,
        cursor: dict[str, Any] | None = None,
        direction: StreamDirection | None = None,
        snapshot: bool | None = None,
        mapping_version: int | None = None,
        mapping_contributions: dict[str, Any] | None = None,
    ) -> Any:
        """Create one new baseline while retaining identities and history.

        Concurrent requests against a superseded epoch return its successor. Links
        follow the current epoch without changing their verification marker. An
        open predecessor closes. A retired generation reopens only while its
        container is live (:meth:`RecordLinkQuerySet.live_containers`); otherwise it
        is returned unchanged, so no resync, cursor expiry or declaration revives a
        child whose container is gone. A reopened one stays retired, its pending
        retirement pass dropped: the new baseline verifies its links again.
        An omitted mapping version or composed mapping keeps its predecessor's;
        the composed mapping is copied as stored, so one that no longer names the
        version still does not.
        """

        with system_context(reason="integrate.stream.bump_generation"), transaction.atomic():
            latest = self._lock_latest(stream)
            if latest.pk != stream.pk:
                return latest
            retired = latest.state == StreamState.RETIRED
            if retired and not latest.links.model.objects.filter(pk=latest.container_id).live_containers().exists():
                return latest
            definition = replace(
                StreamDefinition.from_stream(latest),
                cursor={} if cursor is None else cursor,
                direction=latest.direction if direction is None else direction,
                snapshot=latest.snapshot if snapshot is None else snapshot,
                mapping_version=latest.mapping_version if mapping_version is None else mapping_version,
            )
            successor = self.create(
                integration_id=latest.integration_id,
                **definition.stream_fields(),
                mapping_contributions=(
                    deepcopy(latest.mapping_contributions) if mapping_contributions is None else mapping_contributions
                ),
                generation=latest.generation + 1,
                last_advanced_at=timezone.now() if cursor else None,
                inbound=deepcopy(latest.inbound),
            )
            latest.links.model.objects.filter(stream=latest).update(stream=successor)
            if latest.state == StreamState.OPEN:
                latest.state = StreamState.CLOSED
            if retired:
                latest.reconcile_state = {}
            latest.inbound = []
            latest.save(update_fields=["state", "inbound", "reconcile_state", "updated_at"])
            return successor

    def request_resync(self, stream: Any) -> Any:
        """Request a baseline on the next cycle, even from a retained old epoch.

        The driver owns the generation bump. Serialize this intent with that
        transition so a concurrent bump cannot lose the request on the old row.
        """

        with system_context(reason="integrate.stream.request_resync"), transaction.atomic():
            latest = self._lock_latest(stream)
            if not latest.resync_required:
                latest.resync_required = True
                latest.save(update_fields=["resync_required", "updated_at"])
            return latest

    def set_authoritative(self, stream: Any, authoritative: bool) -> Any:
        """Flip whether the stream's source is the system of record, then re-derive its subjects.

        The knob lives on the stream's current generation. Statements are retained,
        so the flip is a re-derivation: survivorship re-runs for every subject with
        a current statement linked through this stream, under the caller's changeset.
        The caller authorizes the flip on the stream's integration.
        """

        derivations = []
        with system_context(reason="integrate.stream.set_authoritative"):
            with transaction.atomic():
                latest = self._lock_latest(stream)
                if latest.authoritative == authoritative:
                    return latest
                for reference in references(latest.links.model):
                    if not issubclass(reference.model, Statement):
                        continue
                    linked = reference.model._base_manager.filter(
                        **{f"{reference.name}__stream": latest}, superseded__isnull=True
                    )
                    subject_ids = linked.order_by("subject_id").values_list("subject_id", flat=True).distinct()
                    derivations.append((reference.model, reference.model.statement_subject_model, subject_ids))
                latest.authoritative = authoritative
                latest.save(update_fields=["authoritative", "updated_at"])
            for statement_model, subject_model, subject_ids in derivations:
                for chunk in batched(subject_ids.iterator(chunk_size=500), 500):
                    for subject in subject_model._base_manager.filter(pk__in=chunk).order_by("pk"):
                        statement_model.objects.resolve(subject=subject)
            return latest

    def _lock_latest(self, stream: Any) -> Any:
        """Lock the integration and its latest epoch in generation-change order."""

        stream.integration.lock_capability()
        return (
            self.filter(
                integration_id=stream.integration_id,
                key=stream.key,
                partition=stream.partition,
            )
            .order_by("-generation")
            .lock_if_supported()
            .first()
        )

    def advance(
        self,
        stream: Any,
        cursor: Any,
        *,
        exhausted: bool = False,
        cursor_expires_at: datetime | None = None,
    ) -> Any:
        """Persist an opaque page cursor inside the caller's apply transaction."""

        with system_context(reason="integrate.stream.advance"), transaction.atomic():
            locked = self.lock_current(stream)
            if locked.state != StreamState.OPEN:
                raise ValidationError("A closed or retired stream requires a new generation before advancement.")
            locked.cursor = cursor
            locked.cursor_expires_at = cursor_expires_at
            locked.last_advanced_at = timezone.now()
            if exhausted:
                locked.phase = StreamPhase.DELTA
                if locked.snapshot and locked.reconcile_interval is None:
                    locked.state = StreamState.CLOSED
            fields = ["cursor", "cursor_expires_at", "last_advanced_at", "phase", "state"]
            locked.save(update_fields=[*fields, "updated_at"])
            for field in fields:
                setattr(stream, field, getattr(locked, field))
            return stream

    def retire_children(self, stream: Any) -> int:
        """Retire the current child streams whose container link in ``stream`` stopped observing.

        Runs inside the parent's page transaction and flips each child's state
        only: a retired generation is no longer drained, and its
        ``reconcile_state`` starts a retirement pass, which
        :func:`~angee.integrate.streams.reconcile_stream` runs in bounded, resumable
        batches, tombstoning the child's links (roots before compound children)
        with the adapter's ``on_absent``; nothing is deleted. A container that is
        only unavailable pauses its child instead: the child is neither declared
        nor retired. A retired stream seeds no retirement of its own children.
        Returns how many streams retired.
        """

        if stream.state == StreamState.RETIRED:
            return 0

        with system_context(reason="integrate.stream.retire_children"), transaction.atomic():
            children = (
                self.filter(container__stream=stream)
                .exclude(RecordLinkQuerySet.observing_rule("container__"))
                .exclude(state=StreamState.RETIRED)
                .latest_generations()
                .only("pk")
                .in_lock_order()
            )
            retired = 0
            for child in children:
                locked = self.lock_current(child)
                locked.state = StreamState.RETIRED
                locked.reconcile_state = {"started_at": timezone.now().isoformat(), "phase": "roots", "after": None}
                locked.save(update_fields=["state", "reconcile_state", "updated_at"])
                retired += 1
            return retired


class SyncStream(ImmutableFieldsMixin, SyncStateMixin, AuditMixin, AngeeDataModel, concrete=True):
    """An epoch's opaque progress and adapter-owned policy for one partition."""

    if TYPE_CHECKING:
        # Populated only by SyncStreamQuerySet.with_record_link_counts.
        observed_record_count: int
        current_record_count: int

    sqid_prefix = "sst_"
    immutable_fields = ("container_id",)
    integration = models.ForeignKey("integrate.Integration", on_delete=models.PROTECT, related_name="sync_streams")
    key = models.CharField(max_length=160)
    partition = models.CharField(max_length=EXTERNAL_KEY_LENGTH, blank=True)
    container = models.ForeignKey(
        "integrate.RecordLink", null=True, blank=True, on_delete=models.PROTECT, related_name="child_streams"
    )
    """The parent stream's link whose record holds this partition (an address book, a calendar).

    Its external key is the partition, and it never changes (a stream declared
    before containers existed adopts it once, :meth:`SyncStreamManager.current`).
    A child of a container created in this cycle drains after the wave that
    created it; a container that stops observing retires this stream
    (:meth:`SyncStreamManager.retire_children`).
    """
    kind = StateField(choices_enum=StreamKind)
    direction = StateField(choices_enum=StreamDirection)
    holds_containers = models.BooleanField(default=False)
    """Whether this stream's records are containers of child streams (address books, calendars).

    Only such a stream makes the driver declare again after a wave, when one of
    its links became a live container.
    """
    snapshot = models.BooleanField(default=False)
    authoritative = models.BooleanField(default=False)
    """Whether this stream's source is the system of record for the aspects it asserts.

    Set on a SYSTEM_OF_RECORD source, its statements outrank people's ordinary
    (normal-rank) edits in every aspect whose precedence lists that kind; unset,
    the stream is a system of reference below people. A person's confirm or
    dismiss stays on top either way. Flip through
    :meth:`SyncStreamManager.set_authoritative`: statements are retained, so the
    flip is a re-derivation, never a migration.
    """
    generation = models.PositiveIntegerField(default=1)
    mapping_version = models.PositiveIntegerField(null=True, blank=True)
    """The mapping version this generation stamps on its evidence.

    A plain declaration's version, or the one the manager gave the contributions
    this generation ran; unknown until seeded by :meth:`SyncStreamManager.current`.
    """
    mapping_contributions = models.JSONField(default=dict, db_default={}, blank=True)
    """The composed mapping this generation ran, ``{"version": V, "parts": [[key, version], ...]}``.

    ``parts`` are in applied order and ``version`` is the mapping version the
    manager assigned them. Stored JSON-native, so a fresh and a reloaded row hold
    the same value; read it through :attr:`retained_contributions`. Empty for a
    stream that never composed, which is also what a stream written before this
    column holds, so it keeps the plain rule. The database default is that empty
    mapping, so a release before this column still creates stream generations.
    """
    phase = StateField(choices_enum=StreamPhase, default=StreamPhase.BASELINE)
    state = StateField(choices_enum=StreamState, default=StreamState.OPEN)
    cursor = models.JSONField(default=dict, blank=True)
    reconcile_state = models.JSONField(default=dict, blank=True)
    config = models.JSONField(default=dict, blank=True)
    cursor_expires_at = models.DateTimeField(null=True, blank=True)
    resync_required = models.BooleanField(default=False)
    last_advanced_at = models.DateTimeField(null=True, blank=True)
    last_reconciled_at = models.DateTimeField(null=True, blank=True)
    reconcile_interval = models.DurationField(null=True, blank=True)
    absence_threshold = models.PositiveIntegerField(default=2)
    tombstone_retention = models.DurationField(null=True, blank=True)
    objects = SyncStreamManager()
    unscoped_objects = AngeeHistoryUnscopedManager()

    def __str__(self) -> str:
        """Label this stream by its adapter key and optional partition."""

        return f"{self.key} ({self.partition})" if self.partition else self.key

    @property
    def retained_contributions(self) -> tuple[tuple[str, int], ...] | None:
        """The composed mapping this generation's version ran, as ``(key, version)`` pairs in applied order.

        Empty when the stream never composed. ``None`` when the stored parts no
        longer name the stream's version: a release before the stored list
        changed that version in place, or the row holds a bare list stored
        without its version (an empty one is a stream that never composed).
        """

        stored = self.mapping_contributions
        if not stored:
            return ()
        if isinstance(stored, list) or stored["version"] != self.mapping_version:
            return None
        return tuple((key, version) for key, version in stored["parts"])

    @property
    def operation_fence(self) -> tuple[Any, ...]:
        """Return all mutable stream facts that external work must fence, compared as JSON (``json_equal``)."""

        return self.state, self.phase, self.cursor, self.reconcile_state, self.resync_required, self.mapping_version

    def accepts_pull(self) -> bool:
        """Whether this generation accepts another inbound page."""

        return (
            self.state == StreamState.OPEN
            and not self.resync_required
            and (self.cursor_expires_at is None or self.cursor_expires_at > timezone.now())
        )

    def accepts_rescan(self) -> bool:
        """Whether this generation accepts repair and reconciliation work."""

        return (
            self.state == StreamState.OPEN
            and self.direction != StreamDirection.PUSH
            and self.kind == StreamKind.RECORD_REPLICA
        )

    def sweep_due(self) -> bool:
        """Whether this generation's periodic sweep is due: ``reconcile_interval`` passed since the last one completed.

        Never without an interval. The sweep compares everything: a pull's absence
        pass (:func:`~angee.integrate.streams.reconcile_stream`) lists every remote
        record, and a push compares every local row
        (:meth:`RecordLinkManager.changed_since_base` narrows nothing while it is
        due). A push stream, which no absence pass sweeps, completes its sweep with
        that push (:func:`~angee.integrate.streams.push_stream`).
        """

        return self.reconcile_interval is not None and (
            self.last_reconciled_at is None or self.last_reconciled_at + self.reconcile_interval <= timezone.now()
        )

    @property
    def writes_back(self) -> bool:
        """Whether this stream writes local changes to its remote: a replica that is not pull-only."""

        return (
            self.state == StreamState.OPEN
            and self.kind == StreamKind.RECORD_REPLICA
            and self.direction != StreamDirection.PULL
        )

    def has_completed_baseline(self) -> bool:
        """Read this generation's persisted completion; earlier baselines do not count."""

        return type(self).unscoped_objects.filter(pk=self.pk, phase=StreamPhase.DELTA).exists()

    def adopts_baseline(self) -> bool:
        """Two-way replicas adopt unbased identities until this generation completes its baseline."""

        return (
            self.kind == StreamKind.RECORD_REPLICA
            and self.direction == StreamDirection.BIDIRECTIONAL
            and not self.has_completed_baseline()
        )

    def save_reconcile(self, state: dict[str, Any] | None) -> None:
        """Persist a locked sweep checkpoint; ``None`` stamps the sweep's completion."""

        if state is None:
            self.last_reconciled_at = timezone.now()
        self.reconcile_state = state or {}
        self.save(update_fields=["reconcile_state", "last_reconciled_at", "updated_at"])

    def resolve_applied(self, record: Any) -> None:
        """Resolve an applied replica record's refusals; event feeds keep theirs.

        Event feeds retain stream-level refusals: only their domain owner knows
        event identity, so a healthy event cannot resolve another event's failure.
        """

        if self.kind == StreamKind.RECORD_REPLICA:
            self.links.model.objects.get(stream=self, external_key=record.external_key).resolve_applied()

    @property
    def failure_stream(self) -> SyncStream:
        return self

    def sync_failures(
        self,
        *,
        open_only: bool = False,
        kind: SyncFailureKind | None = None,
    ) -> tuple[SyncFailure, ...]:
        """Read stream and linked failures through their owning row permissions, optionally of one kind."""
        actor, unscoped = self.effective_actor(strict=True)
        links = self.links.all()
        if unscoped:
            links = links.sudo(reason="integrate.stream.sync_failures")
        else:
            links = links.with_actor(actor)
        if open_only:
            prefetched = getattr(self, "open_failure_links", None)
            links = prefetched if prefetched is not None else links.with_open_failures()
        else:
            links = links.only("stream_id", "inbound", "outbox_last_error").order_by("pk")
        rows = list(self.failures(open_only=open_only))
        for link in links:
            link.stream = self
            rows.extend(link.failures(open_only=open_only))
        return tuple(row for row in rows if kind is None or row.kind == kind)

    class Meta:
        abstract = True
        base_manager_name = "unscoped_objects"
        rebac_resource_type = "integrate/sync_stream"
        rebac_id_attr = "pk"
        constraints = (
            models.UniqueConstraint(
                fields=("integration", "key", "partition", "generation"), name="uniq_sync_stream_generation"
            ),
            models.CheckConstraint(condition=Q(absence_threshold__gte=1), name="sync_stream_absence_positive"),
        )


class RecordLinkQuerySet[RecordLinkT: RecordLink](AngeeHistoryQuerySet[RecordLinkT]):
    """Load comparison evidence for a bounded collection of replica identities."""

    def _changes_tracked_state(
        self, history: CaptureHistory, model: type[models.Model], values: Mapping[str, Any],
    ) -> bool:
        """Presence refreshes retain no new evidence; substantive changes keep native capture."""
        return super()._changes_tracked_state(
            history, model,
            {name: value for name, value in values.items() if name not in self.model.observation_fields},
        )

    def absence_eligible(self) -> Self:
        """Roots, and children whose parent has absence evidence, may accumulate absence."""

        parents = self.model.objects.filter(absence_count__gt=0)
        return self.filter(Q(parent__isnull=True) | Q(parent_id__in=parents.values("pk"))).exclude(
            status=LinkStatus.TOMBSTONE,
        )

    def unseen_since(self, started: datetime) -> Self:
        """Rows a sweep's enumeration did not observe since it started."""

        return self.filter(Q(last_seen_at__isnull=True) | Q(last_seen_at__lt=started))

    def released(self) -> Self:
        """Links naming no row now: released ones, and ones still bound to a row that is gone.

        A deletion releases its row's push links (:meth:`RecordLink.teardown_for_target`)
        only if one names the row when the delete reads them. A delete that locked
        nothing (a cascade Django's collector reaches) can lose the row after a push
        bound its link meanwhile, and that link keeps naming the missing row. One
        anti-join per target content type finds it, the pointer cast to the target's
        key so the key's index answers. A link whose target model is no longer
        installed stays bound.
        """

        gone = Q(target_object_id=None)
        bound = self.exclude(target_object_id=None).order_by().values_list("target_content_type_id", flat=True)
        for content_type_id in sorted(bound.distinct()):
            model = ContentType.objects.get_for_id(content_type_id).model_class()
            if model is None:
                continue
            present = model._base_manager.filter(pk=Cast(OuterRef("target_object_id"), output_field=model._meta.pk))
            gone |= Q(~Exists(present), target_content_type_id=content_type_id)
        return self.filter(gone)

    @staticmethod
    def observing_rule(path: str = "") -> Q:
        """The observing rule on the link at ``path`` (``"container__"`` from a stream): not tombstoned or withdrawn."""

        return Q(**{f"{path}tombstoned_at__isnull": True}) & ~Q(
            **{f"{path}status__in": (LinkStatus.TOMBSTONE, LinkStatus.WITHDRAWN)}
        )

    @classmethod
    def live_container_rule(cls, path: str = "") -> Q:
        """The live-container rule on the link at ``path``: observing, bound to a target, no absence counted."""

        return cls.observing_rule(path) & Q(**{f"{path}target_object_id__isnull": False, f"{path}absence_count": 0})

    def observing(self) -> Self:
        """Identities that still observe their target: neither tombstoned nor withdrawn.

        A container that stops observing retires the child streams it holds.
        """

        return self.filter(self.observing_rule())

    def live_containers(self) -> Self:
        """Links that can hold a child stream now: observing, bound to a target and seen in full.

        The one rule for declaring, opening and reopening a child stream. A
        container whose absence is being counted only pauses its child: it is not
        live, yet still observing, so the child is neither declared nor retired.
        """

        return self.filter(self.live_container_rule())

    def containers_of(self, bridge: models.Model, key: str) -> Self:
        """The live container links of ``bridge``'s ``key`` stream, in key order, each with its stream.

        Links follow their stream's current generation, so the key selects them.
        """

        return (
            self.filter(stream__integration_id=bridge.pk, stream__key=key)
            .live_containers()
            .select_related("stream")
            .order_by("external_key")
        )

    def absence_candidates(self, *, started: datetime, children: bool) -> Self:
        """Select a sweep's unseen roots, or the children of the roots it found missing."""

        rows = self.absence_eligible()
        if not children:
            return rows.filter(parent__isnull=True).unseen_since(started)
        parents = self.filter(parent__isnull=True, absence_count__gt=0).unseen_since(started)
        return rows.filter(parent_id__in=parents.values("pk"))

    def with_sync_evidence(self, *, source_payload: bool = False) -> Self:
        """Load the protected application projection; state is already on the link.

        ``source_payload`` also loads the link's latest observation, for a caller
        that compares it with a new one.
        """
        deferred = ("mapped_payload", "applied_base__source_payload")
        return self.select_related("applied_base", "parent", "stream").defer(
            *deferred if source_payload else ("source_payload", *deferred)
        )

    def with_open_failures(self, *, include_source: bool = False) -> Self:
        """Select open-state owners; include retained sources only for their readable labels."""
        return (
            self.filter(Q(status=LinkStatus.FAILED) | Q(outbox_state__isnull=False))
            .order_by("pk")
            .only(
                "stream_id",
                "parent_id",
                "external_key",
                "pinned",
                "status",
                "inbound",
                "outbox_state",
                "outbox_retry_at",
                "outbox_last_error",
                *(("source_payload",) if include_source else ()),
            )
        )

    def open_failures(self) -> tuple[SyncFailure, ...]:
        """Project state after the caller's actor-scoped link selection."""
        return tuple(
            row
            for link in self.with_open_failures().select_related("stream").iterator(chunk_size=500)
            for row in link.failures(open_only=True)
        )

    def rescan(
        self, *, limit: int, due_by: datetime | None = None, exclude_ids: Collection[str] = (),
    ) -> tuple[SyncFailure, ...]:
        """Bound unpinned inbound failures due by ``due_by`` (now), excluding conflicted aggregates.

        A pinned root also withholds its children. Read in aggregate order so a
        child's conflict is checked before admitting its parent, then stop once
        the bound is met instead of projecting every open failure. Pinned children
        still contribute conflicts, even though their own failures cannot retry.
        Excluded failure IDs do not consume the bound; their aggregate's conflicts
        still withhold every retry, including failures not yet selected.
        """
        if limit < 1:
            raise ValueError("A failure rescan limit must be positive.")
        links = (
            self.with_open_failures()
            .filter(Q(pinned=False) | Q(parent__isnull=False))
            .exclude(parent__pinned=True)
            .select_related("stream")
            .order_by(Coalesce("parent_id", "pk"), "pk")
        )
        due_by = due_by or timezone.now()
        candidates = []
        for _root, aggregate in groupby(links.iterator(chunk_size=500), key=lambda link: link.parent_id or link.pk):
            failures = [(link, link.failures(open_only=True)) for link in aggregate]
            if any(row.kind == SyncFailureKind.CONFLICT for _link, rows in failures for row in rows):
                continue
            for link, rows in failures:
                if link.pinned:
                    continue
                for row in rows:
                    if (
                        row.slot is not None
                        and row.id not in exclude_ids
                        and row.kind != SyncFailureKind.REMOTE_REJECTED
                        and (row.retry_at is None or row.retry_at <= due_by)
                    ):
                        candidates.append(row)
                        if len(candidates) == limit:
                            return tuple(candidates)
        return tuple(candidates)


_RecordLinkManagerBase = AngeeHistoryManager.from_queryset(RecordLinkQuerySet)


def _held_version(mapping_version: int, version: str | None) -> str:
    """Return the stored form of a local version, framed by the mapping version that projected it; ``""`` for none."""

    return f"{mapping_version}:{version}" if version else ""


class RecordLinkManager[RecordLinkT: RecordLink](_RecordLinkManagerBase[RecordLinkT]):
    """Own replica identity, applied bases and count-based absence policy."""

    def observe(
        self,
        stream: Any,
        external_key: str,
        *,
        remote_version: str | None = None,
        source_payload: Any = UNSET,
        source_hash: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        parent: Any = UNSET,
        target: Any = UNSET,
    ) -> Any:
        """Retain identity without advancing applied bases.

        A child belongs to one root link in the same stream. Omitted bindings
        remain unchanged; ``target=None`` withdraws the projection explicitly.
        Only changed columns are written. Presence-only refreshes use the captured
        queryset's telemetry policy: no save signals, history or new application base.
        """

        with system_context(reason="integrate.record.observe"), transaction.atomic():
            stream = type(stream).objects.lock_current(stream)
            if stream.kind != StreamKind.RECORD_REPLICA:
                raise ValidationError("Event feeds do not create record links.")
            link, _ = self.lock_if_supported().get_or_create(stream=stream, external_key=external_key)
            fields = (
                "status", "source_payload", "source_hash", "remote_version", "last_seen_at",
                "last_verified_generation", "absence_count", "metadata", "parent_id",
                "target_content_type_id", "target_object_id",
            )
            before = {name: getattr(link, name) for name in fields}
            if parent is not UNSET:
                if parent is not None:
                    parent = self.filter(pk=parent.pk).lock_if_supported().get()
                    if parent.stream_id != stream.pk or parent.parent_id is not None or parent.pk == link.pk:
                        raise ValidationError("A record parent must be another root link in the same stream.")
                    if self.filter(parent=link).exists():
                        raise ValidationError("A root with children cannot become a child link.")
                parent_id = None if parent is None else parent.pk
                if link.parent_id is not None and link.parent_id != parent_id:
                    raise ValidationError("A record link's aggregate parent is immutable.")
                link.parent_id = parent_id
            if (
                remote_version is not None
                and remote_version != link.remote_version
                and link.status != LinkStatus.FAILED
            ):
                link.status = LinkStatus.OBSERVED
            if remote_version is not None:
                link.remote_version = remote_version
            if source_payload is not UNSET:
                link.source_payload = source_payload
            if source_hash is not None:
                link.source_hash = source_hash
            # The application facts and protected base never change here.
            link.last_seen_at = timezone.now()
            link.last_verified_generation = stream.generation
            link.absence_count = 0
            if metadata is not None:
                link.metadata = dict(metadata)
            if target is not UNSET:
                self._set_target(link, target)
                if target is None:
                    link.status = LinkStatus.WITHDRAWN
            link.update_sync_status()
            changed = {}
            for name in fields:
                value = getattr(link, name)
                equal = (
                    json_equal(before[name], value) if name in {"source_payload", "metadata"} else before[name] == value
                )
                if not equal:
                    changed[name] = value
            if changed.keys() - link.observation_fields:
                link.save(update_fields=[*changed, "updated_at"])
            elif changed:
                self.filter(pk=link.pk).update(**changed)
            return link

    def release_target(self, link: Any) -> Any:
        """Let the bound row go while its domain owner rebuilds it under the same identity.

        A retained reference blocks the row's deletion (declared edge teardown), so an
        adapter whose owner deletes and recreates rows releases the pointer first and
        binds the rebuilt row through ``observe``. Status, evidence and history stay:
        this is not a withdrawal, the identity is still current.
        """

        self.release_targets(self.filter(pk=link.pk))
        link.target_content_type_id = link.target_object_id = None
        link.target = None
        return link

    def release_pushes(self, target: models.Model) -> int:
        """Let ``target`` go from the push links naming it, so each push writes its removal; return how many.

        A row a push link names is the local side of what it publishes. Once it is
        deleted (:meth:`RecordLink.teardown_for_target`), or no longer the record a
        link names, its push links release it, and ``push_stream`` yields each
        released link's removal. A link that holds the row
        (:meth:`RecordLink.live_reference_filter`) stays bound; this never refuses.
        It opens no transaction, so a delete with links takes no extra savepoint.
        Call inside the transaction that deletes or moves the row, holding the
        row's lock (its deletion's ``lock_for_delete``, or the lock a move took
        before changing the row): a push reflecting its write locks the row before
        binding its link (:meth:`lock_target`), so it either binds first and is
        released here, or waits and then finds the row gone or moved. The row is
        locked again here (a plain ``Model.delete()`` took no lock), then its
        links, the order that push takes them.
        """

        content_type, object_id = generic_pointer_target(target)
        pushed = self.model._base_manager.filter(target_content_type=content_type, target_object_id=object_id)
        self.lock_target(target)
        return self.release_targets(pushed.exclude(self.model.live_reference_filter(principal=None)))

    def lock_target(self, target: models.Model) -> bool:
        """Lock a row links name, in its model's delete order; return whether the row is still there.

        An Angee model is locked through its ``lock_for_delete`` hook (its domain
        locks, then the row), the order its deletion takes before the teardown
        releases its push links (:meth:`release_pushes`); any other model, its row
        and multi-table parents. Either way the row is read through its base
        manager: a row its default manager hides is still there. Lock the row
        before its links.
        """

        model = type(target)
        if isinstance(target, AngeeModel):
            return target.lock_for_delete(queryset=model._base_manager.all()) is not None
        return row_lock_queryset(model).filter(pk=target.pk).exists()

    def release_targets(self, links: models.QuerySet[Any]) -> int:
        """Let every row ``links`` binds go at once, as :meth:`release_target` lets one go; return how many.

        For a domain owner that purges a whole replica (an unsubscribed source's
        records): one tracked update, the rows locked in primary-key order first.
        Status, evidence and history stay.
        """

        with system_context(reason="integrate.record.release_targets"), transaction.atomic():
            bound = self.filter(pk__in=links.values("pk")).exclude(target_object_id=None).order_by("pk")
            ids = list(bound.lock_if_supported().values_list("pk", flat=True))
            return self.filter(pk__in=ids).update(
                target_content_type=None, target_object_id=None, updated_at=timezone.now()
            )

    def with_local_versions(self, rows: models.QuerySet[Any], *, context: str = "") -> models.QuerySet[Any]:
        """Annotate ``rows`` with their ``local_version``: their current version under ``context``, else ``NULL``.

        The version of a projection that reads only the row's own tracked columns
        and ``context`` (what else it reads, such as its container's zone): every
        tracked write of the row gives it a new one (``ModelHistory.current_version``),
        and a changed ``context`` changes every row's. ``context`` enters as its
        digest, so a version stays within ``LOCAL_VERSION_LENGTH`` whatever it is.
        A projection that reads other rows needs a version of its own. Yield each
        row's with its projection (``LocalChange.local_version``), read in the same
        statement; ``NULL`` (``None``) is a row without a version yet, which a push
        baselines (:meth:`settle`).
        """

        history = model_history(rows.model)
        if history is None:
            return rows.annotate(local_version=Value(None, output_field=models.CharField()))
        prefix = Value(f"{canonical_json_sha256(context)}@")
        version = Concat(prefix, history.current_version(rows.model), output_field=models.CharField())
        # Without a version the concatenation is the bare prefix, which names no state: NULL.
        return rows.annotate(local_version=NullIf(version, prefix))

    def changed_since_base(self, stream: Any, rows: models.QuerySet[Any]) -> models.QuerySet[Any]:
        """Narrow ``rows`` to those that changed since a link of ``stream`` last held them, by local version.

        ``rows`` carry each row's current version as their ``local_version``
        annotation (:meth:`with_local_versions`; ``NULL`` without one), the version
        a push adapter yields with its projection (``LocalChange.local_version``).
        A row a link of the stream names at that version, under the stream's
        mapping version, is unchanged since that link's base and is left out; a
        new row, a row without a version, and every row after a mapping change
        stay. One ``NOT EXISTS`` per row, on the link's target index.

        While the stream's sweep is due (``SyncStream.sweep_due``) every row stays:
        the push compares them all, so what no version names (a projection change
        without a mapping version bump, a write that skipped history capture) still
        converges once per ``reconcile_interval``.
        """

        if stream.sweep_due():
            return rows
        held = self.model._base_manager.filter(
            stream=stream,
            target_content_type=ContentType.objects.get_for_model(generic_pointer_model(rows.model)),
            target_object_id=Cast(OuterRef("pk"), models.CharField()),
            # The stored form (``_held_version``); a row without a version matches no stored one.
            local_version=Concat(
                Value(f"{stream.mapping_version}:"), OuterRef("local_version"), output_field=models.CharField()
            ),
        )
        return rows.exclude(Exists(held))

    def settle(self, stream: Any, unchanged: Iterable[tuple[Any, Any]]) -> int:
        """Record what a push learned of local changes equal to their link's base; return how many links moved.

        ``unchanged`` pairs a link, read with its base, with a ``LocalChange`` whose
        projection equals that base (``push_candidates``). A change read at a newer
        local version advances its link's (``RecordLink.local_version``), in one
        statement conditional on each link's base: a link whose base moved since
        keeps its version. A row read without a version (``None``: written before
        its history, or its history pruned) gets its baseline
        (``ModelHistory.record_missing_baselines``), so the next push reads it once
        more at that version and settles it.
        """

        moves: dict[Any, tuple[Any, str]] = {}
        unversioned: dict[type[models.Model], list[Any]] = {}
        for link, change in unchanged:
            held = _held_version(stream.mapping_version, change.local_version)
            if held and held != link.local_version:
                moves[link.pk] = (link.applied_base_id, held)
            elif change.local_version is None and change.target is not None:
                model = type(change.target)._meta.concrete_model or type(change.target)
                unversioned.setdefault(model, []).append(change.target.pk)
        with system_context(reason="integrate.record.settle"):
            for model, keys in unversioned.items():
                if (history := model_history(model)) is not None:
                    history.record_missing_baselines(model, keys)
            if not moves:
                return 0
            bases = Q(*(Q(pk=pk, applied_base_id=base) for pk, (base, _held) in moves.items()), _connector=Q.OR)
            versions = [When(pk=pk, then=Value(held)) for pk, (_base, held) in moves.items()]
            return self.filter(bases).update(local_version=Case(*versions, output_field=models.CharField()))

    def promote(
        self,
        link: Any,
        *,
        source_payload: Any,
        source_hash: str,
        mapped_payload: Any,
        mapping_version: int = 1,
        dependency_digest: str = "",
        target: Any = UNSET,
        remote_version: str = "",
        origin: str = "remote",
        tombstone: bool = False,
        local_version: str | None = "",
    ) -> Any:
        """Append applied evidence and pin its base; the driver owns promotion.

        Adapters return their evidence to the driver, never promote its link
        themselves. Omit ``target`` to retain its binding; pass ``None`` to clear
        it and retain a WITHDRAWN identity. ``local_version`` is the version of the
        local state ``mapped_payload`` was read from (a push's write); any other
        promotion clears the link's, so a held version always projects its base.
        """

        with system_context(reason="integrate.record.promote"), transaction.atomic():
            locked = self.filter(pk=link.pk).lock_if_supported().get()
            previous = locked.applied_base
            if mapped_payload is UNSET:
                mapped_payload = previous.mapped_payload if previous is not None else {}
            locked.source_payload = {} if source_payload is None else source_payload
            locked.source_hash, locked.mapped_payload = source_hash, mapped_payload
            locked.mapping_version, locked.dependency_digest = mapping_version, dependency_digest
            locked.applied_at = timezone.now()
            if target is not UNSET:
                self._set_target(locked, target)
            locked.remote_version, locked.origin, locked.status = remote_version, origin, LinkStatus.CURRENT
            locked.local_version = _held_version(mapping_version, local_version)
            if target is None:
                locked.status = LinkStatus.WITHDRAWN
            locked.tombstoned_at = timezone.now() if tombstone else None
            if tombstone:
                locked.status = LinkStatus.TOMBSTONE
            fields = [
                "source_payload",
                "source_hash",
                "mapped_payload",
                "mapping_version",
                "dependency_digest",
                "applied_at",
                "target_content_type_id",
                "target_object_id",
                "remote_version",
                "local_version",
                "origin",
                "status",
                "tombstoned_at",
            ]
            locked.update_sync_status()
            application = None
            context = current_changeset()

            def pin_application(instance: Any, history_instance: Any, **kwargs: Any) -> None:
                nonlocal application
                if instance.pk == locked.pk and current_changeset() is context:
                    application = history_instance
                    locked.applied_base = history_instance
                    # This pointer completes the application save, not a new observation.
                    locked.save_without_historical_record(update_fields=["applied_base"])

            sender = locked.history.model
            post_create_historical_record.connect(pin_application, sender=sender, weak=False)
            try:
                locked.save(update_fields=[*fields, "updated_at"])
            finally:
                post_create_historical_record.disconnect(pin_application, sender=sender)
            if application is None:
                raise RuntimeError("Application save did not create its historical evidence.")
            self._set_target(link, locked.target if target is UNSET else target)
            for field in [*fields, "applied_base"]:
                setattr(link, field, getattr(locked, field))
            return application

    def _set_target(self, link: Any, target: models.Model | None) -> None:
        if target is not None and target.pk is None:
            raise ValidationError("A record target must be saved.")
        link.target = target
        if target is not None:
            # Provenance names any applied row, a plain domain sink included.
            link.target_content_type, object_id = generic_pointer_target(target)
            link.target_object_id = str(object_id)

    def bind_target(self, link: Any, target: models.Model) -> None:
        """Bind the source before assertion admission inside its application transaction.

        The driver's promotion records this binding in the application snapshot.
        Like applied_base, this completes that write without a pointer-only snapshot.
        """

        if not connection.in_atomic_block or not is_sudo():
            raise PermissionDenied("Target binding requires the trusted application transaction.")
        self._set_target(link, target)
        with system_context(reason="integrate.record.bind_target"):
            copy(link).sudo(reason="integrate.record.bind_target").save_without_historical_record(
                update_fields=("target_content_type", "target_object_id")
            )

    def revalidate(self, link: Any, *, target: Any = UNSET) -> Any:
        """Restore a verified identity without advancing its application base.

        A link already current on the same target is left unsaved: the delivery's
        observation recorded it, and a save would repeat that snapshot in history.
        """
        if not connection.in_atomic_block or not is_sudo():
            raise PermissionDenied("Revalidation requires the trusted application transaction.")
        fields = ("target_content_type_id", "target_object_id", "status", "tombstoned_at")
        locked = self.lock_if_supported().get(pk=link.pk)
        before = [getattr(locked, name) for name in fields]
        if target is not UNSET:
            self._set_target(locked, target)
        locked.status = LinkStatus.CURRENT
        locked.tombstoned_at = None
        locked.update_sync_status()
        if [getattr(locked, name) for name in fields] != before:
            with system_context(reason="integrate.record.revalidate"):
                writer = copy(locked).sudo(reason="integrate.record.revalidate")
                writer.save(
                    update_fields=["target_content_type", "target_object_id", "status", "tombstoned_at", "updated_at"]
                )
                locked.updated_at = writer.updated_at
        self._set_target(link, locked.target if target is UNSET else target)
        for name in fields:
            setattr(link, name, getattr(locked, name))
        return locked

    def mark_absent(self, stream: Any, keys: Iterable[str], *, confirmed: bool = False) -> tuple[Any, ...]:
        """Count a bounded batch of missing keys; return the links whose status the absence changed.

        Children may be included only after their parent has absence evidence;
        the sweep supplies bounded child batches after marking missing roots.
        A link turns UNAVAILABLE, then TOMBSTONE once its count reaches the
        stream's ``absence_threshold``; a failed link counts but keeps its status.
        A ``confirmed`` absence (its container is gone) closes the link's open
        failures, conflicts included, and tombstones it at once, so a retired
        stream keeps no open failure. The returned transitions are what the
        adapter's ``on_absent`` receives.
        """

        with system_context(reason="integrate.record.mark_absent"), transaction.atomic():
            stream = type(stream).objects.lock_current(stream)
            rows = (
                self.filter(stream=stream, external_key__in=tuple(keys))
                .absence_eligible()
                .order_by("pk")
                .lock_if_supported()
            )
            changed = []
            for link in rows:
                previous = link.status
                if confirmed:
                    for failure in link.failures(open_only=True):
                        link.resolve_failure(failure.slot, conflict=True)
                link.absence_count += 1
                if link.status != LinkStatus.FAILED:
                    link.status = LinkStatus.UNAVAILABLE
                    if confirmed or link.absence_count >= stream.absence_threshold:
                        link.status, link.tombstoned_at = LinkStatus.TOMBSTONE, timezone.now()
                link.save(update_fields=["absence_count", "status", "tombstoned_at", "updated_at"])
                if link.status != previous:
                    changed.append(link)
            return tuple(changed)

    def tombstone(self, link: Any) -> Any:
        """Retain a confirmed remote deletion; never delete the identity."""

        with system_context(reason="integrate.record.tombstone"), transaction.atomic():
            locked = self.filter(pk=link.pk).lock_if_supported().get()
            if locked.status != LinkStatus.TOMBSTONE:
                locked.status, locked.tombstoned_at = LinkStatus.TOMBSTONE, timezone.now()
                locked.save(update_fields=["status", "tombstoned_at", "updated_at"])
            link.status, link.tombstoned_at = locked.status, locked.tombstoned_at
            return link


class RecordLink(
    RecordRefMixin, SyncStateMixin, AuditMixin, HistoryMixin, StatementLinkMixin, AngeeDataModel, concrete=True
):
    """A remote identity retaining observations, application facts and run state.

    ``applied_base`` pins this link's own historical application snapshot; an
    observation never advances it. Its protected FK keeps the active comparison
    base out of native history pruning. ``pinned`` withholds automatic updates.
    :meth:`RecordLinkManager.promote` is the only writer of ``applied_base``, and
    the held ``local_version`` relies on it: every promotion sets or clears that
    version with the base, and :meth:`RecordLinkManager.settle` advances it only
    while the base it compared is still the applied one.

    ``inbound`` retains a list of failures, including closed evidence. Each entry
    carries kind, code, source_hash, mapping_version, details, status, attempts,
    retry_at, resolved_at, created_at and updated_at. Times are ISO 8601 strings
    or null. Several open failure identities can coexist; resolution updates an
    entry instead of removing it. History captures each change to the list.
    ``outbox_last_error`` retains the same evidence shape for the latest refused
    or failed write; a null outbox state means no write is pending.
    """

    system_written = ('create', 'update', 'delete')
    system_write_reasons = (
        "integrate.record.observe",
        "integrate.record.bind_target",
        "integrate.record.revalidate",
        "integrate.record.release_targets",
        "integrate.record.settle",
        "integrate.record.promote",
        "integrate.record.mark_absent",
        "integrate.record.tombstone",
        "integrate.record.failure",
        "integrate.record.pin",
        "integrate.record.resolve_conflict",
        "integrate.link_evidence_move",
        "integrate.stream.bump_generation",
        "integrate.stream.advance",
        "integrate.stream.cycle",
        "integrate.stream.push",
        "integrate.stream.reconcile",
        "integrate.run_bridge_session",
        "merge",
    )

    # A link's history is sync evidence read through its target: no timeline of its own.
    timeline_subject = False
    history = ModelHistory(inherit=True, excluded_fields=("local_version",))
    observation_fields: ClassVar[frozenset[str]] = frozenset({"last_seen_at", "last_verified_generation"})
    """Presence telemetry: refreshing only these columns creates no history or save hooks.

    They remain in real-change snapshots; absence counts and status transitions
    are evidence and retain their normal save lifecycle.
    """

    merge_policy = MergePolicy.MOVE
    accepts_any_record_target = True
    sqid_prefix = "rlk_"
    authority_related = ("stream",)
    stream = models.ForeignKey("integrate.SyncStream", on_delete=models.PROTECT, related_name="links")

    presentation_related: ClassVar[tuple[str, ...]] = ("stream__integration",)

    def statement_target_keys(self) -> set[tuple[int, str]]:
        """Canonical targets this persisted receipt can substantiate: its own and its aggregate's.

        A mapper that applies one remote record to several local rows retains each
        further target on a child link of this receipt; the record stays the evidence
        for all of them. Protocol addons may add targets from their own retained
        associations. The statement writer always calls this on a freshly loaded receipt.
        """

        children = (
            type(self)
            ._base_manager.filter(
                parent=self,
                target_content_type__isnull=False,
                target_object_id__isnull=False,
            )
            .values_list("target_content_type_id", "target_object_id")
        )
        targets = cast(set[tuple[int, str]], set(children))
        if self.target_content_type_id is not None and self.target_object_id is not None:
            targets.add((self.target_content_type_id, self.target_object_id))
        return targets

    def authorize_statement(self, subject: Any, source: SubjectRef) -> None:
        """An audited import may assert only about a target its own persisted receipt links.

        Those targets are :meth:`statement_target_keys`: the receipt's own target
        and the targets of its aggregate's child links, which a mapper that
        applies one remote record to several local rows retains, all read from
        the stored receipt. The import's integration must be the receipt
        stream's, and the receipt's recorded asserter. This grants no row
        read/write access to an integration principal. Human assertions keep the
        ordinary subject-write and evidence-read checks.
        """

        if StatementSourceMixin.is_trusted_system_source(source):
            stored = type(self)._base_manager.select_related("stream__integration").get(pk=self.pk)
            targets = {
                (content_type.pk, str(object_id))
                for content_type, object_id in map(generic_pointer_target, subject.statement_link_targets())
            }
            if (
                source == to_subject_ref(stored.stream.integration)
                and str(source) == stored.asserted_by
                and bool(stored.statement_target_keys() & targets)
            ):
                return
            raise PermissionDenied("An import must cite its own persisted link to the asserted subject.")
        super().authorize_statement(subject, source)

    @property
    def statement_source_label(self) -> str:
        """Name the connection and stream retaining this remote statement evidence."""

        stream = self.stream
        stream_name = f"{stream.key} ({stream.partition})" if stream.partition else stream.key
        return f"{record_display_label(stream.integration)} · {stream_name} · {self.external_key}"

    @property
    def authoritative(self) -> bool:
        """The stream decides authority for every statement this link backs."""

        return bool(self.stream.authoritative)

    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT, related_name="children")
    external_key = models.CharField(max_length=EXTERNAL_KEY_LENGTH)
    asserted_by = models.TextField(blank=True, editable=False)
    target_content_type = models.ForeignKey(
        ContentType, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    target_object_id = models.CharField(max_length=255, null=True, blank=True)
    target = GenericForeignKey("target_content_type", "target_object_id")
    status = StateField(choices_enum=LinkStatus, default=LinkStatus.OBSERVED)
    source_payload = models.JSONField(default=dict, blank=True)
    source_hash = models.CharField(max_length=64, blank=True)
    mapped_payload = models.JSONField(default=dict, blank=True, null=True)
    mapping_version = models.PositiveIntegerField(default=1)
    dependency_digest = models.CharField(max_length=64, blank=True)
    applied_at = models.DateTimeField(null=True, blank=True)
    applied_base = models.ForeignKey(
        "integrate.HistoricalRecordLink", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    pinned = models.BooleanField(default=False)
    outbox_state = StateField(choices_enum=OutboxState, null=True, blank=True)
    outbox_retry_at = models.DateTimeField(null=True, blank=True)
    outbox_last_error = models.JSONField(default=dict, blank=True)
    remote_version = models.CharField(max_length=512, blank=True)
    local_version = models.CharField(max_length=255, blank=True, default="", db_default="")
    """The local version (``LocalChange.local_version``) whose projection the applied base holds; ``""``: unknown.

    A push records the version it read with what it wrote; any other promotion
    clears it; :meth:`RecordLinkManager.settle` advances it when a newer version
    still projects the base. Stored framed by the mapping version that projected
    it, so a mapping change reads every row again; a version is at most
    ``LOCAL_VERSION_LENGTH`` long, so its framed form fits. It advances without a
    new base, so the link's history leaves it out. The database default is the
    unknown version, so a release before this column still creates links.
    """
    origin = models.CharField(max_length=16, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    last_verified_generation = models.PositiveIntegerField(default=0)
    absence_count = models.PositiveIntegerField(default=0)
    metadata = models.JSONField(default=dict, blank=True)
    tombstoned_at = models.DateTimeField(null=True, blank=True)
    objects = RecordLinkManager()
    unscoped_objects = AngeeHistoryUnscopedManager()

    def __str__(self) -> str:
        """Label this remote identity by its external key."""

        return self.external_key

    @classmethod
    def live_reference_filter(cls, *, principal: SubjectRef | None) -> Q:
        """Select the links that hold their target: every link but a push stream's.

        A push link names the local row its stream publishes, not a remote record
        Angee keeps: deleting the row releases it (:meth:`teardown_for_target`) and the
        push writes the removal. A pull or two-way link keeps its row.
        """

        del principal
        return ~Q(stream__direction=StreamDirection.PUSH)

    @classmethod
    def blocks_target_delete(cls, target: type[models.Model]) -> bool:
        """A link the live filter keeps blocks its target's deletion, before :meth:`teardown_for_target` runs."""

        del target
        return True

    @classmethod
    def teardown_for_target(cls, target: models.Model) -> None:
        """Release the push links naming a deleted row (``release_pushes``); this never refuses.

        Base runs it inside the deleting transaction, which ``release_pushes``
        requires (a direct caller opens one); the deleter holds the row's lock
        (``lock_for_delete``), else ``release_pushes`` takes it.
        """

        cls.objects.release_pushes(target)

    @property
    def failure_stream(self) -> SyncStream:
        return self.stream

    @property
    def root_link(self) -> RecordLink:
        """The root of this link's aggregate: its parent, or the link itself when it has none.

        A child link's key names a part of its root's remote record, so the
        root's key is the identity the provider knows.
        """

        parent = self.parent
        return self if parent is None else parent

    @property
    def source_url(self) -> str | None:
        """Provider URL projected through the connection's implementation."""

        return cast(Bridge, self.stream.integration.concrete_capability()).source_url(self)

    @property
    def source_label(self) -> str:
        """Provider-owned human label for this retained identity."""

        return cast(Bridge, self.stream.integration.concrete_capability()).source_label(self)

    def _lock_sync_state(self) -> Self:
        """Follow a link's current epoch before fencing a retained failure mutation."""
        self.refresh_from_db(fields=("stream",))
        return super()._lock_sync_state()

    def failures(self, *, open_only: bool = False) -> tuple[SyncFailure, ...]:
        rows = list(super().failures(open_only=open_only))
        if self.outbox_last_error:
            row = SyncFailure.from_state(self, None, self.outbox_last_error)
            if not open_only or row.is_open:
                rows.append(row)
        return tuple(rows)

    def asserting_source(self) -> SubjectRef:
        """The principal this link's observations assert as: its retained stamp, else its integration."""

        return SubjectRef.parse(self.asserted_by) if self.asserted_by else to_subject_ref(self.stream.integration)

    def withdraw_statements(self) -> int:
        """Withdraw the source assertions no other link of the source still evidences.

        One source can observe a record through several links (an instance behind
        several company streams, a contact in two address books) while each of its
        assertions names one of them. While another of the source's links still
        observes the record, the assertions move to it through the shared reference
        move, which keeps them asserted; the last link's tombstone withdraws them.
        Two siblings tombstoned at once could otherwise move the assertions onto each
        other: this relies on the bridge advisory lock, held by every sync job, webhook
        landing and live session of the source's integration, to serialize them.
        """

        source = self.asserting_source()
        statements = [
            (reference, statement_model)
            for reference in references(type(self))
            if issubclass(statement_model := reference.model, Statement) and reference.columns == ("link",)
        ]
        observing = (
            type(self)
            .objects.sudo(reason="integrate.link_evidence_siblings")
            .filter(target_content_type_id=self.target_content_type_id, target_object_id=self.target_object_id)
            .observing()
            .exclude(pk=self.pk)
            .select_related("stream__integration")
            .order_by("pk")
        )
        targeted = self.target_content_type_id is not None and bool(self.target_object_id)
        sibling = next((link for link in observing if link.asserting_source() == source), None) if targeted else None
        if sibling is None:
            return sum(
                statement_model.objects.withdraw(source, link=self) for _reference, statement_model in statements
            )
        with system_context(reason="integrate.link_evidence_move"):
            for reference, _statement_model in statements:
                rows = reference.rows(self).filter(asserted_by=str(source))
                if rows.exists():
                    reference.move(rows, survivor=sibling)
        return 0

    def update_sync_status(self) -> None:
        """Open failures dominate observation/application status until resolved."""
        if self.failures(open_only=True):
            self.status = LinkStatus.FAILED
        elif self.status == LinkStatus.FAILED:
            if self.tombstoned_at is not None:
                self.status = LinkStatus.TOMBSTONE
            else:
                self.status = LinkStatus.CURRENT if self.applied_base_id else LinkStatus.OBSERVED

    def on_sync_state_saved(self, locked: Self) -> None:
        """Record an authorized failure decision under the integration writer."""

        locked.update_sync_status()
        fields = ["inbound", "outbox_state", "outbox_retry_at", "outbox_last_error", "status", "updated_at"]
        if system_write_reason(locked) is None:
            locked.require_access("write", instance_actor(self))
        with system_context(reason="integrate.record.failure"):
            writer = copy(locked).sudo(reason="integrate.record.failure")
            writer.save(update_fields=fields)
        for name in fields:
            setattr(self, name, getattr(writer, name))

    def record_failure(
        self,
        *,
        kind: SyncFailureKind,
        code: str,
        source_hash: str = "",
        mapping_version: int = 1,
        details: Mapping[str, Any] | None = None,
        outbox: bool = False,
    ) -> SyncFailure:
        """Retain current failure evidence; older versions of the same problem close.

        A link owns one remote identity, so a newer source or mapping supersedes
        the same inbound problem. Conflicts still require an explicit decision;
        stream-level failures may describe distinct events and keep their slots.
        """
        if not outbox:
            with transaction.atomic():
                locked = self._lock_sync_state()
                for prior in locked.failures(open_only=True):
                    if (
                        prior.slot is not None and kind != SyncFailureKind.CONFLICT
                        and (prior.kind, prior.code) == (kind, code)
                        and (prior.source_hash, prior.mapping_version) != (source_hash, mapping_version)
                    ):
                        locked.resolve_failure(prior.slot)
                return super().record_failure(
                    kind=kind, code=code, source_hash=source_hash, mapping_version=mapping_version, details=details
                )
        with transaction.atomic():
            locked = self._lock_sync_state()
            data = deepcopy(locked.outbox_last_error)
            identity = dict(kind=kind, code=code, source_hash=source_hash, mapping_version=mapping_version)
            if data.get("status") == SyncFailureStatus.RESOLVED or any(
                data.get(name) != value for name, value in identity.items()
            ):
                if data and data["status"] != SyncFailureStatus.RESOLVED:
                    locked.resolve_failure(None, conflict=True)
                data = {}
            data = locked._failure_data(
                data, kind=kind, code=code, source_hash=source_hash, mapping_version=mapping_version, details=details
            )
            locked.outbox_last_error, locked.outbox_state = data, OutboxState.REFUSED
            locked.outbox_retry_at = datetime.fromisoformat(data["retry_at"]) if data["retry_at"] else None
            self.on_sync_state_saved(locked)
            return SyncFailure.from_state(self, None, data)

    def resolve_applied(self) -> None:
        """Successful application resolves refusals while retaining explicit conflicts."""

        for failure in self.failures(open_only=True):
            if failure.kind != SyncFailureKind.CONFLICT:
                failure.resolve()

    def _transition_failure(self, slot: int | None, *, retry: bool, conflict: bool = False) -> SyncFailure:
        if slot is not None:
            return super()._transition_failure(slot, retry=retry, conflict=conflict)
        with transaction.atomic():
            locked = self._lock_sync_state()
            data = locked.outbox_last_error
            locked._transition_state(data, retry=retry, conflict=conflict)
            locked.outbox_state = cast(Any, OutboxState.PENDING if retry else None)
            locked.outbox_retry_at = datetime.fromisoformat(data["retry_at"]) if data["retry_at"] else None
            self.on_sync_state_saved(locked)
            return SyncFailure.from_state(self, None, data)

    def resolve_conflict(self, slot: int | None, keep: ConflictKeep) -> SyncFailure:
        """Fresh-read and retain the chosen side of one linked conflict.

        The row decision runs under the stream, owner and link locks. The remote
        read before it and the apply or push after it are adapter I/O, run by the
        stream driver outside the transaction. A follow-through that leaves the
        record unsynchronized reopens the conflict.

        A push stream never applies its remote: keeping the remote there accepts the
        remote's current version, read through the adapter's identity read. It
        becomes the link's applied base, with its ``remote_version``, over the local
        projection as it stands; nothing is copied into the local row. Nothing is
        pushed until the row changes locally again, and that push writes over the
        version accepted here. A remote the adapter still reads, even one it reports
        cancelled, is a live version, not a tombstone. Keeping the remote of a
        removal (the row was deleted locally) keeps the remote record, which no local
        row names any more: the push never writes it again, and it stays unmanaged.
        """

        if keep not in ConflictKeep.values:
            raise ValidationError("Choose remote or local changes.")
        if connection.in_atomic_block:
            raise RuntimeError("Conflict resolution must run outside a database transaction.")
        with system_context(reason="integrate.record.resolve_conflict"):
            link = type(self).objects.with_sync_evidence().get(pk=self.pk)
            row = link.failure_at(slot)
            if row.kind != SyncFailureKind.CONFLICT:
                raise ValidationError("Conflict resolution requires a linked conflict.")
            if not row.is_open:
                return row
            stream = link.stream
            # Neither choice reads or writes the remote while the integration awaits discovery.
            stream.integration.require_discovery_ready()
            if stream.state != StreamState.OPEN:
                raise ValidationError(
                    "Conflicts resolve on an open stream: resync a closed one; a retired one reopens when its"
                    " container returns."
                )
            owner = link.parent if link.parent is not None else link
            adapter = stream.integration.concrete_capability().capability_impl
            keys = frozenset((owner.external_key,))
            resolved = False
            try:
                if not adapter.supports_identity_reads:
                    raise ValidationError("Conflict resolution requires an adapter with identity reads.")
                if stream.resync_required:
                    raise ValidationError("Complete the requested stream baseline before resolving its conflict.")
                if keep == ConflictKeep.LOCAL and (not stream.writes_back or not stream.has_completed_baseline()):
                    raise ValidationError("Keeping local changes requires a completed writable baseline.")
                precondition = owner.sync_precondition
                accepts_remote = keep == ConflictKeep.REMOTE and stream.direction == StreamDirection.PUSH
                remote = (
                    read_stream_keys(adapter, stream, tuple(keys))[0]
                    if keep == ConflictKeep.LOCAL or accepts_remote
                    else None
                )
                # The local side as it stands: a change the push would write, else the base it already matches.
                local = (
                    next((change for change, _link in push_candidates(stream, adapter, keys)), None)
                    if accepts_remote
                    else None
                )
                with transaction.atomic():
                    locked_stream = type(stream).objects.lock_current(stream, fenced_to=stream)
                    locked = type(owner).objects.lock_if_supported().get(pk=owner.pk)
                    current_link = type(link).objects.lock_if_supported().get(pk=link.pk)
                    current = current_link.failure_at(slot)
                    if not current.is_open:
                        return current
                    if not locked.sync_precondition_matches(precondition):
                        raise RuntimeError("Record bases changed during conflict resolution; retry the choice.")
                    if remote is not None and accepts_remote:
                        type(locked).objects.promote(
                            locked,
                            source_payload=remote.source_payload,
                            source_hash=remote.source_hash,
                            mapped_payload=UNSET if local is None else local.projection,
                            mapping_version=locked_stream.mapping_version,
                            dependency_digest=locked.dependency_digest,
                            remote_version=remote.remote_version,
                            origin="remote",
                            tombstone=remote.tombstone,
                            local_version="" if local is None else local.local_version,
                        )
                    elif remote is not None:
                        type(locked).objects.observe(
                            stream,
                            locked.external_key,
                            source_payload=remote.source_payload,
                            source_hash=remote.source_hash,
                            remote_version=remote.remote_version,
                        )
                    current_link.resolve_failure(slot, conflict=True)
                resolved = True
                if keep == ConflictKeep.REMOTE and not accepts_remote:
                    prepared = begin_stream_cycle(stream, adapter, force_apply=keys)
                    if prepared.resync_required:
                        raise ValidationError("Complete the requested stream baseline before resolving its conflict.")
                elif keep == ConflictKeep.LOCAL and not push_stream(stream, adapter, external_keys=keys).count:
                    raise ValidationError("The selected local record could not be written; its failure remains open.")
                if type(link).objects.filter(pk__in=(link.pk, owner.pk)).open_failures():
                    raise ValidationError("The record could not be synchronized; its failure remains open.")
                return type(link).objects.get(pk=link.pk).failure_at(slot)
            except Exception:
                if resolved:
                    fresh = type(link).objects.get(pk=link.pk)
                    if not type(link).objects.filter(pk__in=(link.pk, owner.pk)).open_failures():
                        # Reopening restores local state only: a refusal from discovery does not stop it.
                        with exempt_from_discovery():
                            fresh.record_failure(
                                kind=row.kind,
                                code=row.code,
                                source_hash=row.source_hash,
                                mapping_version=row.mapping_version,
                                details=row.details,
                                outbox=slot is None,
                            )
                raise
            finally:
                adapter.close()

    def local_changed(self, projection: Any) -> bool:
        """Compare a JSON-native projection with this link's protected applied base as JSON values (``json_equal``)."""
        if self.applied_base is None:
            return projection is not None
        return not json_equal(self.applied_base.mapped_payload, projection)

    def pin(self) -> None:
        """Withhold automatic inbound application and write-back; a pin is local state, so discovery never holds it."""
        self._set_pinned(True)

    def unpin(self) -> None:
        """Resume automatic synchronization on the next cycle; local state, as :meth:`pin`."""
        self._set_pinned(False)

    def _set_pinned(self, pinned: bool) -> None:
        with exempt_from_discovery(), transaction.atomic():
            locked = self._lock_sync_state()
            locked.pinned = pinned
            fields = ["pinned", "updated_at"]
            if system_write_reason(locked) is None:
                locked.require_access("write", instance_actor(self))
            with system_context(reason="integrate.record.pin"):
                locked.sudo(reason="integrate.record.pin").save(update_fields=fields)
            self.pinned = pinned

    @property
    def write_holds(self) -> tuple[SyncFailure, ...]:
        """Conflicts hold indefinitely; an outbox refusal holds until due."""
        now = timezone.now()
        return tuple(
            row
            for row in self.failures(open_only=True)
            if row.kind == SyncFailureKind.CONFLICT
            or (row.slot is None and row.retry_at is not None and row.retry_at > now)
        )

    @property
    def sync_precondition(self) -> dict[str, Any]:
        """The retained state fenced across an external conditional write."""
        return {
            "applied_base": self.applied_base_id,
            "source_hash": self.source_hash,
            "remote_version": self.remote_version,
        }

    def sync_precondition_matches(self, expected: Mapping[str, Any]) -> bool:
        """Compare the complete owner-defined conditional-write fence."""

        return self.sync_precondition == expected

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Retain the integration's native SubjectRef when the identity is saved."""

        if not self.asserted_by:
            self.asserted_by = str(self.asserting_source())
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = {*kwargs["update_fields"], "asserted_by"}
        super().save(*args, **kwargs)

    class Meta:
        abstract = True
        base_manager_name = "unscoped_objects"
        rebac_resource_type = "integrate/record_link"
        rebac_id_attr = "pk"
        constraints = (models.UniqueConstraint(fields=("stream", "external_key"), name="uniq_stream_record_key"),)
        indexes = (models.Index(fields=("target_content_type", "target_object_id")),)


_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOSTNAME = re.compile(rf"^(?=.{{1,253}}$){_LABEL}(?:\.{_LABEL})*$")
_TOKEN_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,128}$")
_ABSOLUTE_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


class HttpApiConnection(ImplDefaultsMixin, Composable, metaclass=RebacModelBase, inherits="integrate.Integration"):
    """An HTTP API a workflow request sends to: its https base URL, the exact hosts it may reach, and its credential.

    Workflow requests read only :meth:`request_url` and :meth:`auth`. The base URL's
    host is always allowed; ``allowed_hosts`` adds exact names, with no wildcards. A
    connection never reaches a private address. Where requests go follows the
    credential: changing the base URL or the allowed hosts of a connection that holds
    a credential needs write access to that credential, so an editor of the
    connection cannot send its owner's key to another host. A static token's key goes
    in the header or query parameter the connection names, else as a bearer token.
    """

    integration_create_mode: ClassVar[IntegrationCreateMode | None] = IntegrationCreateMode.FORM
    backend_class = ImplClassField(HttpApiImpl, default=HttpApiImpl.key, create_only=True)
    base_url = models.URLField(
        max_length=2048, help_text="The https URL a request path joins, such as https://api.example.com/v1.",
    )
    allowed_hosts = models.JSONField(
        default=list, blank=True,
        help_text="Other exact host names a full URL may use. The base URL's host is always allowed.",
    )
    api_key_header = models.CharField(
        max_length=128, blank=True, default="",
        help_text="The header a static token's key is sent in, such as X-API-Key. Empty sends a bearer token.",
    )
    api_key_query = models.CharField(
        max_length=128, blank=True, default="",
        help_text="The query parameter a static token's key is sent in, for an API that reads its key there.",
    )

    class Meta:
        """Compose a native integration child with inherited access and lifecycle."""

        abstract = True
        verbose_name = "HTTP API connection"
        rebac_resource_type = "integrate/http_api_connection"

    def clean(self) -> None:
        """Require an https base URL, exact host names and header-safe key names; guard the credential's reach."""
        super().clean()
        try:
            parse_http_url(self.base_url or "", secure=True)
        except ValidationError as error:
            raise ValidationError({"base_url": error.messages}) from None
        if not isinstance(self.allowed_hosts, list) or not all(
            isinstance(host, str) and _HOSTNAME.match(host) for host in self.allowed_hosts
        ):
            raise ValidationError(
                {"allowed_hosts": "Allowed hosts must be exact lower-case host names, with no wildcards."},
            )
        for name in ("api_key_header", "api_key_query"):
            value = getattr(self, name)
            if value and not _TOKEN_NAME.match(value):
                raise ValidationError({name: "A key name has only letters, digits and - _ . characters."})
        if self.api_key_header and self.api_key_query:
            raise ValidationError({"api_key_query": "Send the key in a header or a query parameter, not both."})
        self._require_credential_authority()

    def _require_credential_authority(self) -> None:
        """Refuse moving where the credential goes unless the acting user may write that credential."""
        if self._state.adding or self.credential_id is None:
            return
        saved = type(self)._base_manager.filter(pk=self.pk).values("base_url", "allowed_hosts").first()
        if saved is None or (saved["base_url"], saved["allowed_hosts"]) == (self.base_url, self.allowed_hosts):
            return
        actor = instance_actor(self)
        if actor is None or is_sudo():
            return
        credentials = apps.get_model("integrate", "Credential").objects.for_write().with_actor(actor)
        if not credentials.filter(pk=self.credential_id).exists():
            raise PermissionDenied(
                "Changing where this connection sends its credential needs write access to that credential.",
            )

    @property
    def hosts(self) -> frozenset[str]:
        """The hosts a request through this connection may reach."""
        return frozenset([urlsplit(self.base_url).hostname or "", *self.allowed_hosts]) - {""}

    def request_url(self, target: str) -> str:
        """Join a path to the base URL, or accept a full https URL to an allowed host; refuse anything else."""
        if _ABSOLUTE_URL.match(target):
            url = target
        else:
            url = f"{self.base_url.rstrip('/')}/{target.lstrip('/')}" if target else self.base_url
        parts = parse_http_url(url, secure=True)
        if (parts.hostname or "") not in self.hosts:
            raise ValidationError(f"The host {parts.hostname or '(none)'} is not allowed by this connection.")
        return url

    def auth(self) -> tuple[dict[str, str], list[tuple[str, str]]]:
        """Return the credential's auth headers and query parameters; a connection with no credential sends none.

        A static token's key goes in :attr:`api_key_header` or :attr:`api_key_query` when one is named, else
        the credential's own headers (a bearer token, OAuth or basic auth) are sent.
        """
        credential = self.credential
        if credential is None:
            return {}, []
        if credential.kind == CredentialKind.STATIC_TOKEN and self.api_key_header:
            return {self.api_key_header: credential.secret_value()}, []
        if credential.kind == CredentialKind.STATIC_TOKEN and self.api_key_query:
            return {}, [(self.api_key_query, credential.secret_value())]
        return credential.auth_headers(), []
