"""The Microsoft OAuth addon: one preset for personal accounts, one deployment client, Outlook over IMAP."""

from __future__ import annotations

import pytest
from django.apps import apps
from django.db.models.fields import NOT_PROVIDED
from rebac import system_context

from angee.integrate.oauth import state
from angee.integrate.oauth.client import OAuthClientProtocol
from angee.integrate.oauth.errors import OAuthFlowError
from angee.integrate.testing.http import mock_transport
from angee.integrate.testing.oidc import OidcProvider
from angee.integrate_microsoft.providers import CONSUMERS_ISSUER, OUTLOOK_IMAP, MicrosoftType
from angee.resources.entries import ResourceEntry, resource_manifest_for

OAuthClient = apps.get_model("integrate", "OAuthClient")
Resource = apps.get_model("resources", "Resource")


def test_microsoft_preset_owns_personal_account_endpoints_scopes_and_no_login_policy() -> None:
    defaults = MicrosoftType.effective_defaults()

    assert defaults["issuer"] == CONSUMERS_ISSUER
    assert defaults["token_endpoint"] == "https://login.microsoftonline.com/consumers/oauth2/v2.0/token"
    # Microsoft issues a refresh token only for offline_access, so every grant asks for it.
    assert defaults["default_scopes"] == ["openid", "email", "profile", "offline_access"]
    assert OUTLOOK_IMAP in defaults["scopes_catalogue"]
    assert not {"login_enabled", "link_on_email_match", "create_on_login"} & defaults.keys()


def test_outlook_mail_is_read_over_imap_with_the_outlook_scope() -> None:
    access = MicrosoftType.imap_access

    assert access is not None
    assert (access.host, access.scopes) == ("outlook.office365.com", (OUTLOOK_IMAP,))


def test_a_mailbox_connect_asks_for_the_defaults_and_the_imap_scope() -> None:
    client = OAuthClient(provider_type="microsoft", **{
        key: value for key, value in MicrosoftType.effective_defaults().items()
        if key in {"scopes_catalogue", "default_scopes"}
    })

    assert client.requested_scopes(MicrosoftType.imap_access.scopes) == [
        "openid", "email", "profile", "offline_access", OUTLOOK_IMAP,
    ]


def test_personal_account_id_tokens_verify_against_the_consumers_issuer_and_connect_picks_an_account() -> None:
    client = OAuthClient(
        provider_type="microsoft", client_id="microsoft-client", issuer=CONSUMERS_ISSUER,
        jwks_uri=MicrosoftType.effective_defaults()["jwks_uri"],
    )
    provider = OidcProvider(issuer=CONSUMERS_ISSUER, client_id="microsoft-client")
    protocol = OAuthClientProtocol(client)
    with mock_transport(provider):
        claims = protocol.verify_id_token(provider.id_token(sub="microsoft-subject"))
        with pytest.raises(OAuthFlowError):
            protocol.verify_id_token(provider.id_token(sub="microsoft-subject", iss="https://elsewhere.example"))
    assert client.external_id_from_claims(claims) == "microsoft-subject"

    assert MicrosoftType.authorize_params(state.StateFlow.CONNECT, {}, consent=False) == {"prompt": "select_account"}
    assert MicrosoftType.authorize_params(state.StateFlow.CONNECT, {}, consent=True) == {
        "prompt": "select_account consent",
    }
    assert MicrosoftType.authorize_params(state.StateFlow.LOGIN, {}, consent=False) == {}
    assert MicrosoftType.authorize_params(state.StateFlow.CONNECT, {"prompt": "none"}, consent=True) == {
        "prompt": "none",
    }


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
