"""One OAuth client, several accounts per user, per-consumer scopes and ID-token identity."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from rebac import PermissionDenied, actor_context, system_context

from angee.base.testing.locks import submit, wait_for_lock
from angee.graphql import records as graphql_records
from angee.graphql.schema import SCHEMA_PART_KEYS, GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, graphql_request
from angee.graphql.testing.documents import result_data as _data
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam import schema as iam_schema
from angee.iam.testing import create_platform_admin, create_user
from angee.integrate import connect
from angee.integrate import schema as integrate_schema
from angee.integrate.credentials import CredentialKind
from angee.integrate.oauth import flow, state
from angee.integrate.oauth.errors import (
    ACCOUNT_SWITCH_REFUSED,
    INVALID_ID_TOKEN,
    SCOPE_NOT_GRANTED,
    SCOPE_NOT_IN_CATALOGUE,
    ConsentRequired,
    OAuthFlowError,
)
from angee.integrate.testing.adapters import ConnectionAdapter
from angee.integrate.testing.http import mock_transport
from angee.integrate.testing.oidc import OidcProvider
from angee.integrate.testing.records import make_integration
from angee.jobs.celery import app as celery_app

ConnectionBridge = apps.get_model("integrate_suite", "ConnectionBridge")
Credential = apps.get_model("integrate", "Credential")
ExternalAccount = apps.get_model("integrate", "ExternalAccount")
Integration = apps.get_model("integrate", "Integration")
OAuthClient = apps.get_model("integrate", "OAuthClient")

pytestmark = pytest.mark.django_db

REDIRECT = "https://app.example/integrate/oauth/callback"
ISSUER = "https://provider.example"


def _bridge(slug: str, **client_fields: Any) -> tuple[ConnectionBridge, OAuthClient]:
    """Create an owned, unbound bridge and an OAuth client that answers the fake OpenID provider."""

    bridge = make_integration(slug, kind=CredentialKind.OAUTH, model=ConnectionBridge)
    fields = {
        "userinfo_endpoint": f"{ISSUER}/userinfo",
        "issuer": ISSUER,
        "jwks_uri": f"{ISSUER}/jwks",
        "default_scopes": ["openid", "email"],
        "scopes_catalogue": ["openid", "email", "calendar", "mail"],
        **client_fields,
    }
    with system_context(reason="fixtures.load"):
        client = OAuthClient.objects.get(pk=bridge.credential.oauth_client_id)
        for name, value in fields.items():
            setattr(client, name, value)
        client.client_secret = "fake"
        client.save()
        fixture_credential = bridge.credential_id
        ConnectionBridge.objects.filter(pk=bridge.pk).update(credential=None, account=None, lifecycle="disconnected")
        Credential.objects.filter(pk=fixture_credential).delete()
    bridge.refresh_from_db()
    return bridge, client


def _connect(
    client: OAuthClient, user: Any, sub: str, *, refresh: str | None = "refresh",
    scope: str = "openid email calendar", state_token: str | None = None,
) -> Any:
    """Complete one account connect for ``sub`` through the fake provider."""

    token = {"access_token": f"access-{sub}", "expires_in": 3600, "scope": scope}
    if refresh is not None:
        token["refresh_token"] = f"{refresh}-{sub}"
    provider = OidcProvider(
        issuer=ISSUER, client_id=client.client_id, token=token, userinfo={"sub": sub, "email": f"{sub}@example.com"},
    )
    if state_token is None:
        state_token, _record = state.issue(client, REDIRECT, user_id=str(user.pk), flow=state.StateFlow.CONNECT)
    with mock_transport(provider):
        return connect.complete_account_connect(client, code="code", state_token=state_token, redirect_uri=REDIRECT)


def _authorize_params(started: Any) -> dict[str, list[str]]:
    return parse_qs(urlsplit(started.authorize_url).query)


def _start(bridge: ConnectionBridge, client: OAuthClient) -> Any:
    return connect.connect_integration_target(
        bridge, client, user=bridge.owner, request=graphql_request(bridge.owner, session=True),
        redirect_uri=REDIRECT, next_path="/",
    )


def test_one_user_connects_two_accounts_through_one_client_and_both_stay_live() -> None:
    bridge, client = _bridge("two-accounts")
    user = bridge.owner

    first = _connect(client, user, "account-one")
    second = _connect(client, user, "account-two")

    assert first.credential.pk != second.credential.pk
    for completion in (first, second):
        live = Credential.objects.live_oauth_for_user(user, client, external_account=completion.account)
        assert live is not None and live.pk == completion.credential.pk
        assert live.reveal()["refresh_token"] == f"refresh-{completion.account.external_id}"


def test_reconnecting_one_account_never_touches_another() -> None:
    bridge, client = _bridge("reconnect-isolation")
    user = bridge.owner
    first = _connect(client, user, "account-one")
    second = _connect(client, user, "account-two")
    bridge.attach_credential(second.credential)
    bridge.refresh_from_db()
    with system_context(reason="fixtures.load"):
        untouched = Credential.objects.get(pk=second.credential.pk)
    generation = bridge.discovery_generation

    # A re-consent that returns no refresh token keeps the stored one.
    again = _connect(client, user, "account-one", refresh=None)

    assert again.credential.pk == first.credential.pk
    assert again.credential.reveal()["access_token"] == "access-account-one"
    assert again.credential.reveal()["refresh_token"] == "refresh-account-one"
    with system_context(reason="fixtures.load"):
        after = Credential.objects.get(pk=second.credential.pk)
    assert (after.material, after.updated_at) == (untouched.material, untouched.updated_at)
    bridge.refresh_from_db()
    assert (bridge.credential_id, bridge.discovery_generation) == (second.credential.pk, generation)


def test_a_credential_stored_without_an_account_is_adopted_by_the_first_account() -> None:
    bridge, client = _bridge("legacy-adoption")
    user = bridge.owner
    with system_context(reason="fixtures.load"):
        legacy = Credential.objects.upsert_for_user(user, client, CredentialKind.OAUTH, {"access_token": "legacy"})
        ConnectionBridge.objects.filter(pk=bridge.pk).update(credential=legacy)

    adopted = _connect(client, user, "account-one")

    assert adopted.credential.pk == legacy.pk
    assert adopted.credential.external_account_id == adopted.account.pk
    bridge.refresh_from_db()
    assert bridge.account_id == adopted.account.pk


def test_adopting_a_credential_stored_without_an_account_sends_its_integrations_to_discover_again() -> None:
    bridge, client = _bridge("legacy-rediscovery")
    user = bridge.owner
    with system_context(reason="fixtures.load"):
        legacy = Credential.objects.upsert_for_user(user, client, CredentialKind.OAUTH, {"access_token": "legacy"})
        bridge.attach_credential(legacy)
        bridge.refresh_from_db()
        assert bridge.finish_discovery(credential_pk=legacy.pk, generation=bridge.discovery_generation)
        generation = bridge.discovery_generation

    adopted = _connect(client, user, "account-one")

    # The account and its tokens are new to the integrations attached to the row: their cursor and links are not.
    bridge.refresh_from_db()
    assert adopted.credential.pk == legacy.pk and bridge.account_id == adopted.account.pk
    assert bridge.discovery_generation == generation + 1 and bridge.discovery_pending
    with system_context(reason="fixtures.load"):
        assert bridge.finish_discovery(credential_pk=legacy.pk, generation=bridge.discovery_generation)
        generation = bridge.discovery_generation
    # Reconnecting the account the row is now bound to keeps discovery.
    _connect(client, user, "account-one")
    bridge.refresh_from_db()
    assert bridge.discovery_generation == generation and bridge.discovery_ready


def test_connecting_another_account_into_a_bound_integration_is_refused() -> None:
    bridge, client = _bridge("account-switch")
    user = bridge.owner
    first = _connect(client, user, "account-one")
    bridge.attach_credential(first.credential)
    with system_context(reason="fixtures.load"):
        Credential.objects.filter(pk=first.credential.pk).update(last_refresh_status="failed")
    bridge.refresh_from_db()

    started = _start(bridge, client)
    params = _authorize_params(started)
    assert params["login_hint"] == ["account-one@example.com"]
    assert "prompt" not in params  # The generic preset asks for no prompt.

    switched = _connect(client, user, "account-two", state_token=started.state)
    with actor_context(user), pytest.raises(OAuthFlowError) as refused:
        Integration.objects.attach_completed_connect(
            switched.integration_id, user, switched.credential, exposed_model_labels={ConnectionBridge._meta.label},
        )

    assert refused.value.code == ACCOUNT_SWITCH_REFUSED
    bridge.refresh_from_db()
    assert (bridge.credential_id, bridge.account_id) == (first.credential.pk, first.account.pk)


def test_the_binding_survives_detach_and_follows_the_identity_across_clients_of_one_issuer() -> None:
    bridge, client = _bridge("binding")
    user = bridge.owner
    first = _connect(client, user, "account-one")
    bridge.attach_credential(first.credential)
    bridge.attach_credential(None)
    bridge.refresh_from_db()
    assert (bridge.credential_id, bridge.account_id) == (None, first.account.pk)

    with system_context(reason="fixtures.load"):
        other_client = OAuthClient.objects.create(
            slug="binding-second", display_name="Second", client_id="second-client", client_secret="fake",
            authorize_endpoint=f"{ISSUER}/authorize", token_endpoint=f"{ISSUER}/token",
            userinfo_endpoint=f"{ISSUER}/userinfo", issuer=ISSUER, jwks_uri=f"{ISSUER}/jwks",
        )
    moved = _connect(other_client, user, "account-one")
    bridge.attach_credential(moved.credential)
    bridge.refresh_from_db()
    assert bridge.account_id == moved.account.pk

    other = _connect(other_client, user, "account-two")
    with pytest.raises(OAuthFlowError) as refused:
        bridge.attach_credential(other.credential)
    assert refused.value.code == ACCOUNT_SWITCH_REFUSED


@pytest.mark.parametrize("transferor", ["admin", "owner", "owner-on-the-parent-row"])
def test_ownership_transfer_hands_the_recipient_an_unbound_integration(transferor: str) -> None:
    bridge, client = _bridge(f"binding-transfer-{transferor}")
    first = _connect(client, bridge.owner, "account-one")
    bridge.attach_credential(first.credential)
    # An owner loses write the moment the row is the recipient's; releasing their connection must not need it.
    actor = create_platform_admin("binding-transfer-admin") if transferor == "admin" else bridge.owner
    recipient = create_user(f"binding-transfer-{transferor}-recipient")
    row: Integration = bridge
    if transferor == "owner-on-the-parent-row":
        with system_context(reason="fixtures.load"):
            row = Integration.objects.get(pk=bridge.pk)

    row.with_actor(actor).transfer_ownership(recipient)

    bridge.refresh_from_db()
    # The integration no longer runs on the previous owner's grant, nor is bound to their account.
    assert (bridge.owner_id, bridge.account_id, bridge.credential_id) == (recipient.pk, None, None)
    assert bridge.lifecycle == "disconnected"
    with actor_context(recipient):
        assert bridge.can_connect(recipient)


def test_merging_the_owner_s_account_keeps_the_integration_connected() -> None:
    """Unlike a transfer, an account merge moves the owner's grant and identity with the integration: no re-consent."""

    bridge, client = _bridge("binding-merge")
    first = _connect(client, bridge.owner, "account-one")
    bridge.attach_credential(first.credential)
    bridge.refresh_from_db()
    connected = (bridge.credential_id, bridge.account_id, bridge.lifecycle)
    merged, kept = bridge.owner, create_user("binding-merge-kept")
    admin = create_platform_admin("binding-merge-admin")

    with actor_context(admin):
        kept.with_actor(admin).merge(records=[merged.public_id])

    bridge.refresh_from_db()
    assert bridge.owner_id == kept.pk
    assert (bridge.credential_id, bridge.account_id, bridge.lifecycle) == connected
    with system_context(reason="fixtures.load"):
        assert Credential._base_manager.get(pk=bridge.credential_id).user_id == kept.pk
        assert ExternalAccount._base_manager.get(pk=bridge.account_id).owner_id == kept.pk


def _bound_and_detached(slug: str) -> tuple[ConnectionBridge, OAuthClient, Any]:
    """A bridge bound to its owner's ``account-one``, detached from its credential, so Connect reuses that grant."""

    bridge, client = _bridge(slug)
    first = _connect(client, bridge.owner, "account-one")
    bridge.attach_credential(first.credential)
    with system_context(reason="fixtures.load"):
        ConnectionBridge.objects.filter(pk=bridge.pk).update(credential=None, lifecycle="disconnected")
    bridge.refresh_from_db()
    return bridge, client, first


def _transfer(bridge: ConnectionBridge, recipient: Any) -> None:
    """An admin transfers ``bridge`` to ``recipient``, which releases its owner's sign-in and binding."""

    admin = create_platform_admin(f"{recipient.username}-transfer-admin")
    with system_context(reason="fixtures.load"):
        row = Integration.objects.get(pk=bridge.pk)
    row.with_actor(admin).transfer_ownership(recipient)


def _transfer_at_the_attachment(monkeypatch, bridge: ConnectionBridge, recipient: Any) -> None:
    """Commit the transfer when the verb attaches, after it judged the owner on its own read: the race's window."""

    attach = Integration.attach_credential

    def transferred_first(self: Any, credential: Any, **options: Any) -> None:
        monkeypatch.setattr(ConnectionBridge, "attach_credential", attach)
        _transfer(bridge, recipient)
        attach(self, credential, **options)

    monkeypatch.setattr(ConnectionBridge, "attach_credential", transferred_first)


def _assert_released_to(bridge: ConnectionBridge, recipient: Any) -> None:
    """The transfer stands: the recipient's row signs in with nothing and is bound to no account."""

    bridge.refresh_from_db()
    assert (bridge.owner_id, bridge.credential_id, bridge.account_id, bridge.lifecycle) == (
        recipient.pk, None, None, "disconnected",
    )


def test_connect_reusing_the_bound_grant_after_a_transfer_is_refused_on_the_locked_row(monkeypatch) -> None:
    """Connect judges the owner again on the row its attachment locks, so a transfer since its own check stands."""

    bridge, client, _first = _bound_and_detached("transfer-reuse")
    recipient = create_user("transfer-reuse-recipient")
    _transfer_at_the_attachment(monkeypatch, bridge, recipient)

    with pytest.raises(PermissionDenied):
        _start(bridge, client)
    _assert_released_to(bridge, recipient)


def test_a_completed_connect_after_a_transfer_is_refused_on_the_locked_row(monkeypatch) -> None:
    """The OAuth completion judges the owner again on the row it locks: the previous owner's grant stays theirs."""

    bridge, client = _bridge("transfer-complete")
    user = bridge.owner
    started = _start(bridge, client)
    completed = _connect(client, user, "account-one", state_token=started.state)
    recipient = create_user("transfer-complete-recipient")
    _transfer_at_the_attachment(monkeypatch, bridge, recipient)

    with actor_context(user), pytest.raises(PermissionDenied):
        Integration.objects.attach_completed_connect(
            completed.integration_id, user, completed.credential, exposed_model_labels={ConnectionBridge._meta.label},
        )
    _assert_released_to(bridge, recipient)


def test_an_attachment_for_a_chooser_refuses_a_credential_of_another_user() -> None:
    """A person attaches only their own credential, judged on the locked row with their choice."""

    bridge, client = _bridge("chooser-credential")
    owners = _connect(client, bridge.owner, "account-one").credential
    stranger = create_user("chooser-credential-stranger")
    strangers = _connect(client, stranger, "stranger-account").credential

    # The bridge is bound to no account, so only the chooser rule refuses: not the owner's choice, not their grant.
    with pytest.raises(PermissionDenied):
        bridge.attach_credential(owners, chooser=stranger)
    with pytest.raises(PermissionDenied):
        bridge.attach_credential(strangers, chooser=bridge.owner)
    bridge.refresh_from_db()
    assert (bridge.credential_id, bridge.account_id) == (None, None)


@pytest.mark.django_db(transaction=True)
def test_connect_waiting_on_a_transfer_is_refused_once_it_commits_on_postgresql() -> None:
    """Connect's reuse waits on the transfer's row lock, then reads the recipient and is refused."""

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locks")
    bridge, client, _first = _bound_and_detached("transfer-reuse-race")
    recipient = create_user("transfer-reuse-race-recipient")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            # The transfer holds the bridge's row until this block commits.
            _transfer(bridge, recipient)
            contender, pid = submit(pool, lambda: _start(bridge, client))
            wait_for_lock(pid, contender)
        with pytest.raises(PermissionDenied):
            contender.result(timeout=10)
    _assert_released_to(bridge, recipient)


@pytest.mark.django_db(transaction=True)
def test_a_completed_connect_waiting_on_a_transfer_is_refused_once_it_commits_on_postgresql() -> None:
    """The completion reads its target before the transfer commits, waits on its row lock, then is refused."""

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locks")
    bridge, client = _bridge("transfer-complete-race")
    user = bridge.owner
    completed = _connect(client, user, "account-one", state_token=_start(bridge, client).state)
    recipient = create_user("transfer-complete-race-recipient")

    def complete() -> None:
        with actor_context(user):
            Integration.objects.attach_completed_connect(
                completed.integration_id, user, completed.credential,
                exposed_model_labels={ConnectionBridge._meta.label},
            )

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            _transfer(bridge, recipient)
            contender, pid = submit(pool, complete)
            wait_for_lock(pid, contender)
        with pytest.raises(PermissionDenied):
            contender.result(timeout=10)
    _assert_released_to(bridge, recipient)


def test_the_binding_cannot_be_patched_away_or_switched(monkeypatch) -> None:
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: None)
    bridge, client = _bridge("binding-patch")
    first = _connect(client, bridge.owner, "account-one")
    second = _connect(client, bridge.owner, "account-two")
    bridge.attach_credential(first.credential)
    bridge.refresh_from_db()

    def patch(fields: dict[str, Any]) -> None:
        with actor_context(bridge.owner), transaction.atomic():
            bridge.with_actor(bridge.owner).prepare_patch(fields)

    # A null account keeps the binding, so another account's credential is still refused.
    with pytest.raises(OAuthFlowError) as refused:
        patch({"credential_id": second.credential.pk, "account_id": None})
    assert refused.value.code == ACCOUNT_SWITCH_REFUSED
    with pytest.raises(OAuthFlowError) as switched:
        patch({"account_id": second.account.pk})
    assert switched.value.code == ACCOUNT_SWITCH_REFUSED
    patch({"credential_id": None, "account_id": None})
    bridge.refresh_from_db()
    assert (bridge.credential_id, bridge.account_id) == (None, first.account.pk)


def test_consumer_scopes_join_the_defaults_and_must_be_in_the_catalogue() -> None:
    client = OAuthClient(slug="scoped", default_scopes=["openid", "email"], scopes_catalogue=["calendar", "mail"])

    assert client.requested_scopes() == ["openid", "email"]
    assert client.requested_scopes(["calendar", "email", "calendar"]) == ["openid", "email", "calendar"]
    assert client.requested_scopes(["mail"], granted=["calendar", "userinfo.unknown"]) == [
        "openid", "email", "mail", "calendar",
    ]
    with pytest.raises(OAuthFlowError) as refused:
        client.requested_scopes(["drive"])
    assert refused.value.code == SCOPE_NOT_IN_CATALOGUE


def test_connect_requests_the_consumer_scopes_and_leaves_the_prompt_to_the_provider(monkeypatch) -> None:
    monkeypatch.setattr(ConnectionAdapter, "oauth_scopes", ("calendar",))
    bridge, client = _bridge("scoped-connect", authorize_params={"access_type": "offline", "prompt": "consent"})

    # Not yet connected as an account: the user's live credential is never attached silently.
    started = _start(bridge, client)

    params = _authorize_params(started)
    assert params["scope"] == ["openid email calendar"]
    assert params["prompt"] == ["consent"]
    assert params["access_type"] == ["offline"]
    assert "login_hint" not in params


def test_a_bound_account_credential_is_reused_only_when_it_holds_the_consumer_scopes(monkeypatch) -> None:
    bridge, client = _bridge("scoped-reuse")
    first = _connect(client, bridge.owner, "account-one")
    bridge.attach_credential(first.credential)
    with system_context(reason="fixtures.load"):
        ConnectionBridge.objects.filter(pk=bridge.pk).update(credential=None, lifecycle="disconnected")
    bridge.refresh_from_db()

    monkeypatch.setattr(ConnectionAdapter, "oauth_scopes", ("mail",))
    started = _start(bridge, client)
    params = _authorize_params(started)
    assert params["login_hint"] == ["account-one@example.com"]
    # The account's grant is asked for again, so the new scope never narrows it.
    assert params["scope"] == ["openid email mail calendar"]

    monkeypatch.setattr(ConnectionAdapter, "oauth_scopes", ("calendar",))
    assert _start(bridge, client) is None
    bridge.refresh_from_db()
    assert bridge.credential_id == first.credential.pk


def test_connect_is_offered_again_when_the_grant_lacks_a_declared_scope(monkeypatch) -> None:
    bridge, client = _bridge("scope-admission")
    first = _connect(client, bridge.owner, "account-one")
    bridge.attach_credential(first.credential)
    bridge.refresh_from_db()

    with actor_context(bridge.owner):
        monkeypatch.setattr(ConnectionAdapter, "oauth_scopes", ("calendar",))
        assert not bridge.can_connect(bridge.owner)
        monkeypatch.setattr(ConnectionAdapter, "oauth_scopes", ("mail",))
        assert bridge.can_connect(bridge.owner)
    # A disconnected row on that grant offers Connect, never Resume beside it.
    with system_context(reason="fixtures.load"):
        ConnectionBridge.objects.filter(pk=bridge.pk).update(lifecycle="disconnected")
    bridge.refresh_from_db()
    with actor_context(bridge.owner):
        assert bridge.can_connect(bridge.owner) and not bridge.can_resume()
        monkeypatch.setattr(ConnectionAdapter, "oauth_scopes", ("calendar",))
        assert bridge.can_resume() and not bridge.can_connect(bridge.owner)


def test_a_grant_that_drops_a_served_integrations_scope_is_refused(monkeypatch) -> None:
    monkeypatch.setattr(ConnectionAdapter, "oauth_scopes", ("calendar",))
    bridge, client = _bridge("scope-downgrade")
    first = _connect(client, bridge.owner, "account-one")
    bridge.attach_credential(first.credential)

    # Granular consent left the calendar box unticked.
    with pytest.raises(OAuthFlowError) as refused:
        _connect(client, bridge.owner, "account-one", scope="openid email")

    assert refused.value.code == SCOPE_NOT_GRANTED
    # A preset without a label for the scope names the scope itself.
    assert refused.value.public_message.endswith("connect again and allow it. Not granted: calendar.")
    first.credential.refresh_from_db()
    assert first.credential.granted_scopes == ["openid", "email", "calendar"]


def test_previously_granted_extras_are_asked_for_but_never_required(monkeypatch) -> None:
    bridge, client = _bridge("granted-extras")
    first = _connect(client, bridge.owner, "account-one", scope="openid email mail")
    bridge.attach_credential(first.credential)
    with system_context(reason="fixtures.load"):
        ConnectionBridge.objects.filter(pk=bridge.pk).update(credential=None, lifecycle="disconnected")
    bridge.refresh_from_db()
    monkeypatch.setattr(ConnectionAdapter, "oauth_scopes", ("calendar",))

    started = _start(bridge, client)
    assert _authorize_params(started)["scope"] == ["openid email calendar mail"]
    # The user unticks the old mail scope; nothing uses it, so the connect succeeds.
    completed = _connect(client, bridge.owner, "account-one", scope="openid email calendar", state_token=started.state)

    assert completed.credential.granted_scopes == ["openid", "email", "calendar"]


def test_a_provider_that_cannot_be_asked_for_consent_stores_what_it_gave() -> None:
    bridge, client = _bridge("no-consent-prompt")

    stored = _connect(client, bridge.owner, "account-one", refresh=None)

    assert "refresh_token" not in stored.credential.reveal()


def test_a_grant_without_a_refresh_token_restarts_the_connect_asking_for_consent() -> None:
    user = create_user("consent-restart")
    with system_context(reason="fixtures.load"):
        client = OAuthClient.objects.create(
            slug="google", provider_type="google", display_name="Google", client_id="google-client",
            client_secret="fake",
        )
    request = graphql_request(user, session=True)
    started = flow.start(request, client, REDIRECT, user_id=str(user.pk), flow=state.StateFlow.CONNECT)
    assert _authorize_params(started)["prompt"] == ["select_account"]
    provider = OidcProvider(
        issuer="https://accounts.google.com", client_id="google-client",
        token={"access_token": "no-refresh", "expires_in": 3600}, userinfo={"sub": "google-subject"},
    )

    with mock_transport(provider), pytest.raises(ConsentRequired) as refused:
        connect.complete_account_connect(client, code="code", state_token=started.state, redirect_uri=REDIRECT)
    with system_context(reason="fixtures.load"):
        assert not ExternalAccount.objects.filter(oauth_client=client).exists()

    restarted = flow.restart_with_consent(request, client, refused.value.record)
    assert _authorize_params(restarted)["prompt"] == ["select_account consent"]
    # The consent attempt stores what the provider gave; it never loops.
    with mock_transport(provider):
        stored = connect.complete_account_connect(
            client, code="code", state_token=restarted.state, redirect_uri=REDIRECT,
        )
    assert "refresh_token" not in stored.credential.reveal()


def test_connect_identifies_the_account_from_the_id_token_without_userinfo() -> None:
    bridge, client = _bridge("id-token-account", userinfo_endpoint="")
    user = bridge.owner
    provider = OidcProvider(
        issuer=ISSUER,
        client_id=client.client_id,
        token={"access_token": "resource-only", "refresh_token": "refresh", "scope": "openid email mail"},
        id_claims={"sub": "mailbox-subject", "email": "mailbox@example.com", "name": "Mailbox"},
    )
    state_token, _record = state.issue(client, REDIRECT, user_id=str(user.pk), flow=state.StateFlow.CONNECT)

    with mock_transport(provider) as requests:
        result = connect.complete_account_connect(client, code="code", state_token=state_token, redirect_uri=REDIRECT)

    assert not [request for request in requests if request.url.path.endswith("/userinfo")]
    assert (result.account.external_id, result.account.email) == ("mailbox-subject", "mailbox@example.com")
    assert result.account.display_name == "Mailbox"
    assert result.credential.external_account_id == result.account.pk

    forged = OidcProvider(
        issuer=ISSUER, client_id="another-client", token={"access_token": "resource-only"}, id_claims={"sub": "forged"},
    )
    state_token, _record = state.issue(client, REDIRECT, user_id=str(user.pk), flow=state.StateFlow.CONNECT)
    with mock_transport(forged), pytest.raises(OAuthFlowError) as refused:
        connect.complete_account_connect(client, code="code", state_token=state_token, redirect_uri=REDIRECT)
    assert refused.value.code == INVALID_ID_TOKEN


def test_token_response_identity_precedes_the_id_token_for_a_client_without_an_issuer() -> None:
    bridge, client = _bridge(
        "token-identity", issuer="", jwks_uri="", external_id_claim="account.uuid", token_identity_keys=["account"],
    )
    provider = OidcProvider(
        issuer=ISSUER, client_id=client.client_id,
        token={"access_token": "a", "refresh_token": "r", "account": {"uuid": "token-account"}},
        id_claims={"sub": "unverifiable-without-an-issuer"},
    )
    state_token, _record = state.issue(client, REDIRECT, user_id=str(bridge.owner.pk), flow=state.StateFlow.CONNECT)

    with mock_transport(provider):
        result = connect.complete_account_connect(client, code="code", state_token=state_token, redirect_uri=REDIRECT)

    assert result.account.external_id == "token-account"


def _race(*calls: Any) -> list[Any]:
    """Run each call on its own thread and database connection, released together."""

    barrier = threading.Barrier(len(calls))
    outcomes: list[Any] = []

    def run(call: Any) -> None:
        try:
            barrier.wait(timeout=10)
            with system_context(reason="fixtures.load"):
                outcomes.append(call())
        except OAuthFlowError as error:
            outcomes.append(error.code)
        finally:
            connection.close()

    threads = [threading.Thread(target=run, args=(call,)) for call in calls]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return outcomes


@pytest.mark.django_db(transaction=True)
def test_concurrent_attaches_bind_one_account_on_postgresql(monkeypatch) -> None:
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locks")
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: None)
    bridge, client = _bridge("attach-race")
    credentials = [_connect(client, bridge.owner, sub).credential for sub in ("account-one", "account-two")]

    def attach(credential: Any) -> Any:
        ConnectionBridge.objects.get(pk=bridge.pk).attach_credential(credential)
        return "attached"

    outcomes = _race(*(lambda credential=credential: attach(credential) for credential in credentials))

    assert sorted(outcomes) == [ACCOUNT_SWITCH_REFUSED, "attached"]


@pytest.mark.django_db(transaction=True)
def test_racing_first_connects_keep_the_refresh_token_on_postgresql() -> None:
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locks")
    bridge, client = _bridge("retention-race")
    user = bridge.owner
    with system_context(reason="fixtures.load"):
        account = ExternalAccount.objects.link(client, "racing", owner=user)

    def upsert(material: dict[str, str]) -> Any:
        return Credential.objects.upsert_for_user(
            user, client, CredentialKind.OAUTH, material, external_account=account,
        )

    _race(
        lambda: upsert({"access_token": "with", "refresh_token": "kept"}),
        lambda: upsert({"access_token": "without"}),
    )

    with system_context(reason="fixtures.load"):
        stored = Credential.objects.get(user=user, oauth_client=client, external_account=account)
    assert stored.reveal()["refresh_token"] == "kept"


@pytest.mark.django_db(transaction=True)
def test_legacy_adoption_racing_an_attach_binds_without_deadlock_on_postgresql(monkeypatch) -> None:
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locks")
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: None)
    bridge, client = _bridge("adoption-race")
    user = bridge.owner
    with system_context(reason="fixtures.load"):
        legacy = Credential.objects.upsert_for_user(user, client, CredentialKind.OAUTH, {"access_token": "legacy"})
        ConnectionBridge.objects.filter(pk=bridge.pk).update(credential=legacy)
        other = ConnectionBridge.objects.create(vendor=bridge.vendor, owner=user, lifecycle="disconnected")

    def attach() -> str:
        ConnectionBridge.objects.get(pk=other.pk).attach_credential(Credential.objects.get(pk=legacy.pk))
        return "attached"

    def adopt() -> str:
        _connect(client, user, "account-one")
        return "adopted"

    # Both writers lock integrations before the credential, so neither deadlocks.
    assert sorted(_race(attach, adopt)) == ["adopted", "attached"]

    with system_context(reason="fixtures.load"):
        adopted = Credential.objects.select_related("external_account").get(pk=legacy.pk)
        bridge.refresh_from_db()
        other.refresh_from_db()
    assert adopted.external_account.external_id == "account-one"
    assert bridge.account_id == adopted.external_account_id
    # An attach that read the credential before adoption committed stays unbound until its next connect.
    assert other.credential_id == legacy.pk and other.account_id in (None, adopted.external_account_id)


@pytest.mark.django_db(transaction=True)
def test_an_account_disconnect_waits_for_the_account_before_locking_its_credential_on_postgresql(monkeypatch) -> None:
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL row locks")
    monkeypatch.setattr(celery_app, "send_task", lambda name, **options: None)
    bridge, client = _bridge("disconnect-order")
    connected = _connect(client, bridge.owner, "account-one")

    def disconnect() -> bool:
        with system_context(reason="fixtures.load"):
            return Credential.objects.disconnect_account(bridge.owner, str(connected.account.sqid))

    with ThreadPoolExecutor(max_workers=1) as pool:
        with system_context(reason="fixtures.load"), transaction.atomic():
            # An OAuth connect locks the account first (``ExternalAccountManager.link``).
            ExternalAccount.objects.select_for_update().get(pk=connected.account.pk)
            contender, pid = submit(pool, disconnect)
            wait_for_lock(pid, contender)
            # The connect then takes the credential: the disconnect holds none of it yet.
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '3s'")
            Credential.objects.lock_with_served_integrations(connected.credential.pk)
        assert contender.result(timeout=10) is True


def test_an_account_connect_asks_again_for_what_the_users_grants_already_serve(monkeypatch) -> None:
    """Providers' Connect account renews every connection on the account, yet requires nothing of another account."""

    monkeypatch.setattr(ConnectionAdapter, "oauth_scopes", ("mail",))
    bridge, client = _bridge("renewal-scopes")
    first = _connect(client, bridge.owner, "account-one", scope="openid email mail")
    bridge.attach_credential(first.credential)
    assert Credential.objects.scopes_to_renew(bridge.owner, client) == {"mail"}
    assert Credential.objects.scopes_to_renew(create_user("renewal-outsider"), client) == set()

    started = _start_account_connect(client, bridge.owner)
    assert _authorize_params(started)["scope"] == ["openid email mail"]

    # Asked for, never required: another account the person picks may leave it unticked.
    second = _connect(client, bridge.owner, "account-two", scope="openid email", state_token=started.state)
    assert second.credential.granted_scopes == ["openid", "email"]


def _start_account_connect(client: OAuthClient, user: Any) -> SimpleNamespace:
    """Start an account connect through the public ``connect_account_start`` mutation (Providers' Connect account)."""

    schema = GraphQLSchemas([
        SchemaAddon({"public": {key: tuple(module.schemas["public"].get(key, ())) for key in SCHEMA_PART_KEYS}})
        for module in (graphql_records, iam_schema, integrate_schema)
    ]).build("public")
    started = _data(execute_schema(schema, """
        mutation Start($id: ID!) {
          connect_account_start(id: $id, redirect_uri: "https://app.example/integrate/oauth/callback") {
            authorize_url state error_code
          }
        }
    """, {"id": str(client.sqid)}, user=user, session=True))["connect_account_start"]
    assert started["error_code"] is None
    return SimpleNamespace(authorize_url=started["authorize_url"], state=started["state"])


def _remembering_google(started: Any) -> OidcProvider:
    """A Google that remembers the app's consent: it issues a refresh token only when asked for consent again."""

    asked = "consent" in _authorize_params(started).get("prompt", [""])[0].split()
    token = {"access_token": "renewed", "expires_in": 3600, "scope": "openid email profile"}
    if asked:
        token["refresh_token"] = "renewed-refresh"
    return OidcProvider(
        issuer="https://accounts.google.com", client_id="google-client", token=token,
        userinfo={"sub": "google-subject", "email": "subject@example.com"},
    )


def test_renewing_an_expired_or_revoked_grant_asks_for_consent_and_heals_it() -> None:
    """After ``invalid_grant`` the renewal asks for consent, so the provider issues a refresh token again."""

    user = create_user("expired-grant-renewal")
    with system_context(reason="fixtures.load"):
        client = OAuthClient.objects.create(
            slug="google", provider_type="google", display_name="Google", client_id="google-client",
            client_secret="fake", authorize_params={"access_type": "offline", "include_granted_scopes": "true"},
        )
    request = graphql_request(user, session=True)
    first = flow.start(request, client, REDIRECT, user_id=str(user.pk), flow=state.StateFlow.CONNECT, consent=True)
    with mock_transport(_remembering_google(first)):
        connected = connect.complete_account_connect(
            client, code="code", state_token=first.state, redirect_uri=REDIRECT,
        )
    credential = connected.credential
    with system_context(reason="fixtures.load"):
        # What a refresh the provider refuses with ``invalid_grant`` records.
        Credential.objects.filter(pk=credential.pk).update(status="expired", last_refresh_status="failed")

    # A renewal that skipped consent brings no refresh token, and the refused one is never carried forward.
    skipped = flow.start(request, client, REDIRECT, user_id=str(user.pk), flow=state.StateFlow.CONNECT)
    with mock_transport(_remembering_google(skipped)), pytest.raises(ConsentRequired):
        connect.complete_account_connect(client, code="code", state_token=skipped.state, redirect_uri=REDIRECT)
    credential.refresh_from_db()
    assert credential.status == "expired"

    # Connect account asks for consent up front, so one round trip heals the grant.
    renewal = _start_account_connect(client, user)
    assert _authorize_params(renewal)["prompt"] == ["select_account consent"]
    with mock_transport(_remembering_google(renewal)):
        healed = connect.complete_account_connect(
            client, code="code", state_token=renewal.state, redirect_uri=REDIRECT,
        )
    assert healed.credential.pk == credential.pk
    assert healed.credential.reveal()["refresh_token"] == "renewed-refresh"
    assert not healed.credential.is_reconnect_required
    assert not Credential.objects.any_reconnect_required(user, client)


def test_an_account_whose_grant_expired_is_listed_to_connect_again_not_to_choose() -> None:
    """The picker never offers a dead grant as ready: choosing it would sign in with an expired refresh token."""

    bridge, client = _bridge("expired-choice")
    first = _connect(client, bridge.owner, "account-one")
    assert bridge.credential_blockers([first.credential]) == [None]
    with system_context(reason="fixtures.load"):
        Credential.objects.filter(pk=first.credential.pk).update(status="expired", last_refresh_status="failed")
    first.credential.refresh_from_db()

    assert bridge.credential_blockers([first.credential]) == ["This account's sign-in has expired; connect it again."]
    with pytest.raises(ValidationError):
        bridge.admit_credential(first.credential)
