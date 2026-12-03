"""OAuth provider-type implementations selected by ``OAuthClient.provider_type``."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

from angee.base.implementations import ImplBase

if TYPE_CHECKING:
    from angee.integrate.oauth.client import OAuthClientProtocol
    from angee.integrate.oauth.state import StateFlow


@dataclass(frozen=True)
class ImapAccess:
    """How a provider's mailboxes are read over IMAP with its OAuth access token (SASL XOAUTH2).

    ``host`` is the provider's IMAP server, reached over implicit TLS on IMAP's
    TLS port; ``scopes`` are what the token must grant for that server to take
    it. The provider owns both facts; a mail capability composes them through
    the OAuth client a mailbox connects with.
    """

    host: str
    scopes: tuple[str, ...]


class OAuthProviderType(ImplBase):
    """Base class for OAuth provider presets."""
    registry_setting = "ANGEE_OAUTH_PROVIDER_TYPE_CLASSES"

    category = "oauth"
    label = "OAuth provider"
    icon = "auth"
    retired: ClassVar[bool] = False
    """A compatibility key kept so existing rows load; never offered for a new client."""
    imap_access: ClassVar[ImapAccess | None] = None
    """How this provider's mailboxes are read over IMAP with its token; none when it offers no OAuth IMAP."""

    @classmethod
    def authorize_params(cls, flow: StateFlow, configured: Mapping[str, str], *, consent: bool) -> dict[str, str]:
        """Return this provider's authorize parameters for one browser flow.

        The provider owns its prompt policy. ``consent`` is set when a connect
        restarts to obtain a refresh token the first grant lacked; a provider that
        can ask for consent again adds its own parameter.
        """

        del flow, consent
        return dict(configured)

    @classmethod
    def issuers(cls, issuer: str) -> tuple[str, ...]:
        """Return the ID-token ``iss`` values that name this client's configured ``issuer``."""

        return (issuer,)

    @classmethod
    def token_params(cls, grant_type: str, configured: Mapping[str, Any]) -> dict[str, Any]:
        """Return this provider's configured extra parameters for the selected grant."""

        return dict(configured)

    @classmethod
    def userinfo_params(cls, protocol: OAuthClientProtocol, access_token: str) -> Mapping[str, str]:
        """Provider-specific profile query parameters, computed from the current grant."""

        return {}

    @classmethod
    def refine_grant(cls, protocol: OAuthClientProtocol, tokens: dict[str, Any]) -> dict[str, Any]:
        """Refine an authorization grant before the connection stores it."""

        return tokens


class GenericOAuth2(OAuthProviderType):
    """Generic OAuth2 provider with no provider-specific endpoint defaults."""

    key = "generic_oauth2"
    label = "Generic OAuth2"
