"""Fixture OAuth providers exercising the native refinement hooks."""

from typing import Any

from angee.integrate.oauth.providers import OAuthProviderType


class RefiningProvider(OAuthProviderType):
    """An addon preset extending a grant through the existing Authlib owner."""

    key = "generic_oauth2"
    label = "Refining provider"

    @classmethod
    def userinfo_params(cls, protocol: Any, access_token: str) -> dict[str, str]:
        return {"proof": access_token}

    @classmethod
    def refine_grant(cls, protocol: Any, tokens: dict[str, Any]) -> dict[str, Any]:
        return protocol.exchange_grant("resource_grant", short_token=tokens["access_token"])


class ContributedProvider(RefiningProvider):
    key = "contributed"
