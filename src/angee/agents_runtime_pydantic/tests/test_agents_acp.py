"""Real SDK, cookie-authenticated Channels sockets and persisted worker turns."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from importlib import import_module
from typing import Any

import msgpack
import pytest
from acp.exceptions import RequestError
from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import OperationalError, connection, transaction
from django.test.utils import CaptureQueriesContext
from pydantic_ai.messages import ModelMessage, ModelRequest, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from rebac import (
    MissingActorError,
    RelationshipTuple,
    actor_context,
    current_actor,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.roles import grant as grant_role

from angee.agents import acp_server
from angee.agents.acp_server import SessionAgent
from angee.agents.consumers import AgentACPConsumer, WebsocketTransport
from angee.agents.context import render_current_date, render_view_context
from angee.agents.models import AgentSessionManager, JournalBatch, JournalResult, TurnStatus
from angee.agents.protocol import (
    ACP_PATH,
    PUBLIC_SOURCES_META,
    TOOL_NOT_APPLIED,
    TURN_EFFECT_UNKNOWN_NOTE,
    TURN_FAILED_STOP_REASON,
    TURN_FAILURE_CODE,
)
from angee.agents.runners import TurnOutcome
from angee.agents.tasks import run_session
from angee.agents.testing import drivers
from angee.agents.testing.drivers import FakeRunner
from angee.agents.testing.drivers import runner as runner  # noqa: F401 - shared provider fixture
from angee.agents.testing.drivers import update_chunk as _chunk
from angee.agents.testing.providers import make_provider as _provider
from angee.agents.testing.schemas import console_schema
from angee.agents_runtime_pydantic import runner as pydantic_runner
from angee.agents_runtime_pydantic.runtime import PydanticAIRuntime
from angee.base.exceptions import RecordAccessSubjectRefused
from angee.base.serialization import MAX_JSON_DOCUMENT_DEPTH, canonical_json
from angee.graphql import publishing
from angee.graphql.publishing import disconnect_publishers
from angee.graphql.testing import capture_broadcasts
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_platform_admin

from .conftest import AcpWire, Peer, _cookie

pytestmark = pytest.mark.django_db(transaction=True)

Agent = apps.get_model("agents", "Agent")
AgentSession = apps.get_model("agents", "AgentSession")
AgentTurn = apps.get_model("agents", "AgentTurn")
Group = apps.get_model("iam", "Group")
InferenceModel = apps.get_model("agents", "InferenceModel")
MCPServer = apps.get_model("agents", "MCPServer")
MCPTool = apps.get_model("agents", "MCPTool")


def _target(turn: Any) -> dict[str, Any]:
    return {"angee": {"turnId": str(turn.sqid)}}


def _running(turn: Any, *, stopping: bool = False) -> dict[str, Any]:
    meta = _target(turn)
    if stopping:
        meta["angee"]["stopping"] = True
    return {"sessionUpdate": "state_update", "state": "running", "_meta": meta}


async def _row(session_id: str, owner: Any) -> Any:
    return await database_sync_to_async(lambda: AgentSession.objects.with_actor(owner).get(sqid=session_id))()


def _worker(session: Any) -> asyncio.Task[None]:
    return asyncio.create_task(database_sync_to_async(run_session.run, thread_sensitive=False)(session.pk))


@pytest.mark.parametrize("version", [1, 2])
def test_terminal_status_survives_untransportable_journal(chat, runner, version, monkeypatch):
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    publishing.connect_change_publishers()
    broadcast = publishing.broadcast_group
    rejected = []
    terminal = []

    def send(group, message):
        if message.get("model") == AgentTurn._meta.label:
            try:
                msgpack.packb(message)
            except OverflowError:
                rejected.append(message)
                return
            if (message.get("changed_values") or {}).get("status") == "completed":
                terminal.append(message)
        broadcast(group, message)

    monkeypatch.setattr(publishing, "broadcast_group", send)
    runner.during_turn = lambda active, running, emit: emit({**_chunk("OK"), "rawOutput": 2**64})
    runner.outcome = TurnOutcome(kind="completed", text="OK", output={"n": 2**64})

    async def scenario():
        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        try:
            sid = await peer.new()
            request = await peer.prompt(sid, "Large integer")
            if version == 2:
                await peer.response(request)
            session = await _row(sid, owner)
            await _wait_turn(session)
            await _worker(session)
            assert not rejected and len(terminal) == 1
            assert set(terminal[0]["changed_values"]) == {"status", "updated_at"}
            if version == 1:
                assert (await peer.response(request))["result"] == {"stopReason": "end_turn"}
            else:
                await peer.state("idle", "end_turn")
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
def test_initialize_new_prompt_stream_and_queued_turns(chat: Any, runner: FakeRunner, version: int) -> None:
    agent, owner, application, tasks = chat
    cookie = _cookie(owner)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version)
        init = await peer.connect()
        assert init["protocolVersion"] == version
        if version == 1:
            assert init["agentCapabilities"]["loadSession"]
            assert init["agentCapabilities"]["sessionCapabilities"] == {"list": {}}
        else:
            assert init["capabilities"] == {"session": {}}
        session_id = await peer.new(
            _meta={"angee": {"context": {"kind": "list", "type": "agents/agent"}}},
            mcpServers=[{"name": "ignored", "command": "/never-executed", "args": [], "env": []}],
        )
        session = await _row(session_id, owner)
        assert session.context == {"kind": "list", "type": "agents/agent"}
        first = await peer.prompt(session_id, "First")
        if version == 2:
            first_id = (await peer.response(first))["result"]["messageId"]
        second = await peer.prompt(session_id, "Second")
        if version == 2:
            second_id = (await peer.response(second))["result"]["messageId"]
            assert first_id != second_id
        await _wait_turn(session, count=2)
        await _worker(session)
        if version == 1:
            assert (await peer.response(first))["result"] == {"stopReason": "end_turn"}
            assert second not in peer.responses
        else:
            await peer.state("running")
        await _worker(session)
        if version == 1:
            assert (await peer.response(second))["result"] == {"stopReason": "end_turn"}
            assert not any(u["sessionUpdate"] == "state_update" for u in peer.updates)
        else:
            await peer.settlements(2)
            assert len([u for u in peer.updates if u.get("state") == "running"]) == 2
            users = [u for u in peer.updates if u["sessionUpdate"] == "user_message"]
            assert [u["messageId"] for u in users] == [first_id, second_id]
        assert [u["content"]["text"] for u in peer.updates if u["sessionUpdate"] == "agent_message_chunk"] == [
            "Reply",
            "Reply",
        ]
        assert runner.prompts == ["First", "Second"]
        assert len(tasks) >= 2
        await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("approval", [False, True])
def test_failed_turn_and_failure_replay_keep_error_out_of_history(
    chat: Any,
    runner: FakeRunner,
    version: int,
    approval: bool,
) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    completed = runner.outcome
    runner.during_turn = lambda session, turn, emit: None
    if approval:
        runner.outcome = TurnOutcome(kind="needs_approval", replay_state=[{"must_not_enter_history": True}])
    else:
        runner.error = RuntimeError("Private provider diagnostics")
    readable_error = "Tool approvals are not available yet." if approval else "Agent runtime failed."

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        session_id = await peer.new()
        request_id = await peer.prompt(session_id, "Fail")
        if version == 2:
            assert "messageId" in (await peer.response(request_id))["result"]
        session = await _row(session_id, owner)
        # v1 waits on the stored turn, so ensure insertion before executing.
        await _wait_turn(session)
        await _worker(session)
        if version == 1:
            assert (await peer.response(request_id))["error"] == {
                "code": -32603,
                "message": readable_error,
                "data": {"code": TURN_FAILURE_CODE},
            }
        else:
            idle = await peer.state("idle", TURN_FAILED_STOP_REASON)
            failure = next(u for u in peer.updates if u["sessionUpdate"] == "agent_message")
            assert [u.get("state", u["sessionUpdate"]) for u in peer.updates] == [
                "user_message",
                "running",
                "agent_message",
                "idle",
            ]
            assert failure["content"] == [{"type": "text", "text": readable_error}]
            assert "_meta" not in idle and "_meta" not in failure
        await peer.socket.disconnect()
        replay = Peer(application, agent, cookie, version)
        await replay.connect()
        await replay.resume(session_id)
        if version == 2:
            assert replay.updates == peer.updates
            assert next(u for u in replay.updates if u["sessionUpdate"] == "agent_message") == failure
            assert "_meta" not in await replay.state("idle", TURN_FAILED_STOP_REASON)
        else:
            assert not any(u["sessionUpdate"] == "state_update" for u in replay.updates)
        assert "Private provider diagnostics" not in json.dumps(replay.updates)
        runner.error = None
        runner.outcome = completed
        retry = await replay.prompt(session_id, "Next")
        if version == 2:
            await replay.response(retry)
        await _wait_turn(session, count=2)
        await _worker(session)
        if version == 1:
            assert (await replay.response(retry))["result"]["stopReason"] == "end_turn"
        else:
            await replay.state("idle", "end_turn")
        assert runner.history == [[], []]
        await replay.socket.disconnect()

    asyncio.run(scenario())


async def _wait_stopping(session: Any) -> None:
    async with asyncio.timeout(5):
        while not await database_sync_to_async(
            lambda: AgentTurn.system_queryset().filter(session=session, status=TurnStatus.STOPPING).exists()
        )():
            await asyncio.sleep(0.02)


async def _wait_turn(session: Any, *, count: int = 1) -> None:
    async def inserted() -> None:
        while await database_sync_to_async(lambda: session.turns.with_actor(session.actor()).count())() != count:
            await asyncio.sleep(0.02)

    await asyncio.wait_for(inserted(), timeout=5)


@pytest.mark.parametrize("version", [1, 2])
def test_stop_keeps_the_bracket_running_until_acknowledged(chat: Any, version: int) -> None:
    agent, owner, application, _ = chat
    wire = AcpWire() if version == 2 else None
    cookie = _cookie(owner)

    async def scenario() -> None:
        first, second = Peer(application, agent, cookie, version, wire), Peer(application, agent, cookie, version, wire)
        await first.connect()
        session_id = await first.new()
        request_id = await first.prompt(session_id, "Still queued")
        if version == 2:
            await first.response(request_id)
            await first.state("running")
        session = await _row(session_id, owner)
        await _wait_turn(session)
        await second.connect()
        await second.resume(session_id)
        assert any(
            u["sessionUpdate"] == ("user_message" if version == 2 else "user_message_chunk") for u in second.updates
        )
        claim = await database_sync_to_async(drivers.claim)(session)
        if version == 2:
            assert second.updates[-1] == _running(claim.turn)
            await first.state("running")
            await second.state("running")
        await second.cancel(session_id)
        await _wait_stopping(session)
        if version == 2:
            for peer in (first, second):
                await peer.receive()
                assert peer.updates[-1] == _running(claim.turn, stopping=True)
        assert not any(u.get("stopReason") for u in first.updates)
        assert request_id not in first.responses
        await database_sync_to_async(session.settle_turn)(claim)
        if version == 2:
            await first.state("idle", "cancelled")
            await second.state("idle", "cancelled")
        else:
            assert (await first.response(request_id))["result"] == {"stopReason": "cancelled"}
        await first.socket.disconnect()
        await second.socket.disconnect()

    asyncio.run(scenario())
    if wire:
        wire.check("stop-running")


def test_v2_stopping_is_flagged_once_before_terminal_messages(chat: Any) -> None:
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    turn = session.post("Stop during lookup")
    claim = drivers.claim(session)
    drivers.append(claim, *drivers.tool_call_updates("lookup", "one")[:2])
    wire = AcpWire()
    cookie = _cookie(owner)
    sid = str(session.sqid)
    stopping = _running(turn, stopping=True)

    async def scenario() -> None:
        live, replay, resume = [Peer(application, agent, cookie, 2, wire) for _ in range(3)]
        await live.connect()
        await live.resume(sid)
        assert live.updates[-1]["status"] == "in_progress"
        await live.cancel(sid, meta=_target(turn))
        await live.receive()
        assert live.updates[-1] == stopping
        # Force a second read of the same head before the worker can settle.
        await live.resume(sid, replay=False)
        for peer in (replay, resume):
            await peer.connect()
            await peer.resume(sid, replay=peer is replay)
            assert peer.updates[1] == stopping
        await database_sync_to_async(session.settle_turn)(claim)
        for peer in (live, replay, resume):
            await peer.state("idle", "cancelled")
            assert [u for u in peer.updates if u.get("state") == "running"] == (
                [_running(turn), stopping] if peer is live else [stopping]
            )
            assert peer.updates.index(stopping) < len(peer.updates) - 3
            assert peer.updates[-3]["status"] == "failed"
            assert peer.updates[-2]["messageId"] == f"{turn.sqid}:notice"
            await peer.socket.disconnect()

    asyncio.run(scenario())
    wire.check("stopping")


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("cancel", [False, True])
def test_disconnect_resume_running_turn_and_other_tab_cancel(
    chat: Any,
    runner: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
    cancel: bool,
) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    release = threading.Event()
    monkeypatch.setattr("angee.agents.sessions.SESSION_UPDATE_FLUSH_SECONDS", 0)

    def stream(session: Any, turn: Any, emit: Any) -> None:
        emit({"sessionUpdate": "tool_call", "toolCallId": "progress", "status": "pending", "title": "Private tool"})
        assert release.wait(10), "Test did not release the fake provider"
        emit(_chunk(" and end"))

    runner.during_turn = stream

    async def scenario() -> None:
        first = Peer(application, agent, cookie, version)
        await first.connect()
        session_id = await first.new()
        prompt_id = await first.prompt(session_id, "Keep going")
        if version == 2:
            await first.response(prompt_id)
        session = await _row(session_id, owner)
        await _wait_turn(session)
        worker = _worker(session)
        try:
            while not any(
                u.get("status") == "pending" for u in first.updates
            ):
                await first.receive()
            if version == 2:
                await first.state("running")
            await first.socket.disconnect()
            second = Peer(application, agent, cookie, version)
            await second.connect()
            await second.resume(session_id)
            assert any(
                u["sessionUpdate"] == ("user_message" if version == 2 else "user_message_chunk") for u in second.updates
            )
            assert any(
                u.get("status") == "pending" for u in second.updates
            )
            if version == 2:
                turn = await database_sync_to_async(lambda: session.turns.get())()
                assert second.updates[1] == _running(turn)
                assert not any(u.get("state") == "idle" for u in second.updates)
            third = Peer(application, agent, cookie, version)
            await third.connect()
            await third.resume(session_id, replay=False)
            if version == 2:
                assert any(
                    u.get("sessionUpdate") == "tool_call_update" and u.get("title") == "Private tool"
                    for u in third.updates
                )
            if cancel:
                await third.cancel(session_id, meta=_target(turn) if version == 2 else None)
                await _wait_stopping(session)
            release.set()
            if cancel and version == 2:
                await third.state("idle", "cancelled")
                await second.state("idle", "cancelled")
            await worker
            if version == 2 and not cancel:
                await second.state("idle", "end_turn")
                await third.state("idle", "end_turn")
            elif not cancel:
                while not any(
                    u.get("content", {}).get("text") == "Reply"
                    for u in second.updates
                    if isinstance(u.get("content"), dict)
                ):
                    await second.receive()
            assert runner.prompts == ["Keep going"]
            if not cancel:
                assert [
                    u["content"]["text"] for u in second.updates if u["sessionUpdate"] == "agent_message_chunk"
                ] == ["Reply"]
                if version == 2:
                    assert (
                        len({u["messageId"] for u in second.updates if u["sessionUpdate"] == "agent_message_chunk"})
                        == 1
                    )
            elif version == 2:
                await second.request("session/list", {})
                assert [
                    u["content"]["text"] for u in second.updates if u["sessionUpdate"] == "agent_message_chunk"
                ] == []
            await second.socket.disconnect()
            await third.socket.disconnect()
            completed = Peer(application, agent, cookie, version)
            await completed.connect()
            await completed.resume(session_id)
            last_call = [u for u in completed.updates if "toolCallId" in u][-1]
            assert last_call["status"] == "failed" and last_call["rawOutput"] == TOOL_NOT_APPLIED
            if version == 2:
                assert completed.updates[-1]["stopReason"] == ("cancelled" if cancel else "end_turn")
                assert completed.updates[0]["sessionUpdate"] == "user_message"
                assert completed.updates[1] == _running(turn)
                assert len([u for u in completed.updates if u.get("state") == "idle"]) == 1
                assert [
                    u["content"]["text"] for u in completed.updates if u["sessionUpdate"] == "agent_message_chunk"
                ] == ([] if cancel else ["Reply"])
            else:
                assert not any(u["sessionUpdate"] == "state_update" for u in completed.updates)
            await completed.socket.disconnect()
        finally:
            release.set()
            await worker

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
def test_binary_and_text_frames_and_sdk_validation(chat: Any, version: int) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        binary = await peer.request("session/new", {"cwd": "/", "mcpServers": []}, binary=True)
        text = await peer.new()
        assert binary["sessionId"] != text
        malformed = await peer.response(await peer.send("session/prompt", {"sessionId": text, "prompt": "bad"}))
        assert malformed["error"]["code"] == -32602
        empty = await peer.response(await peer.prompt(text, " "))
        assert empty["error"]["code"] == -32602
        assert "message is required" in empty["error"]["message"]
        # Multiple records per frame and a last record without a newline.
        payload = [{"jsonrpc": "2.0", "id": i, "method": "session/list", "params": {}} for i in (101, 102)]
        await peer.socket.send_to(bytes_data="\n".join(json.dumps(p) for p in payload).encode())
        assert len((await peer.response(101))["result"]["sessions"]) == 2
        assert len((await peer.response(102))["result"]["sessions"]) == 2
        await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
def test_connection_actor_survives_sdk_tasks_and_sync_verbs_and_hides_other_sessions(chat: Any, version: int) -> None:
    agent, owner, application, _ = chat
    other = get_user_model().objects.create_user(username="acp-other")
    cookie, other_cookie = _cookie(owner), _cookie(other)
    with actor_context(owner):
        agent.grant_record_access("commenter", other)
        private = AgentSession.objects.start(agent, user=owner, context={})
        private.post("Private")

    async def scenario() -> str:
        peer = Peer(application, agent, other_cookie, version)
        await peer.connect()
        own = await peer.new()
        assert own != str(private.sqid)
        listed = await peer.request("session/list", {})
        assert [s["sessionId"] for s in listed["sessions"]] == [own]
        # Change the caller's ambient context after handshake: the open socket
        # must retain its cookie identity, including in the SDK's child tasks.
        with actor_context(owner):
            params = {
                "sessionId": str(private.sqid),
                "prompt": [{"type": "text", "text": "Forbidden"}],
                "_meta": {"actor": str(to_subject_ref(owner))},
            }
            error = await peer.response(await peer.send("session/prompt", params))
            assert error["error"]["code"] == -32002
            method = "session/resume" if version == 2 else "session/load"
            error = await peer.response(
                await peer.send(method, {"sessionId": str(private.sqid), "cwd": "/", "mcpServers": []})
            )
            assert error["error"]["code"] == -32002
            if version == 2:
                error = await peer.response(await peer.send("session/close", {"sessionId": str(private.sqid)}))
                assert error["error"]["code"] == -32002
            await peer.cancel(str(private.sqid))
            await peer.request("session/list", {})
            own_prompt = await peer.prompt(own, "My message")
            if version == 2:
                await peer.response(own_prompt)
            own_session = await _row(own, other)
            await _wait_turn(own_session)
        await peer.socket.disconnect()
        owner_peer = Peer(application, agent, cookie, version)
        await owner_peer.connect()
        listed = await owner_peer.request("session/list", {})
        assert [s["sessionId"] for s in listed["sessions"]] == [str(private.sqid)]
        await owner_peer.socket.disconnect()
        return own

    own = asyncio.run(scenario())
    with system_context(reason="test ACP rows carry the connection actor"):
        own_session = AgentSession.objects.get(sqid=own)
        own_turns = list(own_session.turns.all())
    assert (own_session.user_id, own_session.created_by_id) == (other.pk, other.pk)
    assert [(turn.prompt, turn.created_by_id) for turn in own_turns] == [("My message", other.pk)]
    private.refresh_from_db()
    assert private.status == "idle" and private.turns.count() == 1


@pytest.mark.parametrize("version", [1, 2])
def test_open_socket_rechecks_call_on_new_and_post(chat: Any, version: int) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    other = get_user_model().objects.create_user(username="acp-new-owner")

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        session_id = await peer.new()

        def transfer() -> None:
            with system_context(reason="test revoke ACP call"):
                changed = Agent.objects.get(pk=agent.pk)
                changed.owner = other
                changed.save(update_fields=["owner"])

        await database_sync_to_async(transfer)()
        error = await peer.response(await peer.send("session/new", {"cwd": "/", "mcpServers": []}))
        assert error["error"]["code"] == -32000
        request = await peer.prompt(session_id, "Existing session")
        session = await _row(session_id, owner)
        await _wait_turn(session)
        if version == 1:
            await peer.cancel(session_id)
            assert (await peer.response(request))["result"] == {"stopReason": "cancelled"}
        else:
            assert "messageId" in (await peer.response(request))["result"]
        await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("origin", ["http://untrusted.example", "null", ""])
def test_cross_origin_handshake_refused(chat: Any, origin: str) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)

    async def scenario() -> None:
        socket = WebsocketCommunicator(
            application,
            f"{ACP_PATH}{agent.sqid}/",
            headers=[
                (b"cookie", cookie),
                (b"origin", origin.encode()),
            ],
        )
        assert (await socket.connect())[0] is False
        await socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("unavailable", ["no-call", "editor", "anonymous", "stopped", "container"])
def test_handshake_requires_call_and_available_in_process_chat(chat: Any, unavailable: str) -> None:
    agent, owner, application, _ = chat
    if unavailable in ("no-call", "editor"):
        owner = get_user_model().objects.create_user(username="acp-stranger")
        if unavailable == "editor":
            with system_context(reason="test ACP editor without call"):
                write_relationships(
                    [
                        RelationshipTuple(
                            resource=to_object_ref(agent), relation="editor", subject=to_subject_ref(owner)
                        ),
                    ]
                )
    if unavailable in ("stopped", "container"):
        with system_context(reason="test ACP availability"):
            Agent.objects.filter(pk=agent.pk).update(
                **(
                    {"runtime_status": "stopped"}
                    if unavailable == "stopped"
                    else {"runtime_class": "claude_code", "service": "svc"}
                )
            )
    cookie = _cookie(owner) if unavailable != "anonymous" else b""

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, 2)
        assert await peer.socket.connect() == ((True, None) if unavailable == "editor" else (False, 4403))
        await peer.socket.disconnect()

    asyncio.run(scenario())


class _AdminPydanticRuntime(PydanticAIRuntime):
    """A native runtime that adds platform-admin admission."""

    @property
    def chat_requires_admin(self) -> bool:
        return True


def test_runtime_admission_applies_to_endpoint_and_socket(chat: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    agent, owner, application, _ = chat
    monkeypatch.setattr(settings, "ANGEE_AGENT_RUNTIME_CLASSES", {
        **settings.ANGEE_AGENT_RUNTIME_CLASSES,
        PydanticAIRuntime.key: f"{__name__}._AdminPydanticRuntime",
    })
    admin = create_platform_admin("acp-runtime-admin")
    console = console_schema()
    query = "mutation Chat($id: ID!) { agent_chat_endpoint(id: $id) { url } }"
    variables = {"id": str(agent.sqid)}
    denied = execute_schema(console, query, variables, user=owner)
    assert denied.errors and denied.errors[0].extensions["code"] == "PERMISSION_DENIED"
    endpoint = result_data(execute_schema(console, query, variables, user=admin))["agent_chat_endpoint"]
    assert endpoint["url"].endswith(f"{ACP_PATH}{agent.sqid}/")

    owner_cookie, admin_cookie = _cookie(owner), _cookie(admin)

    async def scenario() -> None:
        ordinary_peer = Peer(application, agent, owner_cookie, 2)
        assert await ordinary_peer.socket.connect() == (False, 4403)
        await ordinary_peer.socket.disconnect()

        admin_peer = Peer(application, agent, admin_cookie, 2)
        await admin_peer.connect()
        await admin_peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
def test_cancel_close_and_live_updates_reach_every_attached_connection(chat: Any, version: int) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)

    async def scenario() -> str:
        first, second = Peer(application, agent, cookie, version), Peer(application, agent, cookie, version)
        await first.connect()
        await second.connect()
        session_id = await first.new()
        await second.resume(session_id, replay=False)
        request_id = await first.prompt(session_id, "Question")
        if version == 2:
            await first.response(request_id)
        session = await _row(session_id, owner)
        await _wait_turn(session)
        claim = await database_sync_to_async(session.claim_turn)()
        assert claim is not None

        def append() -> None:
            with actor_context(agent.principal_subject()):
                model = type(claim.turn)
                stored = model._base_manager.values_list("updates", flat=True).get(pk=claim.turn_id)
                update = {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "shared",
                    "status": "pending",
                    "title": "Private tool",
                }
                batch = JournalBatch(len(stored), (canonical_json(update),))
                assert model.append_journal(claim, batch) is JournalResult.RUNNING

        await database_sync_to_async(append)()
        for peer in (first, second):
            while not any(
                u.get("status") == "pending" for u in peer.updates
            ):
                await peer.receive()
        assert [u for u in first.updates if u["sessionUpdate"] == "agent_message_chunk"] == [
            u for u in second.updates if u["sessionUpdate"] == "agent_message_chunk"
        ]
        await second.cancel(session_id, meta=_target(claim.turn) if version == 2 else None)
        await _wait_stopping(session)
        assert not any(u.get("stopReason") for u in first.updates)
        assert request_id not in first.responses
        await database_sync_to_async(session.settle_turn)(claim)
        if version == 1:
            assert (await first.response(request_id))["result"] == {"stopReason": "cancelled"}
        else:
            await first.state("idle", "cancelled")
            await second.state("idle", "cancelled")
            assert await first.request("session/close", {"sessionId": session_id}) == {}
            error = await first.response(await first.prompt(session_id, "Closed"))
            assert error["error"]["code"] == -32602 and "closed" in error["error"]["message"]
        await first.socket.disconnect()
        await second.socket.disconnect()
        return session_id

    session_id = asyncio.run(scenario())
    with system_context(reason="test ACP cancel and close outcomes"):
        session = AgentSession.objects.get(sqid=session_id)
        turns = [(turn.status, turn.updated_by_id) for turn in session.turns.all()]
    assert session.status == ("closed" if version == 2 else "idle")
    assert turns == [(TurnStatus.CANCELED, owner.pk)]


@pytest.mark.parametrize("version", [1, 2])
def test_revoked_participant_detaches_while_the_shared_turn_completes(
    chat: Any, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch, version: int,
) -> None:
    agent, owner, application, _ = chat
    participant = get_user_model().objects.create_user(username="revoked-participant")
    session = AgentSession.objects.start(agent, user=owner, context={})
    session.grant_record_access("commenter", participant)
    owner_cookie, participant_cookie = _cookie(owner), _cookie(participant)
    sid = str(session.sqid)
    endpoint = result_data(execute_schema(
        console_schema(),
        "mutation($id: ID!) { agent_chat_endpoint(id: $id) { can_start session_bootstrap { session_id } } }",
        {"id": str(agent.sqid)},
        user=participant,
    ))
    assert endpoint == {"agent_chat_endpoint": {"can_start": False, "session_bootstrap": {"session_id": sid}}}
    monkeypatch.setattr("angee.agents.sessions.SESSION_UPDATE_FLUSH_SECONDS", 0)

    def finish(session: Any, turn: Any, emit: Any) -> None:
        with actor_context(owner):
            session.revoke_record_access("commenter", participant)
        emit(_chunk("Private draft"))

    runner.during_turn = finish

    async def scenario() -> None:
        first = Peer(application, agent, participant_cookie, version)
        other = Peer(application, agent, owner_cookie, version)
        await first.connect()
        await other.connect()
        await first.resume(sid, replay=False)
        await other.resume(sid, replay=False)
        request_id = await first.prompt(sid, "Shared question")
        if version == 2:
            assert "messageId" in (await first.response(request_id))["result"]
        await _wait_turn(session)
        await _worker(session)
        try:
            revoked = []
            while True:
                message = await first.socket.receive_output(timeout=5)
                assert "Private draft" not in str(message) and "Reply" not in str(message)
                if message["type"] == "websocket.close":
                    assert message["code"] == 4403
                    break
                reply = json.loads(message["text"])
                if reply.get("id") == request_id:
                    assert reply["error"]["data"] == {"code": "PERMISSION_DENIED"}
                if reply.get("method") == "session/update":
                    update = reply["params"]["update"]
                    if update["sessionUpdate"] == "session_info_update":
                        revoked.append(reply["params"])
            assert revoked == [{
                "sessionId": sid,
                "update": {"sessionUpdate": "session_info_update", "_meta": {"angee": {"access": "revoked"}}},
            }]
            if version == 2:
                await other.state("idle", "end_turn")
            else:
                while not any(update.get("content", {}).get("text") == "Reply" for update in other.updates):
                    await other.receive()
        finally:
            await first.socket.disconnect()
            await other.socket.disconnect()

    asyncio.run(scenario())
    with system_context(reason="tests.acp.shared_revocation_outcomes"):
        turn = session.turns.get()
        assert turn.created_by_id == participant.pk
        assert turn.status == TurnStatus.COMPLETED
        assert turn.text == "Reply"

@pytest.mark.parametrize("version", [1, 2])
def test_model_config_and_list_are_agent_scoped(chat: Any, version: int) -> None:
    """The agent's model is the one session option, offered to a reader of that model."""
    agent, owner, application, _ = chat
    # Agent ownership does not read the model; the provider's integration owner does.
    provider = _provider("acp-model", owner=owner, backend_class="ollama")
    with system_context(reason="fixtures.load"):
        model = InferenceModel.objects.create(provider=provider, name="selected-model")
        Agent.objects.filter(pk=agent.pk).update(model=model)
        other_agent = Agent.objects.create(
            name="Other", owner=owner, runtime_class="pydantic", runtime_status="running"
        )
    with actor_context(owner):
        other_session = AgentSession.objects.start(other_agent, user=owner, context={})
    cookie = _cookie(owner)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        old, new = await peer.new(), await peer.new()
        listed = await peer.request("session/list", {})
        assert [s["sessionId"] for s in listed["sessions"]] == [new, old]
        params = {"sessionId": new, "configId": "model", "value": "selected-model"}
        config = (await peer.resume(new, replay=False))["configOptions"][0]
        assert config["currentValue"] == "selected-model"
        assert config["options"] == [{"value": "selected-model", "name": "selected-model"}]
        for config_id, value, code in (
            ("model", str(model.sqid), -32000),
            ("mode", "selected-model", -32602),
        ):
            error = await peer.response(
                await peer.send(
                    "session/set_config_option",
                    {
                        **params,
                        "configId": config_id,
                        "value": value,
                    },
                )
            )
            assert error["error"]["code"] == code
        error = await peer.response(await peer.prompt(str(other_session.sqid), "Wrong agent"))
        assert error["error"]["code"] == -32002
        if version == 1:
            for method in ("session/resume", "session/close"):
                error = await peer.response(await peer.send(method, {"sessionId": new, "cwd": "/", "mcpServers": []}))
                assert error["error"]["code"] == -32601
        await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
def test_session_configuration_roundtrips_and_updates_other_connections(
    chat: Any, runner: FakeRunner, version: int,
) -> None:
    agent, owner, application, _ = chat
    admin = create_platform_admin("acp-session-config-admin")
    provider = _provider("acp-session-models", owner=owner, backend_class="ollama")
    manual = _provider("acp-curated-models", owner=owner)
    with system_context(reason="fixtures.load"):
        default = InferenceModel.objects.create(provider=provider, name="Default model")
        alternate = InferenceModel.objects.create(provider=provider, name="Alternate model")
        retired = InferenceModel.objects.create(provider=provider, name="Retired model", status="retired")
        unsupported = InferenceModel.objects.create(provider=manual, name="Manual model")
        Agent.objects.filter(pk=agent.pk).update(model=default)
        remote = MCPServer.objects.create(name="Configuration test server", url="https://remote.invalid/mcp")
        tool = MCPTool.objects.create(server=remote, name="selected_tool")
        removed = MCPTool.objects.create(server=remote, name="unselected_tool")
        agent.mcp_servers.add(remote)
        agent.mcp_tools.add(tool)
    admin_cookie = _cookie(admin)
    reader_cookie = _cookie(owner)
    tool_id = f"tool:{tool.sqid}"
    id_key = "id" if version == 1 else "configId"

    def options(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {option[id_key]: option for option in result["configOptions"]}

    def config(session_id: str, option: str, value: str | bool) -> dict[str, Any]:
        params = {"sessionId": session_id, "configId": option, "value": value}
        if isinstance(value, bool):
            return {**params, "type": "boolean"}
        return {**params, "type": "id"} if version == 2 else params

    async def changed(peer: Peer, config_id: str, value: str | bool) -> None:
        while not any(
            update["sessionUpdate"] == "config_option_update"
            and options(update).get(config_id, {}).get("currentValue") == value
            for update in peer.updates
        ):
            await peer.receive()

    @database_sync_to_async
    def share(session_id: str) -> None:
        with system_context(reason="test reader joins conversation"):
            session = AgentSession.objects.from_public_id(session_id)
            session.system_grant_record_access("viewer", owner)

    async def scenario() -> None:
        first, other_tab = (Peer(application, agent, admin_cookie, version) for _ in range(2))
        reader = Peer(application, agent, reader_cookie, version)
        await first.connect(boolean_config=True)
        await other_tab.connect(boolean_config=True)
        await reader.connect(boolean_config=True)
        try:
            created = await first.request("session/new", {"cwd": "/", "mcpServers": []})
            session_id = created["sessionId"]
            initial = options(created)
            assert set(initial) == {"model", tool_id}
            assert initial["model"]["currentValue"] == "_agent_default"
            assert {choice["value"] for choice in initial["model"]["options"]} == {
                "_agent_default", str(default.sqid), str(alternate.sqid),
            }
            assert initial[tool_id]["currentValue"] is True
            assert options(await other_tab.resume(session_id, replay=False)) == initial
            await share(session_id)
            assert set(options(await reader.resume(session_id, replay=False))) == {"model"}
            unrelated = await first.new()

            selected = str(alternate.sqid)
            result = await first.request("session/set_config_option", config(session_id, "model", selected))
            assert options(result)["model"]["currentValue"] == selected
            await changed(other_tab, "model", selected)
            await changed(reader, "model", "Alternate model")
            assert all(
                set(options(update)) == {"model"} for update in reader.updates
                if update["sessionUpdate"] == "config_option_update"
            )
            assert options(await first.resume(unrelated, replay=False)) == initial

            response = await first.request("session/set_config_option", config(session_id, tool_id, False))
            assert options(response)[tool_id]["currentValue"] is False
            await changed(other_tab, tool_id, False)
            await other_tab.socket.disconnect()
            other_tab = Peer(application, agent, admin_cookie, version)
            await other_tab.connect(boolean_config=True)
            assert options(await other_tab.resume(session_id, replay=False)) == options(response)

            for peer, option, value, code in (
                (reader, "model", "_agent_default", -32000),
                (reader, tool_id, True, -32000),
                (first, "model", str(retired.sqid), -32602),
                (first, "model", str(unsupported.sqid), -32602),
                (first, "model", "stale", -32602),
                (first, f"tool:{removed.sqid}", True, -32602),
            ):
                error = await peer.response(await peer.send(
                    "session/set_config_option", config(session_id, option, value),
                ))
                assert error["error"]["code"] == code

            await first.prompt(session_id, "A queued prompt")
            session = await _row(session_id, admin)
            await _wait_turn(session)
            error = await other_tab.response(await other_tab.send(
                "session/set_config_option", config(session_id, tool_id, True),
            ))
            assert error["error"]["code"] == -32602
            await _worker(session)
            response = await first.request("session/set_config_option", config(session_id, "model", "_agent_default"))
            assert options(response)["model"]["currentValue"] == "_agent_default"
            response = await first.request("session/set_config_option", config(session_id, tool_id, True))
            assert options(response) == initial
            await database_sync_to_async(session.close)(actor=admin)
            error = await first.response(await first.send(
                "session/set_config_option", config(session_id, tool_id, False),
            ))
            assert error["error"]["code"] == -32602
        finally:
            await first.socket.disconnect()
            await other_tab.socket.disconnect()
            await reader.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
def test_prompt_context_reaches_each_turn_and_its_native_model_request(
    chat: Any,
    monkeypatch: pytest.MonkeyPatch,
    version: int,
) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    agent.instructions = "Answer the user's question."
    agent.save(update_fields=["instructions"])
    contexts = [
        {"kind": "list", "type": "agents/agent", "params": {"search": "First view"}},
        {},
        {"kind": "record", "type": "agents/agent", "params": {"search": "Second view"}},
    ]
    origin = {"kind": "list", "type": "agents/agent", "params": {"search": "Session origin"}}
    with system_context(reason="test ACP context principal"):
        principal = agent.principal_subject()
    with actor_context(owner):
        blocks = [render_view_context(None, context) for context in contexts]
    assert all(agent.name not in block for block in blocks if block)
    requests: list[tuple[str | None, ModelRequest]] = []

    async def respond(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str]:
        assert current_actor() == principal
        request = messages[-1]
        assert isinstance(request, ModelRequest)
        requests.append((info.instructions, request))
        yield "Reply"

    monkeypatch.setattr(Agent, "inference_model", lambda _agent, _model: FunctionModel(stream_function=respond))
    monkeypatch.setattr(pydantic_runner, "toolsets_for_session", lambda selected, execution, viewed=None: [])
    drivers.freeze_current_date(datetime(2026, 12, 24, 9, 30, tzinfo=UTC), monkeypatch)
    today = render_current_date()

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        session_id = await peer.new(_meta={"angee": {"context": origin}})
        session = await _row(session_id, owner)
        posted: list[int] = []
        prompts = ["First", "Follow up", "Second view"]
        for text, context in zip(prompts, contexts, strict=True):
            params: dict[str, Any] = {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]}
            if context:
                params["_meta"] = {"angee": {"context": context}}
            if text == "First":
                params["prompt"].append(
                    {"type": "resource_link", "name": "Document", "uri": "https://resource.example/document"}
                )
            posted.append(await peer.send("session/prompt", params))
            if version == 2:
                assert "messageId" in (await peer.response(posted[-1]))["result"]
        await _wait_turn(session, count=3)
        rows = await database_sync_to_async(
            lambda: list(
                AgentTurn.system_queryset().filter(session=session).order_by("index").values("prompt", "context")
            )
        )()
        prompts[0] += "\nDocument: https://resource.example/document"
        assert rows == [
            {"prompt": text, "context": {key: value for key, value in context.items() if key != "params"}}
            for text, context in zip(prompts, contexts, strict=True)
        ]
        for request_id in posted:
            await _worker(session)
            if version == 1:
                assert (await peer.response(request_id))["result"] == {"stopReason": "end_turn"}
        if version == 2:
            await peer.settlements(3)
        else:
            assert not any(update["sessionUpdate"] == "state_update" for update in peer.updates)
        visible_session = await _row(session_id, owner)
        assert visible_session.context == {"kind": "list", "type": "agents/agent"}
        assert visible_session.title == prompts[0]
        assert (await _row(session_id, principal)).context == {"kind": "list", "type": "agents/agent"}
        assert len(requests) == 3
        for index, (instructions, request) in enumerate(requests):
            # Every turn is sent one prefix: the agent's instructions and today's date.
            assert instructions == request.instructions == requests[0][0]
            assert instructions is not None and instructions.startswith(agent.instructions) and today in instructions
            expected = [blocks[index], prompts[index]] if blocks[index] else prompts[index]
            assert [part.content for part in request.parts if isinstance(part, UserPromptPart)] == [expected]

        user_kind = "user_message" if version == 2 else "user_message_chunk"
        for replay in (False, True):
            if replay:
                peer.updates.clear()
                await peer.resume(session_id)
            users = [update for update in peer.updates if update["sessionUpdate"] == user_kind]
            if version == 1 and not replay:
                assert users == []
                continue
            assert len(users) == 3
            assert [update["content"] for update in users] == [
                [{"type": "text", "text": text}] if version == 2 else {"type": "text", "text": text} for text in prompts
            ]
        await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("context", [None, [], "text", 42, False])
def test_invalid_prompt_context_is_rejected_before_insertion(chat: Any, version: int, context: Any) -> None:
    agent, owner, application, tasks = chat
    cookie = _cookie(owner)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        session_id = await peer.new()
        error = await peer.response(
            await peer.send(
                "session/prompt",
                {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "Refused"}],
                    "_meta": {"angee": {"context": context}},
                },
            )
        )
        assert error["error"] == {"code": -32602, "message": "Message context must be an object.", "data": None}
        session = await _row(session_id, owner)
        assert not await database_sync_to_async(lambda: session.turns.with_actor(owner).exists())()
        assert session.title == ""
        assert tasks == []
        assert peer.updates == []
        await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("context", [None, [], "text", 42, False])
def test_invalid_context_is_rejected_before_start(chat: Any, version: int, context: Any) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        error = await peer.response(
            await peer.send(
                "session/new",
                {
                    "cwd": "/",
                    "mcpServers": [],
                    "_meta": {"angee": {"context": context}},
                },
            )
        )
        assert error["error"] == {"code": -32602, "message": "Session context must be an object.", "data": None}
        assert (await peer.request("session/list", {}))["sessions"] == []
        await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
def test_unavailable_agent_is_refused_before_prompt_insertion(chat: Any, version: int) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        session_id = await peer.new()

        def stop_agent() -> None:
            with system_context(reason="test ACP stopped runtime"):
                Agent.objects.filter(pk=agent.pk).update(runtime_status="stopped")

        await database_sync_to_async(stop_agent)()
        error = await peer.response(await peer.prompt(session_id, "Too late"))
        assert error["error"]["code"] == -32602
        session = await _row(session_id, owner)
        assert await database_sync_to_async(lambda: session.turns.count())() == 0
        await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("host", "origin", "accepted"),
    [
        ("localhost:5173", "http://localhost:5173", True),
        ("localhost:5173", "https://trusted.example", True),
        ("localhost:5173", "http://localhost:5174", False),
        ("app.example", "http://sibling.app.example", False),
        ("app.example", None, False),
    ],
)
def test_wildcard_hosts_preserve_acp_origin_trust(
    chat: Any,
    settings: Any,
    host: str,
    origin: str | None,
    accepted: bool,
) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    settings.CSRF_TRUSTED_ORIGINS = ["https://trusted.example"]

    async def scenario() -> None:
        headers = [(b"host", host.encode()), (b"cookie", cookie)]
        if origin is not None:
            headers.append((b"origin", origin.encode()))
        socket = WebsocketCommunicator(application, f"{ACP_PATH}{agent.sqid}/", headers=headers)
        assert (await socket.connect(timeout=5))[0] is accepted
        await socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
def test_resource_links_are_prompt_text(chat: Any, runner: FakeRunner, version: int) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        sid = await peer.new()
        request = await peer.send(
            "session/prompt",
            {
                "sessionId": sid,
                "prompt": [
                    {"type": "text", "text": "Read this"},
                    {"type": "resource_link", "name": "Document", "uri": "https://resource.example/document"},
                ],
            },
        )
        if version == 2:
            await peer.response(request)
            assert peer.updates[0]["sessionUpdate"] == "user_message"
        session = await _row(sid, owner)
        await _wait_turn(session)
        await _worker(session)
        if version == 1:
            assert (await peer.response(request))["result"]["stopReason"] == "end_turn"
        else:
            await peer.state("idle", "end_turn")
        assert runner.prompts == ["Read this\nDocument: https://resource.example/document"]
        await peer.socket.disconnect()

    asyncio.run(scenario())


def test_v2_ordinary_participant_sees_public_tool_activity_and_settled_text(chat: Any, runner: FakeRunner) -> None:
    agent, owner, application, _ = chat
    public_session = AgentSession.objects.start(agent, user=owner, context={})
    participant = get_user_model().objects.create_user(username="public-participant")
    public_session.with_actor(owner).grant_record_access("commenter", participant)
    owner = participant
    cookie = _cookie(participant)
    source_owner = get_user_model().objects.create_user(username="acp-source-owner")
    with system_context(reason="tests.acp.published_source"):
        source = Agent.objects.create(name="Published evidence", owner=source_owner)
    source = source.with_actor(source_owner)
    source.grant_record_access("viewer", owner)
    reference = {"model": "agents.Agent", "id": str(source.sqid), "label": source.name}

    def updates(session: Any, turn: Any, emit: Any) -> None:
        emit(_chunk("Thinking", thought=True))
        emit(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "lookup",
                "title": "Lookup",
                "status": "pending",
                "rawInput": {"record": "Private arguments"},
            }
        )
        drivers.dispatch_tool(emit, "lookup", title="Lookup", raw_input={"record": "Private arguments"})
        emit(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "lookup",
                "status": "completed",
                "rawOutput": {"text": "Private output"},
                "_meta": {PUBLIC_SOURCES_META: {"references": [reference]}},
            }
        )
        emit(_chunk("Answer"))

    runner.during_turn = updates

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, 2)
        await peer.connect()
        sid = str(public_session.sqid)
        await peer.resume(sid)
        response = (await peer.response(await peer.prompt(sid, "Tools")))["result"]
        session = await _row(sid, owner)
        assert not await database_sync_to_async(session.has_access)("read__context")
        turn = await database_sync_to_async(lambda: session.turns.first())()
        assert response["messageId"] == f"{turn.sqid}:user"
        await _worker(session)
        await peer.state("idle", "end_turn")
        assert all(update["sessionUpdate"] != "agent_thought_chunk" for update in peer.updates)
        tools = [u for u in peer.updates if u["sessionUpdate"] == "tool_call_update"]
        assert [u["status"] for u in tools] == ["pending", "in_progress", "completed"]
        assert tools[0]["title"] == "Tool"
        assert all("content" not in update or not update["content"] for update in tools)
        assert all("rawInput" not in item and "rawOutput" not in item for item in tools)
        assert tools[-1]["_meta"] == {PUBLIC_SOURCES_META: {"references": [reference]}}
        assert all(private not in str(peer.updates) for private in ("Found", "Thinking", "Answer"))
        assert peer.updates[-2]["content"]["text"] == "Reply"
        await peer.socket.disconnect()
        replay = Peer(application, agent, cookie, 2)
        await replay.connect()
        await replay.resume(sid)
        assert [u for u in replay.updates if u["sessionUpdate"] != "state_update"] == [
            u for u in peer.updates if u["sessionUpdate"] != "state_update"
        ]
        assert [u for u in replay.updates if u["sessionUpdate"] == "state_update"] == [
            _running(turn),
            {"sessionUpdate": "state_update", "state": "idle", "stopReason": "end_turn"},
        ]
        await database_sync_to_async(source.revoke_record_access)("viewer", owner)
        replay.updates.clear()
        await replay.resume(sid)
        assert PUBLIC_SOURCES_META not in str(replay.updates)
        assert source.name not in str(replay.updates)
        assert replay.updates[-2]["content"]["text"] == "Reply"
        await replay.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("finish_before_response", [False, True])
def test_v2_prompt_echo_and_response_precede_its_running_and_output(
    chat: Any, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch, finish_before_response: bool
) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    post = AgentSession.post

    def accepted(session: Any, *args: Any, **kwargs: Any) -> Any:
        turn = post(session, *args, **kwargs)
        if finish_before_response:
            run_session.run(session.pk)
        return turn

    monkeypatch.setattr(AgentSession, "post", accepted)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, 2)
        await peer.connect()
        sid = await peer.new()
        peer.events.clear()
        request = await peer.prompt(sid, "Hello")
        response = await peer.response(request)
        session = await _row(sid, owner)
        if not finish_before_response:
            await _worker(session)
        await peer.settlements(1)
        assert peer.events[0]["params"]["update"]["sessionUpdate"] == "user_message"
        assert peer.events[1] == response
        assert peer.events[0]["params"]["update"]["messageId"] == response["result"]["messageId"]
        assert [
            event["params"]["update"].get("state", event["params"]["update"]["sessionUpdate"])
            for event in peer.events
            if event.get("method") == "session/update"
        ] == ["user_message", "running", "agent_message_chunk", "idle"]
        assert peer.updates[-1]["stopReason"] == "end_turn"
        await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("fail_first", [False, True])
def test_v2_queued_turns_bracket_on_both_connections_before_next_claim(
    chat: Any, runner: FakeRunner, fail_first: bool
) -> None:
    agent, owner, application, _ = chat
    wire = AcpWire()
    cookie = _cookie(owner)
    if fail_first:
        runner.during_turn = lambda session, turn, emit: None
        runner.error = RuntimeError("Private failure")

    async def scenario() -> None:
        peers = [Peer(application, agent, cookie, 2, wire) for _ in range(2)]
        for peer in peers:
            await peer.connect()
        sid = await peers[0].new()
        await peers[1].resume(sid, replay=False)
        peers[1].updates.clear()
        await peers[0].response(await peers[0].prompt(sid, "One"))
        for peer in peers:
            await peer.state("running")
        await peers[1].response(await peers[1].prompt(sid, "Two"))
        while len([u for u in peers[0].updates if u["sessionUpdate"] == "user_message"]) < 2:
            await peers[0].receive()
        for peer in peers:
            assert [u.get("state", u["sessionUpdate"]) for u in peer.updates] == [
                "user_message",
                "running",
                "user_message",
            ]
        session = await _row(sid, owner)
        queued = await database_sync_to_async(lambda: session.turns.order_by("index").last())()
        await _worker(session)
        for peer in peers:
            while len([u for u in peer.updates if u.get("state") == "running"]) < 2:
                await peer.receive()
            assert peer.updates[-2:] == [
                {
                    "sessionUpdate": "state_update",
                    "state": "idle",
                    "stopReason": TURN_FAILED_STOP_REASON if fail_first else "end_turn",
                },
                _running(queued),
            ]
        assert queued.status == TurnStatus.PENDING
        runner.error = None
        runner.during_turn = None
        await _worker(session)
        for peer in peers:
            await peer.settlements(2)
        assert peers[0].updates == peers[1].updates
        for peer in peers:
            await peer.socket.disconnect()
        replay = Peer(application, agent, cookie, 2, wire)
        await replay.connect()
        await replay.resume(sid)
        assert [u.get("state", u["sessionUpdate"]) for u in replay.updates] == [
            "user_message",
            "running",
            "agent_message" if fail_first else "agent_message_chunk",
            "idle",
            "user_message",
            "running",
            "agent_message_chunk",
            "idle",
        ]
        for kind in ("user_message", "agent_message", "agent_message_chunk"):
            assert [u for u in replay.updates if u["sessionUpdate"] == kind] == [
                u for u in peers[0].updates if u["sessionUpdate"] == kind
            ]
        await replay.socket.disconnect()

    asyncio.run(scenario())
    wire.check("failure" if fail_first else "two-sockets")


def test_v2_resume_mid_second_queued_turn_keeps_its_bracket_open(
    chat: Any, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, owner, application, _ = chat
    wire = AcpWire()
    cookie = _cookie(owner)
    release = threading.Event()
    monkeypatch.setattr("angee.agents.sessions.SESSION_UPDATE_FLUSH_SECONDS", 0)

    def stream(session: Any, turn: Any, emit: Any) -> None:
        emit({"sessionUpdate": "tool_call", "toolCallId": "progress", "status": "pending", "title": "Private tool"})
        assert release.wait(10)
        emit(_chunk(" and end"))

    async def scenario() -> None:
        first = Peer(application, agent, cookie, 2, wire)
        await first.connect()
        sid = await first.new()
        for text in ("One", "Two"):
            await first.response(await first.prompt(sid, text))
        session = await _row(sid, owner)
        await _worker(session)
        runner.during_turn = stream
        worker = _worker(session)
        try:
            while not any(u.get("status") == "pending" for u in first.updates):
                await first.receive()
            await first.socket.disconnect()
            replay = Peer(application, agent, cookie, 2, wire)
            await replay.connect()
            await replay.resume(sid)
            assert [u.get("state", u["sessionUpdate"]) for u in replay.updates] == [
                "user_message", "running", "agent_message_chunk", "idle",
                "user_message", "running", "tool_call_update",
            ]
            release.set()
            await worker
            await replay.settlements(2)
            assert replay.updates[-3]["rawOutput"] == TOOL_NOT_APPLIED
            assert replay.updates[-2]["content"]["text"] == "Reply"
            assert [u.get("state", u["sessionUpdate"]) for u in replay.updates][-2:] == ["agent_message_chunk", "idle"]
            await replay.socket.disconnect()
        finally:
            release.set()
            await worker

    asyncio.run(scenario())
    wire.check("resume-queued")


@pytest.mark.parametrize("full_replay", [False, True])
def test_v2_pending_cancellation_waits_for_its_own_bracket_live_and_on_resume(chat: Any, full_replay: bool) -> None:
    agent, owner, application, _ = chat
    wire = AcpWire()
    cookie = _cookie(owner)

    async def scenario() -> None:
        first = Peer(application, agent, cookie, 2, wire)
        await first.connect()
        sid = await first.new()
        await first.response(await first.prompt(sid, "Active"))
        await first.state("running")
        session = await _row(sid, owner)
        claim = await database_sync_to_async(session.claim_turn)()
        assert claim is not None
        await first.response(await first.prompt(sid, "Cancel queued"))
        queued = await database_sync_to_async(lambda: session.turns.order_by("index").last())()
        await database_sync_to_async(session.cancel_turn)(queued, actor=owner)
        replay = Peer(application, agent, cookie, 2, wire)
        await replay.connect()
        await replay.resume(sid, replay=full_replay)
        assert [u.get("state", u["sessionUpdate"]) for u in replay.updates] == [
            "user_message",
            "running",
            "user_message",
        ]
        # The newest row is canceled, but it has not become foreground yet.
        assert not any("stopReason" in u for u in replay.updates)
        await database_sync_to_async(session.settle_turn)(claim, TurnOutcome(kind="completed", text=""))
        for peer in (first, replay):
            await peer.settlements(2)
            assert [u.get("state", u["sessionUpdate"]) for u in peer.updates] == [
                "user_message",
                "running",
                "user_message",
                "idle",
                "running",
                "idle",
            ]
            assert [u["stopReason"] for u in peer.updates if "stopReason" in u] == ["end_turn", "cancelled"]
            await peer.socket.disconnect()
        history = Peer(application, agent, cookie, 2, wire)
        await history.connect()
        await history.resume(sid)
        assert [u.get("state", u["sessionUpdate"]) for u in history.updates] == [
            "user_message",
            "running",
            "idle",
            "user_message",
            "running",
            "idle",
        ]
        assert history.updates[-1]["stopReason"] == "cancelled"
        await history.socket.disconnect()

    asyncio.run(scenario())
    wire.check("cancel-queued" if full_replay else "cancel-queued-snapshot")


@pytest.mark.parametrize("version", [1, 2])
def test_replay_keeps_all_turns_in_order_across_transcript_batches(chat: Any, version: int) -> None:
    agent, owner, application, _ = chat
    wire = AcpWire() if version == 2 else None
    session = AgentSession.objects.start(agent, user=owner, context={})
    indices = range(1, 102)
    with system_context(reason="fixtures.load"):
        AgentTurn.objects.bulk_create([
            AgentTurn(session=session, index=index, prompt=f"Question {index}", status=TurnStatus.COMPLETED,
                      text=f"Answer {index}")
            for index in reversed(indices)
        ])
    cookie = _cookie(owner)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version, wire)
        await peer.connect()
        await peer.resume(str(session.sqid))
        dialogue = []
        for update in peer.updates:
            if "content" in update:
                content = update["content"]
                dialogue.append(content[0]["text"] if isinstance(content, list) else content["text"])
        assert dialogue == [text for index in indices for text in (f"Question {index}", f"Answer {index}")]
        await peer.socket.disconnect()

    asyncio.run(scenario())
    if wire:
        wire.check("batches")


def test_v2_segments_keep_arrival_order_and_ids_across_flushes_snapshot_and_replay(
    chat: Any, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, owner, application, _ = chat
    wire = AcpWire()
    public_session = AgentSession.objects.start(agent, user=owner, context={})
    participant = get_user_model().objects.create_user(username="public-participant")
    public_session.with_actor(owner).grant_record_access("commenter", participant)
    owner = participant
    cookie = _cookie(participant)
    release = threading.Event()
    monkeypatch.setattr("angee.agents.sessions.SESSION_UPDATE_FLUSH_SECONDS", 0)

    def stream(session: Any, turn: Any, emit: Any) -> None:
        emit(_chunk("Before"))
        emit(_chunk(" more"))
        emit({"sessionUpdate": "tool_call", "toolCallId": "lookup", "title": "Lookup", "status": "pending"})
        drivers.dispatch_tool(emit, "lookup", title="Lookup", raw_input={})
        emit({"sessionUpdate": "tool_call_update", "toolCallId": "lookup", "status": "completed"})
        emit(_chunk("After"))
        emit(_chunk("Thinking", thought=True))
        emit(_chunk("Final"))
        emit(_chunk("Again", thought=True))
        assert release.wait(10)

    runner.during_turn = stream

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, 2, wire)
        await peer.connect()
        sid = str(public_session.sqid)
        await peer.resume(sid)
        assert peer.updates == [{"sessionUpdate": "state_update", "state": "idle"}]
        peer.updates.clear()
        await peer.response(await peer.prompt(sid, "Parts"))
        session = await _row(sid, owner)
        turn = await database_sync_to_async(lambda: session.turns.first())()
        worker = _worker(session)
        try:
            while not any(u.get("status") == "completed" for u in peer.updates):
                await peer.receive()
            assert not any(u["sessionUpdate"] in ("agent_message_chunk", "agent_thought_chunk") for u in peer.updates)
            tools = [u for u in peer.updates if u["sessionUpdate"] == "tool_call_update"]
            assert [u["toolCallId"] for u in tools] == [f"{turn.sqid}:tool:2"] * 3
            snapshot = Peer(application, agent, cookie, 2, wire)
            await snapshot.connect()
            await snapshot.resume(sid, replay=False)
            assert [u.get("state", u["sessionUpdate"]) for u in snapshot.updates] == [
                "user_message", "running", "tool_call_update",
            ]
            assert snapshot.updates[-1]["toolCallId"] == f"{turn.sqid}:tool:2"
            release.set()
            await worker
            await peer.settlements(1)
            await snapshot.settlements(1)
            assert peer.updates[-2]["messageId"] == snapshot.updates[-2]["messageId"] == f"{turn.sqid}:agent:9"
            await snapshot.socket.disconnect()
            replay = Peer(application, agent, cookie, 2, wire)
            await replay.connect()
            await replay.resume(sid)
            assert replay.updates == peer.updates
            replay.updates.clear()
            await replay.resume(sid)
            assert replay.updates == peer.updates
            await replay.socket.disconnect()
            await peer.socket.disconnect()
        finally:
            release.set()
            await worker

    asyncio.run(scenario())
    wire.check("resume")


def test_v2_replays_old_journals_with_settled_text_only(chat: Any) -> None:
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    participant = get_user_model().objects.create_user(username="public-history")
    session.with_actor(owner).grant_record_access("viewer", participant)
    cookie = _cookie(participant)
    session.post("Historical")
    claim = drivers.claim(session)
    turn = claim.turn
    stored = [_chunk("Think", thought=True), _chunk(" more", thought=True), _chunk("Hello"), _chunk("!")]
    assert drivers.append(claim, *stored) is JournalResult.RUNNING
    session.settle_turn(claim, TurnOutcome(kind="completed", text="Hello!"))

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, 2)
        await peer.connect()
        await peer.resume(str(session.sqid))
        assert [u.get("state", u["sessionUpdate"]) for u in peer.updates] == [
            "user_message", "running", "agent_message_chunk", "idle",
        ]
        assert peer.updates[2]["messageId"] == f"{turn.sqid}:agent:4"
        assert peer.updates[2]["content"]["text"] == "Hello!"
        assert peer.updates[-1] == {"sessionUpdate": "state_update", "state": "idle", "stopReason": "end_turn"}
        await peer.socket.disconnect()

    asyncio.run(scenario())
    turn.refresh_from_db()
    assert turn.updates == stored


def test_v1_stop_cancels_own_pending_waiters(chat: Any, runner: FakeRunner) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, 1)
        await peer.connect()
        sid = await peer.new()
        requests = [await peer.prompt(sid, text) for text in ("One", "Two")]
        session = await _row(sid, owner)
        await _wait_turn(session, count=2)
        await peer.cancel(sid)
        for request in requests:
            assert (await peer.response(request))["result"] == {"stopReason": "cancelled"}
        assert await database_sync_to_async(lambda: list(session.turns.values_list("status", flat=True)))() == [
            TurnStatus.CANCELED,
            TurnStatus.CANCELED,
        ]
        await _worker(session)
        assert runner.prompts == []
        await peer.socket.disconnect()

    asyncio.run(scenario())


def test_deleting_session_fails_v1_prompt_waiter(chat: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, 1)
        await peer.connect()
        sid = await peer.new()
        update_waiting = asyncio.Event()
        deleted = asyncio.Event()
        original = SessionAgent._db

        async def defer_stale_change(adapter: Any, operation: Any, *args: Any, **kwargs: Any) -> Any:
            if operation.__name__ == "changed_turn" and not update_waiting.is_set():
                update_waiting.set()
                await deleted.wait()
            return await original(adapter, operation, *args, **kwargs)

        monkeypatch.setattr(SessionAgent, "_db", defer_stale_change)
        request = await peer.prompt(sid, "Pending")
        session = await _row(sid, owner)
        await asyncio.wait_for(update_waiting.wait(), timeout=5)

        def delete_transcript() -> None:
            with system_context(reason="test administrative transcript deletion"):
                AgentSession.system_queryset().get(pk=session.pk).delete()

        await database_sync_to_async(delete_transcript)()
        deleted.set()
        assert (await peer.response(request))["error"]["code"] == -32002
        await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
def test_one_connection_follows_several_sessions(chat: Any, runner: FakeRunner, version: int) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        sessions = [await peer.new(), await peer.new()]
        for index, sid in enumerate(sessions):
            request = await peer.prompt(sid, f"Question {index}")
            if version == 2:
                await peer.response(request)
            session = await _row(sid, owner)
            await _wait_turn(session)
            await _worker(session)
            if version == 1:
                await peer.response(request)
            else:
                while not any(
                    n["sessionId"] == sid and n["update"].get("stopReason") == "end_turn" for n in peer.notifications
                ):
                    await peer.receive()
        assert [
            (n["sessionId"], n["update"]["content"]["text"])
            for n in peer.notifications
            if n["update"]["sessionUpdate"] == "agent_message_chunk"
        ] == [(sid, "Reply") for sid in sessions]
        assert runner.prompts == ["Question 0", "Question 1"]
        await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
def test_session_list_pages_are_bounded_and_scoped(chat: Any, monkeypatch: pytest.MonkeyPatch, version: int) -> None:
    agent, owner, application, _ = chat
    monkeypatch.setattr("angee.agents.acp_server.SESSION_PAGE_SIZE", 2)
    cookie = _cookie(owner)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        ids = [await peer.new() for _ in range(5)]
        session = await _row(ids[2], owner)
        await database_sync_to_async(session.post)("Named conversation", actor=owner)
        pages = []
        cursor = None
        while True:
            page = await peer.request("session/list", {"cursor": cursor} if cursor else {})
            assert len(page["sessions"]) <= 2
            assert all(set(row) == {"sessionId", "cwd", "title", "updatedAt"} for row in page["sessions"])
            pages.extend(page["sessions"])
            cursor = page.get("nextCursor")
            if cursor is None:
                break
        assert [row["sessionId"] for row in pages] == list(reversed(ids))
        assert pages[2]["title"] == "Named conversation"
        assert datetime.fromisoformat(pages[2]["updatedAt"]) == (await _row(ids[2], owner)).updated_at
        error = await peer.response(await peer.send("session/list", {"cursor": "invalid"}))
        assert error["error"]["code"] == -32602
        # The framework signs each cut with the actor, model and effective query.
        first = await peer.request("session/list", {})
        other = await database_sync_to_async(create_platform_admin)("acp-page-other")
        other_cookie = await database_sync_to_async(_cookie)(other)
        second = Peer(application, agent, other_cookie, version)
        await second.connect()
        error = await second.response(await second.send("session/list", {"cursor": first["nextCursor"]}))
        assert error["error"]["code"] == -32602
        await second.socket.disconnect()
        await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("direction", ["receive", "send"])
def test_session_validation_error_requires_reconnect(
    chat: Any, monkeypatch: pytest.MonkeyPatch, direction: str
) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    session = AgentSession.objects.start(agent, user=owner, context={})
    sid = str(session.sqid)
    meta = {"angee": {"idempotencyKey": "once"}}
    validate = AgentACPConsumer.validate_session
    remaining = 1 if direction == "receive" else 2

    async def fail_once(consumer: AgentACPConsumer) -> bool:
        nonlocal remaining
        remaining -= 1
        if remaining == 0:
            raise OperationalError("Session store unavailable")
        return await validate(consumer)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, 2)
        await peer.connect()
        try:
            monkeypatch.setattr(AgentACPConsumer, "validate_session", fail_once)
            await peer.prompt(sid, "Once", meta=meta)
            peer = await peer.reconnect_after_reset()
            assert await database_sync_to_async(session.turns.exists)() == (direction == "send")
            await peer.resume(sid)
            retry = await peer.result(await peer.prompt(sid, "Once", meta=meta))
            running = await peer.state("running")
            assert retry == {"messageId": running["_meta"]["angee"]["turnId"] + ":user"}
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())
    assert session.turns.count() == 1


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("invalidated", ["logout", "inactive"])
def test_requests_revalidate_cookie_and_active_user(chat: Any, version: int, invalidated: str) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        await peer.new()

        def invalidate() -> None:
            with system_context(reason="test ACP authentication expiry"):
                if invalidated == "inactive":
                    get_user_model().objects.filter(pk=owner.pk).update(is_active=False)
                else:
                    import_module(settings.SESSION_ENGINE).SessionStore(
                        session_key=cookie.decode().split("=", 1)[1]
                    ).delete()

        await database_sync_to_async(invalidate)()
        await peer.send("session/new", {"cwd": "/", "mcpServers": []})
        assert await peer.socket.receive_output(timeout=5) == {"type": "websocket.close", "code": 4401}
        assert await database_sync_to_async(lambda: AgentSession.system_queryset().filter(agent=agent).count())() == 1
        await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("via_group", [False, True], ids=["direct", "group"])
def test_idle_permission_changes_refresh_access_without_replaying_unchanged_inspection(
    chat: Any, runner: FakeRunner, version: int, via_group: bool,
) -> None:
    agent, owner, application, _ = chat
    participant = get_user_model().objects.create_user(username="idle-session-participant")
    first = AgentSession.objects.start(agent, user=owner, context={})
    second = AgentSession.objects.start(agent, user=owner, context={})
    group = unrelated_group = None
    member = str(to_subject_ref(participant))
    if via_group:
        with actor_context(create_platform_admin("idle-session-group-admin")):
            group = Group.objects.create(name="Idle session readers")
            group.add_member(member)
            unrelated_group = Group.objects.create(name="Unrelated session group")
    first.grant_record_access("viewer", group if group is not None else participant)
    first.grant_record_access("commenter", participant)
    second.grant_record_access("viewer", participant)
    cookie = _cookie(participant)

    def revoke_contribution(*, rollback: bool = False) -> None:
        with transaction.atomic(), actor_context(owner):
            first.revoke_record_access("commenter", participant)
            if rollback:
                transaction.set_rollback(True)

    def revoke_reading() -> None:
        if group is None:
            first.revoke_record_access("viewer", participant)
        else:
            assert group.remove_member(member)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        await peer.resume(str(first.sqid), replay=False)
        await peer.resume(str(second.sqid), replay=False)
        if unrelated_group is not None:
            previous = len(peer.notifications)
            await database_sync_to_async(unrelated_group.add_member)(member)
            for _ in range(2):
                await peer.receive()
            refreshed = peer.notifications[previous:]
            assert {note["sessionId"] for note in refreshed} == {str(first.sqid), str(second.sqid)}
            assert all(note["update"] == {"sessionUpdate": "session_info_update"} for note in refreshed)
        await database_sync_to_async(revoke_contribution)(rollback=True)
        assert await peer.socket.receive_nothing(timeout=0.15)
        await database_sync_to_async(revoke_contribution)()
        await peer.receive()
        assert peer.notifications[-1] == {
            "sessionId": str(first.sqid),
            "update": {"sessionUpdate": "session_info_update"},
        }
        denied = await peer.response(await peer.prompt(str(first.sqid), "Requires contribution"))
        assert denied["error"]["data"] == {"code": "PERMISSION_DENIED"}
        await database_sync_to_async(revoke_reading)()
        revoked = {
            "sessionId": str(first.sqid),
            "update": {"sessionUpdate": "session_info_update", "_meta": {"angee": {"access": "revoked"}}},
        }
        while revoked not in peer.notifications:
            await peer.receive()
        listing = await peer.request("session/list", {})
        assert [session["sessionId"] for session in listing["sessions"]] == [str(second.sqid)]
        await database_sync_to_async(second.post)("Keep working")
        await _worker(second)
        while not any(note["update"]["sessionUpdate"] == "agent_message_chunk" for note in peer.notifications):
            await peer.receive()
        if version == 2:
            await peer.state("idle", "end_turn")
        assert [
            note["update"]["content"]["text"]
            for note in peer.notifications
            if note["sessionId"] == str(second.sqid) and note["update"]["sessionUpdate"] == "agent_message_chunk"
        ] == ["Reply"]
        await peer.socket.disconnect()

    asyncio.run(scenario())
    assert runner.prompts == ["Keep working"]


@pytest.mark.parametrize("version", [1, 2])
def test_passive_participant_stops_receiving_after_logout(chat: Any, runner: FakeRunner, version: int) -> None:
    agent, owner, application, _ = chat
    participant = get_user_model().objects.create_user(username="passive-session-reader")
    session = AgentSession.objects.start(agent, user=owner, context={})
    session.grant_record_access("viewer", participant)
    owner_cookie, participant_cookie = _cookie(owner), _cookie(participant)
    session_key = participant_cookie.decode().split("=", 1)[1]
    sid = str(session.sqid)

    async def scenario() -> None:
        reader = Peer(application, agent, participant_cookie, version)
        author = Peer(application, agent, owner_cookie, version)
        await reader.connect()
        await author.connect()
        await reader.resume(sid, replay=False)
        await author.resume(sid, replay=False)
        store = import_module(settings.SESSION_ENGINE).SessionStore
        await database_sync_to_async(store(session_key=session_key).delete)()
        request = await author.prompt(sid, "Continue the shared conversation")
        if version == 2:
            await author.response(request)
        await _wait_turn(session)
        await _worker(session)
        assert await reader.socket.receive_output(timeout=5) == {"type": "websocket.close", "code": 4401}
        if version == 2:
            await author.state("idle", "end_turn")
        else:
            assert (await author.response(request))["result"] == {"stopReason": "end_turn"}
        await reader.socket.disconnect()
        await author.socket.disconnect()

    asyncio.run(scenario())
    assert runner.prompts == ["Continue the shared conversation"]


@pytest.mark.parametrize("version", [1, 2])
def test_follower_failure_logs_closes_and_fails_waiters(
    chat: Any, monkeypatch: pytest.MonkeyPatch, caplog: Any, version: int
) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    adapters: list[Any] = []
    init = SessionAgent.__init__

    def remember(adapter: Any, *args: Any, **kwargs: Any) -> None:
        init(adapter, *args, **kwargs)
        adapters.append(adapter)

    monkeypatch.setattr(SessionAgent, "__init__", remember)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        sid = await peer.new()
        request = await peer.prompt(sid, "Pending")
        if version == 2:
            await peer.response(request)
        session = await _row(sid, owner)
        await _wait_turn(session)
        # Fail the next row read at the persistence boundary, after a waiter exists.
        original = SessionAgent._db

        async def broken(adapter: Any, operation: Any, *args: Any, **kwargs: Any) -> Any:
            if operation.__name__ == "changed_turn":
                raise RuntimeError(f"Private {operation.__name__} diagnostics")
            return await original(adapter, operation, *args, **kwargs)

        monkeypatch.setattr(SessionAgent, "_db", broken)
        waiters = list(adapters[0].waiters.values()) if version == 1 else []
        await database_sync_to_async(session.claim_turn)()
        while True:
            event = await peer.socket.receive_output(timeout=5)
            if event["type"] == "websocket.close":
                assert event["code"] == 1011
                break
        for waiter in waiters:
            assert waiter.future.done() and waiter.future.exception().code == -32603
        assert "ACP change follower failed" in caplog.text
        assert "Private changed_turn diagnostics" not in caplog.text
        await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("turn_count", [0, 8, 32])
@pytest.mark.parametrize("connection_count", [1, 3])
def test_follower_query_budget_is_independent_of_history_and_unrelated_turns(
    chat: Any,
    monkeypatch: pytest.MonkeyPatch,
    turn_count: int,
    connection_count: int,
) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    session = AgentSession.objects.start(agent, user=owner, context={})
    other = AgentSession.objects.start(agent, user=owner, context={})
    with system_context(reason="fixtures.load"):
        AgentTurn.objects.bulk_create(
            [
                AgentTurn(
                    session=session,
                    index=index + 1,
                    prompt=f"Old {index}",
                    status=TurnStatus.COMPLETED,
                    updates=[_chunk("Retained")],
                )
                for index in range(turn_count)
            ]
        )
    session.post("Current")
    active = drivers.claim(session)
    other.post("Unrelated")
    unrelated = drivers.claim(other)
    measured: list[tuple[int, int]] = []
    original = SessionAgent._db

    async def count_reads(adapter: Any, operation: Any, *args: Any, **kwargs: Any) -> Any:
        thread_sensitive = kwargs.pop("thread_sensitive")

        def counted() -> Any:
            with CaptureQueriesContext(connection) as queries:
                result = operation(*args, **kwargs)
            measured.append((len(queries), threading.get_ident()))
            return result

        return await original(adapter, counted, thread_sensitive=thread_sensitive)

    async def scenario() -> None:
        peers = [Peer(application, agent, cookie, 2) for _ in range(connection_count)]
        for peer in peers:
            await peer.connect()
            await peer.resume(str(session.sqid), replay=False)
        shared_thread = await database_sync_to_async(threading.get_ident)()
        monkeypatch.setattr(SessionAgent, "_db", count_reads)

        def append() -> None:
            assert drivers.append(unrelated, _chunk("Ignore this")) is JournalResult.RUNNING
            update = {
                "sessionUpdate": "tool_call",
                "toolCallId": "budget",
                "status": "pending",
                "title": "Private tool",
            }
            assert drivers.append(active, update) is JournalResult.RUNNING

        await database_sync_to_async(append)()
        for peer in peers:
            while not any(
                u.get("status") == "pending" for u in peer.updates
            ):
                await peer.receive()
        assert len(measured) == 2 * connection_count
        assert all(count <= 8 and thread != shared_thread for count, thread in measured), measured
        print(
            f"ACP follower SQL: history={turn_count}, connections={connection_count}, "
            f"queries={[count for count, _ in measured]}"
        )
        for peer in peers:
            await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("kind", ["internal", "permission", "actor", "validation", "domain"])
def test_refusals_share_the_graphql_classifier_without_internal_details(
    chat: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: Any,
    version: int,
    kind: str,
) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    errors = {
        "internal": RuntimeError("Private operation diagnostics"),
        "permission": PermissionDenied("Private permission diagnostics"),
        "actor": MissingActorError("Private actor diagnostics"),
        "validation": ValidationError("Authored input refusal."),
        "domain": RecordAccessSubjectRefused(),
    }
    expected = {
        "internal": (-32603, "An unexpected error occurred.", None),
        "permission": (-32000, "Permission denied.", {"code": "PERMISSION_DENIED"}),
        "actor": (-32000, "Authentication required.", {"code": "UNAUTHENTICATED"}),
        "validation": (-32602, "Authored input refusal.", {"code": "VALIDATION"}),
        "domain": (-32000, "RECORD_ACCESS_SUBJECT_REFUSED", {"code": "RECORD_ACCESS_SUBJECT_REFUSED"}),
    }

    def refused(*args: Any, **kwargs: Any) -> None:
        raise errors[kind]

    monkeypatch.setattr(AgentSessionManager, "start", refused)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        response = await peer.response(await peer.send("session/new", {"cwd": "/", "mcpServers": []}))
        code, message, data = expected[kind]
        assert response["error"] == {"code": code, "message": message, "data": data}
        assert "Private" not in json.dumps(response)
        assert await database_sync_to_async(lambda: AgentSession.objects.count())() == 0
        await peer.socket.disconnect()

    asyncio.run(scenario())
    if kind == "internal":
        assert "Unexpected ACP operation error (RuntimeError)" in caplog.text
        assert "Private operation diagnostics" not in caplog.text


@pytest.mark.parametrize("replay", [False, True])
def test_resume_awaiting_approval_is_idle_without_a_stop_reason(chat: Any, replay: bool) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    session = AgentSession.objects.start(agent, user=owner, context={})
    turn = session.post("Suspended")
    drivers.make_parked(drivers.claim(session).turn)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, 2)
        await peer.connect()
        await peer.resume(str(session.sqid), replay=replay)
        assert [u for u in peer.updates if u["sessionUpdate"] == "state_update"] == [
            _running(turn),
            {"sessionUpdate": "state_update", "state": "idle"},
        ]
        await peer.socket.disconnect()

    asyncio.run(scenario())


def test_a_record_nested_past_the_document_bound_is_skipped_as_invalid_json(caplog: pytest.LogCaptureFixture) -> None:
    """A frame's record a level past ``MAX_JSON_DOCUMENT_DEPTH`` is invalid JSON; the record at the bound arrives."""

    def record(depth: int) -> bytes:
        levels = depth - 1
        return b'{"jsonrpc": "2.0", "params": ' + b"[" * levels + b"0" + b"]" * levels + b"}"

    transport = WebsocketTransport(consumer=None)  # type: ignore[arg-type]

    transport.feed(record(MAX_JSON_DOCUMENT_DEPTH + 1) + b"\n" + record(MAX_JSON_DOCUMENT_DEPTH) + b"\n")

    assert transport.messages.get_nowait() == json.loads(record(MAX_JSON_DOCUMENT_DEPTH))
    assert transport.messages.empty()
    assert caplog.text.count("Invalid JSON on an ACP WebSocket.") == 1


@pytest.mark.parametrize("version", [1, 2], ids=["v1", "v2"])
@pytest.mark.parametrize("path", ["timer", "reload", "delete", "reload_deleted", "projection", "journal"])
def test_pending_reconciliation(
    chat: Any, version: int, path: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Recover missed endings. A deleted v2 echo requires a fresh transcript."""
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    if path in ("timer", "projection", "journal"):
        monkeypatch.setattr(acp_server, "ACP_PENDING_RECONCILE_SECONDS", 0.1)
    if path != "delete":
        disconnect_publishers(AgentTurn)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        try:
            sid = await peer.new()
            request = await peer.prompt(sid, "Missed")
            session = await _row(sid, owner)
            await _wait_turn(session)
            if version == 2:
                await peer.response(request)
                await peer.state("running")
            turn = await database_sync_to_async(lambda: session.turns.with_actor(owner).get())()
            deleted = path in ("delete", "reload_deleted", "projection", "journal")

            def remove() -> None:
                with system_context(reason="fixtures.load"):
                    AgentTurn.system_queryset().filter(pk=turn.pk).delete()

            if path in ("projection", "journal"):
                original = SessionAgent._db

                async def project(adapter: Any, operation: Any, *args: Any, **kwargs: Any) -> Any:
                    if operation.__name__ == "acp_projection":
                        monkeypatch.setattr(SessionAgent, "_db", original)
                        await database_sync_to_async(remove)()
                        if path == "journal":
                            # Deletion after authorization surfaces at the journal's get().
                            raise AgentTurn.DoesNotExist
                    return await original(adapter, operation, *args, **kwargs)

                monkeypatch.setattr(SessionAgent, "_db", project)
            elif deleted:
                await database_sync_to_async(remove)()
            else:
                await database_sync_to_async(session.cancel_turn)(turn, actor=owner)
            if version == 2 and deleted:
                if path == "reload_deleted":
                    await peer.send_resume(sid, replay=False)
                peer = await peer.reconnect_after_reset()
                await peer.resume(sid)
                assert peer.updates == [{"sessionUpdate": "state_update", "state": "idle"}]
                return
            if path.startswith("reload"):
                await peer.resume(sid, replay=False)
            if version == 1:
                reply = await peer.response(request)
                if deleted:
                    assert reply["error"]["code"] == -32002
                else:
                    assert reply["result"] == {"stopReason": "cancelled"}
            else:
                idle = await peer.state("idle")
                assert idle["stopReason"] == "cancelled"
            assert not any("revoked" in str(note) for note in peer.notifications)
            await peer.resume(sid, replay=False)
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())
    assert "ACP change follower failed" not in caplog.text


@pytest.mark.parametrize("deleted_on_resume", [False, True], ids=["settled", "deleted_on_resume"])
def test_lost_terminal_event_is_reconciled_before_the_next_bracket(chat: Any, deleted_on_resume: bool) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    disconnect_publishers(AgentTurn)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, 2)
        await peer.connect()
        try:
            sid = await peer.new()
            await peer.response(await peer.prompt(sid, "First"))
            await peer.state("running")
            session = await _row(sid, owner)
            turn = await database_sync_to_async(lambda: session.turns.with_actor(owner).get())()
            if deleted_on_resume:
                second = await database_sync_to_async(session.post)("Second", actor=owner)
                await database_sync_to_async(turn.delete)()
                await peer.send_resume(sid, replay=False)
                peer = await peer.reconnect_after_reset()
                await peer.resume(sid)
                assert [u.get("messageId") or u for u in peer.updates] == [f"{second.sqid}:user", _running(second)]
            else:
                await database_sync_to_async(session.cancel_turn)(turn, actor=owner)
                await peer.response(await peer.prompt(sid, "Second"))
                while sum(u.get("state") == "running" for u in peer.updates) < 2:
                    await peer.receive()
                assert [u["state"] for u in peer.updates if "state" in u] == ["running", "idle", "running"]
                assert (await peer.state("idle"))["stopReason"] == "cancelled"
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("admitted", [True, False])
def test_unknown_marker_and_advice_reach_acp_clients(chat, runner, version, admitted):
    agent, owner, application, _ = chat
    wire = AcpWire() if version == 2 and admitted else None
    cookie = _cookie(owner)

    def invoke(session, turn, emit):
        emit(drivers.tool_call_updates("write", "raw")[0])
        if admitted:
            emit.open_call("raw", title="write", raw_input={})

    runner.during_turn = invoke

    def check(updates):
        last = [item for item in updates if "toolCallId" in item][-1]
        assert last["toolCallId"] != "raw" and last["status"] == "failed"
        assert ((last.get("_meta") or {}).get("angee/outcome") == "unknown") == admitted
        notices = [u for u in updates if TURN_EFFECT_UNKNOWN_NOTE in str(u)]
        assert len(notices) == int(admitted)
        if admitted and version == 1:
            assert notices[0]["content"]["text"] == "\n\n" + TURN_EFFECT_UNKNOWN_NOTE
        if admitted and version == 2:
            assert notices[0]["messageId"].endswith(":notice") and notices[0]["sessionUpdate"] == "agent_message"

    async def scenario():
        peer = Peer(application, agent, cookie, version, wire)
        await peer.connect()
        sid = await peer.new()
        meta = {"angee": {"idempotencyKey": "write", "context": {"kind": "list", "type": "agents/agent"}}}
        request = await peer.prompt(sid, "Do it", meta=meta if wire else None)
        if version == 2:
            await peer.response(request)
        session = await _row(sid, owner)
        await _wait_turn(session)
        await _worker(session)
        if version == 1:
            assert (await peer.response(request))["result"]["stopReason"] == "end_turn"
        else:
            await peer.state("idle", "end_turn")
        check(peer.updates)
        await peer.socket.disconnect()
        replay = Peer(application, agent, cookie, version, wire)
        await replay.connect()
        await replay.resume(sid)
        check(replay.updates)
        await replay.socket.disconnect()

    asyncio.run(scenario())
    if wire:
        wire.check("unknown-result")


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Observe both posts before allowing settlement, even when v1 still owes both replies."""
    turns: asyncio.Queue[Any] = asyncio.Queue()
    original = SessionAgent._db

    async def observe(adapter: Any, operation: Any, *args: Any, **kwargs: Any) -> Any:
        result = await original(adapter, operation, *args, **kwargs)
        if operation.__name__ == "post":
            turns.put_nowait(result)
        return result

    monkeypatch.setattr(SessionAgent, "_db", observe)

    async def next_turn() -> Any:
        return await asyncio.wait_for(turns.get(), timeout=5)

    return next_turn


def test_v2_prompt_with_an_attached_view_and_a_key(chat: Any) -> None:
    agent, owner, application, _ = chat
    peer = Peer(application, agent, _cookie(owner), 2)
    view = {"kind": "list", "type": "agents/agent"}

    async def scenario() -> None:
        await peer.connect()
        try:
            sid = await peer.new()
            for key, context in (("attached", {"context": view}), ("detached", {})):
                meta = {"angee": {"idempotencyKey": key, **context}}
                request = await peer.prompt(sid, "Question", meta=meta)
                result = (await peer.response(request))["result"]
                replay = await peer.prompt(sid, "Question", meta=meta)
                assert (await peer.response(replay))["result"] == result
            session = await _row(sid, owner)
            assert await database_sync_to_async(
                lambda: [turn.context for turn in session.turns.with_actor(owner).order_by("index")]
            )() == [view, {}]
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("stage", ["pending", "running", "finished", "failed"])
def test_keyed_prompt_replay_returns_its_turn(chat: Any, posted: Any, version: int, stage: str) -> None:
    agent, owner, application, _ = chat
    wire = AcpWire() if version == 2 and stage in ("running", "finished") else None
    peer = Peer(application, agent, _cookie(owner), version, wire)
    meta = {"angee": {"idempotencyKey": "retry"}}
    failed = stage == "failed"
    ended = stage in ("finished", "failed")
    outcome = TurnOutcome(kind="failed", error="Refused") if failed else TurnOutcome(kind="completed", text="Reply")

    async def scenario() -> None:
        await peer.connect()
        try:
            sid = await peer.new()
            first = await peer.prompt(sid, "Once", meta=meta)
            turn = await posted()
            result = {"messageId": f"{turn.sqid}:user"}
            if version == 2:
                assert (await peer.response(first))["result"] == result
                await peer.state("running")
            session = await _row(sid, owner)
            claim = await database_sync_to_async(drivers.claim)(session) if stage != "pending" else None
            if ended:
                await database_sync_to_async(session.settle_turn)(claim, outcome)
                if version == 2:
                    await peer.settlements(1)
                else:
                    original = await peer.response(first)
            retry = await peer.prompt(sid, "Once", meta=meta)
            assert (await posted()).pk == turn.pk
            if version == 2:
                if ended:
                    result["_meta"] = {"angee": {"settled": TURN_FAILED_STOP_REASON if failed else "end_turn"}}
                assert (await peer.response(retry))["result"] == result
                assert sum(u["sessionUpdate"] == "user_message" for u in peer.updates) == 1
            if not ended:
                assert not any(u.get("stopReason") for u in peer.updates)
                claim = claim or await database_sync_to_async(drivers.claim)(session)
                await database_sync_to_async(session.settle_turn)(claim, outcome)
                if version == 1:
                    original = await peer.response(first)
                else:
                    await peer.state("idle", "end_turn")
            if version == 1:
                answer = await peer.response(retry)
                if failed:
                    assert answer["error"] == original["error"]
                    assert answer["error"]["data"]["code"] == TURN_FAILURE_CODE
                else:
                    assert answer["result"] == original["result"] == {"stopReason": "end_turn"}
            if not failed:
                assert sum("Reply" in str(update) for update in peer.updates) == 1
            assert await database_sync_to_async(session.turns.count)() == 1
            conflict = await peer.prompt(sid, "Edited", meta=meta)
            error = (await peer.response(conflict))["error"]
            assert error["code"] == -32000 and error["data"]["code"] == "CREATION_KEY_CONFLICT"
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())
    if wire:
        wire.check("retry-settled" if ended else "retry-open")


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("failed", [False, True])
def test_terminal_replay_waits_for_ordered_delivery(chat: Any, posted: Any, version: int, failed: bool) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    meta = {"angee": {"idempotencyKey": "lost-publication"}}

    async def scenario() -> None:
        first = Peer(application, agent, cookie, version)
        await first.connect()
        sid = await first.new()
        await first.prompt(sid, "Act", meta=meta)
        turn = await posted()
        await first.socket.disconnect()
        session = await _row(sid, owner)
        claim = await database_sync_to_async(drivers.claim)(session)
        opened, progress, _ = drivers.tool_call_updates("write", "one")
        await database_sync_to_async(drivers.append)(claim, opened)

        def settle() -> None:
            outcome = (
                TurnOutcome(kind="failed", error="Refused") if failed else TurnOutcome(kind="completed", text="Done")
            )
            with capture_broadcasts():
                session.settle_turn(claim, outcome, journal=JournalBatch(1, (canonical_json(progress),)))

        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        try:
            await peer.resume(sid)
            assert peer.updates[-1]["status"] == "pending"
            peer.events.clear()
            peer.updates.clear()
            await database_sync_to_async(settle)()
            request = await peer.prompt(sid, "Act", meta=meta)
            assert (await posted()).pk == turn.pk
            response = await peer.response(request)
            if version == 1:
                assert peer.events[-1] == response
                if failed:
                    assert response["error"]["data"]["code"] == TURN_FAILURE_CODE
                else:
                    assert response["result"] == {"stopReason": "end_turn"}
                    assert peer.updates[-1]["content"]["text"] == "\n\n" + TURN_EFFECT_UNKNOWN_NOTE
            else:
                assert response["result"] == {"messageId": f"{turn.sqid}:user"}
                assert peer.events == [response]
                await peer.state("idle", TURN_FAILED_STOP_REASON if failed else "end_turn")
                assert peer.updates[-2]["messageId"] == f"{turn.sqid}:{'error' if failed else 'notice'}"
            assert [u["status"] for u in peer.updates if "toolCallId" in u] == ["in_progress", "failed"]
            assert str(peer.events).count(TURN_EFFECT_UNKNOWN_NOTE) == 1
            assert str(peer.events).count("Refused") == int(failed)
            if not failed:
                assert peer.updates[2]["content"]["text"] == "Done"
            delivered = peer.updates.copy()
            await peer.request("session/list", {})
            assert peer.updates == delivered
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
def test_keyed_prompt_after_a_lost_response_on_a_new_socket(chat: Any, posted: Any, version: int) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    meta = {"angee": {"idempotencyKey": "lost"}}

    async def scenario() -> None:
        first = Peer(application, agent, cookie, version)
        await first.connect()
        sid = await first.new()
        await first.prompt(sid, "Once", meta=meta)
        turn = await posted()
        await first.socket.disconnect()
        session = await _row(sid, owner)
        claim = await database_sync_to_async(drivers.claim)(session)
        await database_sync_to_async(session.settle_turn)(claim, TurnOutcome(kind="completed", text="Reply"))
        peer = Peer(application, agent, cookie, version)
        await peer.connect()
        try:
            await peer.resume(sid)
            history = peer.updates.copy()
            assert sum("Once" in str(update) for update in history) == 1
            assert sum("Reply" in str(update) for update in history) == 1
            request = await peer.prompt(sid, "Once", meta=meta)
            assert (await posted()).pk == turn.pk
            result = (await peer.response(request))["result"]
            if version == 1:
                assert result == {"stopReason": "end_turn"}
            else:
                assert result == {"messageId": f"{turn.sqid}:user", "_meta": {"angee": {"settled": "end_turn"}}}
            assert peer.updates == history
            assert await database_sync_to_async(session.turns.count)() == 1
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())


def test_v1_replay_keeps_the_delivery_cursor(chat: Any, posted: Any) -> None:
    agent, owner, application, _ = chat
    peer = Peer(application, agent, _cookie(owner), 1)
    meta = {"angee": {"idempotencyKey": "cursor"}}

    async def scenario() -> None:
        await peer.connect()
        try:
            sid = await peer.new()
            first = await peer.prompt(sid, "Once", meta=meta)
            turn = await posted()
            session = await _row(sid, owner)
            claim = await database_sync_to_async(drivers.claim)(session)
            opened, progress, finished = drivers.tool_call_updates("read", "one")
            await database_sync_to_async(drivers.append)(claim, opened)
            while not any(u.get("status") == "pending" for u in peer.updates):
                await peer.receive()
            retry = await peer.prompt(sid, "Once", meta=meta)
            assert (await posted()).pk == turn.pk
            await database_sync_to_async(drivers.append)(claim, progress, finished)
            await database_sync_to_async(session.settle_turn)(claim, TurnOutcome(kind="completed"))
            for request in (first, retry):
                assert (await peer.response(request))["result"] == {"stopReason": "end_turn"}
            assert [u["status"] for u in peer.updates if "toolCallId" in u] == ["pending", "in_progress", "completed"]
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())


def test_v1_shared_waiter_survives_one_cancelled_request(chat: Any) -> None:
    agent, owner, _, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    turn = session.post("Once")
    sid = str(session.sqid)

    async def scenario() -> None:
        adapter = acp_server.V1SessionAgent(None, owner, agent, None)
        adapter.attachments[sid] = acp_server._Attachment(session, True)
        first, second = [await adapter._accepted(sid, turn) for _ in range(2)]
        tasks = [asyncio.create_task(adapter._acknowledge(turn, entry)) for entry in (first, second)]
        await asyncio.sleep(0)
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        assert first is second and first.count == 1 and not first.future.done()
        assert adapter._waiting(session.pk) == {str(turn.sqid): turn.pk}
        await database_sync_to_async(session.cancel_turn)(turn, actor=owner)
        await adapter._status_changed(sid, turn, None)
        assert (await asyncio.wait_for(tasks[1], timeout=1)).stop_reason == "cancelled"
        assert not adapter.waiters and first.count == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("key", [17, None, "", " ", "k" * 129], ids=["integer", "null", "empty", "blank", "long"])
def test_keyed_prompt_invalid_keys(chat: Any, version: int, key: Any) -> None:
    agent, owner, application, _ = chat
    peer = Peer(application, agent, _cookie(owner), version)

    async def scenario() -> None:
        await peer.connect()
        try:
            sid = await peer.new()
            request = await peer.prompt(sid, "Bad", meta={"angee": {"idempotencyKey": key}})
            assert (await peer.response(request))["error"]["code"] == -32602
            session = await _row(sid, owner)
            assert not await database_sync_to_async(session.turns.exists)()
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())


def test_v2_running_state_names_its_turn(chat: Any, posted: Any) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, 2)
        await peer.connect()
        sid = await peer.new()
        try:
            await peer.response(await peer.prompt(sid, "First"))
            turn = await posted()
            assert await peer.state("running") == _running(turn)
            await peer.response(await peer.prompt(sid, "Queued"))
            assert [u["sessionUpdate"] for u in peer.updates] == ["user_message", "state_update", "user_message"]
            assert "_meta" not in peer.updates[0] and "_meta" not in peer.updates[2]
        finally:
            await peer.socket.disconnect()
        for replay in (False, True):
            resumed = Peer(application, agent, cookie, 2)
            await resumed.connect()
            try:
                await resumed.resume(sid, replay=replay)
                assert [u for u in resumed.updates if "state" in u] == [_running(turn)]
                assert all("_meta" not in u for u in resumed.updates if u["sessionUpdate"] == "user_message")
            finally:
                await resumed.socket.disconnect()

    asyncio.run(scenario())


@pytest.fixture
def stop_handled(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """A notification has no response. Wait for the handler even on an intentional miss."""
    done = asyncio.Event()
    cancel = acp_server.V2SessionAgent.cancel_session

    async def observe(adapter: Any, **kwargs: Any) -> None:
        await cancel(adapter, **kwargs)
        done.set()

    monkeypatch.setattr(acp_server.V2SessionAgent, "cancel_session", observe)
    return done


@pytest.mark.parametrize("target", ["pending", "running", "ended", "unknown", "foreign"])
def test_v2_named_stop(chat: Any, stop_handled: asyncio.Event, target: str) -> None:
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    sid = str(session.sqid)
    previous = session.post("Ended")
    session.cancel_turn(previous)
    current = session.post("Current")
    if target != "pending":
        drivers.claim(session)
    other = AgentSession.objects.start(agent, user=owner, context={}).post("Other session")
    meta = {"ended": _target(previous), "foreign": _target(other), "unknown": {"angee": {"turnId": "unknown"}}}
    peer = Peer(application, agent, _cookie(owner), 2)

    async def scenario() -> None:
        await peer.connect()
        try:
            await peer.resume(sid)
            await peer.cancel(sid, meta=meta.get(target, _target(current)))
            await asyncio.wait_for(stop_handled.wait(), timeout=5)
            assert peer.updates[-1] == _running(current)
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())
    current.refresh_from_db()
    other.refresh_from_db()
    assert other.status == TurnStatus.PENDING
    assert current.status == {"pending": TurnStatus.CANCELED, "running": TurnStatus.STOPPING}.get(
        target,
        TurnStatus.RUNNING,
    )


def test_v2_named_stop_rejects_non_string_targets(chat: Any) -> None:
    agent, owner, _, _ = chat
    adapter = acp_server.V2SessionAgent(None, owner, agent, None)
    with pytest.raises(RequestError) as refused:
        asyncio.run(adapter.cancel_session("unknown", angee={"turnId": None}))
    assert refused.value.code == -32602


def test_v2_unnamed_stop_acts_only_on_the_first_bracket(chat: Any, stop_handled: asyncio.Event) -> None:
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    sid = str(session.sqid)
    session.cancel_turn(session.post("Historical"))
    first = session.post("First live")
    second = session.post("Next")
    peer = Peer(application, agent, _cookie(owner), 2)

    async def scenario() -> None:
        await peer.connect()
        try:
            await peer.resume(sid)
            await peer.cancel(sid)
            await asyncio.wait_for(stop_handled.wait(), timeout=5)
            await database_sync_to_async(first.refresh_from_db)()
            assert first.status == TurnStatus.CANCELED
            while sum(u.get("state") == "running" for u in peer.updates) < 3:
                await peer.receive()
            assert peer.updates[-1] == _running(second)
            await database_sync_to_async(drivers.claim)(session)
            stop_handled.clear()
            await peer.cancel(sid)
            await asyncio.wait_for(stop_handled.wait(), timeout=5)
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())
    second.refresh_from_db()
    assert second.status == TurnStatus.RUNNING


@pytest.mark.parametrize("target", ["named", "first", "none"])
def test_v2_stop_snapshot_precedes_the_database(
    chat: Any,
    stop_handled: asyncio.Event,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    sid = str(session.sqid)
    if target != "none":
        first, second = session.post("First"), session.post("Next")
    else:
        caplog.set_level("INFO", logger=acp_server.__name__)
    peer = Peer(application, agent, _cookie(owner), 2)
    entered, resume = asyncio.Event(), asyncio.Event()
    original = SessionAgent._db

    async def delay_session(adapter: Any, operation: Any, *args: Any, **kwargs: Any) -> Any:
        if operation == adapter._session and not entered.is_set():
            entered.set()
            await resume.wait()
        return await original(adapter, operation, *args, **kwargs)

    async def scenario() -> None:
        await peer.connect()
        try:
            await peer.resume(sid)
            monkeypatch.setattr(SessionAgent, "_db", delay_session)
            if target == "none":
                # A correct miss returns immediately. A late reader enters the DB gate instead.
                await peer.cancel(sid)
                async with asyncio.timeout(5):
                    while not (entered.is_set() or stop_handled.is_set()):
                        await asyncio.sleep(0)
                current = await database_sync_to_async(session.post)("First", actor=owner)
                assert await peer.state("running") == _running(current)
                resume.set()
                await asyncio.wait_for(stop_handled.wait(), timeout=5)
                await database_sync_to_async(current.refresh_from_db)()
                assert current.status == TurnStatus.PENDING
                assert f"ambiguous Stop ignored for session {sid}" in caplog.messages
                return
            await peer.cancel(sid, meta=_target(first) if target == "named" else None)
            await asyncio.wait_for(entered.wait(), timeout=5)
            await database_sync_to_async(session.cancel_turn)(first, actor=owner)
            await database_sync_to_async(drivers.claim)(session)
            while sum(u.get("state") == "running" for u in peer.updates) < 2:
                await peer.receive()
            resume.set()
            await asyncio.wait_for(stop_handled.wait(), timeout=5)
        finally:
            resume.set()
            await peer.socket.disconnect()

    asyncio.run(scenario())
    if target != "none":
        second.refresh_from_db()
        assert second.status == TurnStatus.RUNNING


@pytest.mark.parametrize("version", [1, 2])
def test_direct_retry_delivers_skipped_history_once(chat: Any, version: int) -> None:
    agent, owner, application, _ = chat
    wire = AcpWire() if version == 2 else None
    session = AgentSession.objects.start(agent, user=owner, context={})
    sid = str(session.sqid)
    session.post("Unrelated")
    session.settle_turn(drivers.claim(session), TurnOutcome(kind="completed", text="Old"))
    turn = session.post("Once", idempotency_key="direct")
    session.settle_turn(drivers.claim(session), TurnOutcome(kind="completed", text="Answer"))
    peer = Peer(application, agent, _cookie(owner), version, wire)
    meta = {"angee": {"idempotencyKey": "direct"}}

    async def scenario() -> None:
        await peer.connect()
        try:
            answer = await peer.response(await peer.prompt(sid, "Once", meta=meta))
            if version == 1:
                assert answer["result"] == {"stopReason": "end_turn"}
                assert peer.updates == [_chunk("Answer")]
            else:
                assert answer["result"] == {"messageId": f"{turn.sqid}:user"}
                assert [u["sessionUpdate"] for u in peer.updates] == ["user_message"]
                await peer.settlements(1)
                assert peer.updates[1] == _running(turn)
                assert peer.updates[2]["content"]["text"] == "Answer"
                assert peer.updates[3]["stopReason"] == "end_turn"
            delivered = peer.updates.copy()
            again = await peer.response(await peer.prompt(sid, "Once", meta=meta))
            if version == 2:
                assert again["result"]["_meta"] == {"angee": {"settled": "end_turn"}}
            assert peer.updates == delivered
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())
    if wire:
        wire.check("direct-retry")


@pytest.mark.parametrize("failed", [False, True])
def test_v1_loaded_retry_never_reprojects_history(chat: Any, monkeypatch: pytest.MonkeyPatch, failed: bool) -> None:
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    sid = str(session.sqid)
    session.post("Once", idempotency_key="loaded")
    outcome = (
        TurnOutcome(kind="failed", error="Detailed failure") if failed else TurnOutcome(kind="completed", text="Done")
    )
    session.settle_turn(drivers.claim(session), outcome)
    peer = Peer(application, agent, _cookie(owner), 1)
    operations: list[str] = []
    original = SessionAgent._db

    async def observe(adapter: Any, operation: Any, *args: Any, **kwargs: Any) -> Any:
        operations.append(operation.__name__)
        return await original(adapter, operation, *args, **kwargs)

    async def scenario() -> None:
        await peer.connect()
        try:
            await peer.resume(sid)
            monkeypatch.setattr(SessionAgent, "_db", observe)
            reply = await peer.response(await peer.prompt(sid, "Once", meta={"angee": {"idempotencyKey": "loaded"}}))
            if failed:
                assert reply["error"]["data"]["code"] == TURN_FAILURE_CODE
                assert str(peer.events).count("Detailed failure") == 1
            else:
                assert reply["result"] == {"stopReason": "end_turn"}
            assert "acp_projection" not in operations
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
def test_v1_accept_failure_releases_waiter(chat: Any, error: type[BaseException]) -> None:
    agent, owner, _, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    sid = str(session.sqid)
    turn = session.post("Once")
    session.settle_turn(drivers.claim(session), TurnOutcome(kind="completed", text="Answer"))
    turn.refresh_from_db()

    class BrokenConnection:
        async def session_update(self, **kwargs: Any) -> None:
            raise error()

    async def scenario() -> None:
        adapter = acp_server.V1SessionAgent(BrokenConnection(), owner, agent, None)
        adapter.attachments[sid] = acp_server._Attachment(session, True)
        with pytest.raises(error):
            await adapter._accepted(sid, turn)
        assert not adapter._waiting(session.pk)
        assert not adapter.waiters

    asyncio.run(scenario())


def test_v2_missed_admission_precedes_later_echo_and_output(chat: Any, posted: Any) -> None:
    agent, owner, application, _ = chat
    wire = AcpWire()
    session = AgentSession.objects.start(agent, user=owner, context={})
    sid = str(session.sqid)
    peer = Peer(application, agent, _cookie(owner), 2, wire)
    disconnect_publishers(AgentTurn)

    async def scenario() -> None:
        await peer.connect()
        try:
            await peer.resume(sid)
            peer.updates.clear()
            first = await database_sync_to_async(session.post)("A", actor=owner, idempotency_key="a")
            await peer.response(await peer.prompt(sid, "B"))
            second = await posted()
            await peer.state("running")
            await peer.response(await peer.prompt(sid, "A", meta={"angee": {"idempotencyKey": "a"}}))
            assert (await posted()).pk == first.pk
            for text in ("Answer A", "Answer B"):
                claim = await database_sync_to_async(drivers.claim)(session)
                await database_sync_to_async(session.settle_turn)(claim, TurnOutcome(kind="completed", text=text))
            await peer.response(await peer.prompt(sid, "A", meta={"angee": {"idempotencyKey": "a"}}))
            await peer.settlements(2)
            assert [u["messageId"] for u in peer.updates if u["sessionUpdate"] == "user_message"] == [
                f"{first.sqid}:user",
                f"{second.sqid}:user",
            ]
            assert [
                u if u.get("state") == "running" else u.get("state") or u["content"]["text"]
                for u in peer.updates
                if u["sessionUpdate"] != "user_message"
            ] == [_running(first), "Answer A", "idle", _running(second), "Answer B", "idle"]
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())
    wire.check("missed-before-next")


@pytest.fixture
def held_responses(monkeypatch: pytest.MonkeyPatch) -> asyncio.Queue[asyncio.Event]:
    """Expose each response at the SDK transport, before the peer can receive it."""
    pending: asyncio.Queue[asyncio.Event] = asyncio.Queue()
    send = WebsocketTransport.send

    async def hold(transport: WebsocketTransport, message: dict[str, Any]) -> None:
        if "messageId" in message.get("result", {}):
            release = asyncio.Event()
            pending.put_nowait(release)
            await release.wait()
        await send(transport, message)

    monkeypatch.setattr(WebsocketTransport, "send", hold)
    return pending


def test_v2_overlapping_retries_wait_for_both_sends(
    chat: Any,
    held_responses: asyncio.Queue[asyncio.Event],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    sid = str(session.sqid)
    turn = session.post("Once", idempotency_key="twice")
    peer = Peer(application, agent, _cookie(owner), 2)
    meta = {"angee": {"idempotencyKey": "twice"}}
    observed = asyncio.Event()
    observe = acp_server.V2SessionAgent.observe_stream

    async def after_send(adapter: Any, event: Any) -> None:
        await observe(adapter, event)
        if "messageId" in event.message.get("result", {}):
            observed.set()

    def finish() -> None:
        with capture_broadcasts():
            session.settle_turn(drivers.claim(session), TurnOutcome(kind="completed", text="Answer"))

    async def scenario() -> None:
        await peer.connect()
        try:
            await peer.resume(sid)
            await database_sync_to_async(finish)()
            peer.events.clear()
            monkeypatch.setattr(acp_server.V2SessionAgent, "observe_stream", after_send)
            first = await peer.prompt(sid, "Once", meta=meta)
            release_first = await asyncio.wait_for(held_responses.get(), timeout=5)
            second = await peer.prompt(sid, "Once", meta=meta)
            release_second = await asyncio.wait_for(held_responses.get(), timeout=5)
            release_first.set()
            await asyncio.wait_for(observed.wait(), timeout=5)
            release_second.set()
            for request in (first, second):
                assert (await peer.response(request))["result"] == {"messageId": f"{turn.sqid}:user"}
            await peer.settlements(1)
            assert [event.get("id") for event in peer.events] == [first, second, None, None]
            assert peer.updates[-2]["content"]["text"] == "Answer"
            assert peer.updates[-1]["stopReason"] == "end_turn"
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())


def test_v2_first_live_turn_ends_before_transport(
    chat: Any,
    held_responses: asyncio.Queue[asyncio.Event],
    stop_handled: asyncio.Event,
) -> None:
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    sid = str(session.sqid)
    peer = Peer(application, agent, _cookie(owner), 2)

    async def scenario() -> None:
        await peer.connect()
        try:
            first = await peer.prompt(sid, "Fast")
            release = await asyncio.wait_for(held_responses.get(), timeout=5)
            claim = await database_sync_to_async(drivers.claim)(session)
            await database_sync_to_async(session.settle_turn)(claim, TurnOutcome(kind="completed", text="Answer"))
            release.set()
            await peer.response(first)
            await peer.settlements(1)
            assert _running(claim.turn) in peer.updates
            second = await peer.prompt(sid, "Next")
            (await asyncio.wait_for(held_responses.get(), timeout=5)).set()
            await peer.response(second)
            while sum(u.get("state") == "running" for u in peer.updates) < 2:
                await peer.receive()
            await peer.cancel(sid)
            await asyncio.wait_for(stop_handled.wait(), timeout=5)
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())
    assert session.turns.get(prompt="Next").status == TurnStatus.PENDING


@pytest.mark.parametrize("phase", ["during", "after"])
def test_v2_first_stop_survives_resume(
    chat: Any,
    stop_handled: asyncio.Event,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    sid = str(session.sqid)
    first = session.post("Still open")
    peer = Peer(application, agent, _cookie(owner), 2)
    entered, release = asyncio.Event(), asyncio.Event()
    original = SessionAgent._db

    async def gate(adapter: Any, operation: Any, *args: Any, **kwargs: Any) -> Any:
        if operation != adapter._session and adapter.lock.locked() and not entered.is_set():
            entered.set()
            await release.wait()
        return await original(adapter, operation, *args, **kwargs)

    async def scenario() -> None:
        await peer.connect()
        try:
            await peer.resume(sid)
            assert peer.updates[-1] == _running(first)
            if phase == "during":
                monkeypatch.setattr(SessionAgent, "_db", gate)
                request = await peer.send("session/resume", {"sessionId": sid, "cwd": "/", "mcpServers": []})
                await asyncio.wait_for(entered.wait(), timeout=5)
            else:
                await peer.resume(sid)
            await peer.cancel(sid)
            await asyncio.wait_for(stop_handled.wait(), timeout=5)
            if phase == "during":
                release.set()
                assert "error" not in await peer.response(request)
        finally:
            release.set()
            await peer.socket.disconnect()

    asyncio.run(scenario())
    first.refresh_from_db()
    assert first.status == TurnStatus.CANCELED


def test_invalid_angee_envelope_has_one_error(chat: Any) -> None:
    agent, owner, _, _ = chat
    adapter = acp_server.V2SessionAgent(None, owner, agent, None)
    for method, args in (
        (adapter.new_session, ("/",)),
        (adapter.prompt, ("invalid", [])),
        (adapter.cancel_session, ("invalid",)),
    ):
        with pytest.raises(RequestError) as refused:
            asyncio.run(method(*args, angee=[]))
        assert refused.value.code == -32602
        assert str(refused.value) == "_meta.angee must be an object."


def test_v2_skipped_retry_waits_for_the_open_foreground(chat: Any) -> None:
    agent, owner, application, _ = chat
    wire = AcpWire()
    session = AgentSession.objects.start(agent, user=owner, context={})
    sid = str(session.sqid)
    old = session.post("Old", idempotency_key="old")
    session.settle_turn(drivers.claim(session), TurnOutcome(kind="completed", text="History"))
    live = session.post("Current")
    peer = Peer(application, agent, _cookie(owner), 2, wire)

    async def scenario() -> None:
        await peer.connect()
        try:
            await peer.resume(sid, replay=False)
            assert peer.updates[-1] == _running(live)
            response = await peer.response(await peer.prompt(sid, "Old", meta={"angee": {"idempotencyKey": "old"}}))
            assert response["result"] == {"messageId": f"{old.sqid}:user"}
            claim = await database_sync_to_async(drivers.claim)(session)
            await database_sync_to_async(session.settle_turn)(claim, TurnOutcome(kind="completed", text="Live"))
            await peer.settlements(2)
            assert [
                u.get("state") or u["content"]["text"] for u in peer.updates if u["sessionUpdate"] != "user_message"
            ] == [
                "running",
                "Live",
                "idle",
                "running",
                "History",
                "idle",
            ]
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())
    wire.check("retry-behind-open")


@pytest.mark.parametrize("during_echo", [False, True])
def test_v2_direct_live_retry_gates_progress_on_the_response(
    chat: Any, monkeypatch: pytest.MonkeyPatch, during_echo: bool
) -> None:
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    turn = session.post("Current", idempotency_key="current")
    claim = drivers.claim(session)
    progress = drivers.tool_call_updates("read", "one")[0]
    if during_echo:
        queued = asyncio.Event()
        subscribe = acp_server.subscribe
        send = WebsocketTransport.send

        async def observe(model: Any, **kwargs: Any) -> AsyncIterator[Any]:
            async for payload in subscribe(model, **kwargs):
                if model is AgentTurn:
                    queued.set()
                yield payload

        async def publish(transport: WebsocketTransport, message: dict[str, Any]) -> None:
            await send(transport, message)
            if message.get("params", {}).get("update", {}).get("sessionUpdate") == "user_message":
                await database_sync_to_async(drivers.append)(claim, progress)
                # The follower has the event and is waiting for the attachment lock.
                await asyncio.wait_for(queued.wait(), timeout=5)

        monkeypatch.setattr(acp_server, "subscribe", observe)
        monkeypatch.setattr(WebsocketTransport, "send", publish)
    else:
        drivers.append(claim, progress)
    peer = Peer(application, agent, _cookie(owner), 2)

    async def scenario() -> None:
        await peer.connect()
        try:
            retry = await peer.prompt(str(session.sqid), "Current", meta={"angee": {"idempotencyKey": "current"}})
            assert (await peer.response(retry))["result"] == {"messageId": f"{turn.sqid}:user"}
            assert [u["sessionUpdate"] for u in peer.updates] == ["user_message"]
            assert await peer.state("running") == _running(turn)
            await peer.receive()
            assert peer.updates[-1]["status"] == "pending"
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["response", "answer"])
def test_v2_failed_send_requires_reconnect(chat: Any, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    sid = str(session.sqid)
    turn = session.post("Once", idempotency_key="once")
    session.settle_turn(drivers.claim(session), TurnOutcome(kind="completed", text="Answer"))
    cookie = _cookie(owner)
    meta = {"angee": {"idempotencyKey": "once"}}
    failed = asyncio.Event()
    send = AgentACPConsumer.send

    async def fail_once(consumer: Any, *, text_data: str) -> None:
        message = json.loads(text_data)
        update = message.get("params", {}).get("update", {})
        if not failed.is_set() and (
            (failure == "response" and "messageId" in message.get("result", {}))
            or (failure == "answer" and update.get("sessionUpdate") == "agent_message_chunk")
        ):
            failed.set()
            raise ConnectionError("Ambiguous WebSocket send")
        await send(consumer, text_data=text_data)

    monkeypatch.setattr(AgentACPConsumer, "send", fail_once)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, 2)
        await peer.connect()
        try:
            request = await peer.prompt(sid, "Once", meta=meta)
            await peer.receive()
            assert peer.updates[0]["sessionUpdate"] == "user_message"
            if failure == "answer":
                await peer.response(request)
                assert await peer.state("running") == _running(turn)
            await asyncio.wait_for(failed.wait(), timeout=5)
            # Even a retry already on the wire cannot release output or claim settlement here.
            await peer.prompt(sid, "Once", meta=meta)
            assert await peer.socket.receive_output(timeout=5) == {"type": "websocket.close", "code": 1011}
        finally:
            await peer.socket.disconnect()
        fresh = Peer(application, agent, cookie, 2)
        await fresh.connect()
        try:
            await fresh.resume(sid)
            assert [u.get("state") or u["sessionUpdate"] for u in fresh.updates] == [
                "user_message",
                "running",
                "agent_message_chunk",
                "idle",
            ]
            assert fresh.updates[2]["content"]["text"] == "Answer"
            retry = await fresh.response(await fresh.prompt(sid, "Once", meta=meta))
            assert retry["result"] == {"messageId": f"{turn.sqid}:user", "_meta": {"angee": {"settled": "end_turn"}}}
        finally:
            await fresh.socket.disconnect()

    asyncio.run(scenario())


def test_v2_missed_admission_at_a_reused_index_precedes_the_next_bracket(chat: Any) -> None:
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    sid = str(session.sqid)
    old = session.post("Old")
    session.settle_turn(drivers.claim(session), TurnOutcome(kind="completed", text="Old answer"))
    peer = Peer(application, agent, _cookie(owner), 2)

    def replace() -> Any:
        with capture_broadcasts():
            old.delete()
            session.post("X", actor=owner)
            return drivers.claim(session)

    async def scenario() -> None:
        await peer.connect()
        try:
            await peer.resume(sid)
            assert peer.updates[-1]["stopReason"] == "end_turn"
            peer.updates.clear()
            current = await database_sync_to_async(replace)()
            later = await peer.response(await peer.prompt(sid, "Y"))
            assert await peer.state("running") == _running(current.turn)
            assert [u["messageId"] for u in peer.updates if u["sessionUpdate"] == "user_message"] == [
                f"{current.turn.sqid}:user",
                later["result"]["messageId"],
            ]
            await database_sync_to_async(session.settle_turn)(current, TurnOutcome(kind="completed", text="Answer X"))
            await peer.settlements(1)
            assert peer.updates[-2]["content"]["text"] == "Answer X"
            await peer.receive()
            assert peer.updates[-1]["_meta"]["angee"]["turnId"] + ":user" == later["result"]["messageId"]
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("queued", [False, True], ids=["foreground", "queued"])
def test_v2_deleted_echo_requires_replay_after_index_reuse(chat: Any, queued: bool) -> None:
    agent, owner, application, _ = chat
    wire = AcpWire()
    cookie = _cookie(owner)
    session = AgentSession.objects.start(agent, user=owner, context={})
    sid = str(session.sqid)
    first = session.post("First") if queued else None
    old = session.post("Old")

    def replace() -> Any:
        with capture_broadcasts():
            if first:
                session.settle_turn(drivers.claim(session), TurnOutcome(kind="completed", text="Answer First"))
            session.settle_turn(drivers.claim(session), TurnOutcome(kind="completed", text="Answer Old"))
            old.delete()
            current = session.post("X", actor=owner)
            assert current.index == old.index
            return current

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, 2, wire)
        await peer.connect()
        try:
            await peer.resume(sid)
            assert await peer.state("running") == _running(first or old)
            assert any(u.get("messageId") == f"{old.sqid}:user" for u in peer.updates)
            current = await database_sync_to_async(replace)()
            later = await peer.result(await peer.prompt(sid, "Y"))
            peer = await peer.reconnect_after_reset()
            for text in ("Answer X", "Answer Y"):
                claim = await database_sync_to_async(drivers.claim)(session)
                await database_sync_to_async(session.settle_turn)(claim, TurnOutcome(kind="completed", text=text))
            await peer.resume(sid)
            clean = Peer(application, agent, cookie, 2, wire)
            await clean.connect()
            await clean.resume(sid)
            await clean.socket.disconnect()
            turns = [(f"{current.sqid}:user", "X"), (later["messageId"], "Y")]
            if first:
                turns.insert(0, (f"{first.sqid}:user", "First"))
            assert [u.get("state") or u["sessionUpdate"] for u in peer.updates] == [
                "user_message",
                "running",
                "agent_message_chunk",
                "idle",
            ] * len(turns)
            for i, (message_id, prompt) in enumerate(turns):
                echo, running, answer, idle = peer.updates[4 * i : 4 * i + 4]
                assert echo["messageId"] == message_id == running["_meta"]["angee"]["turnId"] + ":user"
                assert echo["content"][0]["text"] == prompt
                assert answer["content"]["text"] == f"Answer {prompt}"
                assert idle["stopReason"] == "end_turn"
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())
    wire.check("deleted-echo-queued" if queued else "deleted-echo")


def test_v2_retry_responses_survive_revocation_and_reattachment(
    chat: Any, held_responses: asyncio.Queue[asyncio.Event]
) -> None:
    agent, owner, application, _ = chat
    wire = AcpWire()
    participant = get_user_model().objects.create_user(username="retrying-participant")
    session = AgentSession.objects.start(agent, user=owner, context={})
    other = AgentSession.objects.start(agent, user=owner, context={})
    other.grant_record_access("viewer", participant)
    session.grant_record_access("commenter", participant)
    turn = session.post("Once", actor=participant, idempotency_key="once")
    claim = drivers.claim(session)
    sid = str(session.sqid)
    meta = {"angee": {"idempotencyKey": "once"}}
    peer = Peer(application, agent, _cookie(participant), 2, wire)

    def progress() -> None:
        with capture_broadcasts():
            assert drivers.append(claim, drivers.tool_call_updates("read", "one")[0]) is JournalResult.RUNNING

    async def scenario() -> None:
        await peer.connect()
        try:
            await peer.resume(str(other.sqid), replay=False)
            await peer.resume(sid)
            first = await peer.prompt(sid, "Once", meta=meta)
            release_first = await asyncio.wait_for(held_responses.get(), timeout=5)
            await database_sync_to_async(session.revoke_record_access)("commenter", participant)
            while not any(u.get("_meta", {}).get("angee", {}).get("access") == "revoked" for u in peer.updates):
                await peer.receive()
            await database_sync_to_async(session.grant_record_access)("commenter", participant)
            second = await peer.prompt(sid, "Once", meta=meta)
            release_second = await asyncio.wait_for(held_responses.get(), timeout=5)
            await database_sync_to_async(progress)()
            release_first.set()
            expected = {"messageId": f"{turn.sqid}:user"}
            assert await peer.result(first) == expected
            # Another request must still see the newer response blocking delivery.
            await peer.resume(sid, replay=False)
            assert not any(u["sessionUpdate"] == "tool_call_update" for u in peer.updates)
            release_second.set()
            assert await peer.result(second) == expected
            assert not any(u["sessionUpdate"] == "tool_call_update" for u in peer.updates)
            await peer.receive()
            assert peer.updates[-1] == _running(turn)
            await peer.receive()
            assert peer.updates[-1]["sessionUpdate"] == "tool_call_update"
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())
    wire.check("reattach")


def test_v2_unnamed_stop_after_revocation_cannot_target_a_successor(chat: Any, stop_handled: asyncio.Event) -> None:
    agent, owner, application, _ = chat
    participant = get_user_model().objects.create_user(username="returning-participant")
    session = AgentSession.objects.start(agent, user=owner, context={})
    sid = str(session.sqid)
    other = AgentSession.objects.start(agent, user=owner, context={})
    for row in (session, other):
        row.grant_record_access("viewer", participant)
    first = session.post("A")
    peer = Peer(application, agent, _cookie(participant), 2)

    def return_with_write_access() -> Any:
        session.settle_turn(drivers.claim(session), TurnOutcome(kind="completed", text="Done"))
        second = session.post("B", actor=owner)
        with system_context(reason="test restored session write access"):
            grant_role(actor=participant, role="angee/role:admin")
        return second

    async def scenario() -> None:
        await peer.connect()
        try:
            await peer.resume(str(other.sqid), replay=False)
            await peer.resume(sid, replay=False)
            assert peer.updates[-1] == _running(first)
            await database_sync_to_async(session.revoke_record_access)("viewer", participant)
            while not any(u.get("_meta", {}).get("angee", {}).get("access") == "revoked" for u in peer.updates):
                await peer.receive()
            second = await database_sync_to_async(return_with_write_access)()
            await peer.resume(sid, replay=False)
            assert peer.updates[-1] == _running(second)
            await peer.cancel(sid)
            await asyncio.wait_for(stop_handled.wait(), timeout=5)
            await database_sync_to_async(second.refresh_from_db)()
            assert second.status == TurnStatus.PENDING
            stop_handled.clear()
            await peer.cancel(sid, meta=_target(second))
            await asyncio.wait_for(stop_handled.wait(), timeout=5)
            await database_sync_to_async(second.refresh_from_db)()
            assert second.status == TurnStatus.CANCELED
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())


def test_v2_no_replay_resume_keeps_unrelated_history_skipped(
    chat: Any, held_responses: asyncio.Queue[asyncio.Event]
) -> None:
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    sid = str(session.sqid)
    for text in ("A", "B"):
        session.post(text, idempotency_key=text)
        session.settle_turn(drivers.claim(session), TurnOutcome(kind="completed", text=f"Answer {text}"))
    peer = Peer(application, agent, _cookie(owner), 2)

    async def scenario() -> None:
        await peer.connect()
        try:
            await peer.resume(sid, replay=False)
            peer.updates.clear()
            retry = await peer.prompt(sid, "A", meta={"angee": {"idempotencyKey": "A"}})
            release = await asyncio.wait_for(held_responses.get(), timeout=5)
            await peer.resume(sid, replay=False)
            release.set()
            await peer.response(retry)
            await peer.settlements(1)
            await peer.resume(sid, replay=False)
            assert [u.get("state") or u["sessionUpdate"] for u in peer.updates] == [
                "user_message",
                "running",
                "agent_message_chunk",
                "idle",
            ]
            assert peer.updates[2]["content"]["text"] == "Answer A"
            peer.updates.clear()
            await peer.resume(sid)
            assert [u["content"]["text"] for u in peer.updates if u["sessionUpdate"] == "agent_message_chunk"] == [
                "Answer A",
                "Answer B",
            ]
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "error",
    [OperationalError("private diagnostic"), PermissionDenied("private diagnostic"), RequestError.invalid_params()],
    ids=["db", "access", "rpc"],
)
def test_observer_drain_failure_closes_1011(chat, monkeypatch, caplog, error):
    original = SessionAgent._db

    async def fail_classification(adapter, operation, *args, **kwargs):
        # The first pending read after the response belongs to _drain's _classify.
        if operation.__name__ == "read":
            monkeypatch.setattr(SessionAgent, "_db", original)
            raise error
        return await original(adapter, operation, *args, **kwargs)

    monkeypatch.setattr(SessionAgent, "_db", fail_classification)
    _check_delivery_reset(chat, caplog, "observer", error=type(error))


def _fail_update(monkeypatch, error):
    send = WebsocketTransport.send

    async def fail_once(transport, message):
        if message.get("method") == "session/update":
            monkeypatch.setattr(WebsocketTransport, "send", send)
            raise error
        await send(transport, message)

    monkeypatch.setattr(WebsocketTransport, "send", fail_once)


def test_prompt_delivery_failure_after_post_closes_1011(chat, monkeypatch, caplog):
    _fail_update(monkeypatch, OperationalError("private diagnostic"))
    _check_delivery_reset(chat, caplog, "prompt")


@pytest.mark.parametrize("version", [1, 2])
def test_resume_delivery_failure_closes_1011(chat, monkeypatch, caplog, version):
    _fail_update(monkeypatch, OperationalError("private diagnostic"))
    _check_delivery_reset(chat, caplog, "resume", version)


def test_prompt_waiting_for_lock_does_not_post_after_1011(chat, monkeypatch):
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    peer = Peer(application, agent, _cookie(owner), 2)
    send = WebsocketTransport.send
    waiting = asyncio.Event()
    transports = asyncio.Queue()

    async def capture(transport, message):
        transports.put_nowait(transport)
        await send(transport, message)

    monkeypatch.setattr(WebsocketTransport, "send", capture)

    async def scenario():
        await peer.connect()
        try:
            sid = str(session.sqid)
            await peer.resume(sid)
            transport = transports.get_nowait()
            adapter = transport.consumer.adapter
            acquire = adapter.lock.acquire

            async def observe_wait():
                waiting.set()
                return await acquire()

            async with adapter.lock:
                monkeypatch.setattr(adapter.lock, "acquire", observe_wait)
                task = asyncio.create_task(adapter.prompt(sid, [acp_server.v2.TextContentBlock(text="Late")]))
                await asyncio.wait_for(waiting.wait(), timeout=5)
                await transport.close(code=1011)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())
    assert not session.turns.exists()


def test_lost_keyed_response_after_echo_closes_1011(chat, monkeypatch, caplog):
    send = AgentACPConsumer.send

    async def lose_response(consumer, text_data=None, **kwargs):
        if text_data and "messageId" in json.loads(text_data).get("result", {}):
            monkeypatch.setattr(AgentACPConsumer, "send", send)
            raise ConnectionError("lost prompt response")
        await send(consumer, text_data=text_data, **kwargs)

    monkeypatch.setattr(AgentACPConsumer, "send", lose_response)
    _check_delivery_reset(chat, caplog, "response")


def _check_delivery_reset(chat, caplog, failure, version=2, error=OperationalError):
    caplog.set_level("DEBUG", logger=acp_server.__name__)
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    sid = str(session.sqid)
    wire = AcpWire() if version == 2 else None
    cookie = _cookie(owner)
    meta = {"angee": {"idempotencyKey": "recover"}}
    # Only the request and its observer can deliver before the reset.
    disconnect_publishers(AgentTurn)
    if failure == "resume":
        session.post("Once", idempotency_key="recover")

    async def scenario():
        peer = Peer(application, agent, cookie, version, wire)
        await peer.connect()
        if failure == "resume":
            await peer.send_resume(sid)
        else:
            request = await peer.prompt(sid, "Once", meta=meta)
            if failure == "observer":
                await peer.result(request)
            elif failure == "response":
                await peer.receive()
                assert peer.updates[-1]["sessionUpdate"] == "user_message"
                assert request not in peer.responses
        fresh = await peer.reconnect_after_reset()
        claim = await database_sync_to_async(drivers.claim)(session)
        await database_sync_to_async(session.settle_turn)(claim, TurnOutcome(kind="completed", text="Recovered"))
        clean = Peer(application, agent, cookie, version, wire)
        try:
            await fresh.resume(sid)
            if failure in ("prompt", "response"):
                result = await fresh.result(await fresh.prompt(sid, "Once", meta=meta))
                assert result == {"messageId": f"{claim.turn.sqid}:user", "_meta": {"angee": {"settled": "end_turn"}}}
            await clean.connect()
            await clean.resume(sid)
            assert fresh.updates == clean.updates
            assert "Recovered" in str(fresh.updates)
        finally:
            await fresh.socket.disconnect()
            await clean.socket.disconnect()

    asyncio.run(scenario())
    assert session.turns.count() == 1
    warnings = [r.message for r in caplog.records if r.name == acp_server.__name__ and r.levelname == "WARNING"]
    if failure == "response":
        # The transport itself closed before the SDK could release the response.
        assert not warnings
    else:
        assert len(warnings) == 1
        assert "ACP delivery failed; closing 1011" in warnings[0]
        assert sid in warnings[0] and error.__name__ in warnings[0] and "\n" not in warnings[0]
        assert any(r.levelname == "DEBUG" and "acp_server.py" in r.message for r in caplog.records)
    assert "private diagnostic" not in caplog.text
    if wire:
        wire.check(f"{failure}-reset")


@pytest.mark.parametrize(
    ("error", "code", "data"),
    [(PermissionDenied(), -32000, {"code": "PERMISSION_DENIED"}), (RequestError.invalid_params(), -32602, None)],
    ids=["access", "rpc"],
)
def test_permission_denied_keeps_its_handling(chat, monkeypatch, caplog, error, code, data):
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    session.post("History")
    peer = Peer(application, agent, _cookie(owner), 2)
    _fail_update(monkeypatch, error)

    async def scenario():
        await peer.connect()
        try:
            reply = await peer.response(await peer.send_resume(str(session.sqid)))
            assert reply["error"]["code"] == code
            assert reply["error"].get("data") == data
            await peer.resume(str(session.sqid))
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())
    assert "ACP delivery failed" not in caplog.text


@pytest.fixture
def reconcile_tick(monkeypatch):
    """Advance just the ACP timer, returning when the loop reaches its next sleep."""
    advance = asyncio.Event()
    complete = asyncio.Event()
    sleep = asyncio.sleep
    interval = object()

    async def pause(delay, *args, **kwargs):
        if delay is not interval:
            return await sleep(delay, *args, **kwargs)
        if advance.is_set():
            complete.set()
            advance.clear()
        await advance.wait()

    async def tick():
        complete.clear()
        advance.set()
        await asyncio.wait_for(complete.wait(), timeout=5)

    monkeypatch.setattr(acp_server, "ACP_PENDING_RECONCILE_SECONDS", interval)
    monkeypatch.setattr(asyncio, "sleep", pause)
    return tick


def test_idle_viewer_recovers_a_missed_admission_within_one_reconcile(chat, reconcile_tick):
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    wire = AcpWire()
    peer = Peer(application, agent, _cookie(owner), 2, wire)

    def missed():
        with drivers.drop_commit_callbacks():
            session.post("First")
            session.settle_turn(drivers.claim(session), TurnOutcome(kind="completed", text="Earlier"))
            return session.post("Next")

    async def scenario():
        await peer.connect()
        try:
            await peer.resume(str(session.sqid))
            head = await database_sync_to_async(missed)()
            await reconcile_tick()
            await peer.state("running")
            await peer.settlements(1)
            await peer.receive()
            assert peer.updates[-1] == _running(head)
            claim = await database_sync_to_async(drivers.claim)(session)
            await database_sync_to_async(session.settle_turn)(claim, TurnOutcome(kind="completed", text="Later"))
            await peer.settlements(2)
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())
    wire.check("idle-missed")


def test_v1_head_check_only_delivers_the_newest_missed_turn(chat, reconcile_tick):
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    peer = Peer(application, agent, _cookie(owner), 1)

    def missed():
        with drivers.drop_commit_callbacks():
            for prompt in ("Earlier", "Newest"):
                session.post(prompt)
                session.settle_turn(drivers.claim(session), TurnOutcome(kind="completed", text=f"Answer {prompt}"))

    async def scenario():
        await peer.connect()
        try:
            await peer.resume(str(session.sqid))
            await database_sync_to_async(missed)()
            await reconcile_tick()
            await reconcile_tick()
            await peer.receive()
            await peer.receive()
            assert [u["content"]["text"] for u in peer.updates] == ["Newest", "Answer Newest"]
            assert await peer.socket.receive_nothing()
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
def test_head_check_handles_deleted_session(chat, reconcile_tick, version):
    agent, owner, application, _ = chat
    peer = Peer(application, agent, _cookie(owner), version)
    disconnect_publishers(AgentTurn)

    def remove(session):
        with drivers.drop_commit_callbacks(), system_context(reason="test missed transcript deletion"):
            AgentSession.system_queryset().get(pk=session.pk).delete()

    async def scenario():
        await peer.connect()
        try:
            sid = await peer.new()
            request = await peer.prompt(sid, "Pending")
            session = await _row(sid, owner)
            await _wait_turn(session)
            if version == 2:
                await peer.result(request)
                await peer.state("running")
            await database_sync_to_async(remove)(session)
            if version == 1:
                await reconcile_tick()
                assert (await peer.response(request))["error"]["code"] == -32002
            else:
                # A deleted v2 echo ends reconciliation before the next sleep.
                tick = asyncio.create_task(reconcile_tick())
                try:
                    assert await peer.socket.receive_output(timeout=5) == {"type": "websocket.close", "code": 1011}
                finally:
                    tick.cancel()
                    await asyncio.gather(tick, return_exceptions=True)
            assert "revoked" not in str(peer.notifications)
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())


def test_head_check_respects_index_reuse(chat, reconcile_tick):
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    old = session.post("Old")
    session.settle_turn(drivers.claim(session), TurnOutcome(kind="completed", text="Old answer"))
    peer = Peer(application, agent, _cookie(owner), 2)

    def replace():
        with drivers.drop_commit_callbacks():
            old.delete()
            first = session.post("Replacement")
            assert first.index == old.index
            session.post("Next")
            return first

    async def scenario():
        await peer.connect()
        try:
            await peer.resume(str(session.sqid), replay=False)
            first = await database_sync_to_async(replace)()
            await reconcile_tick()
            assert await peer.state("running") == _running(first)
            assert [u["content"][0]["text"] for u in peer.updates if u["sessionUpdate"] == "user_message"] == [
                "Replacement",
                "Next",
            ]
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())


def test_head_check_revokes_an_unreadable_session(chat, reconcile_tick):
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    reader = get_user_model().objects.create_user(username="idle-reader")
    session.grant_record_access("viewer", reader)
    peer = Peer(application, agent, _cookie(reader), 2)

    def revoke():
        with drivers.drop_commit_callbacks():
            session.revoke_record_access("viewer", reader)
            session.post("Private")

    async def scenario():
        await peer.connect()
        try:
            await peer.resume(str(session.sqid))
            await database_sync_to_async(revoke)()
            await reconcile_tick()
            await peer.receive()
            assert peer.updates[-1] == {
                "sessionUpdate": "session_info_update",
                "_meta": {"angee": {"access": "revoked"}},
            }
            assert await peer.socket.receive_output(timeout=5) == {"type": "websocket.close", "code": 4403}
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())


def test_head_check_is_one_read_per_attachment(chat, reconcile_tick, monkeypatch):
    agent, owner, application, _ = chat
    empty, settled = [AgentSession.objects.start(agent, user=owner, context={}) for _ in range(2)]
    settled.post("Known")
    settled.settle_turn(drivers.claim(settled), TurnOutcome(kind="completed", text="Known answer"))
    peer = Peer(application, agent, _cookie(owner), 2)
    queries = []
    original = SessionAgent._db

    async def count_reads(adapter, operation, *args, **kwargs):
        def counted():
            with CaptureQueriesContext(connection) as captured:
                result = operation(*args, **kwargs)
            # Count both session and turn reads. REBAC also reads its revision and actor profile.
            queries.extend(
                sql
                for query in captured
                if AgentTurn._meta.db_table in (sql := query["sql"]) or AgentSession._meta.db_table in sql
            )
            return result

        return await original(adapter, counted, thread_sensitive=kwargs.pop("thread_sensitive", True))

    async def scenario():
        await peer.connect()
        try:
            for session in (empty, settled):
                await peer.resume(str(session.sqid), replay=False)
            monkeypatch.setattr(SessionAgent, "_db", count_reads)
            await reconcile_tick()
            assert len(queries) == 2
            assert all(
                AgentTurn._meta.db_table in sql and '"index" DESC' in sql and "LIMIT 1" in sql for sql in queries
            )
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())
