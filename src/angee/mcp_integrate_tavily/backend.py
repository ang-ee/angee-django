"""Tavily's static-token integration declaration."""

from __future__ import annotations

from typing import Any

from angee.integrate.credentials import CredentialKind
from angee.integrate.impl import IntegrationImpl


class TavilyBackend(IntegrationImpl):
    """One deployment-level Tavily account used by the web-search tool."""

    registry_setting = "ANGEE_TAVILY_BACKEND_CLASSES"
    key = "tavily"
    label = "Tavily"
    category = "search"
    icon = "search"
    defaults = {"vendor": "tavily", "display_name": "Tavily web search"}

    def credential_blocker(self, credential: Any) -> str | None:
        """Admit only a usable static token, whose API key is the bearer value."""

        if credential.kind != CredentialKind.STATIC_TOKEN or not credential.secret_value():
            return "Tavily web search requires a static token containing its API key."
        if credential.is_reconnect_required:
            return "This Tavily API key must be reconnected: enter the key again."
        return None
