"""Exercise compiled tools through FastMCP's actual HTTP application in memory."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from django.db import OperationalError, connections
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport

from angee.mcp import server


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
