"""Settings contributed by the Tavily MCP integration."""

from __future__ import annotations

from typing import TypedDict

_Settings = TypedDict("_Settings", {"ANGEE_TAVILY_API_KEY": str})

SETTINGS: _Settings = {"ANGEE_TAVILY_API_KEY": ""}
"""The deployment's Tavily API key; an empty value leaves calls disabled."""
