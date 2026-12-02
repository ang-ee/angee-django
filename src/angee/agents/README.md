# Agents and Angee home

The Agents addon installs **Angee**, a configurable chief-of-staff assistant,
and declares the `agents.home` dashboard at `/dashboards/addon/agents.home`.
**Agents → Angee** opens it, and it is the default landing destination when
the person and their selected app have no higher-priority home. The dashboard
catalogue remains available in navigation.

The dashboard greets the signed-in person by name and uses the existing ACP
chat and conversation history. Home resolves the assistant by its stable
`agents.angee` install resource, which preserves its identity across renames
and updates to other agents. Home conversations carry no current view.

Installation leaves the model and runtime unconfigured and adds no tool or
business grants. An administrator opens **Set up Angee**, selects a runtime
and model, configures the intended tools, and provisions the agent in the
native agent form. Install reloads preserve those edits, including tool
selections, and the assistant's customized name and instructions.

In the general `pydantic` runtime, granted built-in shortcuts appear immediately.
The model uses tool search for other available tools, independently of the
generated resource reader bundle. The `pydantic_restricted` runtime exposes
selected native read tools directly. Both runtimes execute native tools as the
agent's service user. Remote tools in the general runtime can use the configured
credential for their MCP server. [Toolset implementation](../agents_runtime_pydantic/toolsets.py)

Home offers setup to people with write access. An active person needs Chat
access to a running Angee to open a conversation. Angee's owner or a platform
administrator can share Chat access. Call opens a new session. A reader or
contributor can open a shared session from the same Django login. A session's
inspector grant controls its raw execution data. Container chat requires
platform-admin membership.
[Agent permissions](permissions.zed)

See the [agent composition guide](skills/agent-composition/SKILL.md) for runtimes,
models, tool selection, permissions and resource declarations.
