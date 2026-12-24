"""Conversations recorded by another tool, in the shape ``AgentSession.objects.ingest`` stores.

A recorder's parser describes each prompt cycle through :class:`TurnBuilder`,
which writes the ACP ``session/update`` vocabulary the turn journal already uses,
removes well-known credentials and keeps the journal inside its size bound.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from django.db import models

from angee.agents.protocol import (
    TOOL_PAYLOAD_OMITTED,
    TURN_JOURNAL_MAX_BYTES,
    TURN_PAYLOAD_MAX_BYTES,
    minimal_tool_update,
)
from angee.base.serialization import jsonb_text_size, storable_json

TEXT_EDGE_CHARS = 8 * 1024
"""How much of each end of an over-long tool payload is kept."""
PROMPT_EDGE_CHARS = 128 * 1024
"""How much of each end of an over-long prompt is kept."""
TOOL_INPUT_MAX_BYTES = 64 * 1024
"""A tool input still larger than this after its texts are cut is omitted."""


class TurnKind(models.TextChoices):
    """What one row of a conversation records."""

    EXCHANGE = "exchange", "Exchange"
    COMPACTION = "compaction", "Compaction"
    PROMPT = "prompt", "Prompt only"
    """A prompt known only from a prompt history, replaced once its transcript arrives."""


_CREDENTIALS = re.compile(
    r"""
    (?P<private_key>-----BEGIN[ ][A-Z0-9 ]{0,40}PRIVATE[ ]KEY(?:[ ]BLOCK)?-----.*?
        (?:-----END[ ][A-Z0-9 ]{0,40}PRIVATE[ ]KEY(?:[ ]BLOCK)?-----|\Z))
    |(?P<anthropic_key>(?<![A-Za-z0-9])sk-ant-[A-Za-z0-9_-]{16,})
    |(?P<api_key>(?<![A-Za-z0-9])(?:sk-(?=[A-Za-z0-9_-]*[0-9])[A-Za-z0-9_-]{20,}|[rs]k_(?:live|test)_[A-Za-z0-9]{16,}))
    |(?P<github_token>(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}))
    |(?P<gitlab_token>(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{20,})
    |(?P<npm_token>(?<![A-Za-z0-9])npm_[A-Za-z0-9]{36})
    |(?P<pypi_token>(?<![A-Za-z0-9])pypi-[A-Za-z0-9_-]{50,})
    |(?P<slack_token>(?<![A-Za-z0-9])(?:xox[abeoprs]|xapp)-[A-Za-z0-9-]{10,})
    |(?P<aws_key_id>(?<![A-Za-z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9]))
    |(?P<google_key>(?<![A-Za-z0-9])(?:AIza[A-Za-z0-9_-]{35}|ya29\.[A-Za-z0-9_-]{20,}))
    |(?P<jwt>(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})
    |(?P<url_password>(?<=://)[^\s/:@]{1,256}:[^\s/@]{1,256}(?=@))
    |(?P<authorization>(?<=[Bb]earer[ ])[A-Za-z0-9._~+/=-]{20,})
    """,
    re.VERBOSE | re.DOTALL,
)


def redact_credentials(value: Any) -> Any:
    """Replace well-known credential formats in a JSON value's texts with a typed placeholder.

    Best effort by format: a secret without a recognizable shape stays.
    """

    if isinstance(value, str):
        return _CREDENTIALS.sub(lambda match: f"[redacted {str(match.lastgroup).replace('_', ' ')}]", value)
    if isinstance(value, dict):
        return {redact_credentials(key): redact_credentials(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_credentials(item) for item in value]
    return value


def cut_text(value: str, *, edge: int = TEXT_EDGE_CHARS) -> str:
    """Keep both ends of an over-long text around a mark naming how much was cut."""

    omitted = len(value) - 2 * edge
    if omitted <= 0:
        return value
    return f"{value[:edge]}\n\n[... {omitted} characters omitted ...]\n\n{value[-edge:]}"


def _cut_texts(value: Any) -> Any:
    if isinstance(value, str):
        return cut_text(value)
    if isinstance(value, dict):
        return {key: _cut_texts(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_cut_texts(item) for item in value]
    return value


def recorded_text(value: str, *, edge: int = PROMPT_EDGE_CHARS) -> str:
    """A text ready for storage: credentials removed first, so a cut never splits one, then bounded."""

    return str(storable_json(cut_text(redact_credentials(value), edge=edge)))


@dataclass(frozen=True, slots=True)
class RecordedTurn:
    """One finished prompt cycle. :class:`TurnBuilder` builds it."""

    external_id: str
    prompt: str
    kind: TurnKind = TurnKind.EXCHANGE
    started_at: datetime | None = None
    updates: list[dict[str, Any]] = field(default_factory=list)
    text: str = ""
    usage: dict[str, int] = field(default_factory=dict)
    model_name: str = ""


@dataclass(frozen=True, slots=True)
class RecordedSession:
    """One conversation as its source file tells it now."""

    external_id: str
    turns: tuple[RecordedTurn, ...] = ()
    parent_external_id: str = ""
    """The conversation that started this one as a subagent."""
    title: str = ""
    workspace_path: str = ""
    vcs_ref: str = ""
    started_at: datetime | None = None
    last_activity_at: datetime | None = None

    @property
    def prompts_only(self) -> bool:
        """Whether this comes from a prompt history rather than a transcript."""

        return bool(self.turns) and all(turn.kind == TurnKind.PROMPT for turn in self.turns)


@dataclass(slots=True)
class TurnBuilder:
    """Collect one turn's updates in source order.

    Each decision depends only on what came before it, so reading a file that has
    grown yields the stored journal followed by its new updates.
    """

    external_id: str
    prompt: str
    kind: TurnKind = TurnKind.EXCHANGE
    started_at: datetime | None = None
    model_name: str = ""
    usage: dict[str, int] = field(default_factory=dict)
    _updates: list[dict[str, Any]] = field(default_factory=list)
    _text: str = ""
    _size: int = 2
    _full: bool = False

    def _append(self, update: dict[str, Any]) -> None:
        if self._full:
            return
        update = storable_json(update)
        size = jsonb_text_size(update) + 2
        if "toolCallId" in update and self._size + size > TURN_PAYLOAD_MAX_BYTES:
            update = minimal_tool_update(update)
            size = jsonb_text_size(update) + 2
        # The last KiB is kept for the mark that ends a full journal.
        if self._size + size > TURN_JOURNAL_MAX_BYTES - 1024:
            self._full = True
            update = self._chunk("agent_message_chunk", f"[{TOOL_PAYLOAD_OMITTED}]")
            size = jsonb_text_size(update) + 2
        self._updates.append(update)
        self._size += size

    @staticmethod
    def _chunk(kind: str, text: str) -> dict[str, Any]:
        return {"sessionUpdate": kind, "content": {"type": "text", "text": text}}

    def message(self, text: str) -> None:
        """Append answer text. The turn's ``text`` is its last answer."""

        if text.strip():
            self._text = recorded_text(text)
            self._append(self._chunk("agent_message_chunk", self._text))

    def thought(self, text: str) -> None:
        """Append visible reasoning."""

        if text.strip():
            self._append(self._chunk("agent_thought_chunk", recorded_text(text)))

    def notice(self, text: str) -> None:
        """Append input that reached the agent during the turn without a person's new prompt."""

        if text.strip():
            self._append(self._chunk("user_message_chunk", recorded_text(text, edge=TEXT_EDGE_CHARS)))

    def tool_call(self, call_id: str, title: str, raw_input: Any) -> None:
        """Append an issued call. It reads as unconfirmed until its result arrives."""

        value = _cut_texts(redact_credentials(storable_json(raw_input)))
        if jsonb_text_size(value) > TOOL_INPUT_MAX_BYTES:
            value = TOOL_PAYLOAD_OMITTED
        self._append({
            "sessionUpdate": "tool_call", "toolCallId": call_id, "title": title or call_id,
            "rawInput": value, "status": "in_progress",
        })

    def tool_result(self, call_id: str, output: str, *, failed: bool = False) -> None:
        """Append a call's result, keeping both ends of a long one."""

        self._append({
            "sessionUpdate": "tool_call_update", "toolCallId": call_id,
            "status": "failed" if failed else "completed",
            "rawOutput": recorded_text(output, edge=TEXT_EDGE_CHARS),
        })

    def add_usage(self, usage: Mapping[str, int]) -> None:
        """Count one model request or tool call once."""

        for key, value in usage.items():
            self.usage[key] = self.usage.get(key, 0) + value

    def build(self) -> RecordedTurn:
        """Return the turn as recorded so far."""

        return RecordedTurn(
            external_id=self.external_id,
            prompt=recorded_text(self.prompt),
            kind=self.kind,
            started_at=self.started_at,
            updates=self._updates,
            text=self._text,
            usage={key: value for key, value in self.usage.items() if value},
            model_name=self.model_name,
        )
