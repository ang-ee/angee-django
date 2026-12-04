"""One-shot inference and mapped conversation declaration contracts."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from django.apps import apps
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from rebac import system_context

from angee.agents.models import INFERENCE_OUTPUT_TOOL
from angee.agents.testing.providers import StubInferenceBackend, make_provider
from angee.workflows.definition import Definition
from angee.workflows.testing.drivers import load_workflow, run_until
from angee.workflows_agents.steps import Infer, StartConversation

InferenceModel = apps.get_model("agents", "InferenceModel")
StepAttempt = apps.get_model("workflows", "StepAttempt")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

pytestmark = pytest.mark.django_db(transaction=True)

SECTION_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["sections"],
    "properties": {
        "sections": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["title"],
                "properties": {"title": {"type": "string", "minLength": 1}},
            },
        }
    },
}


def test_infer_makes_one_scripted_structured_request(execution: Any, settings: Any, monkeypatch: Any) -> None:
    actor, _deliveries = execution
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = None
    provider = make_provider("workflow-infer", backend_class="stub_inference")
    with system_context(reason="test workflow inference model"):
        InferenceModel.objects.create(provider=provider, name="scripted", is_default=True)

    requested: list[list[ModelMessage]] = []

    @asynccontextmanager
    async def scripted_model(
        _backend: StubInferenceBackend, _handle: str, *, credential: Any = None,
    ) -> AsyncIterator[FunctionModel]:
        del credential

        def respond(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
            requested.append(messages)
            return ModelResponse(parts=[ToolCallPart(
                INFERENCE_OUTPUT_TOOL,
                {"sections": [{"title": "Retries"}]},
            )])

        yield FunctionModel(respond)

    monkeypatch.setattr(StubInferenceBackend, "model", scripted_model)
    workflow = load_workflow(
        {
            "nodes": {
                "plan": {
                    "step": "infer",
                    "config": {
                        "prompt_template": "Plan {input[topic]}",
                        "output_schema": SECTION_SCHEMA,
                    },
                }
            },
            "results": [{"from": "plan"}],
        },
        key="scripted-infer",
        actor=actor,
    )
    run = WorkflowRun.objects.start(workflow, actor=actor, input={"data": {"topic": "retries"}})
    run_until(run)
    run = WorkflowRun.system_queryset().get(pk=run.pk)

    assert run.status == "succeeded", list(
        StepAttempt.system_queryset().values_list("error", flat=True)
    )
    assert run.output == {"sections": [{"title": "Retries"}]}
    assert len(requested) == 1
    prompt = requested[0][-1].parts[0]
    assert isinstance(prompt, UserPromptPart) and prompt.content == "Plan retries"
    assert StepAttempt.system_queryset().get(step_run__run=run).effect_started_at is not None


def test_infer_schema_can_feed_a_map_and_conversation_rows_are_named() -> None:
    definition, issues = Definition.check({
        "nodes": {
            "plan": {
                "step": "infer",
                "config": {"prompt_template": "Plan {input[topic]}", "output_schema": SECTION_SCHEMA},
                "next": {"done": "write"},
            },
            "write": {
                "step": "map",
                "input": {"items": {"from": "plan", "path": ["sections"]}},
                "body": {
                    "step": "start_conversation",
                    "input": {"data": {"from": "item"}},
                    "config": {"agent": "agt_scripted", "prompt_template": "Write {input[title]}"},
                },
            },
        },
        "results": [{"from": "write", "when": ["done"]}],
    })

    assert definition is not None
    assert issues == []
    assert definition.output_schema("plan") == SECTION_SCHEMA
    assert StartConversation.row_label(
        {"data": {"title": "Retries"}}, subject_model=None,
    ) == "Retries"
    assert StartConversation.row_label(
        {"data": {"title": "   "}}, subject_model=None,
    ) == ""
    assert definition.step("plan") is Infer
