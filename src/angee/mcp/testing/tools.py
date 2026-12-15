"""Exercise compiled tools through FastMCP's actual HTTP application in memory."""

from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextvars import copy_context
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from django.db import OperationalError, connections
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport

from angee.mcp import server


def allow_worker_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the worker take SQLite's single writer slot before the resolver writes."""
    database = connections["default"]
    if database.vendor == "sqlite":
        monkeypatch.setitem(database.settings_dict["OPTIONS"], "transaction_mode", "DEFERRED")
        monkeypatch.setattr(database, "transaction_mode", "DEFERRED")


def in_worker[T](call: Callable[[], T]) -> T:
    """Join a copy of the resolver's context on a separate Django connection."""

    def work() -> T:
        try:
            return call()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(copy_context().run, work).result(timeout=10)


def lose_commit_acknowledgement(monkeypatch: pytest.MonkeyPatch) -> None:
    """Commit the resolver's transaction but lose its acknowledgement before callbacks."""
    database = connections["default"]
    commit = database.commit

    def lost_ack() -> None:
        monkeypatch.setattr(database, "commit", commit)
        commit()
        raise OperationalError("lost commit acknowledgement")

    monkeypatch.setattr(database, "commit", lost_ack)


@asynccontextmanager
async def mounted_client(registry: FastMCP) -> AsyncIterator[Client[Any]]:
    """Keep the mount's native transport and lifespan, supplying an isolated test registry."""
    with patch.object(server, "mcp_server", return_value=registry):
        app = server.mcp_app.__wrapped__()

    def client(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
        **options: Any,
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), headers=headers, timeout=timeout, auth=auth, **options
        )

    transport = StreamableHttpTransport("http://localhost/", httpx_client_factory=client)
    async with app.router.lifespan_context(app), Client(transport) as mounted:
        yield mounted
