"""Tests for the IMAP-owned console connect flow: a typed server proven at connect, or a provider's account.

A mailbox read with an OAuth account takes its server and scope from the
account's provider (``OAuthProviderType.imap_access``; Google's
``imap.gmail.com`` and ``https://mail.google.com/``), connects through the
client its vendor names, and is attached through integrate's connect rule.
"""

from __future__ import annotations

import importlib
import socket
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.exceptions import ValidationError
from imapclient.exceptions import LoginError
from rebac import actor_context, system_context

from angee.graphql.schema import SCHEMA_PART_KEYS, GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, graphql_request
from angee.graphql.testing.documents import result_data as _data
from angee.integrate import connect as integrate_connect
from angee.integrate.credentials import CredentialKind
from angee.integrate.oauth import flow
from angee.integrate.oauth.errors import OAUTH_CLIENT_NOT_CONNECTABLE, OAuthFlowError
from angee.integrate.streams import CursorInvalid, advance_stream
from angee.integrate_google.providers import GMAIL, GoogleType
from angee.messaging_integrate_imap.testing.server import ImapServer, mailbox
from angee.messaging_integrate_imap.testing.server import imap_server as imap_server
from tests.conftest import (
    Credential,
    ExternalAccount,
    OAuthClient,
    SchemaAddon,
    Vendor,
    create_user,
    current_stream,
)
from tests.test_messaging_graphql import (
    Channel,
    _platform_admin,
    iam_schema,
    integrate_schema,
    messaging_schema,
    parties_schema,
)
from tests.test_messaging_imap import _eml

pytest_plugins = ("tests.test_messaging_graphql",)


def test_connect_imap_channel_creates_basic_auth_channel(db: None, imap_server: ImapServer) -> None:
    """The IMAP addon creates the credential and channel together, once the server took the login."""

    admin = _platform_admin("msg-imap-connect-admin")
    _seed_imap_vendor()

    channel = _connect(
        admin,
        {
            "name": "Ada Mail",
            "host": "10.0.0.4",
            "security": "starttls",
            "port": 143,
            "username": "ada@example.com",
            "password": "mail-password",
            "mailboxes": ["INBOX", "Archive"],
            "ownAddresses": ["ada@example.com", "a.lovelace@example.com"],
        },
    )

    assert channel == {
        "id": channel["id"],
        "display_name": "Ada Mail",
        "backend_class": "IMAP",
        "lifecycle": "CONNECTED",
        "credential_status": "active",
        "runtime_status": "OK",
        "config": {
            "host": "10.0.0.4",
            "security": "starttls",
            "port": 143,
            "mailboxes": ["INBOX", "Archive"],
            "own_addresses": ["ada@example.com", "a.lovelace@example.com"],
        },
    }
    with system_context(reason="test.messaging.imap.connect.verify"):
        saved = Channel.objects.get(sqid=channel["id"])
        assert saved.owner_id == admin.pk
        assert saved.created_by_id == admin.pk
        assert saved.vendor.slug == "imap"
        assert saved.backend_class == "imap"
        assert saved.lifecycle == "connected"
        assert saved.runtime_status == "ok"
        assert saved.credential.kind == CredentialKind.BASIC_AUTH
        assert saved.credential.reveal() == {
            "username": "ada@example.com",
            "password": "mail-password",
        }
    assert imap_server.logins == [("login", "ada@example.com", "mail-password")]
    assert imap_server.logouts == 1


def test_connect_imap_channel_reuses_no_credentials_by_label(db: None, imap_server: ImapServer) -> None:
    """Two channels with the same display name keep separate Basic-auth secrets."""

    admin = _platform_admin("msg-imap-repeat-admin")
    _seed_imap_vendor()

    first = _connect(
        admin,
        {
            "name": "Shared Mail",
            "host": "10.0.1.1",
            "security": "ssl",
            "port": None,
            "username": "first@example.com",
            "password": "first-password",
            "mailboxes": None,
            "ownAddresses": None,
        },
    )
    second = _connect(
        admin,
        {
            "name": "Shared Mail",
            "host": "10.0.1.2",
            "security": "ssl",
            "port": None,
            "username": "second@example.com",
            "password": "second-password",
            "mailboxes": None,
            "ownAddresses": None,
        },
    )

    with system_context(reason="test.messaging.imap.repeat.verify"):
        first_channel = Channel.objects.get(sqid=first["id"])
        second_channel = Channel.objects.get(sqid=second["id"])
        assert first_channel.credential_id != second_channel.credential_id
        assert first_channel.credential.reveal() == {
            "username": "first@example.com",
            "password": "first-password",
        }
        assert second_channel.credential.reveal() == {
            "username": "second@example.com",
            "password": "second-password",
        }


def test_connect_imap_channel_requires_seeded_vendor(db: None) -> None:
    """The mutation reads the addon-owned vendor catalogue row; it never creates it."""

    admin = _platform_admin("msg-imap-missing-vendor-admin")

    result = execute_schema(
        _schema(),
        _CONNECT_MUTATION,
        {
            "name": "Ada Mail",
            "host": "imap.example.com",
            "security": "ssl",
            "port": None,
            "username": "ada@example.com",
            "password": "mail-password",
            "mailboxes": None,
            "ownAddresses": None,
        },
        user=admin,
    )

    assert result.errors
    assert result.errors[0].message == "IMAP integration is not configured."
    assert result.errors[0].extensions == {"code": "BAD_USER_INPUT"}
    with system_context(reason="test.messaging.imap.vendor.verify"):
        assert not Vendor.objects.filter(slug="imap").exists()


def _schema() -> Any:
    """Build the console schema with the optional IMAP addon installed."""

    imap_schema = importlib.import_module("angee.messaging_integrate_imap.schema")
    addons = [
        SchemaAddon({"console": {key: tuple(module.schemas["console"].get(key, ())) for key in SCHEMA_PART_KEYS}})
        for module in (iam_schema, integrate_schema, parties_schema, messaging_schema, imap_schema)
    ]
    return GraphQLSchemas(addons).build("console")


def test_update_imap_channel_credential_replaces_the_login_in_place(
    db: None, imap_server: ImapServer,
) -> None:
    """The record verb rotates the Basic-auth material; channel and credential rows stay."""

    admin = _platform_admin("msg-imap-rotate-admin")
    _seed_imap_vendor()
    channel = _connect(admin, _CONNECT_VARIABLES)
    with system_context(reason="test.messaging.imap.rotate.before"):
        saved = Channel.objects.get(sqid=channel["id"])
        credential_pk = saved.credential.pk

    result = _data(
        execute_schema(
            _schema(),
            _UPDATE_CREDENTIAL_MUTATION,
            {"id": channel["id"], "username": "ada.lovelace@example.com", "password": "rotated"},
            user=admin,
        )
    )["update_imap_channel_credential"]

    assert result == {"ok": True, "message": "Credential updated."}
    with system_context(reason="test.messaging.imap.rotate.verify"):
        saved = Channel.objects.get(sqid=channel["id"])
        assert saved.credential.pk == credential_pk
        assert saved.credential.reveal() == {"username": "ada.lovelace@example.com", "password": "rotated"}


def test_update_imap_channel_credential_refuses_blank_material(db: None, imap_server: ImapServer) -> None:
    """The shared credential handler identifies the missing field without rotating the secret."""

    admin = _platform_admin("msg-imap-rotate-blank-admin")
    _seed_imap_vendor()
    channel = _connect(admin, _CONNECT_VARIABLES)

    result = execute_schema(
        _schema(),
        _UPDATE_CREDENTIAL_MUTATION,
        {"id": channel["id"], "username": "ada@example.com", "password": ""},
        user=admin,
    )

    assert result.errors
    assert result.errors[0].extensions == {
        "code": "VALIDATION",
        "validationErrors": {"password": ["This field is required."]},
        "formErrors": [],
    }
    with system_context(reason="test.messaging.imap.rotate.blank.verify"):
        saved = Channel.objects.get(sqid=channel["id"])
        assert saved.credential.reveal()["password"] == "mail-password"


def test_update_imap_channel_credential_refuses_a_detached_credential(
    db: None, imap_server: ImapServer,
) -> None:
    """The channel row refuses a rotation when its credential was detached."""

    admin = _platform_admin("msg-imap-rotate-detached-admin")
    _seed_imap_vendor()
    channel = _connect(admin, _CONNECT_VARIABLES)
    with system_context(reason="test.messaging.imap.rotate.detached.seed"):
        Channel._base_manager.filter(sqid=channel["id"]).update(credential=None)

    result = execute_schema(
        _schema(),
        _UPDATE_CREDENTIAL_MUTATION,
        {"id": channel["id"], "username": "ada@example.com", "password": "rotated"},
        user=admin,
    )

    assert result.errors
    assert result.errors[0].extensions == {
        "code": "VALIDATION",
        "validationErrors": {},
        "formErrors": ["This channel has no credential; connect it again."],
    }


def test_sample_preview_is_a_paged_query_with_no_mutation_or_dead_output(
    db: None, imap_server: ImapServer,
) -> None:
    admin, channel = _paused_sample_channel(imap_server)
    schema = _schema()
    first = _data(execute_schema(schema, _PREVIEW_QUERY, {"id": channel["id"]}, user=admin))[
        "preview_imap_sample"
    ]
    second = _data(execute_schema(schema, _PREVIEW_QUERY, {
        "id": channel["id"], "uidvalidity": first["uidvalidity"], "upperUid": first["upper_uid"],
        "beforeUid": first["next_before_uid"], "totalCount": first["total_count"],
    }, user=admin))["preview_imap_sample"]

    assert first["messages"] == [{"uid": 3, "subject": "3"}, {"uid": 2, "subject": "2"}]
    assert second["messages"] == [{"uid": 1, "subject": "1"}]
    assert first["total_count"] == second["total_count"] == 3
    assert second["next_before_uid"] is None
    assert "preview_imap_sample" not in schema._schema.mutation_type.fields
    assert "truncated" not in schema._schema.type_map["ImapSamplePreview"].fields
    # The connect's own test, then one session per preview page.
    assert imap_server.logouts == 3
    with system_context(reason="test.messaging.imap.preview.cursor"):
        saved = Channel.objects.get(sqid=channel["id"])
        stream = current_stream(saved, "messages", "INBOX")
        assert stream.cursor == {"uidvalidity": 100, "last_uid": 1}


def test_sample_preview_denies_non_admin_before_mailbox_probe(
    db: None, imap_server: ImapServer,
) -> None:
    _, channel = _paused_sample_channel(imap_server)
    reader = create_user("imap-sample-reader")

    connected = list(imap_server.logins)
    result = execute_schema(_schema(), _PREVIEW_QUERY, {"id": channel["id"]}, user=reader)

    assert result.errors
    assert imap_server.logins == connected


@pytest.mark.parametrize("operation", ["preview", "import", "prepare"])
def test_imap_resolvers_preserve_safe_transport_errors(
    db: None, imap_server: ImapServer, operation: str,
) -> None:
    admin, channel = _paused_sample_channel(imap_server)
    imap_server.refuse("login", LoginError("vendor payload mail-password"))
    document = {
        "preview": _PREVIEW_QUERY,
        "import": """mutation($id: ID!) {
            import_imap_sample(id: $id, mailbox: "INBOX", uidvalidity: 100, uids: [1]) { imported_uids }
        }""",
        "prepare": """mutation($id: ID!) { prepare_imap_new_mail(id: $id) { ok message } }""",
    }[operation]

    result = execute_schema(_schema(), document, {"id": channel["id"]}, user=admin)

    assert result.errors
    assert result.errors[0].message == (
        "IMAP login failed for 'ada@example.com' at 10.0.0.4. Check the account credentials."
    )
    assert result.errors[0].extensions == {"code": "BAD_USER_INPUT"}


def _paused_sample_channel(imap_server: ImapServer) -> tuple[Any, dict[str, Any]]:
    """Create one admitted channel; only the remote IMAP server is the in-memory one."""

    admin = _platform_admin("msg-imap-sample-admin")
    _seed_imap_vendor()
    channel = _connect(admin, {**_CONNECT_VARIABLES, "host": "10.0.0.4", "mailboxes": ["INBOX"]})
    with system_context(reason="test.messaging.imap.sample.pause"):
        saved = Channel.objects.get(sqid=channel["id"])
        saved.pause()
        current_stream(saved, "messages", "INBOX", cursor={"uidvalidity": 100, "last_uid": 1})
    imap_server.folders["INBOX"] = mailbox(*(_eml(subject=str(uid)) for uid in range(1, 4)))
    return admin, channel


@pytest.mark.django_db(transaction=True)
def test_prepare_imap_new_mail_is_future_only_idempotent_and_epoch_safe(
    imap_server: ImapServer,
) -> None:
    """The paused action skips the current UID set once and never backfills after an epoch change."""

    admin = _platform_admin("msg-imap-new-mail-admin")
    _seed_imap_vendor()
    channel = _connect(admin, {**_CONNECT_VARIABLES, "host": "10.0.0.4", "mailboxes": ["INBOX"]})
    imap_server.folders["INBOX"] = mailbox(
        _eml(subject="old one", message_id="<old-1@example.com>"),
        _eml(subject="old two", message_id="<old-2@example.com>"),
    )
    with system_context(reason="test.messaging.imap.new_mail.pause"):
        saved = Channel.objects.get(sqid=channel["id"])
        current_stream(saved, "messages", "INBOX", cursor={"uidvalidity": 100, "last_uid": 1})
        saved.pause()

    with system_context(reason="test.messaging.imap.new_mail.first"):
        saved = Channel.objects.get(sqid=channel["id"])
    assert saved.prepare_imap_new_mail(actor=admin) == (1, True)

    imap_server.deliver("INBOX", _eml(subject="new", message_id="<new@example.com>"))
    with system_context(reason="test.messaging.imap.new_mail.repeat"):
        saved = Channel.objects.get(sqid=channel["id"])
    assert saved.prepare_imap_new_mail(actor=admin) == (1, False)

    with system_context(reason="test.messaging.imap.new_mail.verify"):
        saved = Channel.objects.get(sqid=channel["id"])
        stream = current_stream(saved, "messages", "INBOX")
        assert saved.config["delivery_mode"] == "new_only"
        assert len(saved.config["source_identity"]) == 64
        assert stream.cursor["uidvalidity"] == 100
        assert stream.cursor["last_uid"] == 2
        backend = saved.backend
        try:
            page = backend.extract(stream, 200)
            assert [message.subject for message in page.records] == ["new"]
        finally:
            backend.close()

        stream.resync_required = True
        stream.save(update_fields=["resync_required"])
        backend = saved.backend
        try:
            reset = advance_stream(stream, backend)
            assert reset.reset
            resumed = advance_stream(reset.stream, backend)
            assert resumed.count == 0
            assert resumed.stream.cursor["last_uid"] == 3
        finally:
            backend.close()

        imap_server.folders["INBOX"]["uidvalidity"] = 200
        backend = saved.backend
        try:
            with pytest.raises(CursorInvalid) as invalid:
                backend.extract(stream, 200)
            assert saved.config["delivery_mode"] == "new_only"
            assert invalid.value.cursor["uidvalidity"] == 200
            assert invalid.value.cursor["last_uid"] == 3
        finally:
            backend.close()


def test_test_connection_logs_in_through_the_imap_backend(db: None, imap_server: ImapServer) -> None:
    """The generic integration verb reaches the channel backend's real login."""

    admin = _platform_admin("msg-imap-test-admin")
    _seed_imap_vendor()
    channel = _connect(admin, {**_CONNECT_VARIABLES, "host": "10.0.0.4"})
    imap_server.folders["INBOX"] = mailbox(uidvalidity=1)

    result = _data(
        execute_schema(_schema(), _TEST_CONNECTION_MUTATION, {"id": channel["id"]}, user=admin)
    )["test_connection"]

    assert result == {"ok": True, "message": "Signed in to 10.0.0.4 as ada@example.com."}
    # The connect proved the login once already; the verb signs in again.
    assert imap_server.logins == [("login", "ada@example.com", "mail-password")] * 2
    assert imap_server.logouts == 2


def test_test_connection_reports_the_imap_refusal(db: None, imap_server: ImapServer) -> None:
    """A rejected login reaches the operator with the account and host named."""

    admin = _platform_admin("msg-imap-test-refused-admin")
    _seed_imap_vendor()
    channel = _connect(admin, {**_CONNECT_VARIABLES, "host": "10.0.0.4"})
    imap_server.refuse("login", LoginError("[AUTHENTICATIONFAILED] unexpected vendor payload mail-password"))

    result = _data(
        execute_schema(_schema(), _TEST_CONNECTION_MUTATION, {"id": channel["id"]}, user=admin)
    )["test_connection"]

    assert result == {
        "ok": False,
        "message": "IMAP login failed for 'ada@example.com' at 10.0.0.4. Check the account credentials.",
    }


def _seed_imap_vendor() -> None:
    """Seed the vendor row normally loaded from messaging_integrate_imap resources."""

    with system_context(reason="test.messaging.imap.vendor.seed"):
        Vendor.objects.create(slug="imap", display_name="IMAP")


def _connect(admin: Any, variables: dict[str, Any]) -> dict[str, Any]:
    """Execute the addon-owned connect mutation and return its channel payload."""

    result = execute_schema(_schema(), _CONNECT_MUTATION, variables, user=admin)
    return _data(result)["connect_imap_channel"]


_CONNECT_MUTATION = """
mutation ConnectImap(
  $name: String!
  $host: String!
  $security: String!
  $port: Int
  $username: String!
  $password: String!
  $mailboxes: [String!]
  $ownAddresses: [String!]
) {
  connect_imap_channel(
    name: $name
    host: $host
    security: $security
    port: $port
    username: $username
    password: $password
    mailboxes: $mailboxes
    own_addresses: $ownAddresses
  ) {
    id
    display_name
    backend_class
    lifecycle
    credential_status
    runtime_status
    config
  }
}
"""

_CONNECT_VARIABLES = {
    "name": "Ada Mail",
    "host": "10.0.0.4",
    "security": "ssl",
    "username": "ada@example.com",
    "password": "mail-password",
}

_PREVIEW_QUERY = """
query PreviewImapSample($id: ID!, $uidvalidity: Int, $upperUid: Int, $beforeUid: Int, $totalCount: Int) {
  preview_imap_sample(id: $id, mailbox: "INBOX", all_dates: true, limit: 2,
    uidvalidity: $uidvalidity, upper_uid: $upperUid, before_uid: $beforeUid, total_count: $totalCount) {
    mailbox uidvalidity upper_uid total_count next_before_uid
    messages { uid subject }
  }
}
"""

_UPDATE_CREDENTIAL_MUTATION = """
mutation UpdateImapCredential($id: ID!, $username: String!, $password: String!) {
  update_imap_channel_credential(id: $id, username: $username, password: $password) {
    ok
    message
  }
}
"""

_TEST_CONNECTION_MUTATION = """
mutation TestConnection($id: ID!) {
  test_connection(id: $id) {
    ok
    message
  }
}
"""


def test_connect_imap_channel_refuses_a_host_that_does_not_resolve_and_keeps_nothing(
    db: None, imap_server: ImapServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mistyped host fails the connect with the backend's own message instead of a channel that never syncs."""

    def absent(*args: Any, **kwargs: Any) -> None:
        raise socket.gaierror(socket.EAI_NONAME, "no such host")

    admin = _platform_admin("msg-imap-absent-host-admin")
    _seed_imap_vendor()
    monkeypatch.setattr(socket, "getaddrinfo", absent)

    result = execute_schema(_schema(), _CONNECT_MUTATION, {**_CONNECT_VARIABLES, "host": "imap.google.com"}, user=admin)

    assert result.errors
    assert result.errors[0].message == "IMAP host 'imap.google.com' could not be resolved."
    assert result.errors[0].extensions == {"code": "BAD_USER_INPUT"}
    assert imap_server.logins == []
    with system_context(reason="test.messaging.imap.absent_host.verify"):
        assert not Channel.objects.exists()
        assert not Credential.objects.filter(user=admin).exists()


def test_connect_imap_channel_refuses_a_rejected_login_and_keeps_nothing(db: None, imap_server: ImapServer) -> None:
    admin = _platform_admin("msg-imap-refused-login-admin")
    _seed_imap_vendor()
    imap_server.refuse("login", LoginError("[AUTHENTICATIONFAILED] vendor payload mail-password"))

    result = execute_schema(_schema(), _CONNECT_MUTATION, _CONNECT_VARIABLES, user=admin)

    assert result.errors
    assert result.errors[0].message == (
        "IMAP login failed for 'ada@example.com' at 10.0.0.4. Check the account credentials."
    )
    with system_context(reason="test.messaging.imap.refused_login.verify"):
        assert not Channel.objects.exists()


@dataclass
class _Google:
    """A deployment with the ``google`` client and the person who connects mailboxes through it."""

    admin: Any
    client: Any

    def account(self, name: str, scopes: str = GMAIL, *, user: Any = None) -> Any:
        """Connect a Google account through integrate's connect verb; return its credential."""

        with system_context(reason="test.messaging.imap.google.account"):
            account = ExternalAccount.objects.connect_oauth(
                self.client,
                user=user or self.admin,
                external_id=name,
                tokens={"access_token": f"{name}-token", "token_type": "Bearer", "scope": f"openid email {scopes}"},
                claims={"sub": name, "email": f"{name}@gmail.example"},
            )
            return account.credential

    def connect(self, credential: Any, channel: dict[str, Any] | None = None) -> Any:
        """Run the IMAP account connect verb as the admin; return the GraphQL result."""

        variables = {"credentialId": str(credential.public_id), "id": None if channel is None else channel["id"]}
        return execute_schema(_schema(), _CONNECT_ACCOUNT_MUTATION, variables, user=self.admin)


@pytest.fixture
def google(db: None) -> _Google:
    admin = _platform_admin("msg-imap-google-admin")
    _seed_imap_vendor()
    with system_context(reason="test.messaging.imap.google.setup"):
        Vendor.objects.create(slug="google", display_name="Google")
        client = OAuthClient.objects.create(
            slug="google", display_name="Google", provider_type="google", client_id="google-cid",
        )
    return _Google(admin, client)


def test_googles_preset_declares_gmails_imap_server_and_scope() -> None:
    assert GoogleType.imap_access is not None
    assert (GoogleType.imap_access.host, GoogleType.imap_access.scopes) == ("imap.gmail.com", (GMAIL,))
    assert GMAIL in GoogleType.effective_defaults()["scopes_catalogue"]


def test_an_imap_mailbox_asks_its_clients_provider_for_the_imap_scope(google: _Google) -> None:
    """The scope is the provider's; a provider without IMAP, or no client at all, serves no mailbox."""

    with system_context(reason="test.messaging.imap.google.scopes"):
        github = OAuthClient.objects.create(slug="github", display_name="GitHub", client_id="github-cid")
        mailbox_channel = Channel.objects.build(backend_class="imap", vendor=Vendor.objects.get(slug="google"))
        assert mailbox_channel.oauth_scopes_for(google.client) == (GMAIL,)
        assert mailbox_channel.oauth_scopes_for(github) is None
        assert mailbox_channel.oauth_scopes_for(None) is None
        assert mailbox_channel.ready_oauth_client() == google.client


def test_the_console_lists_each_providers_accounts_with_mail_access_by_email(google: _Google) -> None:
    ada, grace = google.account("ada"), google.account("grace")
    google.account("narrow", scopes="profile")
    google.account("stranger", user=create_user("msg-imap-google-stranger"))
    with system_context(reason="test.messaging.imap.google.no_imap_provider"):
        Vendor.objects.create(slug="github", display_name="GitHub")
        OAuthClient.objects.create(
            slug="github", display_name="GitHub", client_id="github-cid",
            authorize_endpoint="https://github.example/auth", token_endpoint="https://github.example/token",
        )

    listed = _data(execute_schema(_schema(), _ACCOUNT_PROVIDERS_QUERY, user=google.admin))["imap_account_providers"]

    assert listed == [{
        "vendor": "google",
        "label": "Google",
        "oauth_client": str(google.client.public_id),
        "oauth_scopes": [GMAIL],
        "accounts": [
            {"id": str(ada.public_id), "display_name": "Google (ada@gmail.example)", "blocked_reason": None},
            {"id": str(grace.public_id), "display_name": "Google (grace@gmail.example)", "blocked_reason": None},
        ],
    }]


def test_two_google_accounts_connect_two_mailboxes_each_with_its_own_account(google: _Google) -> None:
    ada, grace = google.account("ada"), google.account("grace")

    first = _data(google.connect(ada))["connect_imap_account"]
    second = _data(google.connect(grace))["connect_imap_account"]

    with system_context(reason="test.messaging.imap.google.two_accounts"):
        channels = {row.credential_id: row for row in Channel.objects.filter(sqid__in=[first["id"], second["id"]])}
        assert set(channels) == {ada.pk, grace.pk}
        for credential, email in ((ada, "ada@gmail.example"), (grace, "grace@gmail.example")):
            channel = channels[credential.pk]
            assert (channel.display_name, channel.vendor.slug, channel.backend_class) == (email, "google", "imap")
            assert channel.config == {"host": "imap.gmail.com", "security": "ssl"}
            assert channel.lifecycle == "connected"
            assert channel.account_id == credential.external_account_id
            assert channel.owner_id == google.admin.pk


def test_a_connected_mailbox_logs_in_over_xoauth2_as_its_accounts_email(
    google: _Google, imap_server: ImapServer, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def gmail(host: str, port: int | None, **kwargs: Any) -> list[Any]:
        assert host == "imap.gmail.com"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.25", 993))]

    monkeypatch.setattr(socket, "getaddrinfo", gmail)
    channel = _data(google.connect(google.account("ada")))["connect_imap_account"]

    result = _data(
        execute_schema(_schema(), _TEST_CONNECTION_MUTATION, {"id": channel["id"]}, user=google.admin)
    )["test_connection"]

    assert result == {"ok": True, "message": "Signed in to imap.gmail.com as ada@gmail.example."}
    assert imap_server.logins == [("oauth2", "ada@gmail.example", "ada-token")]


def test_an_account_without_mail_access_is_refused_and_connect_asks_google_for_it(google: _Google) -> None:
    """The picker never offers it, its attachment is refused, and connecting another asks for the scope."""

    narrow = google.account("narrow", scopes="profile")

    refused = google.connect(narrow)
    assert refused.errors
    assert refused.errors[0].extensions["validationErrors"] == {
        "credential": ["This account cannot read this mailbox; connect it again with mail access."],
    }

    with system_context(reason="test.messaging.imap.google.no_scope"):
        assert not Channel.objects.exists()
    facts = _data(execute_schema(_schema(), _ACCOUNT_PROVIDERS_QUERY, user=google.admin))["imap_account_providers"]
    request = graphql_request(google.admin, session=True)
    started = flow.start(
        request, google.client, "https://console.example/integrate/oauth/callback",
        user_id=str(google.admin.pk), oauth_scopes=facts[0]["oauth_scopes"],
    )
    query = parse_qs(urlsplit(started.authorize_url).query)
    assert GMAIL in query["scope"][0].split()
    assert query["prompt"] == ["select_account"]


def test_a_mailbox_connected_without_mail_access_offers_connect_which_asks_for_it(google: _Google) -> None:
    """A channel connected before mailboxes asked for the scope lacks it; Connect starts the flow asking for it."""

    narrow = google.account("ada", scopes="profile")
    with system_context(reason="test.messaging.imap.google.lacking"):
        channel = Channel.objects.create_disconnected(
            google.admin, name="ada@gmail.example", backend_class="imap", vendor="google",
            config={"host": "imap.gmail.com", "security": "ssl"},
        )
        # Attached as the console attached it before the IMAP capability asked for its scope.
        Channel._base_manager.filter(pk=channel.pk).update(
            credential=narrow, account=narrow.external_account, lifecycle="connected",
        )
        channel = Channel.objects.get(pk=channel.pk)
        assert channel.lacks_oauth_scopes
        assert channel.can_connect(google.admin)

    with actor_context(google.admin):
        started = integrate_connect.connect_integration_target(
            channel, google.client, user=google.admin, request=graphql_request(google.admin, session=True),
            redirect_uri="https://console.example/integrate/oauth/callback", next_path="/",
        )
    assert started is not None
    query = parse_qs(urlsplit(started.authorize_url).query)
    assert GMAIL in query["scope"][0].split()
    assert query["login_hint"] == ["ada@gmail.example"]


def test_a_provider_without_imap_is_refused_at_connect(google: _Google) -> None:
    with system_context(reason="test.messaging.imap.no_imap_provider"):
        Vendor.objects.create(slug="github", display_name="GitHub")
        github = OAuthClient.objects.create(
            slug="github", display_name="GitHub", client_id="github-cid",
            authorize_endpoint="https://github.example/auth", token_endpoint="https://github.example/token",
        )
        channel = Channel.objects.create_disconnected(
            google.admin, name="Code mail", backend_class="imap", vendor="github",
        )
    account = google.account("octo")
    with system_context(reason="test.messaging.imap.no_imap_provider.account"):
        Credential.objects.filter(pk=account.pk).update(oauth_client=github)
        account.refresh_from_db()

    refused = google.connect(account)
    assert refused.errors
    assert refused.errors[0].message == "GitHub offers no IMAP access. Choose an account of a provider that does."
    with actor_context(google.admin), pytest.raises(OAuthFlowError) as not_connectable:
        integrate_connect.connect_integration_target(
            channel, github, user=google.admin, request=graphql_request(google.admin, session=True),
            redirect_uri="https://console.example/integrate/oauth/callback", next_path="/",
        )
    assert (not_connectable.value.code, str(not_connectable.value)) == (
        OAUTH_CLIENT_NOT_CONNECTABLE, "GitHub cannot connect this channel.",
    )


def test_a_password_channel_switches_to_a_google_account_and_back(google: _Google, imap_server: ImapServer) -> None:
    """The channel is repointed through integrate; its typed host gives way to Gmail's; a password signs it in again."""

    channel = _connect(google.admin, {**_CONNECT_VARIABLES, "mailboxes": ["INBOX"]})
    with system_context(reason="test.messaging.imap.switch.before"):
        Channel._base_manager.filter(sqid=channel["id"]).update(
            config={"host": "imap.google.com", "port": 993, "security": "ssl", "mailboxes": ["INBOX"]},
        )
        login = Channel.objects.get(sqid=channel["id"]).credential
        assert not Channel.objects.get(sqid=channel["id"]).can_connect(google.admin)
    ada = google.account("ada")

    switched = _data(google.connect(ada, channel))["connect_imap_account"]

    assert switched["id"] == channel["id"]
    with system_context(reason="test.messaging.imap.switch.to_account"):
        saved = Channel.objects.get(sqid=channel["id"])
        assert (saved.credential_id, saved.account_id, saved.vendor.slug) == (ada.pk, ada.external_account_id, "google")
        assert saved.config == {"host": "imap.gmail.com", "security": "ssl", "mailboxes": ["INBOX"]}
        assert saved.lifecycle == "connected"
        # Integrate keeps a credential it replaces: the login stays the owner's.
        assert Credential.objects.filter(pk=login.pk).exists()
        assert not saved.lacks_oauth_scopes

    back = _data(execute_schema(
        _schema(), _UPDATE_CREDENTIAL_MUTATION,
        {"id": channel["id"], "username": "ada@gmail.example", "password": "app-password"}, user=google.admin,
    ))["update_imap_channel_credential"]

    assert back == {"ok": True, "message": "Credential updated."}
    with system_context(reason="test.messaging.imap.switch.back"):
        saved = Channel.objects.get(sqid=channel["id"])
        assert (saved.credential_id, saved.vendor.slug) == (login.pk, "imap")
        assert saved.credential.reveal() == {"username": "ada@gmail.example", "password": "app-password"}
        assert saved.config["host"] == "imap.gmail.com"
        assert not saved.can_connect(google.admin)


def test_another_users_account_is_never_attached(google: _Google) -> None:
    foreign = google.account("stranger", user=create_user("msg-imap-google-foreign"))

    refused = google.connect(foreign)

    assert refused.errors
    with system_context(reason="test.messaging.imap.foreign.verify"):
        assert not Channel.objects.exists()


def test_a_credential_no_imap_login_uses_is_refused_by_the_channel(google: _Google) -> None:
    user = google.admin
    token = Credential.objects.create_local_credential(
        user, kind=CredentialKind.STATIC_TOKEN, name="Some key", material={"api_key": "synthetic-key"},
    )
    with system_context(reason="test.messaging.imap.static_token"):
        channel = Channel.objects.create_disconnected(user, name="Mail", backend_class="imap")
        with pytest.raises(ValidationError, match="IMAP cannot sign in with a Static Token credential"):
            channel.attach_credential(token)


_ACCOUNT_PROVIDERS_QUERY = """
query {
  imap_account_providers {
    vendor
    label
    oauth_client
    oauth_scopes
    accounts { id display_name blocked_reason }
  }
}
"""

_CONNECT_ACCOUNT_MUTATION = """
mutation ConnectImapAccount($credentialId: ID!, $id: ID) {
  connect_imap_account(credential_id: $credentialId, id: $id) {
    id
    lifecycle
  }
}
"""
