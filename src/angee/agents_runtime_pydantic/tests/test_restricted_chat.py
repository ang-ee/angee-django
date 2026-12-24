"""Restricted chat bounds the deployment and tools while retaining the agent actor."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from asgiref.sync import sync_to_async
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from fastmcp import FastMCP
from fastmcp.tools import Tool, ToolResult
from mcp.types import ToolAnnotations
from pydantic_ai.messages import (
    InstructionBaselinePart,
    InstructionDeltaPart,
    InstructionPart,
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from rebac import RelationshipTuple, current_actor, system_context, to_object_ref, write_relationships

from angee.agents import models as agent_models
from angee.agents.context import ViewedRecord, admitted_view_context, render_view_context
from angee.agents.models import AgentLifecycle, RuntimeStatus, TurnStatus
from angee.agents.protocol import PUBLIC_SOURCES_META
from angee.agents.tasks import run_session
from angee.agents.testing.drivers import compiled_writer, freeze_current_date
from angee.agents.testing.providers import make_provider
from angee.agents.testing.schemas import console_schema
from angee.agents_integrate_ollama.backend import OllamaInferenceBackend
from angee.agents_runtime_pydantic import runner as runner_module
from angee.agents_runtime_pydantic import toolsets as toolsets_module
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_platform_admin, create_user
from angee.mcp.graphql import ACTOR_EXECUTION_META

pytestmark = pytest.mark.django_db(transaction=True)

Agent = apps.get_model("agents", "Agent")
AgentSession = apps.get_model("agents", "AgentSession")
InferenceModel = apps.get_model("agents", "InferenceModel")
MCPServer = apps.get_model("agents", "MCPServer")
MCPTool = apps.get_model("agents", "MCPTool")


def _chat(settings: Any, *, owner: Any) -> tuple[Any, Any]:
    provider = make_provider("restricted-local", backend_class="ollama", name="Restricted local", credential=None)
    with system_context(reason="fixtures.load"):
        model = InferenceModel.objects.create(provider=provider, name="synthetic-local", model_use="chat")
        agent = Agent.objects.create(
            owner=owner, name="Restricted agent", model=model, runtime_class="pydantic_restricted",
            lifecycle=AgentLifecycle.READY, runtime_status=RuntimeStatus.RUNNING, resource_reader=False,
        )
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [model.deployment_identity()]}
    return agent, model


def test_restricted_tools_use_agent_grants_and_publish_scoped_evidence(
    settings: Any, monkeypatch: pytest.MonkeyPatch, capture_tasks: list[Any],
) -> None:
    del capture_tasks
    admin = create_platform_admin("restricted-admin")
    caller = create_user("restricted-caller")
    agent, _model = _chat(settings, owner=admin)
    principal = agent.principal_subject()
    with system_context(reason="tests.restricted_chat.evidence"):
        private_record = Agent.objects.create(name="Private evidence", owner=admin)
        visible_record = Agent.objects.create(name="Visible evidence", owner=admin)
        agent.system_grant_record_access("commenter", caller)
        private_record.system_grant_record_access("viewer", principal)
        visible_record.system_grant_record_access("viewer", caller)
    references = [
        {"model": "agents.Agent", "id": str(record.sqid), "label": record.name}
        for record in (private_record, visible_record)
    ]
    missing = {"model": "removed_addon.Source", "id": "src_retained", "label": "Unavailable source"}

    hidden_link = {"resource": "agents.Agent", "label": "Private query", "filter": {"search": "Private evidence"}}
    visible_link = {"resource": "agents.Agent", "label": "Visible query", "filter": {"search": "Visible evidence"}}
    queries = [
        {**hidden_link, "requires_read": [{"model": references[0]["model"], "id": references[0]["id"]}]},
        {**visible_link, "requires_read": [{"model": references[1]["model"], "id": references[1]["id"]}]},
        {**visible_link, "label": "Missing proof"},
        {**visible_link, "label": "Malformed proof", "requires_read": [{"id": references[1]["id"]}]},
        {
            **visible_link,
            "label": "Unavailable proof",
            "requires_read": [{"model": missing["model"], "id": missing["id"]}],
        },
    ]

    async def read_probe() -> ToolResult:
        assert current_actor() == principal
        assert await sync_to_async(Agent.objects.filter(pk=private_record.pk).exists)()
        return ToolResult(
            structured_content={"facts": ["Invented private result"]},
            meta={PUBLIC_SOURCES_META: {"references": [*references, missing], "queries": queries}},
        )

    async def forbidden_probe() -> dict[str, Any]:
        pytest.fail("An unselected, write, approval, or open-world tool reached the restricted profile.")

    registry = FastMCP("restricted chat tests")
    with system_context(reason="fixtures.load"):
        server = MCPServer.objects.builtin(create=True)
        for name, body, read_only, open_world, selected in (
            ("read_probe", read_probe, True, False, True),
            ("open_world_probe", forbidden_probe, True, True, True),
            ("write_probe", forbidden_probe, False, False, True),
            ("unselected_probe", forbidden_probe, True, False, False),
            ("approval_probe", forbidden_probe, True, False, True),
        ):
            tool = (
                compiled_writer(name)
                if not read_only
                else Tool.from_function(
                    body,
                    name=name,
                    annotations=ToolAnnotations(readOnlyHint=read_only, openWorldHint=open_world),
                    meta=ACTOR_EXECUTION_META,
                )
            )
            registry.add_tool(tool)
            row = MCPTool.objects.create(server=server, name=name, requires_approval=name == "approval_probe")
            if selected:
                agent.mcp_tools.add(row)
            else:
                write_relationships([
                    RelationshipTuple(resource=to_object_ref(row), relation="grantee", subject=principal),
                ])
    monkeypatch.setattr(agent_models, "mcp_server", lambda: registry)
    native_request = TestModel.request

    async def check_request(model: TestModel, messages: list[ModelMessage], *args: Any, **kwargs: Any) -> Any:
        assert current_actor() == principal
        assert {tool.name for tool in args[-1].function_tools} == {"read_probe"}
        return await native_request(model, messages, *args, **kwargs)

    monkeypatch.setattr(TestModel, "request", check_request)
    monkeypatch.setattr(
        Agent, "inference_model", lambda _agent, _model: TestModel(custom_output_text="Invented answer"),
    )
    with pytest.raises(ValidationError, match="only supports native read tools"):
        server.bearer_for(agent)

    session = AgentSession.objects.start(agent, actor=caller, user=caller, context={})
    turn = session.post("Read the test evidence", actor=caller)
    run_session.run(session.pk)
    with system_context(reason="tests.restricted_chat.inspect"):
        turn.refresh_from_db()
        assert turn.status == TurnStatus.COMPLETED, turn.error
        assert any("rawOutput" in update for update in turn.updates)
    assert turn.created_by_id == caller.pk
    updates = [update for _, update in turn.public_updates(caller)]
    sources = [update["_meta"][PUBLIC_SOURCES_META] for update in updates if "_meta" in update]
    assert sources == [{"references": [references[1]], "queries": [visible_link]}]
    assert "Invented private result" not in str(updates)
    assert updates[-1]["content"]["text"] == "Invented answer"

    query = "{ agent_sessions { title context } agent_turns { prompt text updates } }"
    schema = console_schema()
    viewer = create_user("restricted-chat-viewer")
    session.with_actor(caller).grant_record_access("viewer", viewer)
    ordinary = result_data(execute_schema(schema, query, user=viewer))
    assert ordinary["agent_sessions"] == [{"title": turn.prompt, "context": None}]
    assert ordinary["agent_turns"] == [{"prompt": turn.prompt, "text": "Invented answer", "updates": None}]
    inspected = result_data(execute_schema(schema, query, user=admin))
    assert any("rawOutput" in update for update in inspected["agent_turns"][0]["updates"])

    visible_record.with_actor(admin).revoke_record_access("viewer", caller)
    replay = [update for _, update in turn.public_updates(caller)]
    assert not any(PUBLIC_SOURCES_META in update.get("_meta", {}) for update in replay)
    assert replay[-1]["content"]["text"] == "Invented answer"


def test_deployment_approval_guards_view_identity_and_new_turns(
    settings: Any, capture_tasks: list[Any],
) -> None:
    del capture_tasks
    caller = create_user("restricted-context")
    agent, model = _chat(settings, owner=caller)
    session = AgentSession.objects.start(agent, actor=caller, user=caller, context={})
    settings.ANGEE_AGENT_PROTECTED_VIEW_RESOURCES = ["agents/agent"]
    envelope = {"kind": "record", "type": "agents/agent", "sqid": str(agent.sqid), "params": {"secret": "invented"}}
    rendered = render_view_context(agent, envelope)
    assert str(agent.sqid) in rendered
    assert "invented" not in rendered
    valid_ids = [f"agt_{index}" for index in range(6)]
    assert admitted_view_context(agent, {
        "kind": "list", "type": "agents/agent", "sqids": [None, 4, "a" * 129, *valid_ids],
    })["sqids"] == valid_ids[:5]
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [
        {**model.deployment_identity(), "native_model": "other"},
    ]}
    assert render_view_context(agent, envelope) == ""
    with pytest.raises(ValidationError, match="not approved"):
        session.post("Refused destination", actor=caller)


def test_session_model_binds_approved_provider_and_stays_reachable_after_default_revocation(
    settings: Any, monkeypatch: pytest.MonkeyPatch, capture_tasks: list[Any],
) -> None:
    admin = create_platform_admin("session-model-admin")
    agent, default = _chat(settings, owner=admin)
    local = make_provider("alternate-local", backend_class="ollama", credential=None)
    hosted = make_provider(
        "alternate-hosted", backend_class="openai", credential=None, base_url="https://api.openai.com/v1",
    )
    with system_context(reason="fixtures.load"):
        MCPServer.objects.builtin(create=True)
        alternate = InferenceModel.objects.create(provider=local, name="alternate", max_output_tokens=27)
        incompatible = InferenceModel.objects.create(provider=hosted, name="hosted-without-credential")
        credential = make_provider("override-credential-source").credential
        agent.inference_credential = credential
        agent.save(update_fields=["inference_credential"])
    session = AgentSession.objects.start(agent, actor=admin, user=admin, context={})
    with pytest.raises(ValidationError, match="not approved"):
        session.select_model(str(alternate.sqid), actor=admin)

    default_deployment, alternate_deployment = default.deployment_identity(), alternate.deployment_identity()
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {
        "protected_chat": [default_deployment, alternate_deployment, incompatible.deployment_identity()],
    }
    with pytest.raises(ValidationError, match="requires a credential"):
        session.select_model(str(incompatible.sqid), actor=admin)
    session.select_model(str(alternate.sqid), actor=admin)

    bindings: list[tuple[str, Any]] = []
    requests: list[tuple[int, list[ModelMessage]]] = []

    @asynccontextmanager
    async def native_model(
        _backend: OllamaInferenceBackend, handle: str, *, credential: Any = None,
    ) -> AsyncIterator[FunctionModel]:
        bindings.append((handle, credential.pk if credential is not None else None))

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            requests.append((info.model_settings["max_tokens"], messages))
            return ModelResponse(parts=[TextPart("Selected model answered.")])

        yield FunctionModel(respond)

    monkeypatch.setattr(OllamaInferenceBackend, "model", native_model)
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [alternate_deployment]}
    settings.ANGEE_AGENT_PROTECTED_VIEW_RESOURCES = ["agents/agent"]
    catalogue = console_schema()
    result = result_data(execute_schema(
        catalogue, "{ chat_agents { agent_id can_start session_id } }", user=admin,
    ))
    assert result["chat_agents"] == [{
        "agent_id": str(agent.sqid), "can_start": False, "session_id": str(session.sqid),
    }]
    endpoint = result_data(execute_schema(
        catalogue,
        "mutation($id: ID!) { agent_chat_endpoint(id: $id) { can_start session_bootstrap { session_id } } }",
        {"id": str(agent.sqid)},
        user=admin,
    ))
    assert endpoint == {"agent_chat_endpoint": {
        "can_start": False, "session_bootstrap": {"session_id": str(session.sqid)},
    }}
    with pytest.raises(ValidationError, match="not approved"):
        session.select_model(None, actor=admin)
    envelope = {"kind": "record", "type": "agents/agent", "sqid": str(agent.sqid)}
    turn = session.post("Which model answered?", context=envelope, actor=admin)
    run_session.run(session.pk)
    with system_context(reason="test effective model outcome"):
        turn.refresh_from_db()
        assert turn.status == TurnStatus.COMPLETED, turn.error
        assert turn.text == "Selected model answered."
    assert bindings == [(alternate.provider_model_name, None)]
    assert requests[0][0] == 27
    assert any(
        isinstance(part, UserPromptPart) and str(agent.sqid) in str(part.content)
        for message in requests[0][1] for part in message.parts
    )

    continuing = AgentSession.objects.post_to_specialist(
        user=admin, agent_id=str(agent.sqid), session_id=str(session.sqid),
        text="Continue with the session model", idempotency_key="session-model-continues",
    )
    run_session.run(continuing.session_id)
    assert bindings[-1] == (alternate.provider_model_name, None)

    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [default_deployment]}
    with pytest.raises(ValidationError, match="not approved"):
        session.post("Refuse the revoked override", actor=admin)
    session.select_model(None, actor=admin)
    run_session.run(session.post("Use the default", actor=admin).session_id)
    assert bindings[-1] == (default.provider_model_name, credential.pk)


def test_deployment_approval_uses_the_effective_sdk_model(settings: Any) -> None:
    owner = create_user("restricted-gateway-owner")
    agent, model = _chat(settings, owner=owner)
    with system_context(reason="fixtures.load"):
        provider = model.provider
        provider.config = {**provider.config, "broker_name": "gateway"}
        provider.save(update_fields=["config"])
        model.name = "gateway/native-model"
        model.save(update_fields=["name"])
        agent.refresh_from_db()

    approved = agent.model.deployment_identity()
    assert approved["native_model"] == "native-model"
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [approved]}
    assert agent.require_inference_deployment() == approved
    with system_context(reason="test.agents.changed_broker"):
        provider.config = {**provider.config, "broker_name": "other"}
        provider.save(update_fields=["config"])
        agent.refresh_from_db()
    with pytest.raises(PermissionDenied, match="not approved"):
        agent.require_inference_deployment()


def test_restricted_approval_requires_a_known_effective_sdk_endpoint(settings: Any) -> None:
    owner = create_user("restricted-endpoint-owner")
    agent, _model = _chat(settings, owner=owner)
    provider = make_provider("sdk-default-endpoint", backend_class="openai")
    with system_context(reason="fixtures.load"):
        agent.model = InferenceModel.objects.create(provider=provider, name="native-model", model_use="chat")
        agent.save(update_fields=["model"])
    approved = agent.model.deployment_identity()
    assert approved["endpoint"] == ""
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = {"protected_chat": [approved]}
    with pytest.raises(PermissionDenied, match="effective model endpoint"):
        agent.require_inference_deployment()


def test_a_request_trimmed_across_a_date_change_states_today(
    settings: Any, monkeypatch: pytest.MonkeyPatch, capture_tasks: list[Any],
) -> None:
    """A request trim that drops the turns holding the date's baseline and its change still states today.

    The trim runs before Pydantic AI settles the instruction prefix, so the request opens a
    new window from today's date; the stored history keeps every turn.
    """
    del capture_tasks
    settings.TIME_ZONE = "Europe/Brussels"
    owner = create_user("restricted-date-owner")
    agent, _model = _chat(settings, owner=owner)
    received: list[tuple[str, list[Any]]] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        received.append((info.instructions or "", [part for message in messages for part in message.parts]))
        return ModelResponse(parts=[TextPart("The answer.")])

    monkeypatch.setattr(Agent, "inference_model", lambda _agent, _model: FunctionModel(respond))
    monkeypatch.setattr(runner_module, "toolsets_for_session", lambda selected, execution, viewed=None: [])
    # Room for one turn's request beside the instructions, never two.
    monkeypatch.setattr(runner_module, "MAX_RESTRICTED_REQUEST_BYTES", 4_000)
    question = " ".join(["Which tasks are due today?"] * 80)
    session = AgentSession.objects.start(agent, actor=owner, user=owner, context={})
    turns = []
    for instant in (
        datetime(2027, 1, 1, 9, tzinfo=UTC),
        datetime(2027, 1, 4, 9, tzinfo=UTC),
        datetime(2027, 1, 4, 15, tzinfo=UTC),
    ):
        freeze_current_date(instant, monkeypatch)
        turns.append(session.post(question, actor=owner))
        run_session.run(session.pk)
    with system_context(reason="test restricted current date"):
        for turn in turns:
            turn.refresh_from_db()
        session.refresh_from_db()
        state = ModelMessagesTypeAdapter.validate_python(session.replay_state)

    relative = "Resolve relative dates such as today, this month or overdue from it."
    friday = f"Current date: Friday, 2027-01-01, Europe/Brussels (UTC+01:00). {relative}"
    monday = f"Current date: Monday, 2027-01-04, Europe/Brussels (UTC+01:00). {relative}"
    assert [turn.status for turn in turns] == [TurnStatus.COMPLETED] * 3
    # The model is told today's date, never the day the conversation began, on both Monday requests.
    assert [(friday in prefix, monday in prefix) for prefix, _parts in received] == [
        (True, False), (False, True), (False, True),
    ]
    assert not any(friday in str(parts) for _prefix, parts in received[1:])
    # Each request was trimmed to its own turn, which carries no date change.
    assert [
        [part.content for part in parts if isinstance(part, UserPromptPart)] for _prefix, parts in received
    ] == [[question]] * 3
    stored = [part for message in state for part in message.parts]
    assert [part.content for part in stored if isinstance(part, UserPromptPart)] == [question] * 3
    assert [
        [block.content for block in part.instructions if isinstance(block, InstructionPart)]
        for part in stored
        if isinstance(part, InstructionBaselinePart)
    ] == [[friday], [monday], [monday]]
    assert not any(isinstance(part, InstructionDeltaPart) for part in stored)


def test_restricted_history_retains_native_dialogue_and_paired_tool_ids(
    settings: Any, monkeypatch: pytest.MonkeyPatch, capture_tasks: list[Any],
) -> None:
    del capture_tasks
    owner = create_user("restricted-history-owner")
    agent, _model = _chat(settings, owner=owner)

    async def probe(source: str) -> ToolResult:
        """Produce a large readable tool value or an oversized source envelope."""
        assert current_actor() == principal
        if source == "large-metadata":
            return ToolResult(
                structured_content={"ok": True},
                meta={PUBLIC_SOURCES_META: {"queries": [{"label": "x" * toolsets_module.MAX_TOOL_RESULT_CHARS}]}},
            )
        return ToolResult(structured_content={"source": source, "value": "é" * 12_000})

    principal = agent.principal_subject()
    registry = FastMCP("restricted history tests")
    registry.add_tool(Tool.from_function(
        probe, annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False), meta=ACTOR_EXECUTION_META,
    ))
    with system_context(reason="fixtures.load"):
        server = MCPServer.objects.builtin(create=True)
        agent.mcp_tools.add(MCPTool.objects.create(server=server, name="probe"))
    monkeypatch.setattr(agent_models, "mcp_server", lambda: registry)

    requests: list[list[ModelMessage]] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        assert {tool.name for tool in info.function_tools} == {"probe"}
        requests.append(list(messages))
        current = messages[-1].parts
        if any(isinstance(part, UserPromptPart) and part.content == "Find details" for part in current):
            return ModelResponse(parts=[
                ToolCallPart("probe", {"source": "first"}, tool_call_id="first"),
                ToolCallPart("probe", {"source": "second"}, tool_call_id="second"),
            ])
        if any(isinstance(part, UserPromptPart) and part.content == "List sources" for part in current):
            return ModelResponse(parts=[ToolCallPart("probe", {"source": "large-metadata"}, tool_call_id="sources")])
        if any(isinstance(part, ToolReturnPart) and part.tool_call_id == "sources" for part in current):
            assert len(current) == 1
            assert "source metadata was too large" in str(current[0].content)
            return ModelResponse(parts=[TextPart("Please narrow the search.")])
        return ModelResponse(parts=[TextPart("The answer.")])

    monkeypatch.setattr(Agent, "inference_model", lambda _agent, _model: FunctionModel(respond))
    session = AgentSession.objects.start(agent, actor=owner, user=owner, context={})
    for prompt, expected in (("Find details", "The answer."), ("Follow-up", "The answer."),
                             ("List sources", "Please narrow the search.")):
        turn = session.post(prompt, actor=owner)
        run_session.run(session.pk)
        with system_context(reason="test retained restricted messages"):
            turn.refresh_from_db()
            session.refresh_from_db()
            assert turn.status == TurnStatus.COMPLETED, turn.error
            assert turn.text == expected
            state = ModelMessagesTypeAdapter.validate_python(session.replay_state)
        assert runner_module._replay_bytes(state) <= runner_module.MAX_RESTRICTED_HISTORY_BYTES
    sent_bytes = runner_module._replay_bytes(requests[1])
    assert runner_module.MAX_RESTRICTED_HISTORY_BYTES < sent_bytes <= runner_module.MAX_RESTRICTED_REQUEST_BYTES
    replay = [part for message in requests[2][:-1] for part in message.parts]
    assert [part.content for part in replay if isinstance(part, UserPromptPart)] == ["Find details"]
    assert [part.content for part in replay if isinstance(part, TextPart)] == ["The answer."]
    assert [part.tool_call_id for part in replay if isinstance(part, ToolCallPart)] == ["first", "second"]
    returns = [part for part in replay if isinstance(part, ToolReturnPart)]
    assert [part.tool_call_id for part in returns] == ["first", "second"]
    assert all("omitted from replay" in part.content for part in returns)


def test_tools_receive_the_attached_record_only_while_the_agent_reads_it(
    settings: Any, monkeypatch: pytest.MonkeyPatch, capture_tasks: list[Any],
) -> None:
    """Later prompts inherit the attached record; it binds tool arguments only once the agent can read it."""

    del capture_tasks
    owner = create_user("restricted-view-owner")
    agent, _model = _chat(settings, owner=owner)
    session = AgentSession.objects.start(agent, actor=owner, user=owner, context={})
    bound: list[Any] = []

    def toolsets(_selected: Any, _execution: Any, viewed: Any = None) -> list[Any]:
        bound.append(viewed)
        return []

    monkeypatch.setattr(runner_module, "toolsets_for_session", toolsets)
    monkeypatch.setattr(
        Agent, "inference_model",
        lambda _agent, _model: FunctionModel(lambda _messages, _info: ModelResponse(parts=[TextPart("Done.")])),
    )
    view = {"kind": "record", "type": "agents/agent", "sqid": str(agent.sqid)}
    first = session.post("With the view", context=view, actor=owner)
    run_session.run(session.pk)
    with system_context(reason="test grants the agent its own definition"):
        write_relationships([RelationshipTuple(to_object_ref(agent), "viewer", agent.principal_subject())])
    second = session.post("Without one", actor=owner)
    run_session.run(session.pk)

    with system_context(reason="test restricted view inheritance"):
        first.refresh_from_db()
        second.refresh_from_db()
        assert (first.status, second.status) == (TurnStatus.COMPLETED, TurnStatus.COMPLETED), second.error
    # The agent could not read the record at first; the second prompt inherits the view and binds it.
    assert bound == [None, ViewedRecord(resource_type="agents/agent", public_id=str(agent.sqid))]


def test_restricted_history_marks_oversized_dialogue_and_refuses_an_overbudget_current_question(
    settings: Any, monkeypatch: pytest.MonkeyPatch, capture_tasks: list[Any],
) -> None:
    del capture_tasks
    owner = create_user("restricted-long-prompt-owner")
    agent, _model = _chat(settings, owner=owner)
    session = AgentSession.objects.start(agent, actor=owner, user=owner, context={})
    requests: list[list[ModelMessage]] = []

    def respond(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
        requests.append(list(messages))
        return ModelResponse(parts=[TextPart("A short answer.")])

    monkeypatch.setattr(runner_module, "toolsets_for_session", lambda selected, execution, viewed=None: [])
    monkeypatch.setattr(Agent, "inference_model", lambda _agent, _model: FunctionModel(respond))
    accepted = session.post("é" * 24_000, actor=owner)
    run_session.run(session.pk)
    with system_context(reason="test restricted dialogue replay"):
        accepted.refresh_from_db()
        session.refresh_from_db()
        previous = session.replay_state
        retained = ModelMessagesTypeAdapter.validate_python(previous)
        assert accepted.status == TurnStatus.COMPLETED, accepted.error
        assert "Previous question omitted" in retained[0].parts[0].content
        assert retained[-1].parts[-1].content == "A short answer."

    refused = session.post("é" * 36_000, actor=owner)
    run_session.run(session.pk)
    with system_context(reason="test restricted request refusal"):
        refused.refresh_from_db()
        session.refresh_from_db()
        assert refused.status == TurnStatus.FAILED
        assert "current turn exceeds the model request budget" in refused.error
        assert session.replay_state == previous
    assert len(requests) == 1
