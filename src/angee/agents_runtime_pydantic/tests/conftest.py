"""Real ACP test sockets and the cross-language delivery fixtures."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from channels.testing import WebsocketCommunicator
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client
from rebac import actor_context, system_context

from angee.agents.protocol import ACP_PATH
from angee.graphql import asgi
from angee.graphql.publishing import connect_publishers, disconnect_publishers

Agent = apps.get_model("agents", "Agent")
AgentSession = apps.get_model("agents", "AgentSession")
AgentTurn = apps.get_model("agents", "AgentTurn")
Group = apps.get_model("iam", "Group")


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


class AcpWire:
    """One scenario in client observation order, sharing identities across sockets."""

    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []
        self.ids: dict[str, dict[str, str]] = {"S": {}, "T": {}, "K": {}}
        self.sockets = iter("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
        self.optimistic = 0

    def normalize(self, value: Any, key: str = "") -> Any:
        if isinstance(value, dict):
            if key in {"info", "agentInfo"} and value.get("name") == "angee" and "version" in value:
                value = {**value, "version": "<version>"}
            return {
                k: self.normalize(v, k) for k, v in value.items() if k not in {"timestamp", "createdAt", "updatedAt"}
            }
        if isinstance(value, list):
            return [self.normalize(item) for item in value]
        if not isinstance(value, str):
            return value
        prefix = {"sessionId": "S", "turnId": "T", "idempotencyKey": "K"}.get(key)
        suffix = ""
        if key in {"messageId", "toolCallId"}:
            prefix = "T"
            value, colon, part = value.partition(":")
            suffix = colon + part
        if prefix is None:
            return value
        ids = self.ids[prefix]
        return ids.setdefault(value, f"{prefix}{len(ids) + 1}") + suffix

    def record(self, socket: str, **frame: Any) -> None:
        if frame.get("dir") == "out" and frame["message"]["method"] == "session/prompt":
            self.optimistic += 1
            self.frames.append(
                {
                    "socket": socket,
                    "local": "optimistic",
                    "message": f"O{self.optimistic}",
                    "request": frame["message"]["id"],
                }
            )
        self.frames.append({"socket": socket, **self.normalize(frame)})

    def check(self, scenario: str) -> None:
        directory = Path(__file__).resolve().parents[2] / "agents/web/src/__fixtures__/acp-wire"
        path = directory / f"{scenario}.json"
        recorded = (json.dumps(self.frames, indent=2, sort_keys=True) + "\n").encode()
        if os.environ.get("ANGEE_ACP_WIRE_UPDATE") == "1":
            directory.mkdir(parents=True, exist_ok=True)
            path.write_bytes(recorded)
        assert path.read_bytes() == recorded, f"ACP wire drift in {scenario}. Review before ANGEE_ACP_WIRE_UPDATE=1."


class _WireSocket(WebsocketCommunicator):
    """Record in receive order, including frames still queued when the application exits."""

    wire: AcpWire | None = None
    name: str

    async def receive_output(self, timeout: float = 1) -> Any:
        output = await super().receive_output(timeout)
        if self.wire:
            if output["type"] == "websocket.close":
                self.wire.record(self.name, close=output["code"])
            elif output["type"] == "websocket.send":
                self.wire.record(self.name, dir="in", message=json.loads(output.get("text") or output["bytes"]))
        return output

    async def disconnect(self, code: int = 1000, timeout: float = 1) -> None:
        await super().disconnect(code, timeout)
        while self.wire and not self.output_queue.empty():
            await self.receive_output()


class Peer:
    """Keep interleaved replies and updates while driving a real communicator."""

    def __init__(self, application: Any, agent: Any, cookie: bytes, version: int, wire: AcpWire | None = None) -> None:
        self.connection_args = application, agent, cookie, version, wire
        self.wire = wire
        self.socket = _WireSocket(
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
        if self.wire:
            self.socket.wire = self.wire
            self.socket.name = next(self.wire.sockets)
            self.wire.record(self.socket.name, connect=True)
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

    async def reconnect_after_reset(self) -> Peer:
        assert await self.socket.receive_output(timeout=5) == {"type": "websocket.close", "code": 1011}
        await self.socket.disconnect()
        fresh = Peer(*self.connection_args)
        await fresh.connect()
        return fresh

    async def send(self, method: str, params: dict[str, Any], *, binary: bool = False) -> int:
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params}
        if self.wire:
            self.wire.record(self.socket.name, dir="out", message=message)
        payload = json.dumps(message) + "\n"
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
        elif "method" not in payload:
            self.responses[payload["id"]] = payload

    async def response(self, request_id: int) -> dict[str, Any]:
        while request_id not in self.responses:
            await self.receive()
        return self.responses.pop(request_id)

    async def result(self, request_id: int) -> dict[str, Any]:
        payload = await self.response(request_id)
        assert "error" not in payload, payload
        return payload["result"]

    async def request(self, method: str, params: dict[str, Any], *, binary: bool = False) -> dict[str, Any]:
        return await self.result(await self.send(method, params, binary=binary))

    async def new(self, **kwargs: Any) -> str:
        return (await self.request("session/new", {"cwd": "/ignored", "mcpServers": [], **kwargs}))["sessionId"]

    async def prompt(self, session_id: str, text: str, *, meta: dict[str, Any] | None = None) -> int:
        return await self.send(
            "session/prompt",
            {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": text}],
                **({"_meta": meta} if meta is not None else {}),
            },
        )

    async def send_resume(self, session_id: str, *, replay: bool = True) -> int:
        params: dict[str, Any] = {"sessionId": session_id, "cwd": "/ignored", "mcpServers": []}
        if self.version == 2 and replay:
            params["replayFrom"] = {"type": "start"}
        return await self.send("session/resume" if self.version == 2 else "session/load", params)

    async def resume(self, session_id: str, *, replay: bool = True) -> dict[str, Any]:
        return await self.result(await self.send_resume(session_id, replay=replay))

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

    async def cancel(self, session_id: str, *, meta: dict[str, Any] | None = None) -> None:
        params = {"sessionId": session_id, **({"_meta": meta} if meta is not None else {})}
        message = {"jsonrpc": "2.0", "method": "session/cancel", "params": params}
        if self.wire:
            self.wire.record(self.socket.name, dir="out", message=message)
        await self.socket.send_json_to(message)

    async def settlements(self, count: int) -> None:
        while len([u for u in self.updates if "stopReason" in u]) < count:
            await self.receive()
