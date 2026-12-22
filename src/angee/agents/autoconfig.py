"""Settings fragments required by the agents addon."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TypedDict

from angee.agents.constants import RUN_SESSION_TASK, InferenceDeploymentApproval

TURN_SWEEP_SECONDS = 15
TURN_SWEEP_TASK = "agents.sweep_turns"

_Settings = TypedDict(
    "_Settings",
    {
        "ANGEE_JOB_INFLIGHT:append": dict[str, str],
        "ANGEE_JOB_KINDS:append": dict[str, str],
        "CELERY_BEAT_SCHEDULE:append": dict[str, dict[str, object]],
        "ANGEE_INFERENCE_BACKEND_CLASSES": dict[str, str],
        "ANGEE_INFERENCE_APPROVED_DEPLOYMENTS": Mapping[str, Sequence[InferenceDeploymentApproval]] | None,
        "ANGEE_AGENT_RUNTIME_CLASSES": dict[str, str],
        "ANGEE_SESSION_RECORDER_BACKEND_CLASSES": dict[str, str],
        "ANGEE_AGENT_PROTECTED_VIEW_RESOURCES": list[str],
        "ANGEE_MCP_TOOL_ACCESS": str,
        "ANGEE_OPENCODE_OAUTH_ENABLED": bool,
        "ANGEE_MCP_ACTOR_VERIFIER": str,
        "ANGEE_AGENT_CHAT_TOKEN_TTL": str,
        "ANGEE_RESOURCE_ENTRY_KIND_CLASSES:append": dict[str, str],
    },
)

SETTINGS: _Settings = {
    "ANGEE_JOB_INFLIGHT:append": {"agents": "angee.agents.jobs.inflight"},
    "ANGEE_JOB_KINDS:append": {TURN_SWEEP_TASK: "control", RUN_SESSION_TASK: "agent"},
    "CELERY_BEAT_SCHEDULE:append": {
        TURN_SWEEP_TASK: {
            "task": TURN_SWEEP_TASK,
            "schedule": float(TURN_SWEEP_SECONDS),
            "options": {"expires": TURN_SWEEP_SECONDS},
        },
    },
    # Inference providers select their backend with a provider-owned
    # ``backend_class`` field. ``manual`` lists no models; its catalogue is
    # hand-curated.
    "ANGEE_INFERENCE_BACKEND_CLASSES": {
        "manual": "angee.agents.backends.ManualInferenceBackend",
    },
    # Optional approval lock keyed by consumer-defined roles; its entries are
    # ``InferenceDeploymentApproval`` (``angee.agents.constants``). ``None`` leaves
    # every role unrestricted; once set, a role it does not name admits nothing.
    "ANGEE_INFERENCE_APPROVED_DEPLOYMENTS": None,
    # Addons contribute view resource types requiring an approved inference deployment.
    "ANGEE_AGENT_PROTECTED_VIEW_RESOURCES": [],
    # An agent selects its runtime (the program it is rendered into) with a
    # ``runtime_class`` field. The runtime owns how it consumes an inference
    # credential as container env and which operator service template renders it
    # (see ``angee.agents.runtimes``). ``none`` renders no service (workspace-only).
    "ANGEE_AGENT_RUNTIME_CLASSES": {
        "none": "angee.agents.runtimes.NoRuntime",
        "claude_code": "angee.agents.runtimes.ClaudeCodeRuntime",
        "opencode": "angee.agents.runtimes.OpenCodeRuntime",
    },
    # The tools whose conversations a ``SessionRecorder`` can import. Each vendor
    # addon adds its transcript format; ``none`` reads nothing.
    "ANGEE_SESSION_RECORDER_BACKEND_CLASSES": {"none": "angee.agents.recorders.RecorderBackend"},
    # OpenCode + Anthropic Personal-Plans OAuth is off by default: it needs a community
    # auth plugin in the opencode image (see its Dockerfile) and using a Pro/Max token in
    # OpenCode is against Anthropic's terms. Enable only on an image built with the plugin.
    "ANGEE_OPENCODE_OAUTH_ENABLED": False,
    # The agents addon owns the MCP catalogue, so it supplies the bearer→actor
    # verifier the base ``angee.mcp`` runtime calls: it matches an inbound bearer to an
    # ``agents.MCPServer.credential`` and resolves the agent actor (see ``mcp_verifier``).
    "ANGEE_MCP_ACTOR_VERIFIER": "angee.agents.mcp_verifier.resolve_actor",
    "ANGEE_MCP_TOOL_ACCESS": "angee.agents.grants.http_tool_names",
    # TTL of the per-actor chat route token minted by ``agentChatEndpoint`` (the
    # daemon caps it at 24h). The TTL policy lives here, not as a literal in the
    # resolver; mirrors ``ANGEE_OPERATOR_TOKEN_TTL`` for the GraphQL token.
    "ANGEE_AGENT_CHAT_TOKEN_TTL": "2h",
    # An internal MCP server's key is generated at load, never committed
    # (``angee.agents.resources.MCPServerKeyResourceKind``).
    "ANGEE_RESOURCE_ENTRY_KIND_CLASSES:append": {
        "agents.mcpserverkey": "angee.agents.resources.MCPServerKeyResourceKind",
    },
}
"""Django settings contributed when the agents addon is installed."""
