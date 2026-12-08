"""Resource-reader role membership, independent of the MCP tool registry."""

from typing import Any

from rebac import ObjectRef, RelationshipTuple
from rebac.roles import ROLE_RELATION

from angee.base.grants import write_grants

RESOURCE_READER_ROLE = ObjectRef("agents/toolrole", "resource_reader")
"""Built-in bundle granted to successfully provisioned in-process agents."""


def sync_resource_reader_role(agent: Any) -> None:
    """Reconcile the default bundle with the agent's persistent tool policy."""

    if agent.user_id is None:
        return
    membership = RelationshipTuple(
        resource=RESOURCE_READER_ROLE, relation=ROLE_RELATION, subject=agent.principal_subject(),
    )
    if (
        agent.resource_reader
        and agent.lifecycle == "ready"
        and agent.runs_in_process
        and not agent.runtime_backend.native_read_tools_only
    ):
        write_grants(grants=[membership], origin="agents.resource_reader.role")
    else:
        write_grants(revocations=[membership], origin="agents.resource_reader.role")
