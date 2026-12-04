"""Agent runtime declaration for the in-process pydantic-ai loop."""

from __future__ import annotations

from angee.agents.runtimes import AgentRuntime
from angee.integrate.credentials import CredentialKind


class PydanticAIRuntime(AgentRuntime):
    """Run persisted chat turns and one-shot agent calls inside the worker with pydantic-ai."""

    key = "pydantic"
    label = "In-process (pydantic-ai)"
    icon = "robot"
    service_template_name = ""
    session_runner_class = "angee.agents_runtime_pydantic.runner.PydanticAISessionRunner"
    call_runner_class = "angee.agents_runtime_pydantic.runner.PydanticAICallRunner"
    bounded_chat = False
    supported_credential_kinds = frozenset({CredentialKind.STATIC_TOKEN, CredentialKind.OAUTH})


class RestrictedPydanticAIRuntime(PydanticAIRuntime):
    """Use an approved deployment and selected native read tools within tighter budgets."""

    key = "pydantic_restricted"
    label = "In-process (pydantic-ai, restricted)"
    inference_approval_role = "protected_chat"
    native_read_tools_only = True
    bounded_chat = True
