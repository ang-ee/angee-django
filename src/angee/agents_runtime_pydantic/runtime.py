"""Agent runtime declaration for the in-process pydantic-ai loop."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from angee.agents.runtimes import AgentRuntime
from angee.integrate.credentials import CredentialKind

if TYPE_CHECKING:
    from pydantic_ai.settings import ModelSettings

    from angee.agents.models import InferenceModel

MAX_RESTRICTED_OUTPUT_TOKENS = 2_048


class PydanticAIRuntime(AgentRuntime):
    """Run persisted chat turns inside the task worker with pydantic-ai."""

    key = "pydantic"
    label = "In-process (pydantic-ai)"
    icon = "robot"
    service_template_name = ""
    session_runner_class = "angee.agents_runtime_pydantic.runner.PydanticAISessionRunner"
    bounded_chat = False
    supported_credential_kinds = frozenset({CredentialKind.STATIC_TOKEN, CredentialKind.OAUTH})


class RestrictedPydanticAIRuntime(PydanticAIRuntime):
    """Use an approved deployment and selected native read tools within tighter budgets."""

    key = "pydantic_restricted"
    label = "In-process (pydantic-ai, restricted)"
    inference_approval_role = "protected_chat"
    native_read_tools_only = True
    bounded_chat = True

    def model_settings(self, model: InferenceModel) -> ModelSettings | None:
        """Turn thinking off and cap output below the provider's and the model's own limits."""

        provider: Any = model.provider
        settings = cast("ModelSettings", provider.backend.request_settings({"thinking": False}) or {})
        settings["max_tokens"] = min(
            settings.get("max_tokens") or MAX_RESTRICTED_OUTPUT_TOKENS,
            model.max_output_tokens or MAX_RESTRICTED_OUTPUT_TOKENS,
            MAX_RESTRICTED_OUTPUT_TOKENS,
        )
        return settings
