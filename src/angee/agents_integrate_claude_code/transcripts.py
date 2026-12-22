"""Reads Claude Code's JSON-lines transcripts and prompt history.

The format is undocumented and changes between releases, so an unknown record,
block or half-written line is passed over. Files are streamed twice: once to find
the visible conversation, once to read it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from angee.agents.recorders import Opener, iter_lines
from angee.agents.recordings import RecordedSession, RecordedTurn, TurnBuilder, TurnKind, recorded_text
from angee.integrate.streams import SemanticError

_MESSAGES = frozenset({"user", "assistant"})
_CHAINED = _MESSAGES | {"system", "attachment"}
_REQUEST_CAPTURE = re.compile(rb'\s*\{\s*"type"\s*:\s*"api-request')
"""Captured API requests repeat the whole conversation. Skip them before decoding."""
_COMMAND = re.compile(r"<command-name>(?P<name>[^<]*)</command-name>")
_COMMAND_ARGS = re.compile(r"<command-args>(?P<args>.*?)</command-args>", re.DOTALL)
_BASH = re.compile(r"\s*<bash-input>(?P<command>.*?)</bash-input>\s*", re.DOTALL)
_NOTICES = (
    "<task-notification>", "<bash-stdout>", "<bash-stderr>", "<local-command-stdout>", "<local-command-stderr>",
    "[Request interrupted by user",
)


def _records(open_stream: Opener) -> Iterator[dict[str, Any]]:
    """Yield each decodable record. The last line of a session still being written is often partial."""

    with open_stream() as stream:
        for line in iter_lines(stream):
            if _REQUEST_CAPTURE.match(line):
                continue
            try:
                record = json.loads(line)
            except ValueError, RecursionError:
                continue
            if isinstance(record, dict):
                yield record


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def _flatten(content: Any) -> str:
    """Join a content value's text, naming what is not text instead of inlining it."""

    parts = []
    for block in _blocks(content):
        text = _text(block.get("text"))
        parts.append(text if block.get("type") == "text" else f"[{_text(block.get('type')) or 'attachment'}]")
    return "\n".join(part for part in parts if part)


def _time(value: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return moment.replace(tzinfo=UTC) if moment is not None and moment.tzinfo is None else moment


def _usage(message: dict[str, Any]) -> dict[str, int]:
    """One model request in the session usage vocabulary, where input counts cached tokens too."""

    usage = _dict(message.get("usage"))

    def count(name: str) -> int:
        value = usage.get(name)
        return value if isinstance(value, int) and value > 0 else 0

    read = sum(count(name) for name in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
    written = count("output_tokens")
    if not read and not written:
        return {}
    return {"input_tokens": read, "output_tokens": written, "tokens": read + written, "requests": 1}


@dataclass(slots=True)
class _Outline:
    """What the first pass keeps: identities and links, never content."""

    subagent: bool
    parents: dict[str, str] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)
    positions: dict[str, int] = field(default_factory=dict)
    messages: dict[str, str] = field(default_factory=dict)
    calls: dict[str, set[str]] = field(default_factory=dict)
    results: dict[str, set[str]] = field(default_factory=dict)
    usage: dict[str, dict[str, int]] = field(default_factory=dict)
    titles: dict[str, str] = field(default_factory=dict)
    leaf: str = ""
    session_id: str = ""
    known: bool = False
    seen: bool = False

    def add(self, record: dict[str, Any]) -> None:
        self.seen = True
        kind = record.get("type")
        if isinstance(kind, str) and (record.get("sessionId") or record.get("leafUuid")):
            self.known = True
        if kind in ("custom-title", "ai-title", "summary"):
            title = record.get({"custom-title": "customTitle", "ai-title": "aiTitle"}.get(kind, "summary"))
            self.titles[kind] = _text(title) or self.titles.get(kind, "")
        elif kind == "last-prompt" and _text(record.get("leafUuid")) in self.positions:
            self.leaf = record["leafUuid"]
        uuid = _text(record.get("uuid"))
        if kind not in _CHAINED or not uuid or (record.get("isSidechain") is True and not self.subagent):
            return
        self.session_id = _text(record.get("sessionId")) or self.session_id
        if uuid not in self.positions:
            self.positions[uuid] = len(self.order)
            self.order.append(uuid)
        self.parents[uuid] = _text(record.get("parentUuid")) or _text(record.get("logicalParentUuid"))
        self.leaf = uuid
        message = _dict(record.get("message"))
        blocks = _blocks(message.get("content"))
        if kind == "assistant" and (message_id := _text(message.get("id"))):
            self.messages[uuid] = message_id
            self.usage[message_id] = _usage(message) or self.usage.get(message_id, {})
        for block in blocks:
            if call := _text(block.get("id")) if kind == "assistant" else "":
                self.calls.setdefault(uuid, set()).add(call)
            if call := _text(block.get("tool_use_id")):
                self.results.setdefault(uuid, set()).add(call)

    def visible(self) -> set[str]:
        """The records of the conversation as it stands: the chain that ends at the leaf.

        One answer spans several records, and parallel tool calls branch the
        chain, so an answer's other records and its calls' results belong to it.
        A parent missing from the file falls back to the record before it.
        """

        chain: set[str] = set()
        uuid = self.leaf
        while uuid and uuid not in chain:
            chain.add(uuid)
            parent = self.parents[uuid]
            if parent and parent not in self.positions:
                position = self.positions[uuid]
                parent = self.order[position - 1] if position else ""
            uuid = parent
        answers = {self.messages[uuid] for uuid in chain if uuid in self.messages}
        chain.update(uuid for uuid, answer in self.messages.items() if answer in answers)
        calls = {call for uuid in chain for call in self.calls.get(uuid, ())}
        chain.update(uuid for uuid, results in self.results.items() if results & calls)
        return chain


class _Reader:
    """Second pass: turn visible records into turns."""

    def __init__(self, usage: dict[str, dict[str, int]]) -> None:
        self.usage = usage
        self.turns: list[TurnBuilder] = []
        self.calls: dict[str, TurnBuilder] = {}

    def open(self, record: dict[str, Any], prompt: str, kind: TurnKind = TurnKind.EXCHANGE) -> TurnBuilder:
        turn = TurnBuilder(
            external_id=record["uuid"], prompt=prompt, kind=kind, started_at=_time(record.get("timestamp")),
        )
        self.turns.append(turn)
        return turn

    def current(self, record: dict[str, Any]) -> TurnBuilder:
        return self.turns[-1] if self.turns else self.open(record, "")

    def read(self, record: dict[str, Any]) -> None:
        match record["type"]:
            case "assistant":
                self.answer(record)
            case "user":
                self.input(record)
            case "attachment":
                attachment = _dict(record.get("attachment"))
                if attachment.get("type") == "queued_command" and attachment.get("isMeta") is not True:
                    notice = attachment.get("commandMode") == "task-notification"
                    self.prompt(record, _flatten(attachment.get("prompt")), notice=notice)

    def answer(self, record: dict[str, Any]) -> None:
        message = _dict(record.get("message"))
        turn = self.current(record)
        model = _text(message.get("model"))
        if model and not model.startswith("<"):
            turn.model_name = model
        # Every record of one answer repeats its usage: count it at the first.
        turn.add_usage(self.usage.pop(_text(message.get("id")), {}))
        for block in _blocks(message.get("content")):
            kind = _text(block.get("type"))
            if kind == "text":
                turn.message(_text(block.get("text")))
            elif kind == "thinking":
                turn.thought(_text(block.get("thinking")))
            elif kind.endswith("tool_use") and (call := _text(block.get("id"))):
                if call not in self.calls:
                    self.calls[call] = turn
                    turn.add_usage({"tool_calls": 1})
                    turn.tool_call(call, _text(block.get("name")), block.get("input"))
            elif kind.endswith("tool_result"):
                self.result(block)

    def result(self, block: dict[str, Any]) -> None:
        call = _text(block.get("tool_use_id"))
        if (turn := self.calls.get(call)) is not None:
            turn.tool_result(call, _flatten(block.get("content")), failed=block.get("is_error") is True)

    def input(self, record: dict[str, Any]) -> None:
        content = _dict(record.get("message")).get("content")
        blocks = _blocks(content)
        results = [block for block in blocks if block.get("type") == "tool_result"]
        if results:
            for block in results:
                self.result(block)
            return
        text = _flatten(content)
        if record.get("isCompactSummary") is True:
            self.open(record, text, TurnKind.COMPACTION)
        elif record.get("isMeta") is not True:
            origin = _dict(record.get("origin")).get("kind")
            self.prompt(record, text, notice=origin == "task-notification")

    def prompt(self, record: dict[str, Any], text: str, *, notice: bool) -> None:
        if not text.strip() or text.lstrip().startswith("<local-command-caveat>"):
            return
        if notice or text.lstrip().startswith(_NOTICES):
            self.current(record).notice(text)
            return
        if (command := _COMMAND.search(text)) is not None:
            args = _COMMAND_ARGS.search(text)
            text = f"{command['name']} {args['args'] if args else ''}".strip()
        elif (command := _BASH.fullmatch(text)) is not None:
            text = f"! {command['command']}"
        self.open(record, text)


def read_transcript(open_stream: Opener, *, session_id: str, agent_id: str = "") -> Iterator[RecordedSession]:
    """Read one session file, or one subagent's file when ``agent_id`` names it."""

    outline = _Outline(subagent=bool(agent_id))
    for record in _records(open_stream):
        outline.add(record)
    if outline.seen and not outline.known:
        raise SemanticError("not_transcript", details={"message": "This file is not a Claude Code transcript."})
    session_id = session_id or outline.session_id
    if not session_id or not outline.order:
        return
    visible = outline.visible()
    reader = _Reader(outline.usage)
    facts = {"cwd": "", "gitBranch": ""}
    times: list[datetime] = []
    for record in _records(open_stream):
        uuid = record.get("uuid")
        if not isinstance(uuid, str) or uuid not in visible or record.get("type") not in _CHAINED:
            continue
        visible.discard(uuid)
        for name in facts:
            facts[name] = _text(record.get(name)) or facts[name]
        if (moment := _time(record.get("timestamp"))) is not None:
            times = [min((*times, moment)), max((*times, moment))]
        reader.read(record)
    titles = outline.titles
    yield RecordedSession(
        external_id=f"{session_id}/{agent_id}" if agent_id else session_id,
        parent_external_id=session_id if agent_id else "",
        turns=tuple(turn.build() for turn in reader.turns),
        title=titles.get("custom-title") or titles.get("ai-title") or titles.get("summary") or "",
        workspace_path=facts["cwd"],
        vcs_ref=facts["gitBranch"],
        started_at=times[0] if times else None,
        last_activity_at=times[-1] if times else None,
    )


def read_history(open_stream: Opener) -> Iterator[RecordedSession]:
    """Read the prompt history: all that remains of sessions whose transcript was cleaned up."""

    sessions: dict[str, dict[str, RecordedTurn]] = {}
    projects: dict[str, str] = {}
    for record in _records(open_stream):
        session_id, prompt = _text(record.get("sessionId")), _text(record.get("display"))
        stamp = record.get("timestamp")
        if not session_id or not prompt.strip() or not isinstance(stamp, int):
            continue
        try:
            moment = datetime.fromtimestamp(stamp / 1000, UTC)
        except ValueError, OverflowError, OSError:
            continue
        external_id = f"history:{stamp}"
        sessions.setdefault(session_id, {})[external_id] = RecordedTurn(
            external_id=external_id, prompt=recorded_text(prompt), kind=TurnKind.PROMPT, started_at=moment,
        )
        projects[session_id] = _text(record.get("project")) or projects.get(session_id, "")
    for session_id, prompts in sessions.items():
        turns = tuple(prompts.values())
        times = [turn.started_at for turn in turns if turn.started_at is not None]
        yield RecordedSession(
            external_id=session_id, turns=turns, workspace_path=projects[session_id],
            started_at=min(times), last_activity_at=max(times),
        )
