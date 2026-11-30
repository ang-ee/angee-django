"""The MCP transport resolves its optional trusted verifier through its native setting."""

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import override_settings

from angee.agents.mcp_verifier import resolve_actor
from angee.mcp.verifier import _verifier


def test_mcp_verifier_resolves_optional_hook() -> None:
    """The base MCP transport declines when no verifier is configured."""

    with override_settings(ANGEE_MCP_ACTOR_VERIFIER=""):
        assert _verifier() is None
    with override_settings(ANGEE_MCP_ACTOR_VERIFIER="angee.agents.mcp_verifier.resolve_actor"):
        assert _verifier() is resolve_actor
    with (
        override_settings(ANGEE_MCP_ACTOR_VERIFIER="builtins.Ellipsis"),
        pytest.raises(ImproperlyConfigured, match="not callable"),
    ):
        _verifier()
