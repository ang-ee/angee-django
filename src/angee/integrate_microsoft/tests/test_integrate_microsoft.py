"""The Microsoft OAuth addon: one preset for personal accounts, one deployment client, Outlook over IMAP."""

from __future__ import annotations

import httpx2
import pytest
from django.apps import apps
from django.db.models.fields import NOT_PROVIDED
from rebac import system_context

from angee.iam.testing import create_user
from angee.integrate import connect
from angee.integrate.oauth import state
from angee.integrate.testing.http import mock_transport
from angee.integrate.testing.oidc import OidcProvider
from angee.integrate_microsoft.providers import CONSUMERS_ISSUER, OUTLOOK_IMAP, MicrosoftType
from angee.resources.entries import ResourceEntry, resource_manifest_for

OAuthClient = apps.get_model("integrate", "OAuthClient")
Resource = apps.get_model("resources", "Resource")

REDIRECT = "https://app.example/integrate/oauth/callback"


def test_microsoft_preset_owns_personal_account_endpoints_scopes_and_no_login_policy() -> None:
    defaults = MicrosoftType.effective_defaults()

    assert defaults["issuer"] == CONSUMERS_ISSUER
    assert defaults["token_endpoint"] == "https://login.microsoftonline.com/consumers/oauth2/v2.0/token"
    # Microsoft issues a refresh token only for offline_access, so every grant asks for it.
    assert defaults["default_scopes"] == ["openid", "email", "profile", "offline_access"]
    assert OUTLOOK_IMAP in defaults["scopes_catalogue"]
    assert not {"login_enabled", "link_on_email_match", "create_on_login"} & defaults.keys()


def test_a_mailbox_connect_asks_for_the_defaults_and_the_imap_scope() -> None:
    client = OAuthClient(provider_type="microsoft", **{
        key: value for key, value in MicrosoftType.effective_defaults().items()
        if key in {"scopes_catalogue", "default_scopes"}
    })

    assert client.requested_scopes(MicrosoftType.imap_access.scopes) == [
        "openid", "email", "profile", "offline_access", OUTLOOK_IMAP,
    ]


def test_a_connect_picks_an_account_and_never_asks_for_consent_again() -> None:
    connect_flow, login_flow = state.StateFlow.CONNECT, state.StateFlow.LOGIN

    assert MicrosoftType.authorize_params(connect_flow, {}, consent=False) == {"prompt": "select_account"}
    # Microsoft issues a refresh token for offline_access on every grant: a consent restart gains nothing.
    assert MicrosoftType.authorize_params(connect_flow, {}, consent=True) == {"prompt": "select_account"}
    assert not OAuthClient(provider_type="microsoft").asks_consent_again(connect_flow)
    assert MicrosoftType.authorize_params(login_flow, {}, consent=False) == {}


@pytest.mark.django_db
def test_a_connect_identifies_the_account_from_the_id_token_when_userinfo_refuses_the_outlook_token(settings) -> None:
    # OAuth state stays in the standalone host's process-local test cache.
    settings.ANGEE_INTEGRATE_ALLOW_LOCAL_OAUTH_STATE_CACHE = True
    user = create_user("outlook-owner")
    provider = OidcProvider(
        issuer=CONSUMERS_ISSUER,
        client_id="microsoft-client",
        token={"access_token": "outlook-only", "refresh_token": "refresh", "scope": f"openid email {OUTLOOK_IMAP}"},
        id_claims={"sub": "microsoft-subject", "email": "mailbox@outlook.example", "name": "Mailbox"},
    )
    with system_context(reason="fixtures.load"):
        client = OAuthClient.objects.create(
            slug="microsoft-test", provider_type="microsoft", client_id="microsoft-client", client_secret="fake",
            **{
                **MicrosoftType.effective_defaults(),
                "discovery_url": f"{CONSUMERS_ISSUER}/.well-known/openid-configuration",
                "jwks_uri": provider.metadata["jwks_uri"],
            },
        )
    state_token, _record = state.issue(client, REDIRECT, user_id=str(user.pk), flow=state.StateFlow.CONNECT)

    def refuse_userinfo(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/userinfo"):
            return httpx2.Response(401)
        return provider(request)

    with mock_transport(refuse_userinfo) as requests:
        result = connect.complete_account_connect(client, code="code", state_token=state_token, redirect_uri=REDIRECT)

    assert [request for request in requests if request.url.path.endswith("/userinfo")]

    # The email is the IMAP login name the mailbox authenticates with.
    assert (result.account.external_id, result.account.email) == ("microsoft-subject", "mailbox@outlook.example")
    assert result.credential.reveal()["refresh_token"] == "refresh"


def test_microsoft_seeds_the_deployment_client_bare() -> None:
    config = apps.get_app_config("integrate_microsoft")
    declaration = next(item for item in resource_manifest_for(config)["install"])
    rows = ResourceEntry.from_declaration(config, "install", declaration).read_groups()[0].dataset.dict
    seeded = {key: value for key, value in rows[0].items() if value is not NOT_PROVIDED}

    assert seeded == {
        "_xref": "oauth_microsoft", "slug": "microsoft", "environment": "prod", "provider_type": "microsoft",
        "display_name": "Microsoft", "icon": "microsoft",
    }


@pytest.mark.django_db
def test_the_seeded_microsoft_client_takes_the_preset_and_needs_its_registration() -> None:
    with system_context(reason="test Microsoft seed"):
        Resource.objects.load_addons((apps.get_app_config("integrate_microsoft"),), tiers=[Resource.Tier.INSTALL])
        microsoft = OAuthClient.objects.get(slug="microsoft", environment="prod")

    preset = MicrosoftType.effective_defaults()
    for field in ("issuer", "authorize_endpoint", "token_endpoint", "jwks_uri", "discovery_url"):
        assert getattr(microsoft, field) == preset[field]
    assert microsoft.default_scopes == preset["default_scopes"]
    assert (microsoft.client_id, microsoft.configuration_state) == ("", "needs_client")
