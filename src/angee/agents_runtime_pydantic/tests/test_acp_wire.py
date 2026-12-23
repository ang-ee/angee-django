"""Socket transcripts shared with the web ACP reducers."""

import asyncio
from typing import Any

import pytest
from acp.exceptions import RequestError
from django.apps import apps
from django.contrib.auth import get_user_model

from angee.agents.acp_server import V1SessionAgent, V2SessionAgent
from angee.agents.models import TurnStatus
from angee.agents.runners import TurnOutcome
from angee.agents.testing import drivers

from .conftest import AcpWire, Peer, _cookie

pytestmark = pytest.mark.django_db(transaction=True)
AgentSession = apps.get_model("agents", "AgentSession")


def test_wire_normalizes_only_the_server_build():
    wire = AcpWire()
    info = {"name": "angee", "version": "9.8.7"}
    assert wire.normalize({"info": info, "version": "1"}) == {
        "info": {"name": "angee", "version": "<version>"},
        "version": "1",
    }


def test_wire_records_unread_frames(chat):
    agent, owner, application, _ = chat
    wire = AcpWire()
    peer = Peer(application, agent, _cookie(owner), 2, wire)

    async def scenario():
        await peer.connect()
        request = await peer.send("session/list", {})
        assert not await peer.socket.receive_nothing(timeout=5)
        await peer.socket.disconnect()
        assert wire.frames[-1]["dir"] == "in"
        assert wire.frames[-1]["message"]["id"] == request

    asyncio.run(scenario())


def test_stop_pending(chat: Any) -> None:
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    turn = session.post("Pending")
    wire = AcpWire()
    peer = Peer(application, agent, _cookie(owner), 2, wire)

    async def scenario() -> None:
        await peer.connect()
        try:
            sid = str(session.sqid)
            await peer.resume(sid)
            await peer.cancel(sid, meta={"angee": {"turnId": str(turn.sqid)}})
            await peer.state("idle", "cancelled")
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())
    wire.check("stop-pending")


def test_reader_and_inspector_replay_the_same_turn(chat: Any) -> None:
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    reader = get_user_model().objects.create_user(username="reader")
    session.grant_record_access("viewer", reader)
    session.post("Lookup")
    claim = drivers.claim(session)
    drivers.append(
        claim,
        drivers.update_chunk("Private thought", thought=True),
        *drivers.tool_call_updates("lookup", "one", output="Private output"),
    )
    session.settle_turn(claim, TurnOutcome(kind="completed", text="Public answer"))
    wire = AcpWire()
    cookies = [_cookie(reader), _cookie(owner)]

    async def scenario() -> None:
        for cookie in cookies:
            peer = Peer(application, agent, cookie, 2, wire)
            await peer.connect()
            try:
                await peer.resume(str(session.sqid))
                assert ("Private" in str(peer.updates)) == (cookie == cookies[1])
            finally:
                await peer.socket.disconnect()

    asyncio.run(scenario())
    wire.check("projections")


@pytest.mark.parametrize(("version", "named"), [(1, False), (2, False), (2, True)], ids=["v1", "v2-first", "v2-named"])
def test_stop_requires_session_write(chat, version, named, monkeypatch):
    agent, owner, application, _ = chat
    session = AgentSession.objects.start(agent, user=owner, context={})
    reader = get_user_model().objects.create_user(username="participant")
    session.grant_record_access("commenter", reader)
    session.post("Working")
    claim = drivers.claim(session)
    peer = Peer(application, agent, _cookie(reader), version)
    adapter = V2SessionAgent if version == 2 else V1SessionAgent
    cancel = adapter.cancel_session
    errors = asyncio.Queue()

    async def observe(agent, *args, **kwargs):
        # session/cancel is a notification. Observe its classified refusal at the RPC boundary.
        try:
            await cancel(agent, *args, **kwargs)
        except RequestError as error:
            errors.put_nowait(error)

    monkeypatch.setattr(adapter, "cancel_session", observe)

    async def scenario():
        await peer.connect()
        try:
            sid = str(session.sqid)
            await peer.resume(sid)
            meta = {"angee": {"turnId": str(claim.turn.sqid)}} if named else None
            await peer.cancel(sid, meta=meta)
            error = await asyncio.wait_for(errors.get(), timeout=5)
            assert error.code == -32000
            assert error.data == {"code": "PERMISSION_DENIED"}
        finally:
            await peer.socket.disconnect()

    asyncio.run(scenario())
    claim.turn.refresh_from_db()
    assert claim.turn.status == TurnStatus.RUNNING
