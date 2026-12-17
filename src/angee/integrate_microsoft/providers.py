"""The Microsoft OAuth provider preset, for personal Microsoft accounts."""

from __future__ import annotations

from collections.abc import Mapping

from angee.integrate.oauth.providers import ImapAccess, OAuthProviderType
from angee.integrate.oauth.state import StateFlow

CONSUMERS = "https://login.microsoftonline.com/consumers"
"""The Microsoft identity platform's endpoints for personal accounts (Outlook.com, Hotmail, Live)."""

CONSUMERS_ISSUER = "https://login.microsoftonline.com/9188040d-6c67-4c5b-b112-36a304b66dad/v2.0"
"""The ``iss`` of a personal account's ID token: the fixed tenant every personal account signs in through."""

OUTLOOK_IMAP = "https://outlook.office.com/IMAP.AccessAsUser.All"
"""Outlook mail over IMAP: the scope Outlook's IMAP server takes a token with."""


class MicrosoftType(OAuthProviderType):
    """The Microsoft identity platform's OAuth 2.0 and OpenID Connect endpoints, claims and scope catalogue.

    The preset targets personal Microsoft accounts through the ``consumers``
    authority; a work or school tenant sets its own authority's discovery,
    issuer and endpoints on the client row. Microsoft issues a refresh token
    only for ``offline_access``, a default scope here, and rotates it on every
    refresh. An Outlook token's audience is Outlook, which Microsoft's userinfo
    endpoint refuses, so connect identifies the account from the verified ID
    token. Outlook mail is read over IMAP at ``outlook.office365.com`` with an
    :data:`OUTLOOK_IMAP` token (:attr:`imap_access`). The preset carries no
    login policy.
    """

    key = "microsoft"
    label = "Microsoft"
    category = "oidc"
    icon = "microsoft"
    imap_access = ImapAccess(host="outlook.office365.com", scopes=(OUTLOOK_IMAP,))

    @classmethod
    def authorize_params(cls, flow: StateFlow, configured: Mapping[str, str], *, consent: bool) -> dict[str, str]:
        """Let a connect choose among the user's Microsoft accounts, and ask for consent on request.

        Sign-in keeps Microsoft's own prompt.
        """

        params = super().authorize_params(flow, configured, consent=consent)
        prompts = params.get("prompt", "").split()
        if "none" in prompts:
            # An operator's prompt=none admits no other value (OIDC Core §3.1.2.1).
            return params
        if flow == StateFlow.CONNECT:
            prompts.append("select_account")
        if consent:
            prompts.append("consent")
        if prompts:
            params["prompt"] = " ".join(dict.fromkeys(prompts))
        return params

    defaults = {
        "discovery_url": f"{CONSUMERS}/v2.0/.well-known/openid-configuration",
        "issuer": CONSUMERS_ISSUER,
        "jwks_uri": f"{CONSUMERS}/discovery/v2.0/keys",
        "authorize_endpoint": f"{CONSUMERS}/oauth2/v2.0/authorize",
        "token_endpoint": f"{CONSUMERS}/oauth2/v2.0/token",
        "token_endpoint_auth_method": "client_secret_post",
        "supports_pkce": True,
        "supports_refresh": True,
        "refresh_rotates": True,
        "external_id_claim": "sub",
        "email_claim": "email",
        "display_name_claim": "name",
        "scopes_catalogue": ["openid", "email", "profile", "offline_access", OUTLOOK_IMAP],
        "default_scopes": ["openid", "email", "profile", "offline_access"],
    }
