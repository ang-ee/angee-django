"""Reads Codex's rollout files: one JSON-lines journal per thread.

The model-facing ``response_item`` records tell the conversation. The ``event_msg``
records beside them repeat it for display, so only their turn boundaries, failures
and token counts are read.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import datetime
from typing import Any

from angee.agents.recorders import Opener
from angee.agents.recordings import RecordedSession, TurnBuilder, TurnKind
from angee.agents.transcript_json import as_dict, as_text, as_time, content_blocks, flatten_content, iter_records
from angee.integrate.streams import SemanticError

APPROVAL_REVIEW = "guardian"
"""The subagent Codex starts to judge one action. Its prompt is a copy of the thread it judges."""
_INJECTED = re.compile(
    r"\s*(?:# AGENTS\.md|<(?:environment_context|recommended_plugins|user_instructions|permissions instructions"
    r"|turn_aborted|codex_internal_context|in-app-browser-context|external_[a-z_]+)[ >])"
)
"""Context Codex writes into a user message, for releases that do not label each part."""


class _Reader:
    """Turn one thread's records into turns."""

    def __init__(self) -> None:
        self.turns: list[TurnBuilder] = []
        self.calls: dict[str, TurnBuilder] = {}
        self.failed: set[str] = set()
        self.model = ""
        self.workspace_path = ""
        self.cycle = "start"
        """The Codex turn being read. It can hold several prompts, so ``opened`` tells their turns apart."""
        self.opened = 0
        self.tokens = 0

    def open(self, moment: datetime | None, prompt: str, kind: TurnKind = TurnKind.EXCHANGE) -> TurnBuilder:
        turn = TurnBuilder(
            external_id=f"{self.cycle}/{self.opened}" if self.opened else self.cycle,
            prompt=prompt, kind=kind, started_at=moment, model_name=self.model,
        )
        self.opened += 1
        self.turns.append(turn)
        return turn

    def current(self, moment: datetime | None) -> TurnBuilder:
        return self.turns[-1] if self.opened else self.open(moment, "")

    def read(self, kind: str, payload: dict[str, Any], moment: datetime | None) -> None:
        if kind == "response_item":
            self.item(payload, moment)
        elif kind == "event_msg":
            self.event(payload, moment)
        elif kind == "turn_context":
            self.model = as_text(payload.get("model")) or self.model
            self.workspace_path = as_text(payload.get("cwd")) or self.workspace_path
            self.begin(as_text(payload.get("turn_id")))
            if self.opened:
                self.turns[-1].model_name = self.model
        elif kind == "compacted":
            self.open(moment, as_text(payload.get("message")) or "[context compacted]", TurnKind.COMPACTION)

    def begin(self, cycle: str) -> None:
        if cycle and cycle != self.cycle:
            self.cycle, self.opened = cycle, 0

    def event(self, payload: dict[str, Any], moment: datetime | None) -> None:
        match payload.get("type"):
            case "task_started":
                self.begin(as_text(payload.get("turn_id")))
            case "token_count":
                if usage := self.request(payload):
                    self.current(moment).add_usage(usage)
            case "item_completed":
                item = as_dict(payload.get("item"))
                if item.get("status") == "failed":
                    self.failed.add(as_text(item.get("id")))

    def request(self, payload: dict[str, Any]) -> dict[str, int]:
        """The model request a count reports, or nothing when it repeats the last one."""

        info = as_dict(payload.get("info"))
        total = as_dict(info.get("total_token_usage")).get("total_tokens")
        if not isinstance(total, int) or total == self.tokens:
            return {}
        self.tokens = total
        last = as_dict(info.get("last_token_usage"))
        read, written = (
            value if isinstance(value := last.get(name), int) and value > 0 else 0
            for name in ("input_tokens", "output_tokens")
        )
        return {"input_tokens": read, "output_tokens": written, "tokens": read + written, "requests": 1}

    def item(self, payload: dict[str, Any], moment: datetime | None) -> None:
        kind = as_text(payload.get("type"))
        if kind == "message":
            role = payload.get("role")
            if role == "assistant":
                self.current(moment).message(flatten_content(payload.get("content")))
            elif role == "user" and (prompt := _prompt(payload)).strip():
                self.open(moment, prompt)
        elif kind == "agent_message":
            text = flatten_content(payload.get("content"))
            if self.opened:
                self.turns[-1].notice(text)
            elif text.strip():
                self.open(moment, text)
        elif kind == "reasoning":
            for part in content_blocks(payload.get("summary")):
                self.current(moment).thought(as_text(part.get("text")))
        elif kind.endswith("_call"):
            self.call(kind, payload, moment)
        elif kind.endswith("_output"):
            call = as_text(payload.get("call_id"))
            if (turn := self.calls.get(call)) is not None:
                turn.tool_result(call, flatten_content(payload.get("output")), failed=call in self.failed)

    def call(self, kind: str, payload: dict[str, Any], moment: datetime | None) -> None:
        call = as_text(payload.get("call_id")) or as_text(payload.get("id"))
        if not call or call in self.calls:
            return
        name = as_text(payload.get("name")) or kind.removesuffix("_call")
        if namespace := as_text(payload.get("namespace")):
            name = f"{namespace}.{name}"
        given = (payload.get(key) for key in ("arguments", "input", "action"))
        value: Any = next((item for item in given if item is not None), {})
        if kind == "function_call" and isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError, RecursionError:
                pass
        turn = self.calls[call] = self.current(moment)
        turn.add_usage({"tool_calls": 1})
        turn.tool_call(call, name, value)
        if not payload.get("call_id"):
            # A tool the model's host ran, such as web search, reports no output of its own.
            turn.tool_result(call, "", failed=payload.get("status") == "failed")


def _prompt(payload: dict[str, Any]) -> str:
    """What the person wrote, without the context Codex adds to the same message."""

    blocks = content_blocks(payload.get("content"))
    kinds = as_dict(payload.get("internal_chat_message_metadata_passthrough")).get("content_item_kinds")
    if not isinstance(kinds, list) or len(kinds) != len(blocks):
        kinds = [None] * len(blocks)
    return flatten_content([
        block for block, kind in zip(blocks, kinds, strict=True)
        if (str(kind).startswith("user.") if kind not in (None, "unknown")
            else not _INJECTED.match(as_text(block.get("text"))))
    ])


def read_rollout(open_stream: Opener) -> Iterator[RecordedSession]:
    """Read one thread's rollout. An approval review yields nothing."""

    records = iter_records(open_stream)
    first = next(records, None)
    if first is None:
        return
    meta = as_dict(first.get("payload"))
    thread = as_text(meta.get("id"))
    if first.get("type") != "session_meta" or not thread:
        raise SemanticError("not_transcript", details={"message": "This file is not a Codex rollout."})
    subagent = as_dict(meta.get("source")).get("subagent")
    if as_dict(subagent).get("other") == APPROVAL_REVIEW:
        return
    own = meta.get("subagent_history_start_ordinal")
    reader = _Reader()
    reader.workspace_path = as_text(meta.get("cwd"))
    times = [moment for moment in (as_time(meta.get("timestamp")),) if moment is not None]
    for record in records:
        payload = as_dict(record.get("payload"))
        ordinal = record.get("ordinal")
        if isinstance(own, int) and isinstance(ordinal, int) and ordinal < own:
            # The parent's history, copied. Its last count is where this thread's own begins.
            if payload.get("type") == "token_count":
                reader.request(payload)
            continue
        moment = as_time(record.get("timestamp"))
        if moment is not None:
            times = [min((*times, moment)), max((*times, moment))]
        reader.read(as_text(record.get("type")), payload, moment)
    yield RecordedSession(
        external_id=thread,
        parent_external_id=as_text(meta.get("parent_thread_id")) if subagent else "",
        turns=tuple(turn.build() for turn in reader.turns),
        workspace_path=reader.workspace_path,
        vcs_ref=as_text(as_dict(meta.get("git")).get("branch")),
        started_at=times[0] if times else None,
        last_activity_at=times[-1] if times else None,
    )
