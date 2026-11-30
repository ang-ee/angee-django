"""IMAP channel connection service.

The optional IMAP addon owns the concrete bridge facts: the ``imap`` backend key,
the IMAP connection config, and the credential needed to sync, a Basic-auth
login or one of the user's OAuth accounts. Base ``messaging`` owns only the
neutral ``Channel`` model and list/detail surface; the provider of an OAuth
account owns its IMAP server and scope (``OAuthProviderType.imap_access``).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.apps import apps
from django.db import transaction
from rebac import system_context

from angee.integrate.credentials import CredentialKind
from angee.integrate.oauth.providers import ImapAccess

Channel = apps.get_model("messaging", "Channel")
Credential = apps.get_model("integrate", "Credential")
OAuthClient = apps.get_model("integrate", "OAuthClient")
Vendor = apps.get_model("integrate", "Vendor")

_IMAP_VENDOR_SLUG = "imap"
_CREDENTIAL_NAME_MAX_LENGTH = 255


class ImapConnectError(ValueError):
    """A safe, actionable IMAP connection input failure."""


def connect_imap_channel(
    user: Any,
    *,
    name: str,
    host: str,
    username: str,
    password: str,
    security: str = "ssl",
    port: int | None = None,
    mailboxes: list[str] | None = None,
    own_addresses: list[str] | None = None,
) -> Any:
    """Create a connected IMAP channel and a channel-scoped Basic-auth credential.

    The typed host is proven before the channel is committed: its connection
    test (``ImapChannelBackend.test_connection``: resolve, dial, log in) runs in
    the creating transaction, so a host that does not resolve or a refused login
    raises the backend's own ``ImapError`` and leaves nothing behind.
    """

    clean_host = str(host).strip()
    if not clean_host:
        raise ImapConnectError("An IMAP host is required.")
    display_name = str(name).strip() or clean_host
    config = _connection_config(
        host=clean_host,
        security=security,
        port=port,
        mailboxes=mailboxes,
        own_addresses=own_addresses,
    )

    with system_context(reason="messaging_integrate_imap.connect"), transaction.atomic():
        channel = Channel.objects.create_disconnected(
            user,
            name=display_name,
            backend_class=_IMAP_VENDOR_SLUG,
            config=config,
        )
        credential = Credential.objects.create_local_credential(
            user,
            kind=CredentialKind.BASIC_AUTH,
            name=credential_name(display_name, channel.sqid),
            material={"username": username, "password": password},
        )
        channel.connect(credential=credential, account=None)
        channel.test_connection()
    return channel


def imap_account_vendors() -> list[Any]:
    """Return the vendors whose ready OAuth client reads mailboxes over IMAP, in slug order.

    A client qualifies when its provider declares IMAP access
    (``OAuthProviderType.imap_access``) and a seeded vendor shares its slug: an
    IMAP channel connects through the client its vendor names.
    """

    with system_context(reason="messaging_integrate_imap.account_vendors"):
        slugs = {client.slug for client in OAuthClient.objects.connectable() if client.provider.imap_access is not None}
        return list(Vendor.objects.filter(slug__in=slugs).order_by("slug"))


def connect_imap_account(user: Any, credential: Any, *, channel: Any = None) -> Any:
    """Connect ``credential``, one of ``user``'s OAuth accounts, as a mailbox read through its provider.

    The mutation finds ``credential`` among the user's connected accounts
    (``CredentialManager.connected_for``). Its provider names the IMAP server and
    the scope (``OAuthProviderType.imap_access``); a provider that names none is
    refused. The channel carries the provider's vendor, whose OAuth client it
    connects through, and reads the provider's server over implicit TLS
    (:func:`provider_config`), so nobody types a host; its login is the account's
    email (``ImapChannelBackend._login``).

    Without ``channel`` a channel named by the account's email is created. With
    one, that IMAP channel is pointed at the account in place, keeping its
    mailboxes and cursors. Either way, a credential other than the one attached
    is admitted by integrate's connect rule (``Integration.require_connect``: the
    owner, with write, while the channel needs an account) and attached through
    ``Integration.attach_credential``, which applies the backend's admission
    (``ImapChannelBackend.credential_blocker``) and the account binding. A
    replaced login stays the owner's credential, as integrate keeps any it
    replaces, and signing in with a password again re-enters it.
    """

    with system_context(reason="messaging_integrate_imap.connect_account"):
        oauth_client = credential.oauth_client if credential.kind == CredentialKind.OAUTH else None
        access = None if oauth_client is None else oauth_client.provider.imap_access
        if oauth_client is None or access is None:
            label = "This account" if oauth_client is None else oauth_client.display_name or oauth_client.slug
            raise ImapConnectError(f"{label} offers no IMAP access. Choose an account of a provider that does.")
        account = credential.external_account
        vendor = Vendor.objects.seeded(oauth_client.slug)
        with transaction.atomic():
            if channel is None:
                channel = Channel.objects.create_disconnected(
                    user,
                    name=(account.email or account.display_name) if account is not None else vendor.display_name,
                    backend_class=_IMAP_VENDOR_SLUG,
                    vendor=vendor.slug,
                    config=provider_config({}, access),
                )
            else:
                rows = Channel.objects.sudo(reason="messaging_integrate_imap.connect_account.lock")
                channel = rows.lock_if_supported(of=()).get(pk=channel.pk)
                if channel.backend_class != _IMAP_VENDOR_SLUG:
                    raise ImapConnectError("Only an IMAP channel reads mail with an account.")
                channel.vendor = vendor
                channel.config = provider_config(channel.config, access)
                channel.save(update_fields=["vendor", "config", "updated_at"])
            if channel.credential_id != credential.pk:
                channel.require_connect(user)
                channel.attach_credential(credential)
    return channel


def provider_config(config: Mapping[str, Any], access: ImapAccess) -> dict[str, Any]:
    """Return ``config`` reading the provider's IMAP server, over implicit TLS on its default port.

    The provider's host replaces a typed one, and a typed port or login name
    goes: the server is the provider's and the login the connected account's.
    Mailboxes, own addresses and delivery intent stay.
    """

    kept = {key: value for key, value in config.items() if key not in {"host", "port", "security", "username"}}
    return {**kept, "host": access.host, "security": "ssl"}


def _connection_config(
    *,
    host: str,
    security: str,
    port: int | None,
    mailboxes: list[str] | None,
    own_addresses: list[str] | None,
) -> dict[str, Any]:
    """Return the backend config persisted on the channel."""

    clean_security = str(security or "ssl").strip().lower() or "ssl"
    config: dict[str, Any] = {"host": host, "security": clean_security}
    if port is not None:
        config["port"] = port
    if cleaned_mailboxes := _clean_string_list(mailboxes):
        config["mailboxes"] = cleaned_mailboxes
    if cleaned_own_addresses := _clean_string_list(own_addresses):
        config["own_addresses"] = cleaned_own_addresses
    return config


def _clean_string_list(values: list[str] | None) -> list[str]:
    """Return non-empty strings from optional GraphQL list input."""

    return [cleaned for value in values or [] if (cleaned := str(value).strip())]


def credential_name(display_name: str, channel_id: str) -> str:
    """Return a provider-less credential key scoped to one channel."""

    suffix = f" ({channel_id})"
    prefix = f"IMAP - {display_name}"
    return f"{prefix[: _CREDENTIAL_NAME_MAX_LENGTH - len(suffix)]}{suffix}"
