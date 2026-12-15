"""Production entrypoints own their changeset boundaries; this module runs without the test one."""

from __future__ import annotations

import asyncio
import sys
import threading
from contextlib import nullcontext
from typing import Any

import pytest
import strawberry
from asgiref.sync import async_to_sync, iscoroutinefunction, sync_to_async
from channels.db import database_sync_to_async
from django.apps import apps
from django.core.management import ManagementUtility
from django.core.management.base import BaseCommand
from django.db import connections, transaction
from django.http import HttpResponse
from django.test import RequestFactory
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from rebac import actor_context, system_context, to_subject_ref
from rebac.middleware import ActorMiddleware

from angee.graphql.actions import ActionResult
from angee.graphql.schema import AngeeSchema, GraphQLSchemas
from angee.graphql.testing.schemas import schema_addon
from angee.iam.testing import create_user
from angee.jobs.celery import app as celery_app
from angee.mcp import graphql as mcp_graphql
from angee.mcp.graphql import _execute_sync
from angee.mcp.testing.tools import allow_worker_write, in_worker, mounted_client
from angee.provenance.context import (
    ChangesetRequired,
    changeset,
    changeset_model_label,
    current_changeset,
    require_changeset,
)
from angee.provenance.contrib.angee.context import SERVER_COMMANDS
from angee.provenance.middleware import ChangesetMiddleware, ChangesetScopeMiddleware
from angee.provenance.tasks import Task
from angee.server import management as manage
from tests.core_persistence import OwnedRow

pytestmark = [pytest.mark.entrypoint_boundaries, pytest.mark.django_db(transaction=True)]


@pytest.fixture(autouse=True)
def management_changeset_context(settings):
    """Select the optional provenance policy for these attribution contracts."""

    settings.ANGEE_SERVER_COMMAND_CONTEXT = ("angee.provenance.contrib.angee.context.management_context",)


def write(title: str = "captured") -> Any:
    """Capture one history row as a system write under whatever actor is ambient."""

    with system_context(reason="boundary-test"):
        return OwnedRow.objects.create(title=title)


def changesets() -> list[Any]:
    """The changesets the test recorded; the host baseline's resource loads are not under test."""

    changeset_model = apps.get_model(changeset_model_label())
    return list(changeset_model._base_manager.exclude(change_reason="resources.load").order_by("pk"))


def changeset_of(row: Any) -> Any:
    return row.history.get(history_type="+").changeset


def test_require_changeset_refuses_missing_storage_and_returns_the_open_owner(settings) -> None:
    with pytest.raises(ChangesetRequired):
        require_changeset()
    with changeset(), system_context(reason="required changeset"):
        assert require_changeset() is current_changeset()
    settings.ANGEE_CHANGESET_MODEL = ""
    with changeset(), pytest.raises(ChangesetRequired):
        require_changeset()


def _native_command(monkeypatch, operation):
    """Use Django's winning command and parser with the native context dispatcher."""

    class Command(BaseCommand):
        requires_system_checks = []

        def add_arguments(self, parser):
            parser.add_argument("--noreload", action="store_true")
            parser.add_argument("--database", default="default")

        def handle(self, *args, **options):
            operation()

    monkeypatch.setattr(ManagementUtility, "fetch_command", lambda self, name: Command())


@pytest.mark.parametrize("command", sorted(SERVER_COMMANDS))
def test_servers_run_without_a_process_boundary(monkeypatch, command):
    seen = []
    _native_command(monkeypatch, lambda: seen.append(current_changeset()))
    manage.execute(["manage.py", command, *(["--noreload"] if command == "runserver" else [])])
    assert seen == [None]


@pytest.mark.parametrize("command", ["shell", "migrate"])
def test_main_attributes_a_command_to_one_closed_changeset(monkeypatch, command):
    _native_command(monkeypatch, write)
    manage.execute(["manage.py", command])
    (context,) = changesets()
    assert changeset_of(OwnedRow.system_queryset().get()) == context
    assert (context.change_reason, context.activity, context.actor_ref) == (f"manage.{command}", "system", "")
    assert (context.state, context.outcome) == ("closed", "success")


def test_a_thread_a_command_starts_writes_under_the_command_boundary(monkeypatch):
    """Plain threads share the process attribution intent while storing their own rows."""

    def command():
        write("main thread")
        thread = threading.Thread(target=lambda: (write("plain thread"), connections.close_all()))
        thread.start()
        thread.join()

    _native_command(monkeypatch, command)
    manage.execute(["manage.py", "migrate"])
    rows = changesets()
    assert len(rows) == 2
    assert {row.change_reason for row in rows} == {"manage.migrate"}
    assert {changeset_of(row) for row in OwnedRow.system_queryset().all()} == set(rows)
    assert current_changeset() is None


def test_a_write_without_a_boundary_names_the_manage_py_remedy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["/srv/app/manage.py", "seed_lorem_notes"])
    remedy = r"manage\.py must run commands through the project's command wrapper"
    with pytest.raises(ChangesetRequired, match=remedy) as error:
        write()
    # Provenance names the remedy, not a serving addon's import path.
    assert "angee.server" not in str(error.value)
    monkeypatch.setattr(sys, "argv", ["celery", "worker"])
    with pytest.raises(ChangesetRequired) as error:
        write()
    assert "manage.py" not in str(error.value)
    assert not OwnedRow.system_queryset().exists()


@pytest.mark.parametrize(("status", "outcome"), [(200, "success"), (500, "failure")])
def test_sync_request_boundary_closes_with_the_response(status: int, outcome: str) -> None:
    def get_response(request: Any) -> HttpResponse:
        write()
        return HttpResponse(status=status)

    middleware = ChangesetMiddleware(get_response)
    assert not iscoroutinefunction(middleware)
    assert middleware(RequestFactory().get("/")).status_code == status
    (context,) = changesets()
    assert changeset_of(OwnedRow.system_queryset().get()) == context
    assert (context.state, context.outcome) == ("closed", outcome)


@pytest.mark.parametrize(("status", "outcome"), [(200, "success"), (500, "failure")])
def test_async_request_boundary_stays_on_the_request_task(status: int, outcome: str) -> None:
    tasks: list[Any] = []

    async def get_response(request: Any) -> HttpResponse:
        tasks.append(asyncio.current_task())
        await sync_to_async(write)()
        return HttpResponse(status=status)

    middleware = ChangesetMiddleware(get_response)
    assert iscoroutinefunction(middleware)

    async def scenario() -> HttpResponse:
        tasks.append(asyncio.current_task())
        return await middleware(RequestFactory().get("/"))

    assert async_to_sync(scenario)().status_code == status
    assert tasks[0] is tasks[1], "the request was awaited on its own task, not through a sync bridge"
    (context,) = changesets()
    assert changeset_of(OwnedRow.system_queryset().get()) == context
    assert (context.state, context.outcome) == ("closed", outcome)


@pytest.mark.parametrize("failing", [False, True])
def test_a_connection_scope_owns_one_changeset(failing: bool) -> None:
    async def consumer(scope: Any, receive: Any, send: Any) -> None:
        await database_sync_to_async(write)("first")
        await database_sync_to_async(write)("second")
        if failing:
            raise RuntimeError("consumer failed")

    application = ChangesetScopeMiddleware(consumer)
    if failing:
        with pytest.raises(RuntimeError):
            async_to_sync(application)({"type": "websocket"}, None, None)
    else:
        async_to_sync(application)({"type": "websocket"}, None, None)
    (context,) = changesets()
    assert {changeset_of(row) for row in OwnedRow.system_queryset()} == {context}
    assert (context.state, context.outcome) == ("closed", "failure" if failing else "success")


def test_worker_threads_record_their_own_changesets_under_the_shared_facts() -> None:
    def work(title: str) -> Any:
        write(title)
        return require_changeset().pk

    with changeset(fresh=True, change_reason="pool"):
        write("main")
        main_pk = require_changeset().pk
        worker_pks = [in_worker(lambda title=title: work(title)) for title in ("a", "b")]
    assert len({main_pk, *worker_pks}) == 3
    assert {row.title: changeset_of(row).pk for row in OwnedRow.system_queryset()} == {
        "main": main_pk,
        "a": worker_pks[0],
        "b": worker_pks[1],
    }
    assert {(context.change_reason, context.state, context.outcome) for context in changesets()} == {
        ("pool", "closed", "success")
    }


def test_each_actor_under_one_boundary_records_its_own_changeset() -> None:
    alice, bob = create_user("alice"), create_user("bob")
    with changeset(fresh=True, change_reason="loop"):
        write("system")
        with actor_context(alice):
            write("alice")
            write("alice-again")
        with actor_context(bob):
            write("bob")
    by_title = {row.title: changeset_of(row) for row in OwnedRow.system_queryset()}
    assert by_title["alice"] == by_title["alice-again"]
    assert len({context.pk for context in by_title.values()}) == 3
    assert {title: context.actor_ref for title, context in by_title.items()} == {
        "system": "",
        "alice": str(to_subject_ref(alice)),
        "alice-again": str(to_subject_ref(alice)),
        "bob": str(to_subject_ref(bob)),
    }
    # Each user's storage Trash folder keeps history, so creating the users records its own boundary.
    assert {(context.change_reason, context.state, context.outcome) for context in changesets()} == {
        ("loop", "closed", "success"), ("storage.trash_folder", "closed", "success"),
    }


@pytest.mark.parametrize("fail", [False, True])
def test_celery_task_owns_attribution_and_correlation_on_success_and_failure(fail: bool) -> None:
    """Celery's configured task base owns one boundary around the actual eager run."""

    assert issubclass(celery_app.Task, Task)
    name = f"tests.attributed_task.{fail}"

    @celery_app.task(name=name, lazy=False, shared=False)
    def attributed() -> str:
        write("task write")
        if fail:
            raise RuntimeError("task failed")
        return "done"

    try:
        if fail:
            with pytest.raises(RuntimeError, match="task failed"):
                attributed.apply(task_id="task-correlation", throw=True)
        else:
            assert attributed.apply(task_id="task-correlation", throw=True).result == "done"
    finally:
        celery_app.tasks.pop(name, None)
    (context,) = changesets()
    assert context.change_reason == f"task.{name}"
    assert context.correlation_id == "task-correlation"
    assert (context.state, context.outcome) == ("closed", "failure" if fail else "success")
    assert current_changeset() is None


@pytest.mark.parametrize("errors", [False, True])
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("join", [False, True])
def test_graphql_operation_attributes_direct_and_transport_execution(errors, asynchronous, join):
    @strawberry.type
    class Query:
        @strawberry.field
        def ready(self) -> bool:
            write()
            if errors:
                raise ValueError("boom")
            return True

    @strawberry.type
    class AsyncQuery:
        @strawberry.field
        async def ready(self) -> bool:
            await sync_to_async(write)()
            if errors:
                raise ValueError("boom")
            return True

    schema = AngeeSchema(query=AsyncQuery if asynchronous else Query)
    with changeset(fresh=True) if join else nullcontext():
        result = (async_to_sync(schema.execute)("{ready}") if asynchronous
                  else schema.execute_sync("{ready}"))
        assert bool(result.errors) == errors
    (context,) = changesets()
    assert (context.state, context.outcome) == ("closed", "failure" if errors else "success")



@pytest.mark.parametrize("boundary_outer", [True, False])
@pytest.mark.parametrize("asynchronous", [True, False])
def test_request_captures_actor_in_either_boundary_order(boundary_outer, asynchronous):
    with changeset(fresh=True):
        user = create_user("request-actor")
    request = RequestFactory().get("/")
    request.user = user

    def response(request):
        actor_middleware.process_view(request, response, (), {})
        write("request-actor")
        return HttpResponse()

    async def async_response(request):
        await sync_to_async(actor_middleware.process_view)(request, async_response, (), {})
        await sync_to_async(write)("request-actor")
        return HttpResponse()

    endpoint = async_response if asynchronous else response
    # Django invokes the view hook inside the request middleware scopes.
    actor_middleware = ActorMiddleware(endpoint if boundary_outer else ChangesetMiddleware(endpoint))
    endpoint = ChangesetMiddleware(actor_middleware) if boundary_outer else actor_middleware
    if asynchronous:
        async_to_sync(endpoint)(request)
    else:
        endpoint(request)
    context = changeset_of(OwnedRow.system_queryset().get(title="request-actor"))
    assert context.actor_ref == str(to_subject_ref(user))
    assert (context.state, context.outcome) == ("closed", "success")


def create_claimed(title):
    with changeset(fresh=True), transaction.atomic():
        claims = apps.get_model(changeset_model_label()).objects
        assert claims.claim("tests.mcp", "request", fingerprint="a") is None
        require_changeset().record_created(write(title))


def test_direct_mcp_graphql_rolls_back_a_mutation_with_errors():
    @strawberry.type
    class Query:
        ready: bool = True

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def create(self) -> bool:
            create_claimed("partial MCP success")
            return True

        @strawberry.mutation
        def fail(self) -> bool | None:
            raise ValueError("handled failure")

    schema = AngeeSchema(query=Query, mutation=Mutation)
    with pytest.raises(ToolError):
        _execute_sync(lambda: schema, "mutation {create fail}", None)
    assert not OwnedRow.system_queryset().exists()
    assert not OwnedRow.history.exists()
    assert not changesets()


@pytest.mark.parametrize("document", ["{ missing }", "{ fail }"])
def test_failed_mcp_query_preserves_the_callers_transaction(document):
    seen = []

    @strawberry.type
    class Query:
        @strawberry.field
        def fail(self) -> bool:
            seen.append(current_changeset())
            raise ValueError("query failed")

    schema = AngeeSchema(query=Query)
    with changeset(fresh=True), transaction.atomic():
        write("before")
        caller = current_changeset()
        with pytest.raises(ToolError):
            _execute_sync(lambda: schema, document, None)
        assert not transaction.get_rollback()
        if document == "{ fail }":
            assert len(seen) == 1 and seen[0] is not None and seen[0] is not caller
        assert current_changeset() is caller
        write("after")
    assert list(OwnedRow.system_queryset().order_by("pk").values_list("title", flat=True)) == ["before", "after"]
    (row,) = changesets()
    assert (row.state, row.outcome) == ("closed", "success")


@pytest.mark.parametrize("attempt", ["refinement", "write", "claim"])
def test_mcp_refuses_worker_attribution_even_if_handled(monkeypatch, attempt):
    allow_worker_write(monkeypatch)
    refused = []

    def worker():
        with transaction.atomic():
            if attempt == "refinement":
                with changeset(change_reason="worker"):
                    pass
            elif attempt == "claim":
                create_claimed("worker")
            else:
                write("worker")

    @strawberry.type
    class Query:
        ready: bool = True

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def save(self) -> bool:
            try:
                in_worker(worker)
            except ChangesetRequired as error:
                refused.append(str(error))
            write("owned")
            return True

    schema = AngeeSchema(query=Query, mutation=Mutation)
    with mcp_graphql.mutation_boundary() as boundary, pytest.raises(ToolError) as caught:
        _execute_sync(lambda: schema, "mutation { save }", None)
    assert len(refused) == 1 and "connection" in refused[0]
    assert boundary.outcome is mcp_graphql.MutationOutcome.ROLLED_BACK
    assert not boundary.may_have_written(caught.value)
    assert not OwnedRow.system_queryset().exists()
    assert not OwnedRow.history.exists()
    assert not changesets()


def test_mcp_query_refuses_worker_capture():
    @strawberry.type
    class Query:
        @strawberry.field
        def probe(self) -> bool:
            in_worker(lambda: write("worker"))
            return True

    with pytest.raises(ToolError):
        _execute_sync(lambda: AngeeSchema(query=Query), "{ probe }", None)
    assert not OwnedRow.system_queryset().exists()
    assert not changesets()


FAILED_ATTRIBUTION = (
    "atomic-first",
    "changeset-first",
    "handled",
    "refinement",
    "nested-refinement",
    "explicit",
    "explicit-write",
    "explicit-capture",
)


@pytest.fixture
def attributed_mutation(monkeypatch):
    @strawberry.type
    class Query:
        ready: bool = True

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def save(self, title: str) -> ActionResult:
            if title in ("callback", "receipt"):

                def fail():
                    raise ValueError("callback failed")

                transaction.on_commit(fail)
                with transaction.atomic():
                    write("discarded")
                    transaction.set_rollback(True)
            if title in ("atomic-first", "changeset-first"):
                scopes = transaction.atomic(), changeset()
                first, second = scopes if title == "atomic-first" else reversed(scopes)
                try:
                    with first, second:
                        write("discarded")
                        raise ValueError("recoverable")
                except ValueError:
                    pass
            if title == "handled":
                with transaction.atomic(), changeset() as mark_failed:
                    mark_failed()
                    transaction.set_rollback(True)
            if title.startswith("explicit"):
                sid = transaction.savepoint_create()
                with changeset(change_reason="provisional") if title != "explicit-capture" else nullcontext():
                    if title != "explicit":
                        write("provisional")
                transaction.savepoint_rollback(sid)
                transaction.savepoint_commit(sid)
            if title == "nested-query":
                with pytest.raises(ToolError):
                    _execute_sync(lambda: AngeeSchema(query=Query), "{ missing }", None)
            if title in ("refinement", "nested-refinement", "accepted"):
                with transaction.atomic():
                    with changeset(fresh=True) if title == "nested-refinement" else nullcontext():
                        with changeset(change_reason="provisional"):
                            write("provisional")
                    if title != "accepted":
                        transaction.set_rollback(True)
                if title == "accepted":
                    with transaction.atomic():
                        write("discarded")
                        transaction.set_rollback(True)
                    probe = transaction.savepoint_create()
                    transaction.savepoint_commit(probe)
            if title in FAILED_ATTRIBUTION:
                create_claimed("receipt")
                title = "replacement"
            if title == "receipt":
                create_claimed(title)
            else:
                write(title)
            if title == "B":
                raise ValueError("declined")
            return ActionResult(ok=True, message=title)

    schemas = GraphQLSchemas([schema_addon({"public": {"query": (Query,), "mutation": (Mutation,)}})])
    monkeypatch.setattr(GraphQLSchemas, "from_discovery", classmethod(lambda cls: schemas))
    return mcp_graphql._compile(
        mcp_graphql.GraphQLTool(
            name="save",
            operation="save",
            description="Save.",
            fields=mcp_graphql.ACTION_RESULT,
            args=("title",),
        )
    )


def assert_revertible(titles):
    rows = list(OwnedRow.system_queryset().order_by("pk"))
    assert [row.title for row in rows] == titles
    contexts = [changeset_of(row) for row in rows]
    assert len({context.pk for context in contexts}) == len(titles) == len(changesets())
    assert OwnedRow.history.count() == len(titles)
    with system_context(reason="tests.revert"):
        for context in contexts:
            assert (context.state, context.outcome) == ("closed", "success")
            context.revert()
    assert not OwnedRow.system_queryset().exists()


@pytest.mark.parametrize("entrypoint", ["task", "http"])
def test_failed_attempt_never_flags_committed_attribution(entrypoint, attributed_mutation):
    tool = attributed_mutation
    if entrypoint == "task":

        @celery_app.task(name="tests.tool_attempts", lazy=False, shared=False)
        def attempt():
            for title in ("A", "B", "C"):
                with pytest.raises(ToolError) if title == "B" else nullcontext():
                    async_to_sync(tool.run)({"title": title})

        try:
            attempt.apply(task_id="dispatch-123", throw=True)
            for row in changesets():
                assert (row.activity, row.change_reason, row.correlation_id) == (
                    "system",
                    "task.tests.tool_attempts",
                    "dispatch-123",
                )
        finally:
            celery_app.tasks.pop(attempt.name, None)
    else:
        registry = FastMCP("attribution")
        registry.add_tool(tool)

        async def invoke():
            async with mounted_client(registry) as client:
                for title in ("A", "B", "C"):
                    result = await client.call_tool("save", {"title": title}, raise_on_error=False)
                    assert result.is_error == (title == "B")

        with changeset(fresh=True):
            async_to_sync(invoke)()
    assert_revertible(["A", "C"])


def test_closure_survives_a_failing_callback(attributed_mutation):
    with pytest.raises(ToolError) as caught:
        async_to_sync(attributed_mutation.run)({"title": "callback"})
    assert str(caught.value) == mcp_graphql.MUTATION_SAVED_UNREADABLE
    assert changesets()[0].counts[OwnedRow._meta.label_lower] == 1
    assert_revertible(["callback"])


def test_nested_creation_receipt_is_closed_before_callbacks(attributed_mutation):
    with pytest.raises(ToolError) as caught:
        async_to_sync(attributed_mutation.run)({"title": "receipt"})
    assert str(caught.value) == mcp_graphql.MUTATION_SAVED_UNREADABLE
    (receipt,) = changesets()
    assert (receipt.state, receipt.outcome) == ("closed", "success")
    assert receipt.created_row.title == "receipt"
    assert receipt.counts[OwnedRow._meta.label_lower] == 1


@pytest.mark.parametrize("case", FAILED_ATTRIBUTION)
def test_mcp_rejects_failed_or_rolled_back_attribution(attributed_mutation, case):
    with changeset(fresh=True, activity="run", correlation_id="run-1", change_reason="workflow"):
        with mcp_graphql.mutation_boundary() as boundary, pytest.raises(ToolError) as caught:
            async_to_sync(attributed_mutation.run)({"title": case})
        assert str(caught.value) == mcp_graphql.MUTATION_NOT_SAVED
        assert boundary.outcome is mcp_graphql.MutationOutcome.ROLLED_BACK
        assert not OwnedRow.system_queryset().exists()
        assert not OwnedRow.history.exists()
        assert not changesets()
        async_to_sync(attributed_mutation.run)({"title": "later"})
    (row,) = changesets()
    assert (row.activity, row.correlation_id, row.change_reason) == ("run", "run-1", "workflow")
    assert_revertible(["later"])


def test_failed_mcp_query_preserves_an_enclosing_mutation(attributed_mutation):
    async_to_sync(attributed_mutation.run)({"title": "nested-query"})
    assert_revertible(["nested-query"])


def test_mcp_keeps_a_refinement_when_the_savepoint_survives(attributed_mutation):
    with changeset(fresh=True, change_reason="workflow"):
        async_to_sync(attributed_mutation.run)({"title": "accepted"})
    (row,) = changesets()
    assert (row.change_reason, row.outcome) == ("provisional", "success")
    assert row.counts[OwnedRow._meta.label_lower] == 2
    with system_context(reason="tests.revert"):
        row.revert()
    assert not OwnedRow.system_queryset().exists()


def test_joined_failure_outside_mcp_still_records_failed_attribution():
    with changeset(fresh=True):
        with transaction.atomic(), changeset() as mark_failed:
            mark_failed()
            transaction.set_rollback(True)
        row = write("ordinary")
    assert changeset_of(row).outcome == "failure"


def test_fresh_mutation_keeps_transactional_defaults(attributed_mutation):
    with changeset(fresh=True, activity="run", correlation_id="run-1", change_reason="workflow"):
        async_to_sync(attributed_mutation.run)({"title": "ordinary"})
    (row,) = changesets()
    assert (row.activity, row.correlation_id, row.change_reason) == ("run", "run-1", "workflow")
    assert_revertible(["ordinary"])
