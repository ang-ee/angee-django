"""IMAP channel connection service: create a mailbox channel and sign it in.

The optional IMAP addon owns the concrete bridge facts: the ``imap`` backend key,
the IMAP connection config, and the credential needed to sync, a Basic-auth
login or one of the user's OAuth accounts. Base ``messaging`` owns only the
neutral ``Channel`` model and list/detail surface; the provider of an OAuth
account owns its IMAP server and scope (``OAuthProviderType.imap_access``). A
channel's switch between the two sign-ins is the channel's own
(``ImapChannelSampling.sign_in_with_account``, ``sign_in_with_password``); these
functions create the channel and dispatch to it.
"""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.db import connection, transaction
from rebac import system_context

from angee.integrate.credentials import CredentialKind
from angee.integrate.oauth.registrations import operation_registrations
from angee.messaging_integrate_imap.backend import ImapChannelBackend

Channel = apps.get_model("messaging", "Channel")
Credential = apps.get_model("integrate", "Credential")
Vendor = apps.get_model("integrate", "Vendor")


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
    """Create a connected IMAP channel and a channel-scoped Basic-auth credential, tested before anything is saved.

    Called outside any transaction, since it reaches the network, and refused
    inside one, as ``DirectoryManager.connect`` is. An unsaved channel
    (``IntegrationManager.build``) with an unsaved credential
    (``CredentialManager.prepare_local_credential``) runs the backend's connection
    test (``ImapChannelBackend.test_connection``: resolve within its timeout,
    dial, log in): a host that does not resolve or a refused login raises the
    backend's own ``ImapError``, and nothing is saved. Then one short transaction
    creates the channel and its login and connects it.
    """

    if connection.in_atomic_block:
        raise RuntimeError("Connecting an IMAP mailbox runs outside any transaction: its connection test is remote.")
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
    material = {"username": username, "password": password}
    key = ImapChannelBackend.key
    vendor = Channel.objects.default_vendor(key)
    candidate = Channel.objects.build(
        backend_class=key, vendor=vendor, owner=user, display_name=display_name, config=config,
    )
    candidate.attach_connection(
        Credential.objects.prepare_local_credential(
            user, kind=CredentialKind.BASIC_AUTH, name=display_name, material=material,
        )
    )
    candidate.test_connection()
    with system_context(reason="messaging_integrate_imap.connect"), transaction.atomic():
        channel = Channel.objects.create_disconnected(user, name=display_name, backend_class=key, config=config)
        credential = Credential.objects.create_local_credential(
            user,
            kind=CredentialKind.BASIC_AUTH,
            name=ImapChannelBackend.login_credential_name(display_name, channel.sqid),
            material=material,
        )
        channel.connect(credential=credential, account=None)
    return channel


def imap_account_vendors() -> list[Any]:
    """Return the vendors whose ready OAuth client reads mailboxes over IMAP, in slug order.

    A client qualifies when its provider declares IMAP access
    (``ImapChannelBackend.imap_access``) and a seeded vendor shares its slug: an
    IMAP channel connects through the client its vendor names. The clients are
    the operation's readiness snapshot (``operation_registrations``), read with
    their public facts alone, and the vendors the catalogue's rows, read as
    structure.
    """

    slugs = [
        slug for slug, client in operation_registrations().items()
        if ImapChannelBackend.imap_access(client) is not None
    ]
    return list(Vendor._base_manager.filter(slug__in=slugs).order_by("slug"))


def connect_imap_account(user: Any, credential: Any) -> Any:
    """Create a channel reading ``credential``, one of ``user``'s OAuth accounts, and sign it in.

    The channel is named by the account's email and signed in by the channel's
    own verb (``ImapChannelSampling.sign_in_with_account``), which checks that
    the account is ``user``'s own, that its provider reads mail over IMAP and
    that no other channel reads it, in the same transaction: a refusal saves no
    channel. Nothing is fetched here.
    """

    with system_context(reason="messaging_integrate_imap.connect_account"), transaction.atomic():
        account = credential.external_account
        name = (account.email or account.display_name) if account is not None else ""
        channel = Channel.objects.create_disconnected(
            user, name=name or ImapChannelBackend.label, backend_class=ImapChannelBackend.key,
        )
        channel.sign_in_with_account(credential, actor=user)
    return channel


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
