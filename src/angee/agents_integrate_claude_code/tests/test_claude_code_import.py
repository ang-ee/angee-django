"""Claude Code files, from the drive to stored conversations. Every transcript here is synthetic."""

from __future__ import annotations

import json
import zipfile
from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from typing import Any

import pytest
from django.apps import apps
from django.utils import timezone
from rebac import actor_context, system_context

from angee.agents.models import TurnStatus
from angee.agents.recorders import iter_lines
from angee.agents.recordings import RecordedSession, TurnKind
from angee.agents.testing.recordings import make_recorder, store_file
from angee.agents.testing.schemas import console_schema
from angee.agents_integrate_claude_code.backend import ClaudeCodeRecorder
from angee.agents_integrate_claude_code.transcripts import read_history, read_transcript
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_user
from angee.storage.testing import drive as drive  # noqa: F401

SESSION = "11111111-2222-4333-8444-555555555555"
OTHER = "99999999-2222-4333-8444-555555555555"
PROJECT = "projects/-work-demo"


class Transcript:
    """Write records the way Claude Code does: one line each, linked by parent."""

    def __init__(self, session: str = SESSION, **facts: Any) -> None:
        self.session, self.facts = session, facts
        self.lines: list[str] = []
        self.parent: str | None = None
        self.count = 0

    def raw(self, record: dict[str, Any]) -> Transcript:
        self.lines.append(json.dumps(record))
        return self

    def add(self, kind: str, *, parent: str | None = None, uuid: str = "", **values: Any) -> str:
        self.count += 1
        uuid = uuid or f"u{self.count}"
        self.raw({
            "type": kind, "uuid": uuid, "parentUuid": self.parent if parent is None else parent,
            "sessionId": self.session, "timestamp": f"2026-01-02T03:04:{self.count:02d}.000Z",
            "cwd": "/work/demo", "gitBranch": "main", "isSidechain": False, **self.facts, **values,
        })
        self.parent = uuid
        return uuid

    def user(self, content: Any, **values: Any) -> str:
        return self.add("user", message={"role": "user", "content": content}, **values)

    def assistant(self, *blocks: Any, id: str = "", tokens: int = 5, model: str = "claude-test", **values: Any) -> str:
        content = [{"type": "text", "text": block} if isinstance(block, str) else block for block in blocks]
        usage = {"input_tokens": 1, "cache_read_input_tokens": 100, "output_tokens": tokens}
        message = {"id": id or f"msg{self.count}", "role": "assistant", "model": model, "content": content}
        return self.add("assistant", message={**message, "usage": usage}, **values)

    def data(self) -> bytes:
        return "".join(line + "\n" for line in self.lines).encode()


def call(key: str, name: str = "Read") -> dict[str, Any]:
    return {"type": "tool_use", "id": key, "name": name, "input": {"path": key}}


def result(key: str, content: Any = "ok", **values: Any) -> dict[str, Any]:
    return {"type": "tool_result", "tool_use_id": key, "content": content, **values}


def read(data: bytes, **values: Any) -> RecordedSession:
    (session,) = read_transcript(lambda: BytesIO(data), **{"session_id": SESSION, **values})
    return session


def simple(prompt: str = "Hello", session: str = SESSION) -> Transcript:
    transcript = Transcript(session)
    transcript.user(prompt)
    transcript.assistant("Hi")
    return transcript


@pytest.fixture
def recorder(transactional_db: None, drive: Any) -> Any:  # noqa: F811
    with system_context(reason="tests.claude.vendor"):
        apps.get_model("integrate", "Vendor").objects.create(slug="claude-code", display_name="Claude Code")
    return make_recorder(drive, backend_class="claude_code")


def sync(recorder: Any) -> int:
    with system_context(reason="tests.claude.sync"):
        return recorder.sync()


def stored(**filters: Any) -> Any:
    return apps.get_model("agents", "AgentSession").objects.system_context(reason="tests.claude.read").filter(**filters)


def turns(session: Any) -> list[Any]:
    with system_context(reason="tests.claude.read"):
        return list(session.turns.order_by("index"))


def failures(recorder: Any) -> list[str]:
    with system_context(reason="tests.claude.read"):
        return sorted(
            failure.code
            for stream in apps.get_model("integrate", "SyncStream").objects.filter(integration_id=recorder.pk)
            for failure in stream.sync_failures(open_only=True)
        )


# Parsing


def test_an_answer_split_over_records_is_one_request() -> None:
    transcript = Transcript()
    transcript.user("Look at both")
    first = transcript.assistant({"type": "thinking", "thinking": "Two reads"}, call("t1"), id="m1", tokens=3)
    second = transcript.assistant(call("t2"), id="m1", tokens=9)
    # Parallel results branch: the first hangs off its own call, away from the main chain.
    transcript.user([result("t1", "one")], parent=first)
    transcript.user([result("t2", [{"type": "text", "text": "two"}, {"type": "image", "source": {}}], is_error=True)],
                    parent=second)
    transcript.assistant("Both read", id="m2")
    (turn,) = read(transcript.data()).turns
    assert [update["sessionUpdate"] for update in turn.updates] == [
        "agent_thought_chunk", "tool_call", "tool_call", "tool_call_update", "tool_call_update", "agent_message_chunk",
    ]
    assert [update.get("rawOutput") for update in turn.updates[3:5]] == ["one", "two\n[image]"]
    assert turn.updates[4]["status"] == "failed"
    assert turn.usage == {"input_tokens": 202, "output_tokens": 14, "tokens": 216, "requests": 2, "tool_calls": 2}
    assert (turn.model_name, turn.text) == ("claude-test", "Both read")


def test_only_the_visible_branch_is_read() -> None:
    transcript = Transcript()
    root = transcript.user("Start")
    kept = transcript.assistant("Ready")
    transcript.user("Abandoned")
    transcript.assistant("Lost work")
    transcript.user("Again", parent=kept)
    leaf = transcript.assistant("Better")
    transcript.add("user", isSidechain=True, message={"content": "inline subagent"})
    assert root and [turn.prompt for turn in read(transcript.data()).turns] == ["Start", "Again"]
    transcript.raw({"type": "last-prompt", "sessionId": SESSION, "leafUuid": kept})
    assert [turn.prompt for turn in read(transcript.data()).turns] == ["Start"]
    transcript.raw({"type": "last-prompt", "sessionId": SESSION, "leafUuid": leaf})
    assert [turn.prompt for turn in read(transcript.data()).turns] == ["Start", "Again"]


def test_a_compaction_keeps_what_came_before_it() -> None:
    transcript = simple()
    before = transcript.parent
    transcript.add("system", subtype="compact_boundary", parent="", logicalParentUuid=before)
    transcript.user("Summary so far", isCompactSummary=True)
    transcript.assistant("Continuing")
    session = read(transcript.data())
    assert [(turn.kind, turn.prompt) for turn in session.turns] == [
        (TurnKind.EXCHANGE, "Hello"), (TurnKind.COMPACTION, "Summary so far"),
    ]


def test_a_missing_parent_does_not_lose_earlier_turns() -> None:
    transcript = simple()
    transcript.user("After a gap", parent="gone")
    assert [turn.prompt for turn in read(transcript.data()).turns] == ["Hello", "After a gap"]


def test_unknown_records_and_a_partial_last_line_are_passed_over() -> None:
    transcript = simple()
    data = transcript.data()
    noise = [
        b'{"type":"api-request","sessionId":"x","body":"' + b"z" * 100 + b'"}\n', b'{"type":"from-the-future"}\n',
        b"not json\n", b"[1, 2]\n", b"\n", b'{"type":"user","uuid":7,"message":"odd"}\n',
        b'{"type":"assistant","uuid":"odd","parentUuid":"u2","sessionId":"x","message":{"content":[7,{"type":"new"}]}}\n',
        b'{"type":"user","uuid":"cut","message":{"conte',
    ]
    assert read(data + b"".join(noise)).turns == read(data).turns


def test_injected_input_is_not_a_persons_prompt() -> None:
    transcript = Transcript()
    transcript.user("<local-command-caveat>ignore</local-command-caveat>", isMeta=True)
    transcript.user("<command-name>/review</command-name><command-message>x</command-message>"
                    "<command-args>the diff</command-args>")
    transcript.assistant("Reviewing")
    transcript.user("<task-notification>done</task-notification>", origin={"kind": "task-notification"})
    transcript.assistant("Noted")
    transcript.add("attachment", attachment={"type": "queued_command", "prompt": "Also this"})
    transcript.assistant("Sure")
    first, second = read(transcript.data()).turns
    assert (first.prompt, second.prompt) == ("/review the diff", "Also this")
    assert [update["sessionUpdate"] for update in first.updates] == [
        "agent_message_chunk", "user_message_chunk", "agent_message_chunk",
    ]


def test_the_persons_title_wins_over_the_generated_one() -> None:
    transcript = simple()
    transcript.raw({"type": "custom-title", "customTitle": "Mine", "sessionId": SESSION})
    transcript.raw({"type": "ai-title", "aiTitle": "Generated", "sessionId": SESSION})
    session = read(transcript.data())
    assert (session.title, session.workspace_path, session.vcs_ref) == ("Mine", "/work/demo", "main")


def test_a_history_groups_prompts_by_session() -> None:
    lines: list[dict[str, Any]] = [
        {"display": "one", "project": "/a", "sessionId": SESSION, "timestamp": 1_767_000_000_000},
        {"display": "two", "project": "/b", "sessionId": OTHER, "timestamp": 1_767_000_001_000},
        {"display": "three", "project": "/a", "sessionId": SESSION, "timestamp": 1_767_000_002_000},
        {"display": "no session", "timestamp": 1},
        {"display": "odd time", "sessionId": SESSION, "timestamp": 10**30},
    ]
    data = b"".join(json.dumps(line).encode() + b"\n" for line in lines)
    first, second = read_history(lambda: BytesIO(data))
    assert first.prompts_only and [turn.prompt for turn in first.turns] == ["one", "three"]
    assert (first.workspace_path, second.external_id) == ("/a", OTHER)


def test_an_endless_line_is_skipped_without_being_held() -> None:
    assert list(iter_lines(BytesIO(b"a\n" + b"x" * 50 + b"\nb\n" + b"y" * 9), limit=10)) == [b"a\n", b"b\n", b"y" * 9]


@pytest.mark.parametrize(
    ("path", "admitted"),
    [
        (f"{PROJECT}/{SESSION}.jsonl", True), (f".claude/{PROJECT}/{SESSION}.jsonl", True),
        (f"-work-demo/{SESSION}.jsonl", True), (f"C--Users-me/{SESSION}.jsonl", True), (f"{SESSION} (1).jsonl", True),
        (f"{PROJECT}/{SESSION}/subagents/agent-abc.jsonl", True), ("agent-abc.jsonl", True), ("history.jsonl", True),
        ("settings.json", False), (".credentials.json", False), ("other.jsonl", False),
        (f"{PROJECT}/{SESSION}.orphaned-1.jsonl", False), (f"{PROJECT}/{SESSION}/tool-results/x.jsonl", False),
        (f"plugins/{SESSION}.jsonl", False), (f"debug/deep/{SESSION}.jsonl", False), ("todos/history.jsonl", False),
        (f"{PROJECT}/{SESSION}/subagents/agent-abc.meta.json", False),
    ],
)
def test_only_transcripts_of_a_claude_home_are_admitted(path: str, admitted: bool) -> None:
    assert ClaudeCodeRecorder.admits(path) is admitted


def test_a_claude_homes_inner_zips_stay_closed() -> None:
    assert ClaudeCodeRecorder.admits_archive("exports/a.zip", {"exports", "photos"})
    assert ClaudeCodeRecorder.admits_archive("a.zip", {"projects"})
    assert not ClaudeCodeRecorder.admits_archive("plugins/a.zip", {"projects", "plugins"})


# Import


def test_a_drive_is_imported_once_and_follows_growth(recorder: Any) -> None:
    transcript = simple()
    store_file(recorder, f"{PROJECT}/{SESSION}.jsonl", transcript.data())
    store_file(recorder, "settings.json", b'{"secret": 1}')
    agent = Transcript(isSidechain=True, agentId="abc")
    agent.user("Look")
    agent.assistant("Found")
    store_file(recorder, f"{PROJECT}/{SESSION}/subagents/agent-abc.jsonl", agent.data())
    assert sync(recorder) == 2
    parent, child = stored(external_id=SESSION).get(), stored(external_id=f"{SESSION}/abc").get()
    assert child.parent_id == parent.pk and parent.user_id == recorder.owner_id
    assert sync(recorder) == 0 and stored().count() == 2 and failures(recorder) == []

    transcript.user("More")
    transcript.assistant("Yes")
    store_file(recorder, f"{PROJECT}/{SESSION}.jsonl", transcript.data())
    assert sync(recorder) == 1
    rows = turns(parent)
    assert [row.prompt for row in rows] == ["Hello", "More"]
    assert {row.status for row in rows} == {TurnStatus.COMPLETED}
    links = apps.get_model("integrate", "RecordLink").objects.system_context(reason="tests.claude.read")
    assert "Hello" not in json.dumps(list(links.values("source_payload", "mapped_payload", "metadata")))


def test_a_broken_file_is_recorded_and_blocks_nothing(recorder: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    store_file(recorder, f"{PROJECT}/{OTHER}.jsonl", b'{"some": "other json"}\n')
    store_file(recorder, "bad.zip", b"PK not a zip")
    store_file(recorder, f"{PROJECT}/{SESSION}.jsonl", simple().data())
    assert sync(recorder) == 1
    assert failures(recorder) == ["archive_unreadable", "not_transcript"]
    assert stored().get().external_id == SESSION
    # The same content is not read again by the ordinary pass.
    parsed: list[str] = []
    original: Callable[..., Any] = ClaudeCodeRecorder.parse
    monkeypatch.setattr(ClaudeCodeRecorder, "parse", lambda self, path, opener: parsed.append(path) or original(
        self, path, opener))
    assert sync(recorder) == 0 and parsed == []


def test_the_owner_reads_which_files_were_refused(recorder: Any) -> None:
    store_file(recorder, f"{PROJECT}/{OTHER}.jsonl", b'{"some": "other json"}\n')
    sync(recorder)
    query = "{ session_recorders { refused_files { name message } } }"
    console = console_schema()
    assert result_data(execute_schema(console, query, user=recorder.owner))["session_recorders"] == [
        {"refused_files": [
            {"name": f"{OTHER}.jsonl", "message": "This file is not a Claude Code transcript."},
        ]},
    ]
    assert result_data(execute_schema(console, query, user=create_user("refused-other")))["session_recorders"] == []


@pytest.mark.parametrize("trigger", ["reimport", "parser"])
def test_unchanged_files_are_rebuilt_on_request_or_with_a_new_parser(
    recorder: Any, monkeypatch: pytest.MonkeyPatch, trigger: str,
) -> None:
    store_file(recorder, f"{PROJECT}/{SESSION}.jsonl", simple().data())
    store_file(recorder, "all.zip", archive({f"{PROJECT}/{OTHER}.jsonl": simple("Zipped", OTHER).data()}))
    with monkeypatch.context() as patch:
        original: Callable[..., Any] = ClaudeCodeRecorder.parse
        patch.setattr(ClaudeCodeRecorder, "parse", lambda self, path, opener: [
            replace(item, turns=tuple(replace(turn, prompt="Misread") for turn in item.turns))
            for item in original(self, path, opener)
        ])
        assert sync(recorder) == 2
    assert sync(recorder) == 0
    if trigger == "reimport":
        with system_context(reason="tests.claude.reimport"):
            assert recorder.reimport()
    else:
        monkeypatch.setattr(ClaudeCodeRecorder, "mapping_version", 2)
    sync(recorder)
    assert {row.prompt for session in stored() for row in turns(session)} == {"Hello", "Zipped"}
    assert sync(recorder) == 0 and stored().count() == 2


def test_a_failed_file_is_retried_alone(recorder: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    store_file(recorder, f"{SESSION}.jsonl", simple().data())
    store_file(recorder, "all.zip", archive({f"{PROJECT}/{OTHER}.jsonl": simple("Zipped", OTHER).data()}))
    with monkeypatch.context() as patch:
        patch.setattr(ClaudeCodeRecorder, "parse", lambda self, path, opener: (_ for _ in ()).throw(OSError("gone")))
        assert sync(recorder) == 0
    assert failures(recorder) == ["file_unreadable", "file_unreadable"]
    links = apps.get_model("integrate", "RecordLink").objects.system_context(reason="tests.claude.read")
    with system_context(reason="tests.claude.retry"):
        for link in links.filter(status="failed"):
            for failure in link.failures(open_only=True):
                failure.retry()
    sync(recorder)
    assert stored().count() == 2 and failures(recorder) == []


def archive(members: dict[str, bytes]) -> bytes:
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as target:
        for name, data in members.items():
            target.writestr(name, data)
    return buffer.getvalue()


def test_a_zip_imports_its_transcripts_page_by_page(recorder: Any) -> None:
    names = [f"{index:08d}-2222-4333-8444-555555555555" for index in range(5)]
    members = {f"backup/{PROJECT}/{name}.jsonl": simple(f"Prompt {name}", name).data() for name in names}
    members["backup/projects/-work-demo/notes.txt"] = b"ignored"
    members[f"backup/{PROJECT}/{OTHER}.jsonl"] = b'{"some": "other json"}\n'
    with system_context(reason="tests.claude.config"):
        recorder.config = {"sync_page_bound": 2}
        recorder.save(update_fields=["config", "updated_at"])
    store_file(recorder, "exports/backup.zip", archive({name.removeprefix("backup/"): data
                                                       for name, data in members.items()}))
    assert sync(recorder) == 5
    assert sorted(stored().values_list("external_id", flat=True)) == names
    assert failures(recorder) == ["not_transcript"]
    assert sync(recorder) == 0


@pytest.mark.parametrize("name", ["../escape.jsonl", "/absolute.jsonl", "..\\windows.jsonl"])
def test_a_zip_that_escapes_its_root_is_refused_whole(recorder: Any, name: str) -> None:
    store_file(recorder, "bad.zip", archive({f"{SESSION}.jsonl": simple().data(), name: b"{}"}))
    assert sync(recorder) == 0 and not stored().exists()
    assert failures(recorder) == ["archive_unreadable"]


def test_a_zip_link_is_not_followed(recorder: Any) -> None:
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as target:
        info = zipfile.ZipInfo(f"{SESSION}.jsonl")
        info.external_attr = 0o120777 << 16
        target.writestr(info, "/etc/passwd")
    store_file(recorder, "link.zip", buffer.getvalue())
    assert sync(recorder) == 0 and failures(recorder) == ["archive_empty"]


def test_a_transcript_arrives_after_its_prompt_history(recorder: Any) -> None:
    prompts = [("Hello", 1_767_323_041_000), ("Only here", 1_767_323_100_000)]
    store_file(recorder, "history.jsonl", b"".join(
        json.dumps({"display": text, "project": "/demo", "sessionId": SESSION, "timestamp": stamp}).encode() + b"\n"
        for text, stamp in prompts
    ))
    assert sync(recorder) == 1
    assert [row.kind for row in turns(stored().get())] == [TurnKind.PROMPT, TurnKind.PROMPT]
    store_file(recorder, f"{PROJECT}/{SESSION}.jsonl", simple().data())
    assert sync(recorder) == 1
    assert [(row.kind, row.prompt) for row in turns(stored().get())] == [
        (TurnKind.EXCHANGE, "Hello"), (TurnKind.PROMPT, "Only here"),
    ]


def test_files_the_owner_cannot_read_are_not_imported(recorder: Any) -> None:
    store_file(recorder, f"{SESSION}.jsonl", simple().data())
    with system_context(reason="tests.claude.owner"):
        recorder.owner = create_user("recorder-stranger")
        recorder.save(update_fields=["owner", "updated_at"])
    assert sync(recorder) == 0 and not stored().exists()


def test_the_queued_import_runs_through_the_shared_bridge_task(recorder: Any) -> None:
    store_file(recorder, f"{SESSION}.jsonl", simple().data())
    assert recorder.request_sync(now=timezone.now())
    recorder.refresh_from_db()
    assert recorder.sync_stage in ("queued", "completed")


def test_a_person_uploads_into_their_own_archive(recorder: Any, settings: Any) -> None:
    """The button's path: ensure the target, send the bytes through storage, import, read."""

    settings.ANGEE_STORAGE_DEFAULT_DRIVE = "assets"
    person = create_user("claude-uploader")
    ensure = 'mutation { ensure_session_upload_target(backend_class: "claude_code") { recorder_id drive_id } }'
    console = console_schema()
    target = result_data(execute_schema(console, ensure, user=person))["ensure_session_upload_target"]
    assert result_data(execute_schema(console, ensure, user=person))["ensure_session_upload_target"] == target
    own = apps.get_model("agents", "SessionRecorder").objects.with_actor(person).get()
    assert own.public_id == target["recorder_id"] and own.pk != recorder.pk
    with actor_context(person):
        files, payload = apps.get_model("storage", "File").objects, simple("Mine").data()
        draft = files.draft(
            filename=f"{SESSION}.jsonl", mime_type="application/octet-stream", size_bytes=len(payload),
            drive_id=target["drive_id"],
        )
        files.for_upload_token(draft.issue_upload_token()).receive_bytes(BytesIO(payload))
        files.get(pk=draft.pk).finalize(expected_hash=sha256(payload).hexdigest(), expected_size=len(payload))
    assert sync(own) == 1
    query = "{ agent_sessions { title recorded } }"
    assert result_data(execute_schema(console, query, user=person))["agent_sessions"] == [
        {"title": "Mine", "recorded": True},
    ]
    assert result_data(execute_schema(console, query, user=create_user("claude-other")))["agent_sessions"] == []
