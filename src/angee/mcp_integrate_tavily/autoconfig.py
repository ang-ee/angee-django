"""Register Tavily through the shared integration implementation selector."""

from __future__ import annotations

from typing import TypedDict

_Settings = TypedDict("_Settings", {"ANGEE_TAVILY_BACKEND_CLASSES": dict[str, str]})

SETTINGS: _Settings = {
    "ANGEE_TAVILY_BACKEND_CLASSES": {
        "tavily": "angee.mcp_integrate_tavily.backend.TavilyBackend",
    },
}
