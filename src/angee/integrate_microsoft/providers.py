"""The Microsoft OAuth provider preset, for personal Microsoft accounts."""

from __future__ import annotations

from angee.integrate.oauth.providers import ImapAccess, OAuthProviderType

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
    refresh. An Outlook token's audience is Outlook, so Microsoft's userinfo
    endpoint refuses it; connect's userinfo read then finds no profile and the
    account is identified from the verified ID token's ``sub`` and ``email``.
    ``sub`` is unique to the app registration, so a client keeps its
    registration and rotates only its secret. Outlook mail is read over IMAP
    at ``outlook.office365.com`` with an :data:`OUTLOOK_IMAP` token
    (:attr:`imap_access`). The preset carries no login policy.
    """

    key = "microsoft"
    label = "Microsoft"
    category = "oidc"
    icon = "microsoft"
    connect_prompt = "select_account"
    imap_access = ImapAccess(host="outlook.office365.com", scopes=(OUTLOOK_IMAP,))
    scope_labels = {
        "openid": "Microsoft sign-in",
        "email": "your Microsoft email address",
        "profile": "your Microsoft profile",
        "offline_access": "staying connected (offline access)",
        OUTLOOK_IMAP: "Outlook mail access (read mail over IMAP)",
    }

    defaults = {
        "discovery_url": f"{CONSUMERS}/v2.0/.well-known/openid-configuration",
        "issuer": CONSUMERS_ISSUER,
        "jwks_uri": f"{CONSUMERS}/discovery/v2.0/keys",
        "authorize_endpoint": f"{CONSUMERS}/oauth2/v2.0/authorize",
        "token_endpoint": f"{CONSUMERS}/oauth2/v2.0/token",
        "external_id_claim": "sub",
        "email_claim": "email",
        "display_name_claim": "name",
        "scopes_catalogue": ["openid", "email", "profile", "offline_access", OUTLOOK_IMAP],
        "default_scopes": ["openid", "email", "profile", "offline_access"],
    }
