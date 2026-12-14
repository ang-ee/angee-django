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
selected, approval-free native read tools directly only when their
`openWorldHint` is explicitly `false`. Every native tool declares that hint;
the GraphQL tool compiler supplies the closed-world default. Both
runtimes execute native tools as the agent's service user. Remote tools in the
general runtime can use the configured credential for their MCP server.
[Toolset implementation](../agents_runtime_pydantic/toolsets.py)

Home offers setup to people with write access. An active person needs Chat
access to a running Angee to open a conversation. Angee's owner or a platform
administrator can share Chat access. Call opens a new session. A reader or
contributor can open a shared session from the same Django login. A session's
Inspect access reveals emitted reasoning and named tool activity, including
inputs and outputs, in live and replayed native chat. Other readers see tool
progress and the settled reply. Source links require read access to the
underlying records in either projection. Container chat requires platform-admin
membership.
[Agent permissions](permissions.zed)

The session's access panel uses the agent's service user. The current-view
check uses fresh record Read permissions and the session's inference deployment
policy. An attachment carries view identity. It does not grant access. On
lists the check covers selected records, when available. Agent managers can
browse the direct and group grants whose records and source groups they can
read. Other access can come from permission policy or grants the viewer cannot
see. Sharing a record uses the viewer's native Share permissions and applies
to all sessions of the agent.

Session settings apply to one native conversation. The creator or an agent
operator can turn eligible tools off and back on between turns. Turning a tool
on restores its existing eligibility, including approval requirements. An
administrator with session edit access can select a text inference model or
resume inheriting the agent default. The runtime checks the selected deployment
and uses that model's provider and settings. When the provider differs from
the agent default's provider, it uses the selected provider's own credential.
A provider backend declares in-process chat support through
`InferenceBackend.supports_native_chat`. The SDK-backed providers enable it.

See the [agent composition guide](skills/agent-composition/SKILL.md) for runtimes,
models, tool selection, permissions and resource declarations.

## Turn execution and recovery

Each session runs one turn at a time. [Claim and settlement](models.py) check
the attempt number, private token and current service user's write access.
The [worker](sessions.py) freezes each update when the runtime emits it.
It can save deeply nested tool output in a progress flush or with the answer.
If a database acknowledgement is lost, the worker checks any saved overlap
before appending the remaining updates. It can retry saving the result
within the task's time reserve without repeating inference or tool calls.
On PostgreSQL, each settlement attempt uses
[`angee.base.transactions.database_timeout`](../base/transactions.py) to
limit statement duration and lock waits within the transaction.

If an update cannot be frozen, the worker keeps earlier pending updates and
fails the turn. A runtime cannot turn a rejected write into a successful
reply by catching the error. Returning while a flush is still in progress
also fails the turn, leaving the in-flight write to its original writer.

The last updates, answer, usage and session state commit together. A separate
status notification lets ACP clients read the result even if the channel
cannot encode a progress event. If the database rejects the content, the
worker records the failure with valid integer usage counters and releases
the session for the next turn.

Stop and Close cancel immediately. Updates emitted before the worker observes
cancellation can still arrive. A late answer cannot replace the cancellation
or change usage or replay history. Stop releases a turn left running by a
crashed worker. If a commit succeeds but its queue notification is lost, a
queued turn can wait until the next post wakes the session.

## Rolling upgrade

Hosts with Agents need one [project migration](../../../docs/composer.md#project-migration-history).
After composition, generate it with `manage.py makemigrations agents` on a
host that authors history. Review the two added columns. The database default
of zero on `attempt` lets older processes insert rows. A null `claim_token`
leaves an existing running turn with its original worker until it finishes or
someone stops it.

On PostgreSQL, validating `attempt >= 0` can scan the turn table under
`ACCESS EXCLUSIVE`. Time the migration on a populated copy to size the
deployment window. Run `manage.py migrate` at low traffic **before restarting
any process**. Web and worker processes can then restart in any order.
No data migration or stack re-render is required.
