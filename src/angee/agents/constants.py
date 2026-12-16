"""Django-free contracts of the agents addon: tool catalogue identities and the approval grammar.

Settings composition imports this module, so it holds no model imports.
"""

from typing import Annotated, NotRequired, TypedDict

from pydantic import AfterValidator, ConfigDict, StrictStr, with_config

RUN_SESSION_TASK = "agents.run_session"

BUILTIN_MCP_ANGEE = "angee"
"""MCPServer.config.builtin discriminator for this process's tool registry."""


def normalize_endpoint(url: str) -> str:
    """Return the canonical form of an inference endpoint: no surrounding space or trailing slash."""

    return url.strip().rstrip("/")


@with_config(ConfigDict(extra="forbid"))
class InferenceDeploymentApproval(TypedDict):
    """One entry of ``ANGEE_INFERENCE_APPROVED_DEPLOYMENTS``, the optional approval lock keyed by role.

    ``backend`` (the provider's backend key), ``native_model`` (the provider's own
    model id) and ``endpoint`` name a deployment stably, so an entry can be written
    before its catalogue rows exist; ``endpoint`` is normalized as the deployment's
    is. ``model`` and ``provider`` optionally pin the entry to those rows' public
    ids: pin ``provider`` to bind one provider account. A deployment is approved
    when every key of one of its role's entries equals its identity.
    """

    backend: StrictStr
    native_model: StrictStr
    endpoint: Annotated[StrictStr, AfterValidator(normalize_endpoint)]
    model: NotRequired[StrictStr]
    provider: NotRequired[StrictStr]


HOME_AGENT_XREF = "agents.angee"
