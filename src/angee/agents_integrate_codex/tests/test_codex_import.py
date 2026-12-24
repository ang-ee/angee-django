"""Codex rollouts, from the drive to stored conversations. Every rollout here is synthetic."""

from __future__ import annotations

import json
from compression import zstd
from io import BytesIO
from typing import Any

import pytest
from django.apps import apps
from rebac import system_context

from angee.agents.recordings import RecordedSession, TurnKind
from angee.agents.testing.recordings import make_recorder, store_file
from angee.agents_integrate_codex.backend import CodexRecorder
from angee.agents_integrate_codex.rollouts import read_rollout
from angee.integrate.streams import SemanticError
from angee.storage.testing import drive as drive  # noqa: F401

THREAD = "11111111-2222-7333-8444-555555555555"
CHILD = "99999999-2222-7333-8444-555555555555"


def name(thread: str = THREAD) -> str:
    return f"2026/01/02/rollout-2026-01-02T03-04-05-{thread}.jsonl"


class Rollout:
    """Write records the way Codex does: one line each, numbered."""

    def __init__(self, thread: str = THREAD, **meta: Any) -> None:
        self.lines: list[str] = []
        self.total = 0
        self.add("session_meta", id=thread, session_id=THREAD, cwd="/work/demo", source="vscode",
                 git={"branch": "main"}, **meta)

    def add(self, kind: str, **payload: Any) -> Rollout:
        count = len(self.lines)
        self.lines.append(json.dumps({
            "timestamp": f"2026-01-02T03:04:{count:02d}.000Z", "ordinal": count, "type": kind, "payload": payload,
        }))
        return self

    def start(self, turn: str) -> Rollout:
        self.add("event_msg", type="task_started", turn_id=turn)
        return self.add("turn_context", turn_id=turn, model="gpt-test", cwd="/work/demo")

    def item(self, kind: str, **payload: Any) -> Rollout:
        return self.add("response_item", type=kind, **payload)

    def user(self, *texts: str, kinds: list[str] | None = None) -> Rollout:
        content = [{"type": "input_text", "text": text} for text in texts]
        labels = {"internal_chat_message_metadata_passthrough": {"content_item_kinds": kinds}} if kinds else {}
        return self.item("message", role="user", content=content, **labels)

    def answer(self, text: str) -> Rollout:
        return self.item("message", role="assistant", content=[{"type": "output_text", "text": text}])

    def tokens(self, read: int, written: int) -> Rollout:
        self.total += read + written
        return self.add("event_msg", type="token_count", info={
            "last_token_usage": {"input_tokens": read, "cached_input_tokens": read, "output_tokens": written},
            "total_token_usage": {"total_tokens": self.total},
        })

    def data(self) -> bytes:
        return "".join(line + "\n" for line in self.lines).encode()


def read(rollout: Rollout) -> RecordedSession:
    (session,) = read_rollout(lambda: BytesIO(rollout.data()))
    return session


def simple(thread: str = THREAD, prompt: str = "Hello", **meta: Any) -> Rollout:
    return Rollout(thread, **meta).start("t1").user(prompt).answer("Hi")


def kinds(turn: Any) -> list[str]:
    return [update["sessionUpdate"] for update in turn.updates]


# Parsing


def test_a_turn_holds_its_reasoning_calls_and_answer() -> None:
    session = read(
        Rollout().start("t1").user("Look")
        .item("reasoning", summary=[{"type": "summary_text", "text": "Two steps"}], encrypted_content="x")
        .item("function_call", name="exec_command", arguments='{"cmd": "ls"}', call_id="c1")
        .item("function_call_output", call_id="c1", output="one.txt")
        .item("custom_tool_call", name="apply_patch", input="*** patch", call_id="c2")
        .add("event_msg", type="item_completed", item={"type": "FileChange", "id": "c2", "status": "failed"})
        .item("custom_tool_call_output", call_id="c2", output=[{"type": "input_text", "text": "no"}])
        .item("web_search_call", id="w1", status="completed", action={"query": "q"})
        .answer("One file")
    )
    (turn,) = session.turns
    assert (session.external_id, session.workspace_path, session.vcs_ref) == (THREAD, "/work/demo", "main")
    assert (turn.external_id, turn.prompt, turn.text, turn.model_name) == ("t1", "Look", "One file", "gpt-test")
    assert kinds(turn) == [
        "agent_thought_chunk", *["tool_call", "tool_call_update"] * 3, "agent_message_chunk",
    ]
    assert [turn.updates[index]["rawInput"] for index in (1, 3, 5)] == [{"cmd": "ls"}, "*** patch", {"query": "q"}]
    assert [turn.updates[index]["status"] for index in (2, 4, 6)] == ["completed", "failed", "completed"]
    assert turn.usage["tool_calls"] == 3


@pytest.mark.parametrize("labels", [
    ["agents_md.instructions", "environments.environment_context", "user.text"], None,
])
def test_context_codex_adds_is_not_a_prompt(labels: list[str] | None) -> None:
    added = ("# AGENTS.md instructions for /work", "<environment_context>\n</environment_context>")
    rollout = Rollout().start("t1").user(*added, kinds=labels and labels[:2])
    rollout.user(*added, "Do <b>this</b>", kinds=labels).answer("Done")
    assert [turn.prompt for turn in read(rollout).turns] == ["Do <b>this</b>"]


def test_a_repeated_count_is_one_request() -> None:
    rollout = Rollout().start("t1").user("A").answer("B").tokens(100, 5)
    rollout.lines.append(rollout.lines[-1])
    rollout.tokens(200, 7)
    assert read(rollout).turns[0].usage == {"input_tokens": 300, "output_tokens": 12, "tokens": 312, "requests": 2}


def test_prompts_inside_one_cycle_keep_stable_identities() -> None:
    rollout = Rollout().start("t1").user("First").answer("a").user("And this").answer("b")
    before = [turn.external_id for turn in read(rollout).turns]
    rollout.start("t2").user("Next").add("compacted", message="Summary").answer("c")
    turns = read(rollout).turns
    assert before == ["t1", "t1/1"]
    assert [turn.external_id for turn in turns] == [*before, "t2", "t2/1"]
    assert [turn.kind for turn in turns][-1] == TurnKind.COMPACTION and turns[-1].text == "c"


def test_a_forked_subagent_leaves_out_its_parents_history() -> None:
    rollout = simple(CHILD, "Parent prompt")
    rollout.tokens(1000, 100)
    own = len(rollout.lines)
    meta = json.loads(rollout.lines[0])
    meta["payload"] |= {
        "source": {"subagent": {"thread_spawn": {}}}, "parent_thread_id": THREAD, "subagent_history_start_ordinal": own,
    }
    rollout.lines[0] = json.dumps(meta)
    rollout.start("t9").item("agent_message", author="/root", recipient="/root/a", content=[
        {"type": "input_text", "text": "Your task"},
    ]).answer("Mine").tokens(10, 1)
    session = read(rollout)
    assert session.parent_external_id == THREAD
    (turn,) = session.turns
    assert (turn.prompt, turn.text, turn.usage["tokens"]) == ("Your task", "Mine", 11)


def test_an_approval_review_is_no_conversation() -> None:
    review = simple(CHILD)
    review.lines[0] = review.lines[0].replace('"vscode"', '{"subagent": {"other": "guardian"}}')
    assert list(read_rollout(lambda: BytesIO(review.data()))) == []


def test_other_json_is_refused() -> None:
    with pytest.raises(SemanticError):
        list(read_rollout(lambda: BytesIO(b'{"some": "json"}\n')))


@pytest.mark.parametrize(("path", "admitted"), [
    (name(), True), (f"sessions/{name()}.zst", True), (name().rpartition("/")[2], True),
    (name().replace(".jsonl", f"_{CHILD}.jsonl.zst"), True),
    ("history.jsonl", False), ("auth.json", False), (f"{THREAD}.jsonl", False), (f"{name()}.zst.bak", False),
])
def test_only_rollouts_are_admitted(path: str, admitted: bool) -> None:
    assert CodexRecorder.admits(path) is admitted


# From the drive


@pytest.fixture
def recorder(transactional_db: None, drive: Any) -> Any:  # noqa: F811
    with system_context(reason="tests.codex.vendor"):
        apps.get_model("integrate", "Vendor").objects.create(slug="codex", display_name="Codex")
    return make_recorder(drive, backend_class="codex")


def sync(recorder: Any) -> int:
    with system_context(reason="tests.codex.sync"):
        return recorder.sync()


def test_a_compressed_rollout_continues_the_plain_one(recorder: Any) -> None:
    store_file(recorder, name(), simple().data())
    assert sync(recorder) == 1
    child = simple(CHILD, "Child", parent_thread_id=THREAD)
    child.lines[0] = child.lines[0].replace('"vscode"', '{"subagent": {"thread_spawn": {}}}')
    store_file(recorder, f"{name(CHILD)}.zst", zstd.compress(child.data()))
    store_file(recorder, f"{name()}.zst", zstd.compress(simple().start("t2").user("More").answer("Yes").data()))
    assert sync(recorder) == 2
    with system_context(reason="tests.codex.read"):
        sessions = apps.get_model("agents", "AgentSession").objects.all()
        parent = sessions.get(external_id=THREAD)
        assert [turn.prompt for turn in parent.turns.order_by("index")] == ["Hello", "More"]
        assert parent.title == "Hello" and sessions.get(external_id=CHILD).parent_id == parent.pk


def test_a_damaged_file_is_refused_alone(recorder: Any) -> None:
    store_file(recorder, f"{name(CHILD)}.zst", zstd.compress(simple(CHILD).data())[:-20])
    store_file(recorder, name(), simple().data())
    assert sync(recorder) == 1
    with system_context(reason="tests.codex.read"):
        assert [message for _, message in recorder.refused_files()] == [
            "This compressed file is damaged or incomplete.",
        ]
