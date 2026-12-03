"""Real SDK, cookie-authenticated Channels sockets and persisted worker turns."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from importlib import import_module
from typing import Any

import pytest
from channels.db import database_sync_to_async
from channels.testing import WebsocketCommunicator
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.test import Client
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

from angee.agents.acp_server import SessionAgent
from angee.agents.backends import InferenceDiagnostic
from angee.agents.consumers import WebsocketTransport
from angee.agents.context import render_view_context
from angee.agents.models import AgentSessionManager, TurnStatus
from angee.agents.protocol import (
    ACP_PATH,
    PUBLIC_SOURCES_META,
    TURN_FAILED_STOP_REASON,
    TURN_FAILURE_CODE,
    TURN_FAILURE_MESSAGE,
)
from angee.agents.runners import TurnOutcome
from angee.agents.tasks import run_session
from angee.agents.testing.drivers import FakeRunner
from angee.agents.testing.drivers import runner as runner  # noqa: F401 - shared provider fixture
from angee.agents.testing.drivers import update_chunk as _chunk
from angee.agents.testing.providers import make_provider as _provider
from angee.agents.testing.schemas import console_schema
from angee.agents_runtime_pydantic import runner as pydantic_runner
from angee.agents_runtime_pydantic.runtime import PydanticAIRuntime
from angee.base.exceptions import RecordAccessSubjectRefused
from angee.base.serialization import MAX_JSON_DOCUMENT_DEPTH
from angee.graphql import asgi
from angee.graphql.publishing import connect_publishers, disconnect_publishers
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_platform_admin

pytestmark = pytest.mark.django_db(transaction=True)

Agent = apps.get_model("agents", "Agent")
AgentSession = apps.get_model("agents", "AgentSession")
AgentTurn = apps.get_model("agents", "AgentTurn")
Group = apps.get_model("iam", "Group")
InferenceModel = apps.get_model("agents", "InferenceModel")
MCPServer = apps.get_model("agents", "MCPServer")
MCPTool = apps.get_model("agents", "MCPTool")


@pytest.fixture
def chat(db: None, capture_tasks: list[Any], monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    owner = get_user_model().objects.create_user(username="acp-owner")
    with system_context(reason="test ACP agent"):
        agent = Agent.objects.create(name="Assistant", owner=owner, runtime_class="pydantic", runtime_status="running")
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["*"])
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "CSRF_TRUSTED_ORIGINS", [])
    connect_publishers(AgentTurn)
    connect_publishers(AgentSession)
    connect_publishers(Group)
    try:
        with actor_context(owner):
            yield agent, owner, asgi.websocket_application(), capture_tasks
    finally:
        disconnect_publishers(AgentTurn)
        disconnect_publishers(AgentSession)
        disconnect_publishers(Group)


def _cookie(user: Any) -> bytes:
    client = Client()
    with system_context(reason="test cookie login"):
        client.force_login(get_user_model().objects.get(pk=user.pk), backend="angee.iam.auth.ModelBackend")
    return f"{settings.SESSION_COOKIE_NAME}={client.cookies[settings.SESSION_COOKIE_NAME].value}".encode()


class Peer:
    """Keep interleaved replies and updates while driving a real communicator."""

    def __init__(self, application: Any, agent: Any, cookie: bytes, version: int) -> None:
        self.socket = WebsocketCommunicator(
            application,
            f"{ACP_PATH}{agent.sqid}/",
            headers=[
                (b"host", b"testserver"),
                (b"origin", b"http://testserver"),
                (b"cookie", cookie),
            ],
        )
        self.version = version
        self.next_id = 0
        self.updates: list[dict[str, Any]] = []
        self.notifications: list[dict[str, Any]] = []
        self.responses: dict[int, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []

    async def connect(self, *, boolean_config: bool = False) -> dict[str, Any]:
        assert await self.socket.connect(timeout=5) == (True, None)
        params = {"protocolVersion": self.version}
        params.update(
            {"info": {"name": "test", "version": "1"}, "capabilities": {}}
            if self.version == 2
            else {
                "clientInfo": {"name": "test", "version": "1"},
                "clientCapabilities": {"session": {"configOptions": {"boolean": {}}}} if boolean_config else {},
            }
        )
        return await self.request("initialize", params)

    async def send(self, method: str, params: dict[str, Any], *, binary: bool = False) -> int:
        self.next_id += 1
        payload = json.dumps({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}) + "\n"
        if binary:
            await self.socket.send_to(bytes_data=payload.encode())
        else:
            await self.socket.send_to(text_data=payload)
        return self.next_id

    async def receive(self) -> None:
        payload = json.loads(await self.socket.receive_from(timeout=5))
        self.events.append(payload)
        if payload.get("method") == "session/update":
            self.updates.append(payload["params"]["update"])
            self.notifications.append(payload["params"])
        else:
            self.responses[payload["id"]] = payload

    async def response(self, request_id: int) -> dict[str, Any]:
        while request_id not in self.responses:
            await self.receive()
        return self.responses.pop(request_id)

    async def request(self, method: str, params: dict[str, Any], *, binary: bool = False) -> dict[str, Any]:
        payload = await self.response(await self.send(method, params, binary=binary))
        assert "error" not in payload, payload
        return payload["result"]

    async def new(self, **kwargs: Any) -> str:
        return (await self.request("session/new", {"cwd": "/ignored", "mcpServers": [], **kwargs}))["sessionId"]

    async def prompt(self, session_id: str, text: str) -> int:
        return await self.send("session/prompt", {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]})

    async def resume(self, session_id: str, *, replay: bool = True) -> dict[str, Any]:
        params: dict[str, Any] = {"sessionId": session_id, "cwd": "/ignored", "mcpServers": []}
        if self.version == 2 and replay:
            params["replayFrom"] = {"type": "start"}
        return await self.request("session/resume" if self.version == 2 else "session/load", params)

    async def state(self, state: str, stop: str | None = None) -> dict[str, Any]:
        def found() -> dict[str, Any] | None:
            return next(
                (
                    u
                    for u in reversed(self.updates)
                    if u.get("state") == state and (stop is None or u.get("stopReason") == stop)
                ),
                None,
            )

        while found() is None:
            await self.receive()
        return found()  # type: ignore[return-value]

    async def cancel(self, session_id: str) -> None:
        await self.socket.send_json_to(
            {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session_id}}
        )

    async def settlements(self, count: int) -> None:
        while len([u for u in self.updates if "stopReason" in u]) < count:
            await self.receive()


async def _row(session_id: str, owner: Any) -> Any:
    return await database_sync_to_async(lambda: AgentSession.objects.with_actor(owner).get(sqid=session_id))()


def _worker(session: Any) -> asyncio.Task[None]:
    return asyncio.create_task(database_sync_to_async(run_session.run, thread_sensitive=False)(session.pk))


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
        assert session.context is None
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
    readable_error = TURN_FAILURE_MESSAGE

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


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("diagnostic", [InferenceDiagnostic.OUTPUT_LIMIT.message, "Historical private error"])
def test_failed_turn_projects_diagnostic_only_with_current_inspect(
    chat: Any, runner: FakeRunner, version: int, diagnostic: str,
) -> None:
    agent, owner, application, _ = chat
    admin = create_platform_admin("acp-error-inspector-admin")
    session = AgentSession.objects.start(agent, user=owner, context={})
    session.with_actor(admin).grant_record_access("inspector", owner)
    cookie = _cookie(owner)
    sid = str(session.sqid)
    runner.during_turn = lambda session, turn, emit: None
    runner.outcome = TurnOutcome(kind="failed", error=diagnostic)

    def failure_messages(peer: Peer) -> list[str]:
        if version == 1:
            return [u["content"]["text"] for u in peer.updates if u["sessionUpdate"] == "agent_message_chunk"]
        return [u["content"][0]["text"] for u in peer.updates if u["sessionUpdate"] == "agent_message"]

    async def scenario() -> None:
        poster = Peer(application, agent, cookie, version)
        observer = Peer(application, agent, cookie, version)
        await poster.connect()
        await poster.resume(sid)
        await observer.connect()
        await observer.resume(sid)
        request_id = await poster.prompt(sid, "Fail")
        if version == 2:
            await poster.response(request_id)
        await _wait_turn(session)
        await _worker(session)
        if version == 1:
            assert (await poster.response(request_id))["error"] == {
                "code": -32603,
                "message": diagnostic,
                "data": {"code": TURN_FAILURE_CODE},
            }
            assert failure_messages(poster) == []
            while not failure_messages(observer):
                await observer.receive()
        else:
            await poster.state("idle", TURN_FAILED_STOP_REASON)
            await observer.state("idle", TURN_FAILED_STOP_REASON)
            assert failure_messages(poster) == [diagnostic]
        assert failure_messages(observer) == [diagnostic]

        observer.updates.clear()
        await observer.resume(sid)
        assert failure_messages(observer) == [diagnostic]
        await database_sync_to_async(session.with_actor(admin).revoke_record_access)("inspector", owner)
        observer.updates.clear()
        await observer.resume(sid)
        assert failure_messages(observer) == [TURN_FAILURE_MESSAGE]
        assert diagnostic not in json.dumps(observer.updates)
        await observer.socket.disconnect()
        await poster.socket.disconnect()

    asyncio.run(scenario())


async def _wait_turn(session: Any, *, count: int = 1) -> None:
    async def inserted() -> None:
        while await database_sync_to_async(lambda: session.turns.with_actor(session.actor()).count())() != count:
            await asyncio.sleep(0.02)

    await asyncio.wait_for(inserted(), timeout=5)


@pytest.mark.parametrize("version", [1, 2])
def test_resume_pending_turn_then_follow_its_start_and_cancel(chat: Any, version: int) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)

    async def scenario() -> None:
        first, second = Peer(application, agent, cookie, version), Peer(application, agent, cookie, version)
        await first.connect()
        session_id = await first.new()
        request_id = await first.prompt(session_id, "Still queued")
        if version == 2:
            await first.response(request_id)
        session = await _row(session_id, owner)
        await _wait_turn(session)
        await second.connect()
        await second.resume(session_id)
        assert any(
            u["sessionUpdate"] == ("user_message" if version == 2 else "user_message_chunk") for u in second.updates
        )
        if version == 2:
            assert second.updates[-1] == {"sessionUpdate": "state_update", "state": "running"}
        await database_sync_to_async(session.claim_turn)()
        if version == 2:
            await first.state("running")
            await second.state("running")
        await second.cancel(session_id)
        if version == 2:
            await first.state("idle", "cancelled")
            await second.state("idle", "cancelled")
        else:
            assert (await first.response(request_id))["result"] == {"stopReason": "cancelled"}
        await first.socket.disconnect()
        await second.socket.disconnect()

    asyncio.run(scenario())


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
                assert second.updates[1] == {"sessionUpdate": "state_update", "state": "running"}
                assert not any(u.get("state") == "idle" for u in second.updates)
            third = Peer(application, agent, cookie, version)
            await third.connect()
            await third.resume(session_id, replay=False)
            if version == 2:
                assert any(
                    u.get("sessionUpdate") == "tool_call_update" and u.get("title") == "Tool"
                    for u in third.updates
                )
            if cancel:
                await third.cancel(session_id)
                if version == 2:
                    await third.state("idle", "cancelled")
                    await second.state("idle", "cancelled")
                else:

                    async def canceled() -> None:
                        while True:
                            turn = await database_sync_to_async(lambda: session.turns.first())()
                            if turn.status == TurnStatus.CANCELED:
                                return
                            await asyncio.sleep(0.02)

                    await asyncio.wait_for(canceled(), timeout=5)
            release.set()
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
            if version == 2:
                assert completed.updates[-1]["stopReason"] == ("cancelled" if cancel else "end_turn")
                assert completed.updates[0]["sessionUpdate"] == "user_message"
                assert completed.updates[1] == {"sessionUpdate": "state_update", "state": "running"}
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
        agent.grant_record_access("caller", other)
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
        assert await peer.socket.connect() == (False, 4403)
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
        turn = await database_sync_to_async(session.claim_turn)()

        def append() -> None:
            with actor_context(agent.principal_subject()):
                turn.append_updates([{
                    "sessionUpdate": "tool_call", "toolCallId": "shared", "status": "pending", "title": "Private tool",
                }])

        await database_sync_to_async(append)()
        for peer in (first, second):
            while not any(
                u.get("status") == "pending" for u in peer.updates
            ):
                await peer.receive()
        assert [u for u in first.updates if u["sessionUpdate"] == "agent_message_chunk"] == [
            u for u in second.updates if u["sessionUpdate"] == "agent_message_chunk"
        ]
        await second.cancel(session_id)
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
    session.grant_record_access("contributor", participant)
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
            session.revoke_record_access("contributor", participant)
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
    with system_context(reason="test ACP selected model"):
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
    with system_context(reason="test conversation settings"):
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
            session.system_grant_record_access("reader", owner)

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
    monkeypatch.setattr(pydantic_runner, "toolsets_for_session", lambda selected: [])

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
        assert visible_session.context is None
        assert visible_session.title == prompts[0]
        assert (await _row(session_id, principal)).context == {"kind": "list", "type": "agents/agent"}
        assert len(requests) == 3
        for index, (instructions, request) in enumerate(requests):
            assert instructions == request.instructions == agent.instructions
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
    cookie = _cookie(owner)
    source_owner = get_user_model().objects.create_user(username="acp-source-owner")
    with system_context(reason="tests.acp.published_source"):
        source = Agent.objects.create(name="Published evidence", owner=source_owner)
    source = source.with_actor(source_owner)
    source.grant_record_access("reader", owner)
    reference = {"model": "agents.Agent", "id": str(source.sqid), "label": source.name}

    def updates(session: Any, turn: Any, emit: Any) -> None:
        emit(_chunk("Thinking", thought=True))
        emit(
            {
                "sessionUpdate": "tool_call",
                "toolCallId": "lookup",
                "title": "Lookup",
                "kind": "read",
                "status": "pending",
                "rawInput": {"record": "Private arguments"},
            }
        )
        emit(
            {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "lookup",
                "status": "completed",
                "content": [{"type": "content", "content": {"type": "text", "text": "Found"}}],
                "rawOutput": {"text": "Private output"},
                "_meta": {PUBLIC_SOURCES_META: {"references": [reference]}},
            }
        )
        emit(_chunk("Answer"))

    runner.during_turn = updates

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, 2)
        await peer.connect()
        sid = await peer.new()
        response = (await peer.response(await peer.prompt(sid, "Tools")))["result"]
        session = await _row(sid, owner)
        assert not await database_sync_to_async(session.has_access)("inspect")
        turn = await database_sync_to_async(lambda: session.turns.first())()
        assert response["messageId"] == f"{turn.sqid}:user"
        await _worker(session)
        await peer.state("idle", "end_turn")
        assert all(update["sessionUpdate"] != "agent_thought_chunk" for update in peer.updates)
        tools = [u for u in peer.updates if u["sessionUpdate"] == "tool_call_update"]
        assert [u["status"] for u in tools] == ["pending", "completed"]
        assert tools[0]["title"] == "Tool"
        assert all("content" not in update or not update["content"] for update in tools)
        assert "rawInput" not in tools[0] and "rawOutput" not in tools[1]
        assert tools[1]["_meta"] == {PUBLIC_SOURCES_META: {"references": [reference]}}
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
            {"sessionUpdate": "state_update", "state": "running"},
            {"sessionUpdate": "state_update", "state": "idle", "stopReason": "end_turn"},
        ]
        await database_sync_to_async(source.revoke_record_access)("reader", owner)
        replay.updates.clear()
        await replay.resume(sid)
        assert PUBLIC_SOURCES_META not in str(replay.updates)
        assert source.name not in str(replay.updates)
        assert replay.updates[-2]["content"]["text"] == "Reply"
        await replay.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
def test_inspector_receives_native_activity_live_and_on_replay(
    chat: Any, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch, version: int,
) -> None:
    agent, owner, application, _ = chat
    inspector = get_user_model().objects.create_user(username="acp-inspector")
    unrelated = get_user_model().objects.create_user(username="acp-private-source-owner")
    with system_context(reason="tests.acp.inspect_activity"):
        source = Agent.objects.create(name="Private link label", owner=unrelated)
        readable = Agent.objects.create(name="Readable link label", owner=inspector)
    session = AgentSession.objects.start(agent, user=owner, context={})
    with system_context(reason="tests.acp.inspect_activity"):
        session.system_grant_record_access("inspector", inspector)
    owner_cookie, inspector_cookie = _cookie(owner), _cookie(inspector)
    source_links = [
        {"model": "agents.Agent", "id": str(record.sqid), "label": record.name}
        for record in (source, readable)
    ]
    sid = str(session.sqid)
    continue_turn = threading.Event()
    monkeypatch.setattr("angee.agents.sessions.SESSION_UPDATE_FLUSH_SECONDS", 0)

    def emit_activity(session: Any, turn: Any, emit: Any) -> None:
        emit(_chunk("I am thinking", thought=True))
        assert continue_turn.wait(timeout=10)
        emit(_chunk(" more", thought=True))
        emit({
            "sessionUpdate": "tool_call", "toolCallId": "lookup", "title": "Lookup",
            "status": "pending", "rawInput": {"key": "private input"},
        })
        emit({
            "sessionUpdate": "tool_call_update", "toolCallId": "lookup", "status": "completed",
            "rawOutput": {"answer": "private output"},
            "_meta": {PUBLIC_SOURCES_META: {"references": source_links}, "unpublished": "private metadata"},
        })
        emit({
            "sessionUpdate": "tool_call", "toolCallId": "legacy-lookup", "title": None,
            "status": "failed",
        })
        emit(_chunk("New insight", thought=True))
        emit(_chunk("Re"))
        emit(_chunk("ply"))

    runner.during_turn = emit_activity

    async def scenario() -> None:
        poster = Peer(application, agent, owner_cookie, version)
        live = Peer(application, agent, inspector_cookie, version)
        snapshot = Peer(application, agent, inspector_cookie, version)
        await poster.connect()
        await live.connect()
        await live.resume(sid)
        request_id = await poster.prompt(sid, "Show activity")
        if version == 2:
            await poster.response(request_id)
        await _wait_turn(session)
        worker = _worker(session)
        try:
            while not any(update["sessionUpdate"] == "agent_thought_chunk" for update in live.updates):
                await live.receive()
            thought = next(update for update in live.updates if update["sessionUpdate"] == "agent_thought_chunk")
            assert thought["content"]["text"] == "I am thinking"
            await snapshot.connect()
            try:
                await snapshot.resume(sid, replay=False)
                snapshot_thought = next(u for u in snapshot.updates if u["sessionUpdate"].startswith("agent_thought"))
                if version == 2:
                    assert snapshot_thought["sessionUpdate"] == "agent_thought"
                    assert snapshot_thought["messageId"] == thought["messageId"]
                    assert snapshot_thought["content"] == [{"type": "text", "text": "I am thinking"}]
                else:
                    assert snapshot_thought == thought
            finally:
                await snapshot.socket.disconnect()
        finally:
            continue_turn.set()
            await worker
        if version == 2:
            await live.state("idle", "end_turn")
        else:
            await poster.response(request_id)
            while not any(u.get("content") == {"type": "text", "text": "Reply"} for u in live.updates):
                await live.receive()

        def activity(peer: Peer) -> list[dict[str, Any]]:
            return [
                update for update in peer.updates if update["sessionUpdate"].startswith(("agent_", "tool_"))
            ]

        delivered = activity(live)
        tools = [update for update in delivered if update["sessionUpdate"].startswith("tool_")]
        assert [update["status"] for update in tools] == ["pending", "completed", "failed"]
        assert tools[2]["title"] == "Tool"
        assert tools[0]["title"] == "Lookup"
        assert tools[0]["rawInput"] == {"key": "private input"}
        assert tools[1]["rawOutput"] == {"answer": "private output"}
        assert tools[1]["_meta"] == {PUBLIC_SOURCES_META: {"references": source_links[1:]}}
        assert source.name not in str(delivered) and "private metadata" not in str(delivered)
        assert [u["content"]["text"] for u in delivered if u["sessionUpdate"] == "agent_message_chunk"] == ["Reply"]
        replay = Peer(application, agent, inspector_cookie, version)
        await replay.connect()
        await replay.resume(sid)
        replayed = activity(replay)
        live_thoughts = [u for u in delivered if u["sessionUpdate"] == "agent_thought_chunk"]
        replayed_thoughts = [u for u in replayed if u["sessionUpdate"] == "agent_thought_chunk"]
        assert [u["content"]["text"] for u in live_thoughts] == ["I am thinking", " more", "New insight"]
        assert [u["content"]["text"] for u in replayed_thoughts] == ["I am thinking more", "New insight"]
        if version == 2:
            first_id, second_id, next_run_id = (u["messageId"] for u in live_thoughts)
            assert first_id == second_id
            assert next_run_id != first_id
            assert [u["messageId"] for u in replayed_thoughts] == [first_id, next_run_id]
        assert [u for u in replayed if u["sessionUpdate"] != "agent_thought_chunk"] == [
            u for u in delivered if u["sessionUpdate"] != "agent_thought_chunk"
        ]
        await replay.socket.disconnect()
        await live.socket.disconnect()
        await poster.socket.disconnect()

    asyncio.run(scenario())


@pytest.mark.parametrize("version", [1, 2])
def test_inspect_loss_notifies_before_later_delivery_and_preserves_read(
    chat: Any, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch, version: int,
) -> None:
    agent, owner, application, _ = chat
    inspector = get_user_model().objects.create_user(username="acp-revoked-inspector")
    admin = create_platform_admin("acp-inspect-revoker")
    session = AgentSession.objects.start(agent, user=owner, context={})
    session.grant_record_access("reader", inspector)
    session.with_actor(admin).grant_record_access("inspector", inspector)
    sid = str(session.sqid)
    owner_cookie, inspector_cookie = _cookie(owner), _cookie(inspector)
    continue_turn = threading.Event()
    monkeypatch.setattr("angee.agents.sessions.SESSION_UPDATE_FLUSH_SECONDS", 0)

    def emit_activity(session: Any, turn: Any, emit: Any) -> None:
        emit(_chunk("Before revocation", thought=True))
        assert continue_turn.wait(timeout=10)
        emit(_chunk("After revocation", thought=True))
        emit(_chunk("Private stream text"))
        emit({
            "sessionUpdate": "tool_call", "toolCallId": "secret", "title": "Private tool",
            "rawInput": {"secret": "hidden"}, "status": "completed",
        })

    runner.during_turn = emit_activity

    async def scenario() -> None:
        poster = Peer(application, agent, owner_cookie, version)
        observer = Peer(application, agent, inspector_cookie, version)
        await poster.connect()
        await observer.connect()
        await observer.resume(sid)
        request_id = await poster.prompt(sid, "Keep viewing")
        if version == 2:
            await poster.response(request_id)
        await _wait_turn(session)
        worker = _worker(session)
        try:
            while not any(update["sessionUpdate"] == "agent_thought_chunk" for update in observer.updates):
                await observer.receive()
            await database_sync_to_async(session.revoke_record_access)("inspector", inspector)
        finally:
            continue_turn.set()
            await worker
        if version == 2:
            await observer.state("idle", "end_turn")
        else:
            await poster.response(request_id)
            while not any(u.get("content") == {"type": "text", "text": "Reply"} for u in observer.updates):
                await observer.receive()
        first_public = next(i for i, u in enumerate(observer.updates) if u.get("title") == "Tool")
        assert {"sessionUpdate": "session_info_update", "_meta": {"angee": {"access": "changed"}}} in (
            observer.updates[:first_public]
        )
        assert all(private not in str(observer.updates) for private in (
            "After revocation", "Private stream text", "Private tool", '"secret"',
        ))
        observer.updates.clear()
        await observer.resume(sid)
        assert "Before revocation" not in str(observer.updates)
        assert any(u.get("title") == "Tool" for u in observer.updates)
        assert any(u.get("content") == {"type": "text", "text": "Reply"} for u in observer.updates)
        await observer.socket.disconnect()
        await poster.socket.disconnect()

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
    cookie = _cookie(owner)
    if fail_first:
        runner.during_turn = lambda session, turn, emit: None
        runner.error = RuntimeError("Private failure")

    async def scenario() -> None:
        peers = [Peer(application, agent, cookie, 2) for _ in range(2)]
        for peer in peers:
            await peer.connect()
        sid = await peers[0].new()
        await peers[1].resume(sid, replay=False)
        peers[1].updates.clear()
        await peers[0].response(await peers[0].prompt(sid, "One"))
        for peer in peers:
            await peer.state("running")
        await peers[0].response(await peers[0].prompt(sid, "Two"))
        while len([u for u in peers[1].updates if u["sessionUpdate"] == "user_message"]) < 2:
            await peers[1].receive()
        for peer in peers:
            assert [u.get("state", u["sessionUpdate"]) for u in peer.updates] == [
                "user_message",
                "running",
                "user_message",
            ]
        session = await _row(sid, owner)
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
                {"sessionUpdate": "state_update", "state": "running"},
            ]
        queued = await database_sync_to_async(lambda: session.turns.order_by("index").last())()
        assert queued.status == TurnStatus.PENDING
        runner.error = None
        runner.during_turn = None
        await _worker(session)
        for peer in peers:
            await peer.settlements(2)
        assert peers[0].updates == peers[1].updates
        for peer in peers:
            await peer.socket.disconnect()
        replay = Peer(application, agent, cookie, 2)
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


def test_v2_resume_mid_second_queued_turn_keeps_its_bracket_open(
    chat: Any, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    release = threading.Event()
    monkeypatch.setattr("angee.agents.sessions.SESSION_UPDATE_FLUSH_SECONDS", 0)

    def stream(session: Any, turn: Any, emit: Any) -> None:
        emit({"sessionUpdate": "tool_call", "toolCallId": "progress", "status": "pending", "title": "Private tool"})
        assert release.wait(10)
        emit(_chunk(" and end"))

    async def scenario() -> None:
        first = Peer(application, agent, cookie, 2)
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
            replay = Peer(application, agent, cookie, 2)
            await replay.connect()
            await replay.resume(sid)
            assert [u.get("state", u["sessionUpdate"]) for u in replay.updates] == [
                "user_message", "running", "agent_message_chunk", "idle",
                "user_message", "running", "tool_call_update",
            ]
            release.set()
            await worker
            await replay.settlements(2)
            assert replay.updates[-2]["content"]["text"] == "Reply"
            assert [u.get("state", u["sessionUpdate"]) for u in replay.updates][-2:] == ["agent_message_chunk", "idle"]
            await replay.socket.disconnect()
        finally:
            release.set()
            await worker

    asyncio.run(scenario())


@pytest.mark.parametrize("full_replay", [False, True])
def test_v2_pending_cancellation_waits_for_its_own_bracket_live_and_on_resume(chat: Any, full_replay: bool) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)

    async def scenario() -> None:
        first = Peer(application, agent, cookie, 2)
        await first.connect()
        sid = await first.new()
        await first.response(await first.prompt(sid, "Active"))
        session = await _row(sid, owner)
        active = await database_sync_to_async(session.claim_turn)()
        await first.response(await first.prompt(sid, "Cancel queued"))
        queued = await database_sync_to_async(lambda: session.turns.order_by("index").last())()
        await database_sync_to_async(session.cancel_turn)(queued, actor=owner)
        replay = Peer(application, agent, cookie, 2)
        await replay.connect()
        await replay.resume(sid, replay=full_replay)
        assert [u.get("state", u["sessionUpdate"]) for u in replay.updates] == [
            "user_message",
            "running",
            "user_message",
        ]
        # The newest row is canceled, but it has not become foreground yet.
        assert not any("stopReason" in u for u in replay.updates)
        await database_sync_to_async(session.settle_turn)(active, TurnOutcome(kind="completed", text=""))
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
        history = Peer(application, agent, cookie, 2)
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


@pytest.mark.parametrize("version", [1, 2])
def test_replay_keeps_all_turns_in_order_across_transcript_batches(chat: Any, version: int) -> None:
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    indices = range(1, 102)
    with system_context(reason="test ACP transcript batches"):
        AgentTurn.objects.bulk_create([
            AgentTurn(session=session, index=index, prompt=f"Question {index}", status=TurnStatus.COMPLETED,
                      text=f"Answer {index}")
            for index in reversed(indices)
        ])
    cookie = _cookie(owner)

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, version)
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


def test_v2_segments_keep_arrival_order_and_ids_across_flushes_snapshot_and_replay(
    chat: Any, runner: FakeRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    release = threading.Event()
    monkeypatch.setattr("angee.agents.sessions.SESSION_UPDATE_FLUSH_SECONDS", 0)

    def stream(session: Any, turn: Any, emit: Any) -> None:
        emit(_chunk("Before"))
        emit(_chunk(" more"))
        emit({"sessionUpdate": "tool_call", "toolCallId": "lookup", "title": "Lookup", "status": "pending"})
        emit({"sessionUpdate": "tool_call_update", "toolCallId": "lookup", "status": "completed"})
        emit(_chunk("After"))
        emit(_chunk("Thinking", thought=True))
        emit(_chunk("Final"))
        emit(_chunk("Again", thought=True))
        assert release.wait(10)

    runner.during_turn = stream

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, 2)
        await peer.connect()
        sid = await peer.new()
        await peer.response(await peer.prompt(sid, "Parts"))
        session = await _row(sid, owner)
        turn = await database_sync_to_async(lambda: session.turns.first())()
        worker = _worker(session)
        try:
            while not any(u.get("status") == "completed" for u in peer.updates):
                await peer.receive()
            assert not any(u["sessionUpdate"] in ("agent_message_chunk", "agent_thought_chunk") for u in peer.updates)
            tools = [u for u in peer.updates if u["sessionUpdate"] == "tool_call_update"]
            assert [u["toolCallId"] for u in tools] == [f"{turn.sqid}:tool:2"] * 2
            snapshot = Peer(application, agent, cookie, 2)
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
            assert peer.updates[-2]["messageId"] == snapshot.updates[-2]["messageId"] == f"{turn.sqid}:agent:8"
            await snapshot.socket.disconnect()
            replay = Peer(application, agent, cookie, 2)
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


def test_v2_replays_old_journals_with_settled_text_only(chat: Any) -> None:
    agent, owner, application, _ = chat
    cookie = _cookie(owner)
    session = AgentSession.objects.start(agent, user=owner, context={})
    session.post("Historical")
    turn = session.claim_turn()
    stored = [_chunk("Think", thought=True), _chunk(" more", thought=True), _chunk("Hello"), _chunk("!")]
    with actor_context(agent.principal_subject()):
        turn.append_updates(stored)
    session.settle_turn(turn, TurnOutcome(kind="completed", text="Hello!"))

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
    first.grant_record_access("reader", group if group is not None else participant)
    first.grant_record_access("contributor", participant)
    second.grant_record_access("reader", participant)
    with system_context(reason="tests.acp.unchanged_inspection"):
        second.system_grant_record_access("inspector", participant)
    cookie = _cookie(participant)

    def revoke_contribution(*, rollback: bool = False) -> None:
        with transaction.atomic(), actor_context(owner):
            first.revoke_record_access("contributor", participant)
            if rollback:
                transaction.set_rollback(True)

    def revoke_reading() -> None:
        if group is None:
            first.revoke_record_access("reader", participant)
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
    session.grant_record_access("reader", participant)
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
        for _, waiter in waiters:
            assert waiter.done() and waiter.exception().code == -32603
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
    with system_context(reason="test transcript query budget"):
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
    active = session.post("Current")
    active = session.claim_turn()
    unrelated = other.post("Unrelated")
    unrelated = other.claim_turn()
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
            with actor_context(agent.principal_subject()):
                unrelated.append_updates([_chunk("Ignore this")])
                active.append_updates([{
                    "sessionUpdate": "tool_call", "toolCallId": "budget", "status": "pending", "title": "Private tool",
                }])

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
    session.post("Suspended")
    turn = session.claim_turn()
    with system_context(reason="test future approval state"):
        turn.mark_awaiting_approval()

    async def scenario() -> None:
        peer = Peer(application, agent, cookie, 2)
        await peer.connect()
        await peer.resume(str(session.sqid), replay=replay)
        assert [u for u in peer.updates if u["sessionUpdate"] == "state_update"] == [
            {"sessionUpdate": "state_update", "state": "running"},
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
