"""Settings fragments required by the pydantic-ai runtime addon."""

from __future__ import annotations

SETTINGS = {
    "ANGEE_AGENT_RUNTIME_CLASSES.pydantic": "angee.agents_runtime_pydantic.runtime.PydanticAIRuntime",
    "ANGEE_AGENT_RUNTIME_CLASSES.pydantic_restricted": (
        "angee.agents_runtime_pydantic.runtime.RestrictedPydanticAIRuntime"
    ),
    "ANGEE_IMPL_KEY_REMEDIES.ANGEE_AGENT_RUNTIME_CLASSES.pydantic_user": (
        "Copy the migration template from angee/agents/compose_migrations/agents/ "
        "into the host's native agents history and pin it to the host's agents leaf. "
        "Use agent_principals.py if the agent-principals upgrade is pending, or "
        "agent_runtime_history.py if that upgrade was already applied. "
        "Apply it through the host's migration job."
    ),
}
"""Django settings contributed when the pydantic-ai runtime is installed."""
