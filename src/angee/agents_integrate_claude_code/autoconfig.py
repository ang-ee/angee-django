"""Settings fragments required by the Claude Code recorder."""

from __future__ import annotations

SETTINGS = {
    "ANGEE_SESSION_RECORDER_BACKEND_CLASSES.claude_code": (
        "angee.agents_integrate_claude_code.backend.ClaudeCodeRecorder"
    ),
}
"""Django settings contributed when the addon is installed."""
