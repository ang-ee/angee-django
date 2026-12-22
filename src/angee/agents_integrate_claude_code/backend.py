"""The Claude Code recorder: which files are transcripts, and where each one belongs."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from typing import ClassVar

from angee.agents.recorders import Opener, RecorderBackend
from angee.agents.recordings import RecordedSession
from angee.agents_integrate_claude_code.transcripts import read_history, read_transcript

_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_COPY = r"(?: ?\(\d{1,3}\))?"
"""The suffix a browser adds to a second download of one file."""
_PROJECT_NAME = r"(?:-|[A-Za-z]--)[^/]*"
"""Claude Code names a project folder after its absolute directory, with every separator a dash."""
_PROJECT = rf"(?:(?:[^/]+/)?projects/[^/]+/|{_PROJECT_NAME}/)?"
"""A drive or zip rooted at the home folder, at ``projects``, or at a project; or a loose file."""

TRANSCRIPT = re.compile(rf"{_PROJECT}(?P<session>{_UUID}){_COPY}\.jsonl", re.IGNORECASE)
SUBAGENT = re.compile(
    rf"(?:{_PROJECT}(?P<parent>{_UUID})/subagents/)?agent-(?P<agent>[A-Za-z0-9_-]+){_COPY}\.jsonl", re.IGNORECASE
)
HISTORY = re.compile(rf"(?:\.claude/)?history{_COPY}\.jsonl")
_HOME_ROOT = re.compile(rf"\.claude|projects|{_PROJECT_NAME}")


class ClaudeCodeRecorder(RecorderBackend):
    """Reads session, subagent and prompt-history files. Nothing else in a Claude home is opened."""

    key = "claude_code"
    label = "Claude Code"
    icon = "agent"
    defaults = {"vendor": "claude-code"}
    suffixes: ClassVar[tuple[str, ...]] = (".jsonl",)

    @classmethod
    def admits(cls, path: str) -> bool:
        """Match the whole path against the three known transcript places."""

        return any(pattern.fullmatch(path) for pattern in (TRANSCRIPT, SUBAGENT, HISTORY))

    @classmethod
    def admits_archive(cls, path: str, roots: Collection[str]) -> bool:
        """Look into any zip of an ordinary drive, but in a Claude home only one placed at its top."""

        return "/" not in path or not any(_HOME_ROOT.fullmatch(root) for root in roots)

    def parse(self, path: str, open_stream: Opener) -> Iterable[RecordedSession]:
        """Read one admitted file as the kind its name says."""

        if HISTORY.fullmatch(path):
            return read_history(open_stream)
        if (match := SUBAGENT.fullmatch(path)) is not None:
            return read_transcript(open_stream, agent_id=match["agent"], session_id=(match["parent"] or "").lower())
        match = TRANSCRIPT.fullmatch(path)
        assert match is not None  # The recorder parses admitted paths only.
        return read_transcript(open_stream, session_id=match["session"].lower())
