"""Addon provider refinements and protected-relation-free connection projections."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import httpx2
import pytest
import strawberry
import strawberry_django
from django.apps import apps
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rebac import actor_context, system_context
from rebac.graphql.strawberry_django import RebacDjangoOptimizerExtension

from angee.base.fields.implementation import ImplClassField
from angee.base.implementations import impl_choices
from angee.base.testing.queries import statement_startswith
from angee.iam.testing import create_user
from angee.integrate import connect
from angee.integrate.credentials import CredentialKind
from angee.integrate.errors import IntegrationError, RequestNotBuiltError, RequestNotSentError
from angee.integrate.oauth import state
from angee.integrate.oauth.client import OAuthClientProtocol, with_query
from angee.integrate.oauth.errors import OAuthFlowError
from angee.integrate.oauth.providers import OAuthProviderType
from angee.integrate.oauth.registrations import OAuthRegistrationExtension, operation_registrations
from angee.integrate.schema import IntegrationConnectionMixin, IntegrationOAuthMixin
from angee.integrate.testing.http import mock_transport, request_fields
from angee.integrate.testing.records import make_integration

Credential = apps.get_model("integrate", "Credential")
ExternalAccount = apps.get_model("integrate", "ExternalAccount")
Feed = apps.get_model("posts", "Feed")
OAuthClient = apps.get_model("integrate", "OAuthClient")


def test_query_parameters_replace_existing_keys_and_preserve_unrelated_values():
    result = with_query("https://provider.example/profile?proof=old&proof=older&lang=en#profile", {"proof": "new"})
    assert result == "https://provider.example/profile?lang=en&proof=new#profile"
    assert with_query("https://provider.example/profile?lang=en", {}) == "https://provider.example/profile?lang=en"


@pytest.mark.django_db
@pytest.mark.parametrize("refused", [False, True])
def test_addon_refines_grant_through_authlib_before_identity_or_persistence(refused):
    with override_settings(ANGEE_OAUTH_PROVIDER_TYPE_CLASSES={
        "generic_oauth2": "angee.integrate.testing.oauth.RefiningProvider",
    }), system_context(reason="fixtures.load"):
        user = create_user("grant-user")
        client = OAuthClient.objects.create(
            slug="extension", provider_type="generic_oauth2", display_name="Extension", client_id="application",
            client_secret="fake", token_endpoint="https://provider.example/token",
            userinfo_endpoint="https://provider.example/profile", authorize_endpoint="https://provider.example/auth",
        )
        assert client._meta.get_field("provider_type").registered_keys() == ("generic_oauth2",)
        token, _record = state.issue(
            client, "https://app.example/callback", user_id=str(user.pk), flow=state.StateFlow.CONNECT,
        )

        def respond(request):
            if request.url.path == "/profile":
                assert request.headers["Authorization"] == "Bearer refined"
                assert request.url.params["proof"] == "refined"
                return httpx2.Response(200, json={"sub": "external-user"})
            if request_fields(request)["grant_type"] == "resource_grant":
                if refused:
                    return httpx2.Response(400, json={"error": "invalid_grant"})
                return httpx2.Response(200, json={"access_token": "refined", "expires_in": 7200, "private": "omit"})
            return httpx2.Response(200, json={"access_token": "short", "expires_in": 60})

        with mock_transport(respond) as requests:
            if refused:
                with pytest.raises(OAuthFlowError):
                    connect.complete_account_connect(
                        client, code="code", state_token=token, redirect_uri="https://app.example/callback",
                    )
                assert Credential.objects.count() == ExternalAccount.objects.count() == 0
            else:
                result = connect.complete_account_connect(
                    client, code="code", state_token=token, redirect_uri="https://app.example/callback",
                )
                assert result.account.external_id == "external-user"
                assert result.credential.reveal() == {"access_token": "refined", "expires_in": 7200}
        assert request_fields(requests[1]) == {
            "grant_type": "resource_grant", "short_token": "short", "client_id": "application", "client_secret": "fake",
        }


@pytest.mark.django_db
def test_registration_snapshot_uses_readiness_and_environment_priority_without_secret_columns():
    with system_context(reason="fixtures.load"):
        OAuthClient.objects.create(slug="preferred", environment="dev", display_name="Development", client_id="dev")
        production = OAuthClient.objects.create(
            slug="preferred", display_name="Production", client_id="prod", is_enabled=False,
            authorize_endpoint="https://provider.example/auth", token_endpoint="https://provider.example/token",
        )
        OAuthClient.objects.create(slug="incomplete", display_name="Incomplete", client_id="application")
    operation = OAuthRegistrationExtension().on_operation()
    next(operation)
    try:
        with CaptureQueriesContext(connection) as queries:
            assert operation_registrations() == {}
            assert operation_registrations() == {}
    finally:
        operation.close()
    reads = [query["sql"] for query in queries if statement_startswith(query["sql"], "SELECT")]
    assert len(reads) == 1, reads
    assert "client_secret" not in reads[0]
    with system_context(reason="fixtures.load"):
        production.is_enabled = True
        production.save(update_fields=["is_enabled"])
        assert list(OAuthClient.objects.connectable()) == [production]
        assert OAuthClient.objects.enabled_for_slug("preferred") == production
    assert set(operation_registrations()) == {"preferred"}


@pytest.mark.django_db
@pytest.mark.parametrize("actor_kind", ["owner", "reader"])
def test_non_admin_connection_projection_batches_health_and_restricts_credential_status(monkeypatch, actor_kind):
    @strawberry_django.type(Feed)
    class ProjectedFeed(IntegrationConnectionMixin, IntegrationOAuthMixin):
        pass

    @strawberry.type
    class Query:
        @strawberry_django.field
        def feeds(self, info: strawberry.Info) -> list[ProjectedFeed]:
            return Feed.objects.with_actor(info.context.request.user)

    schema = strawberry.Schema(query=Query, extensions=[RebacDjangoOptimizerExtension, OAuthRegistrationExtension])
    with system_context(reason="fixtures.load"):
        owner, reader = create_user("projection-owner"), create_user("projection-reader")
        for index in range(4):
            feed = make_integration(
                f"projection-{index}", model=Feed, owner=owner, backend_class="feed", feed_backend_class="manual",
            )
            client = feed.credential.oauth_client
            client.authorize_endpoint = "https://provider.example/auth"
            client.token_endpoint = "https://provider.example/token"
            client.save(update_fields=["authorize_endpoint", "token_endpoint"])
            apps.get_model("integrate", "Integration").objects.get(pk=feed.pk).grant_record_access("viewer", reader)
        assert Feed.capability_impl_field().name == "feed_backend_class"
    actor = owner if actor_kind == "owner" else reader
    context = SimpleNamespace(request=SimpleNamespace(user=actor))
    cipher = Credential._meta.get_field("material")._fernet()
    decrypt = Mock(wraps=cipher.decrypt)
    monkeypatch.setattr(cipher, "decrypt", decrypt)
    with actor_context(actor), CaptureQueriesContext(connection) as queries:
        result = schema.execute_sync(
            "{ feeds { credentialStatus isReconnectRequired isOauthConnectable } }", context_value=context,
        )
    assert result.errors is None
    assert result.data == {"feeds": [{
        "credentialStatus": "active" if actor_kind == "owner" else None,
        "isReconnectRequired": False if actor_kind == "owner" else None, "isOauthConnectable": True,
    }] * 4}
    feed_reads = [query["sql"] for query in queries if Feed._meta.db_table in query["sql"]]
    assert len(feed_reads) == 1
    readiness_reads = [query for query in queries if f'FROM "{OAuthClient._meta.db_table}"' in query["sql"]]
    assert len(readiness_reads) == 1
    assert "feed_backend_class" in feed_reads[0]
    assert "client_secret" not in " ".join(query["sql"] for query in queries)
    # Unexpired listing rows use only public health; no encrypted material is loaded.
    material_reads = [query for query in queries if "material" in query["sql"]]
    assert material_reads == []
    decrypt.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("rows", [1, 6])
@pytest.mark.parametrize("expired_row", [False, True])
def test_connection_health_listing_decrypts_only_the_expired_row(monkeypatch, rows, expired_row):
    with system_context(reason="fixtures.load"):
        for index in range(rows):
            integration = make_integration(
                f"lazy-health-{index}", kind="oauth", material={"access_token": "fake", "refresh_token": "fake"},
            )
            if expired_row and index == 0:
                credential = integration.credential
                credential.expires_at = timezone.now() - timedelta(minutes=1)
                credential.save(update_fields=["expires_at"])
    field = Credential._meta.get_field("material")
    cipher = field._fernet()
    decrypt = Mock(wraps=cipher.decrypt)
    monkeypatch.setattr(cipher, "decrypt", decrypt)
    with CaptureQueriesContext(connection) as queries:
        credentials = list(Credential.objects.connection_health())
        assert all(not credential.is_reconnect_required for credential in credentials)
    assert len(credentials) == rows
    assert decrypt.call_count == int(expired_row)
    reads = [query for query in queries if statement_startswith(query["sql"], "SELECT")
             and Credential._meta.db_table in query["sql"]]
    assert len(reads) == 1 + int(expired_row)
    assert len([query for query in queries if "material" in query["sql"]]) == int(expired_row)


@pytest.mark.parametrize("status,failed,expired,refreshable,expected", [
    ("active", False, False, False, False), ("revoked", False, False, True, True),
    ("active", True, False, True, True), ("active", False, True, True, False),
    ("active", False, True, False, True),
])
def test_credential_health_derives_refreshability_from_owning_facts(status, failed, expired, refreshable, expected):
    credential = Credential(
        status=status, last_refresh_status="failed" if failed else "ok", kind="oauth",
        oauth_client=OAuthClient(supports_refresh=True),
        material=Credential.encode_material({
            "access_token": "fake", **({"refresh_token": "fake"} if refreshable else {}),
        }),
        expires_at=timezone.now() - timedelta(minutes=1) if expired else None,
    )
    assert credential.is_reconnect_required is expected


@pytest.mark.django_db
def test_expired_refreshable_grant_is_reused_but_failed_refresh_requires_consent():
    with system_context(reason="fixtures.load"):
        integration = make_integration(
            "refreshable-grant", kind="oauth", material={"access_token": "fake", "refresh_token": "fake-refresh"},
        )
        credential = integration.credential
        credential.expires_at = timezone.now() - timedelta(minutes=1)
        credential.save(update_fields=["expires_at"])
        assert Credential.objects.live_oauth_for_user(
            credential.user, credential.oauth_client, external_account=credential.external_account,
        ).pk == credential.pk
        credential.last_refresh_status = "failed"
        credential.save(update_fields=["last_refresh_status"])
        assert Credential.objects.live_oauth_for_user(
            credential.user, credential.oauth_client, external_account=credential.external_account,
        ) is None


@pytest.mark.django_db
def test_material_and_client_changes_immediately_change_refreshability():
    with system_context(reason="fixtures.load"):
        integration = make_integration("material-refreshability", kind="oauth", material={"access_token": "fake"})
        credential = integration.credential
        credential.expires_at = timezone.now() - timedelta(minutes=1)
        credential.save(update_fields=["expires_at"])
        assert credential.is_reconnect_required
        # A consent that grants a refresh token, its access token already expired.
        credential = Credential.objects.upsert_for_user(
            credential.user, credential.oauth_client, "oauth",
            {"access_token": "fake", "refresh_token": "fake-refresh", "expires_in": -60},
        )
        assert credential.refreshable and not credential.is_reconnect_required
        credential.oauth_client.supports_refresh = False
        credential.oauth_client.save(update_fields=["supports_refresh"])
        credential.refresh_from_db()
        assert not credential.refreshable and credential.is_reconnect_required
        credential.oauth_client.supports_refresh = True
        credential.oauth_client.save(update_fields=["supports_refresh"])
        credential.refresh_from_db()
        assert credential.refreshable and not credential.is_reconnect_required


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("forced", [False, True])
@pytest.mark.parametrize("not_sent", [False, True])
def test_transport_failure_during_refresh_preserves_consent_health(forced, not_sent):
    with system_context(reason="fixtures.load"):
        integration = make_integration(
            "temporary-refresh", kind="oauth", material={"access_token": "fake", "refresh_token": "fake-refresh"},
        )
        credential = integration.credential
        credential.oauth_client.token_endpoint = "https://provider.example/token"
        credential.oauth_client.client_secret = "fake-secret"
        credential.oauth_client.save(update_fields=["token_endpoint", "client_secret"])
        credential.expires_at = timezone.now() - timedelta(minutes=1)
        credential.save(update_fields=["expires_at"])

    def refuse_transport(request):
        if not_sent:
            raise RequestNotSentError()
        raise httpx2.ConnectError("private transport diagnostic", request=request)

    with (
        mock_transport(refuse_transport) as requests,
        system_context(reason="fixtures.load"),
        pytest.raises(OAuthFlowError) as raised,
    ):
        (credential.refresh_now if forced else credential.ensure_fresh)()
    credential.refresh_from_db()
    assert len(requests) == 1
    assert request_fields(requests[0])["grant_type"] == "refresh_token"
    assert raised.value.code == "token_exchange_failed" and raised.value.http_status == 503
    assert raised.value.transient and credential.last_refresh_status == "ok"
    assert isinstance(raised.value.__cause__, RequestNotSentError if not_sent else httpx2.ConnectError)
    assert credential.reveal() == {"access_token": "fake", "refresh_token": "fake-refresh"}
    assert credential.status == "active" and credential.refreshable
    assert not credential.is_reconnect_required


@pytest.mark.django_db(transaction=True)
def test_a_token_request_the_library_will_not_build_is_a_permanent_refusal():
    """Not sent, but the same request fails the same way: the refusal reads the failure's own transience."""

    with system_context(reason="fixtures.load"):
        credential = make_integration(
            "unbuildable-refresh", kind="oauth", material={"access_token": "fake", "refresh_token": "fake-refresh"},
        ).credential
        credential.oauth_client.token_endpoint = "https://provider.example/token"
        credential.oauth_client.save(update_fields=["token_endpoint"])

    def refuse(request):
        raise RequestNotBuiltError()

    with (
        mock_transport(refuse),
        system_context(reason="fixtures.load"),
        pytest.raises(OAuthFlowError) as raised,
    ):
        credential.refresh_now()
    error = raised.value
    assert (error.code, error.http_status, error.transient) == ("token_exchange_failed", 400, False)


@pytest.mark.parametrize(("failure", "raised"), [
    pytest.param(RequestNotSentError(), True, id="a-revocation-not-sent-is-retried"),
    pytest.param(RequestNotBuiltError(), False, id="one-that-cannot-be-built-is-best-effort"),
])
def test_revocation_not_sent_is_retried_only_when_a_later_attempt_can_send_it(failure, raised):
    protocol = OAuthClientProtocol(OAuthClient(
        slug="provider", display_name="Provider", client_id="client-id",
        token_endpoint="https://provider.example/token", revoke_endpoint="https://provider.example/revoke",
    ))

    def refuse(request):
        raise failure

    with mock_transport(refuse) as requests:
        if raised:
            with pytest.raises(OAuthFlowError) as refused:
                protocol.revoke_token("access-token")
            assert (refused.value.http_status, refused.value.transient) == (503, True)
        else:
            protocol.revoke_token("access-token")
    assert len(requests) == 1


def test_provider_choices_are_contributed_through_the_native_impl_registry():
    with override_settings(ANGEE_OAUTH_PROVIDER_TYPE_CLASSES={
        "generic_oauth2": "angee.integrate.oauth.providers.GenericOAuth2",
        "contributed": "angee.integrate.testing.oauth.ContributedProvider",
    }):
        field = ImplClassField(OAuthProviderType)
        assert field.registered_keys() == ("contributed", "generic_oauth2")
        assert {choice.key for choice in impl_choices(OAuthProviderType)} == {"contributed", "generic_oauth2"}
        assert field.resolve_class("contributed").key == "contributed"



@pytest.mark.django_db
def test_channel_typed_feed_resolves_the_feed_admission_selector():
    Channel = apps.get_model("messaging", "Channel")

    @strawberry_django.type(Channel)
    class ProjectedChannel(IntegrationConnectionMixin, IntegrationOAuthMixin):
        pass

    @strawberry.type
    class Query:
        @strawberry_django.field
        def channels(self, info: strawberry.Info) -> list[ProjectedChannel]:
            return Channel.objects.with_actor(info.context.request.user)

    schema = strawberry.Schema(query=Query, extensions=[RebacDjangoOptimizerExtension, OAuthRegistrationExtension])
    with system_context(reason="fixtures.load"):
        feed = make_integration("channel-feed-admission", model=Feed, backend_class="feed", feed_backend_class="manual")
        Feed.objects.filter(pk=feed.pk).update(credential=None, lifecycle="disconnected")
    with actor_context(feed.owner):
        result = schema.execute_sync(
            "{ channels { canConnect canResume canRetryDiscovery isOauthConnectable } }",
            context_value=SimpleNamespace(request=SimpleNamespace(user=feed.owner)),
        )
    assert result.errors is None
    assert result.data == {"channels": [{
        "canConnect": True, "canResume": False, "canRetryDiscovery": False, "isOauthConnectable": True,
    }]}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("request_format", ["form", "json"])
@pytest.mark.parametrize("status", [429, 503, None])
@pytest.mark.parametrize("expired", [False, True])
def test_preexpiry_refresh_failure_keeps_valid_access_token(request_format, status, expired):
    """A rate limit, an outage or a request never sent stays transient on both token request formats."""

    with system_context(reason="fixtures.load"):
        credential = make_integration(
            "preexpiry-refresh", kind="oauth", material={"access_token": "fake", "refresh_token": "fake-refresh"},
        ).credential
        credential.expires_at = timezone.now() + timedelta(minutes=-1 if expired else 2)
        credential.save(update_fields=["expires_at"])
        credential.oauth_client.token_endpoint = "https://provider.example/token"
        credential.oauth_client.token_request_format = request_format
        credential.oauth_client.save(update_fields=["token_endpoint", "token_request_format"])

    def refuse(request):
        if status is None:
            raise RequestNotSentError()
        return httpx2.Response(status, json={"error": "rate_limited" if status == 429 else "server_error"})

    with mock_transport(refuse), system_context(reason="fixtures.load"):
        if expired:
            with pytest.raises(IntegrationError):
                credential.ensure_fresh()
        else:
            credential.ensure_fresh()
            assert credential.secret_value() == "fake"
        credential.refresh_from_db()
        assert credential.last_refresh_status == "ok" and not credential.is_reconnect_required


def test_signing_secret_refuses_public_clients_without_reading_storage():
    class PublicClient:
        is_public_client = OAuthClient.is_public_client
        manual_redirect_uri = "https://provider.example/manual"

        @property
        def client_secret(self):
            raise AssertionError("public client secret storage must stay unread")

    with pytest.raises(IntegrationError, match="Public OAuth clients"):
        OAuthClientProtocol(PublicClient()).confidential_client_secret()
    protocol = OAuthClientProtocol(OAuthClient(manual_redirect_uri="", client_secret="fake"))
    assert protocol.confidential_client_secret() == "fake"


def test_signing_secret_refuses_a_confidential_client_without_a_secret():
    with pytest.raises(IntegrationError, match="has no client secret"):
        OAuthClientProtocol(OAuthClient(manual_redirect_uri="", client_secret="")).confidential_client_secret()


@pytest.mark.parametrize(("response_scope", "granted"), [(None, "openid email"), ("openid", "openid")])
def test_a_code_exchange_that_omits_scope_granted_the_requested_scopes(response_scope, granted):
    """RFC 6749 §5.1: a response names ``scope`` only when it differs from the request."""

    client = OAuthClient(slug="scope-omitted", client_id="client", client_secret="secret",
                         token_endpoint="https://provider.example/token")
    body = {"access_token": "granted", **({"scope": response_scope} if response_scope else {})}
    with mock_transport(lambda request: httpx2.Response(200, json=body)):
        tokens = OAuthClientProtocol(client).exchange_code(
            code="code", redirect_uri="https://app.example/callback", scopes=("openid", "email"),
        )
    assert tokens["scope"] == granted
    assert CredentialKind.OAUTH.handler.upsert_fields(tokens)["granted_scopes"] == granted.split()


@pytest.mark.parametrize("request_format", ["form", "json"])
@pytest.mark.parametrize("provider_type, expected", [("generic_oauth2", True), ("anthropic", False)])
def test_refresh_grant_parameters_are_selected_by_provider(request_format, provider_type, expected):
    client = OAuthClient(slug="grant-policy", client_id="client", token_endpoint="https://provider.example/token",
                         token_request_format=request_format, provider_type=provider_type,
                         token_params={"expires_in": 3600, "audience": "inference"})
    with mock_transport(lambda request: httpx2.Response(200, json={"access_token": "accepted"})) as requests:
        tokens = OAuthClientProtocol(client).exchange_grant("refresh_token", refresh_token="refresh")
    assert tokens["access_token"] == "accepted"
    fields = request_fields(requests[0])
    assert ("expires_in" in fields) is expected
    assert fields["audience"] == "inference"


@pytest.mark.django_db(transaction=True)
def test_an_expired_or_revoked_grant_is_refused_once_and_heals_on_new_consent(caplog):
    """``invalid_grant`` refuses the grant itself: it expires the credential, exchanged and logged once."""

    with system_context(reason="fixtures.load"):
        credential = make_integration(
            "revoked-grant", kind="oauth", material={"access_token": "fake", "refresh_token": "fake-refresh"},
        ).credential
        credential.oauth_client.token_endpoint = "https://provider.example/token"
        credential.oauth_client.client_secret = "fake-secret"
        credential.oauth_client.save(update_fields=["token_endpoint", "client_secret"])
        credential.expires_at = timezone.now() - timedelta(minutes=1)
        credential.save(update_fields=["expires_at"])

    def refuse(request):
        return httpx2.Response(400, json={"error": "invalid_grant", "error_description": "expired or revoked"})

    with mock_transport(refuse) as requests, system_context(reason="fixtures.load"):
        for _ in range(3):
            credential.ensure_fresh()
            type(credential).objects.get(pk=credential.pk).ensure_fresh()
    credential.refresh_from_db()
    assert len(requests) == 1
    assert (credential.status, credential.last_refresh_status) == ("expired", "failed")
    assert credential.is_reconnect_required
    assert len([record for record in caplog.records if "refresh failed" in record.getMessage()]) == 1

    with system_context(reason="fixtures.load"):
        healed = Credential.objects.upsert_for_user(
            credential.user, credential.oauth_client, "oauth",
            {"access_token": "fresh", "refresh_token": "fresh-refresh", "expires_in": -60},
            external_account=credential.external_account,
        )
    assert healed.pk == credential.pk and healed.status == "active" and not healed.is_reconnect_required
    with (
        mock_transport(lambda request: httpx2.Response(200, json={"access_token": "renewed", "expires_in": 3600}))
        as requests,
        system_context(reason="fixtures.load"),
    ):
        healed.ensure_fresh()
    assert len(requests) == 1 and healed.secret_value() == "renewed" and healed.last_refresh_status == "ok"


@pytest.mark.django_db(transaction=True)
def test_a_refusal_of_the_deployment_not_the_grant_heals_at_the_next_refresh():
    """``invalid_client`` is permanent but not the grant's: the credential stays active and retries once fixed."""

    with system_context(reason="fixtures.load"):
        credential = make_integration(
            "client-refusal", kind="oauth", material={"access_token": "fake", "refresh_token": "fake-refresh"},
        ).credential
        credential.oauth_client.token_endpoint = "https://provider.example/token"
        credential.oauth_client.save(update_fields=["token_endpoint"])
        credential.expires_at = timezone.now() + timedelta(minutes=2)
        credential.save(update_fields=["expires_at"])

    with mock_transport(lambda request: httpx2.Response(401, json={"error": "invalid_client"})), \
            system_context(reason="fixtures.load"):
        credential.ensure_fresh()
    credential.refresh_from_db()
    assert (credential.status, credential.last_refresh_status) == ("active", "failed")
    with (
        mock_transport(lambda request: httpx2.Response(200, json={"access_token": "renewed", "expires_in": 3600}))
        as requests,
        system_context(reason="fixtures.load"),
    ):
        credential.ensure_fresh()
    assert len(requests) == 1 and not credential.is_reconnect_required


@pytest.mark.django_db(transaction=True)
def test_a_transient_refresh_refusal_is_retried_on_the_next_use():
    with system_context(reason="fixtures.load"):
        credential = make_integration(
            "transient-retry", kind="oauth", material={"access_token": "fake", "refresh_token": "fake-refresh"},
        ).credential
        credential.oauth_client.token_endpoint = "https://provider.example/token"
        credential.oauth_client.save(update_fields=["token_endpoint"])
        credential.expires_at = timezone.now() + timedelta(minutes=2)
        credential.save(update_fields=["expires_at"])

    with mock_transport(lambda request: httpx2.Response(503, json={"error": "server_error"})) as requests, \
            system_context(reason="fixtures.load"):
        credential.ensure_fresh()
        credential.ensure_fresh()
    assert len(requests) == 2
    credential.refresh_from_db()
    assert credential.last_refresh_status == "ok" and not credential.is_reconnect_required
