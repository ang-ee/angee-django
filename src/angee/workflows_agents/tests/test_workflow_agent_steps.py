"""One-shot inference and mapped conversation declaration contracts."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

import pytest
from django.apps import apps
from pydantic import ValidationError as PydanticValidationError
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from rebac import system_context

from angee.agents.backends import InferenceDiagnostic, TransientInferenceError
from angee.agents.models import INFERENCE_OUTPUT_TOOL, InferenceOutputError, InferenceResult
from angee.agents.testing.providers import StubInferenceBackend, make_provider
from angee.workflows.definition import Definition
from angee.workflows.runner import runner
from angee.workflows.steps import RetryPolicy
from angee.workflows.testing.drivers import load_workflow, run_until
from angee.workflows_agents.steps import (
    INFER_REQUEST_TIMEOUT_SECONDS,
    Infer,
    InferConfig,
)

InferenceModel = apps.get_model("agents", "InferenceModel")
StepAttempt = apps.get_model("workflows", "StepAttempt")
StepRun = apps.get_model("workflows", "StepRun")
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
    request_settings: list[dict[str, Any]] = []

    @asynccontextmanager
    async def scripted_model(
        _backend: StubInferenceBackend, _handle: str, *, credential: Any = None,
    ) -> AsyncIterator[FunctionModel]:
        del credential

        def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            requested.append(messages)
            request_settings.append(dict(info.model_settings or {}))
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
    assert request_settings == [{"timeout": INFER_REQUEST_TIMEOUT_SECONDS}]
    assert StepAttempt.system_queryset().get(step_run__run=run).effect_started_at is not None


def test_infer_config_rejects_a_nonobject_output_schema() -> None:
    with pytest.raises(PydanticValidationError, match="object root"):
        InferConfig.model_validate({
            "prompt_template": "List items",
            "output_schema": {"type": "array", "items": {}},
        })


def test_infer_schema_can_feed_a_map_definition() -> None:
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
                    "input": {
                        "data": {"from": "item"},
                        "label": {"from": "item", "path": ["title"]},
                    },
                    "config": {"agent": "agt_scripted", "prompt_template": "Write {input[title]}"},
                },
            },
        },
        "results": [{"from": "write", "when": ["done"]}],
    })

    assert definition is not None
    assert issues == []
    assert definition.output_schema("plan") == SECTION_SCHEMA
    assert definition.step("plan") is Infer


@pytest.mark.parametrize("first_failure", ["transient", "undecodable", "off_schema"])
def test_infer_retries_repeatable_failures_without_exposing_model_text(
    execution: Any,
    settings: Any,
    monkeypatch: Any,
    first_failure: str,
) -> None:
    actor, _deliveries = execution
    settings.ANGEE_INFERENCE_APPROVED_DEPLOYMENTS = None
    provider = make_provider(f"workflow-retry-{first_failure}", backend_class="stub_inference")
    with system_context(reason="test workflow retry model"):
        InferenceModel.objects.create(provider=provider, name="retry", is_default=True)
    calls = 0

    def infer(_model: Any, *args: Any, **kwargs: Any) -> InferenceResult:
        nonlocal calls
        calls += 1
        if calls == 1 and first_failure == "transient":
            raise TransientInferenceError("private provider failure")
        if calls == 1 and first_failure == "undecodable":
            raise InferenceOutputError(
                "private undecodable response",
                response=ModelResponse(parts=[TextPart("private model response")]),
                usage={"output_tokens": 4},
            )
        output = (
            {"sections": "private off-schema page text"}
            if calls == 1
            else {"sections": [{"title": "Recovered"}]}
        )
        return InferenceResult(ModelResponse(parts=[TextPart("private model response")]), {}, output)

    monkeypatch.setattr(InferenceModel, "infer", infer)
    monkeypatch.setattr(Infer, "retry", RetryPolicy(max_attempts=3, backoff=timedelta()))
    workflow = load_workflow(
        {
            "nodes": {
                "plan": {
                    "step": "infer",
                    "config": {"prompt_template": "Plan {input[topic]}", "output_schema": SECTION_SCHEMA},
                }
            },
            "results": [{"from": "plan"}],
        },
        key=f"retry-{first_failure}",
        actor=actor,
    )
    run = WorkflowRun.objects.start(workflow, actor=actor, input={"data": {"topic": "recovery"}})
    run_until(run)
    step_run = StepRun.system_queryset().get(run=run)

    assert step_run.waiting_kind == "time"
    assert not step_run.requires_duplicate_acknowledgement
    assert step_run.wait_reason == ""
    assert "private" not in str(step_run.output)
    assert runner.wake() == 1
    run_until(run)
    run.refresh_from_db()
    assert run.status == "succeeded"
    assert run.output == {"sections": [{"title": "Recovered"}]}
    assert calls == 2
    first = StepAttempt.system_queryset().get(step_run=step_run, number=1)
    expected = (
        InferenceDiagnostic.TEMPORARY_FAILURE
        if first_failure == "transient"
        else InferenceDiagnostic.INVALID_RESPONSE
    )
    assert expected.message in first.error


def test_mapped_conversation_label_is_bound_on_claim_but_not_while_queued(execution: Any) -> None:
    actor, _deliveries = execution
    workflow = load_workflow(
        {
            "nodes": {
                "write": {
                    "step": "map",
                    "body": {
                        "step": "start_conversation",
                        "input": {
                            "data": {"from": "item"},
                            "label": {"from": "item", "path": ["title"]},
                        },
                        "config": {"agent": "agt_unreached", "prompt_template": "Write {input[title]}"},
                    },
                }
            },
            "results": [{"from": "write"}],
        },
        key="mapped-conversation-label",
        actor=actor,
    )
    run = WorkflowRun.objects.start(workflow, actor=actor, input={"items": [{"title": "Retries"}]})
    run_until(run, node="write.body")
    body = StepRun.system_queryset().get(run=run, node_key="write.body")

    assert body.input == {}
    assert body.label == "Start conversation 1"
    assert runner.execute(body.pk)
    body.refresh_from_db()
    assert body.input == {"data": {"title": "Retries"}, "label": "Retries"}
    assert body.label == "Retries"
