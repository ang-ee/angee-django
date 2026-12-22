"""The Google OAuth provider preset."""

from __future__ import annotations

from angee.integrate.oauth.providers import ImapAccess, OAuthProviderType

GMAIL = "https://mail.google.com/"
"""Gmail over IMAP and SMTP: the one scope Gmail's servers take a token with (a restricted scope)."""


class GoogleType(OAuthProviderType):
    """Google's OAuth 2.0 and OpenID Connect endpoints, claims and scope catalogue.

    The catalogue lists every scope a Google consumer may request through one
    Google client. ``include_granted_scopes`` asks Google for incremental
    authorization, so a consumer that adds a scope keeps the scopes the account
    granted before; ``access_type=offline`` asks for a refresh token. Gmail is
    read over IMAP at ``imap.gmail.com`` with a :data:`GMAIL` token
    (:attr:`imap_access`). The preset carries no login policy.
    """

    key = "google"
    label = "Google"
    category = "oidc"
    icon = "google"
    connect_prompt = "select_account"
    consent_prompt = "consent"
    imap_access = ImapAccess(host="imap.gmail.com", scopes=(GMAIL,))
    scope_labels = {
        "openid": "Google sign-in",
        "email": "your Google email address",
        "profile": "your Google profile",
        GMAIL: "Gmail access (read and send mail)",
        "https://www.googleapis.com/auth/calendar.readonly": "Google Calendar access (view calendars)",
        "https://www.googleapis.com/auth/calendar.events": "Google Calendar access (view and edit events)",
        "https://www.googleapis.com/auth/drive.readonly": "Google Drive access (view files)",
        "https://www.googleapis.com/auth/drive.file": "Google Drive access (files this app uses)",
        "https://www.googleapis.com/auth/youtube.force-ssl": "YouTube access (manage your account)",
        "https://www.googleapis.com/auth/cloud-platform": "Google Cloud access",
    }

    @classmethod
    def issuers(cls, issuer: str) -> tuple[str, ...]:
        """Google signs ID tokens as ``https://accounts.google.com`` or ``accounts.google.com``."""

        return tuple(dict.fromkeys((issuer, issuer.removeprefix("https://"))))

    defaults = {
        "discovery_url": "https://accounts.google.com/.well-known/openid-configuration",
        "issuer": "https://accounts.google.com",
        "jwks_uri": "https://www.googleapis.com/oauth2/v3/certs",
        "authorize_endpoint": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_endpoint": "https://oauth2.googleapis.com/token",
        "revoke_endpoint": "https://oauth2.googleapis.com/revoke",
        "userinfo_endpoint": "https://openidconnect.googleapis.com/v1/userinfo",
        "supports_pkce": True,
        "supports_refresh": True,
        "authorize_params": {"access_type": "offline", "include_granted_scopes": "true"},
        "external_id_claim": "sub",
        "email_claim": "email",
        "display_name_claim": "name",
        "avatar_url_claim": "picture",
        "scopes_catalogue": [
            "openid",
            "email",
            "profile",
            GMAIL,
            "https://www.googleapis.com/auth/calendar.readonly",
            "https://www.googleapis.com/auth/calendar.events",
            "https://www.googleapis.com/auth/drive.readonly",
            "https://www.googleapis.com/auth/drive.file",
            "https://www.googleapis.com/auth/youtube.force-ssl",
            # Gemini through the Google Cloud APIs.
            "https://www.googleapis.com/auth/cloud-platform",
        ],
        "default_scopes": ["openid", "email", "profile"],
    }
