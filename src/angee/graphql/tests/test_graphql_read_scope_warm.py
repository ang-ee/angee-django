"""Serving workers warm the console's REBAC read scopes before a signed-in user reads them."""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack, ExitStack
from threading import Thread, current_thread
from typing import Any

import pytest
from django.apps import apps
from django.contrib.sessions.models import Session
from django.db import connections
from django.test.utils import CaptureQueriesContext
from rebac.backends import reset_backend
from rebac.compile import Compiler
from rebac.models import PermissionAuditEvent

from angee.base.testing.queries import statement_startswith
from angee.graphql import asgi
from angee.graphql.access import warm_read_scopes
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_platform_admin, create_user

pytestmark = pytest.mark.django_db

PERSON_READ = ("parties/person", "read")
PEOPLE = "query WarmPeople { people { id } }"


@pytest.fixture
def compiled_whole(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Each permission compiled whole to find its constant arms, from a cold process on.

    ``Compiler.constant_arms`` answers from what the process keeps for the policy
    and actor shape; only when nothing is kept does it compile the permission
    (``Compiler.holds``) to learn whether it holds outright.
    """

    found: list[tuple[str, str]] = []
    asking: list[tuple[str, str]] = []
    constant_arms, holds = Compiler.constant_arms, Compiler.holds

    def finding(compiler: Compiler, key: tuple[str, str]) -> Any:
        asking.append(key)
        try:
            return constant_arms(compiler, key)
        finally:
            asking.pop()

    def compiling(compiler: Compiler, key: tuple[str, str], *args: Any, **kwargs: Any) -> Any:
        if asking and asking[-1] == key:
            found.append(key)
        return holds(compiler, key, *args, **kwargs)

    monkeypatch.setattr(Compiler, "constant_arms", finding)
    monkeypatch.setattr(Compiler, "holds", compiling)
    reset_backend()
    return found


def _console_resources() -> Any:
    return GraphQLSchemas.from_discovery().resources("console")


def _read_people(user: Any) -> list[dict[str, Any]]:
    schema = GraphQLSchemas.from_discovery().build("console")
    return result_data(execute_schema(schema, PEOPLE, user=user))["people"]


def _warm_threads(monkeypatch: pytest.MonkeyPatch) -> tuple[list[Thread], list[str]]:
    """Record the threads the lifespan starts, and each thread that closes its connections."""

    started: list[Thread] = []
    closed: list[str] = []

    class Recorded(Thread):
        def start(self) -> None:
            started.append(self)
            super().start()

    class Closing:
        def close_all(self) -> None:
            closed.append(current_thread().name)
            connections.close_all()

    monkeypatch.setattr(asgi, "Thread", Recorded)
    monkeypatch.setattr(asgi, "connections", Closing())
    return started, closed


def _serve_lifespans() -> None:
    """Enter and leave the contributed lifespans as ``angee.server.asgi`` does."""

    async def serve() -> None:
        async with AsyncExitStack() as stack:
            for factory in asgi.lifespans():
                await stack.enter_async_context(factory())

    asyncio.run(serve())


def test_a_signed_in_read_after_the_warm_compiles_no_permission_whole(compiled_whole: list[tuple[str, str]]) -> None:
    member = create_user("warm-reader")
    admin = create_platform_admin("warm-admin")
    cold = _read_people(member)
    assert PERSON_READ in compiled_whole, "a cold signed-in read compiles the person read whole"

    reset_backend()
    compiled_whole.clear()
    warm_read_scopes(_console_resources())
    assert PERSON_READ in compiled_whole
    compiled_whole.clear()

    # A member and an administrator share the signed-in shape the warm compiled for.
    assert _read_people(member) == cold
    _read_people(admin)
    assert compiled_whole == []


def test_the_warm_writes_nothing(compiled_whole: list[tuple[str, str]]) -> None:
    changesets = apps.get_model("provenance", "Changeset")._base_manager

    def written() -> tuple[int, int, int]:
        return PermissionAuditEvent.objects.count(), Session.objects.count(), changesets.count()

    before = written()
    with ExitStack() as stack:
        captures = [stack.enter_context(CaptureQueriesContext(connection)) for connection in connections.all()]
        warm_read_scopes(_console_resources())
    statements = [query["sql"] for capture in captures for query in capture]

    assert PERSON_READ in compiled_whole
    assert statements, "building the scopes reads the policy and the placeholder's grants"
    assert [sql for sql in statements if not statement_startswith(sql, "SELECT")] == []
    assert written() == before


def test_test_hosts_start_no_warm() -> None:
    assert asgi.lifespans() == []


@pytest.mark.django_db(transaction=True)
def test_a_serving_lifespan_warms_in_a_daemon_thread(
    settings: Any, monkeypatch: pytest.MonkeyPatch, compiled_whole: list[tuple[str, str]],
) -> None:
    settings.ANGEE_GRAPHQL_WARM_READ_SCOPES = True
    started, closed = _warm_threads(monkeypatch)

    _serve_lifespans()
    [warm] = started
    warm.join(timeout=120)

    assert warm.daemon and not warm.is_alive()
    assert closed == [warm.name]
    assert PERSON_READ in compiled_whole
    compiled_whole.clear()
    _read_people(create_user("served-reader"))
    assert compiled_whole == []


@pytest.mark.django_db(transaction=True)
def test_a_failed_warm_is_logged_and_the_worker_starts(
    settings: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    def refuse(resources: Any) -> None:
        raise RuntimeError("policy unavailable")

    settings.ANGEE_GRAPHQL_WARM_READ_SCOPES = True
    started, closed = _warm_threads(monkeypatch)
    monkeypatch.setattr(asgi, "warm_read_scopes", refuse)

    with caplog.at_level(logging.ERROR, logger=asgi.__name__):
        _serve_lifespans()
        [warm] = started
        warm.join(timeout=120)

    assert not warm.is_alive()
    assert closed == [warm.name]
    [record] = caplog.records
    assert "read scopes failed" in record.getMessage() and record.exc_info is not None
