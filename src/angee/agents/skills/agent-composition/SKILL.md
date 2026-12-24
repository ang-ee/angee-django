---
name: agent-composition
description: "Composes an agent in an Angee addon: the Agent row as a resource, its service-user subject (reach = grants), runtime_class and AgentRuntime, InferenceProvider backend_class and vendor backends, MCP servers, tool grants and Skill sources, provisioning verbs, ACP sessions and FakeRunner tests."
---

# Agent Composition

The reference example is `examples/src/example/notes/resources/demo/095_agents.agent.yaml`; `angee.agents` owns the
catalogue, the subject model and the seams; runtime and vendor addons own their implementations. Tool authoring is the
[mcp-tools](../../../mcp/skills/mcp-tools/SKILL.md) guide.

## Use when

- "Add / seed an agent for `<purpose>`" or "give the `<name>` agent access to `<records>`."
- "Add a runtime for `<program>`" or "add inference backend `<vendor>`."
- "Attach skills / MCP tools to an agent" or "let a workflow talk to an agent."
- "Provision / chat with the agent in tests."
- Not for tool bodies (`mcp-tools`), credentials (`angee.integrate`), or the stack's operator (`angee-runtime`).

## Owners

| File or module | Owns | Reference |
|---|---|---|
| `<addon>/resources/<tier>/NNN_agents.agent.yaml` + `pyproject.toml [tool.angee.resources]` | the agent row and its catalogue dependencies | `examples/src/example/notes/resources/demo/095_agents.agent.yaml`, `[[tool.angee.resources.demo]]` in `notes/pyproject.toml` |
| `src/angee/agents/models.py` | `Agent` (`principal_subject`, `runtime_backend`, `provision_blocker`, `mcp_config`), `Skill`, `MCPServer`, `MCPTool`, `InferenceProvider`, `InferenceModel` (`choose`, `usable`, `require_usable`, `approvals_for`, `infer`, `embed`, `record_usage`), `InferenceRole`, `inference_model_field`; `checks.py` `check_approved_deployments`, `AgentSession`, `AgentTurn` (`tool_calls`) | docstrings |
| `src/angee/agents/runtimes.py`; `agents_runtime_pydantic/runtime.py` | `AgentRuntime`, `NoRuntime`, `OpenCodeRuntime`, `ClaudeCodeRuntime`, `operator_secret_ref`; `PydanticAIRuntime`, `RestrictedPydanticAIRuntime` | docstrings |
| `src/angee/agents/backends.py`, `sdk_backends.py`; vendor `agents_integrate_*/backend.py` | `InferenceBackend` (`chat`, `embed`, `embedding_model`, `TransientInferenceError`), `ManualInferenceBackend`; `SDKInferenceBackend`; `AnthropicInferenceBackend` (`agents_integrate_anthropic/backend.py`) | module docstring |
| `src/angee/agents/autoconfig.py`; runtime/vendor `autoconfig.py` | `ANGEE_INFERENCE_BACKEND_CLASSES`, `ANGEE_AGENT_RUNTIME_CLASSES`, `ANGEE_INFERENCE_APPROVED_DEPLOYMENTS`, `ANGEE_MCP_ACTOR_VERIFIER`, `ANGEE_MCP_TOOL_ACCESS`, `ANGEE_AGENT_PROTECTED_VIEW_RESOURCES`, `ANGEE_AGENT_CHAT_TOKEN_TTL` (`SETTINGS`); contributed keys (`SETTINGS` in `agents_runtime_pydantic/autoconfig.py`, `agents_integrate_anthropic/autoconfig.py`) | comments |
| `src/angee/agents/models.py`; `grants.py`, `permissions.zed`; `agents_runtime_pydantic/toolsets.py` | `MCPServerManager.builtin`, `MCPToolManager.sync_builtin`, `MCPToolManager.authorization_ids`; `tool_grant_ref`, `allowed_tools`, `sync_resource_reader_grants`; `agents/agent`, `agents/toolrole`, `agents/tool_grant` definitions; `ToolGrantAccess`, `toolsets_for_session` | docstrings, zed comments |
| `src/angee/agents/models.py` | `Skill.parse_manifest`; `SkillManager.sync_from_source` | docstrings |
| `src/angee/agents/runners.py`, `sessions.py`, `tasks.py`, `acp_server.py`, `protocol.py` | `SessionRunner`, `TurnOutcome`; `run_next_turn`; `run_session`; ACP mappings; `ACP_PATH` | docstrings |
| `src/angee/agents/provisioning.py` | `provision_agent`, `adopt_agent`, `replace_agent`, `reprovision_agent`, `deprovision_agent`, `ProvisioningError` | module docstring |
| `src/angee/agents/testing/` | concrete `Agent`, `InferenceProvider`, `InferenceModel`, `Skill`, … (`models.py`); `FakeRunner`, `runner` fixture, `update_chunk`, `tool_call_updates` (`drivers.py`) | the `tests/test_agents.py` module docstring |

## Reuse first

- An `Agent` row (resource or console) before any code: instructions, model, workspace template, runtime, servers, skills are data.
- `Agent.principal_subject()` + `actor_context` for anything done *as* the agent; `agent.owner` only manages the definition.
- `InferenceModel.infer` / `objects.choose(actor, role, model=, configured=)` / `require_usable` for one-shot inference from domain code; never a vendor client.
- A `StrEnum` role with `accepted_model_uses` (`InferenceRole`, as `ExtractionRole`), stated once; `inference_model_field(role)` on a step's config or run input for its picker; `choose` decides run, then step, then catalogue default, where the model is used.
- `ServiceUserMixin` (`src/angee/iam/models.py`) — `Agent` composes it: `Agent.save` calls `sync_service_user()`; delete receivers call `deactivate_service_user()` (`deactivate_agent_service_user` in `signals.py`).
- `integrate.Credential` and `integrate_vcs.Source`/`Template` for secrets, skill sources and workspace templates.
- `workflows_agents` step `start_conversation` (`src/angee/workflows_agents/steps.py`) when a workflow needs a turn (its run closes the conversation when it finishes);
  its `grounding` config (`GroundingPolicy`) when the answer must follow completed search or fetch calls.
- `AgentTurn.tool_calls(*names)` to read named ACP calls including unknown outcomes. Use `tool_progress(actor=...)` for the author's progress, including unnamed historical openings. Reserve the raw journal for forensic inspection.
- Upstream: pydantic-ai (`Model`, toolsets, `UsageLimits`), `agent-client-protocol` SDK, FastMCP — [Stack](../../../../../docs/stack.md#backend): the pydantic-ai-slim, agent-client-protocol and FastMCP rows.

## Steps

1. **Decide what is data and what is code.** A new agent, its prompt, model, tools and skills are an `Agent` row (step 2).
   Code is needed only for a new runtime (step 4), a new inference backend (step 5) or new tools (`mcp-tools`).
   **Owner rule:** [Repository role](../../../../../AGENTS.md#repository-role); product agents live in the consumer addon's resources.

2. **Declare the agent row as a resource.** Nested `_meta`/`rows` form, because `Agent` has a `model` field:

   ```yaml
   _meta: {model: agents.Agent}
   rows:
     - _xref: agent_demo
       fields:
         name: Demo Agent
         owner: iam.user_admin
         instructions: |
           You are a helpful coding agent working in /workspace.
         model: agents_integrate_anthropic.model_claude_demo
         workspace_template: notes.tpl_agent_default
         runtime_class: claude_code
         mcp_servers: [agents.mcp_angee]
   ```

   `pyproject.toml` lists the file with `depends_on` on the vendor model file and `agents:demo/020_agents.mcpserver.yaml`
   (`notes/pyproject.toml`); `AgentResource` syncs the built-in tool catalogue before tool selections resolve (`resources/__init__.py`).
   **Owner rule:** row mechanics belong to `angee-resources`; an agent installed without an owner waits for an administrator
   transfer (`Agent` docstring).

3. **Treat the service user as the subject.** `Agent.save` keeps a `kind=service` user in `agent.user`; `principal_subject()` is
   the actor for turns, tool calls and workflow conversations, with the grants on that user
   (`tool_grant.assignee` follows `agents__user`). To widen reach, grant the service user (`grant_record_access`, group membership,
   a role), never the owner. **Owner rule:** [REBAC](../../../../../docs/backend/guidelines.md#rebac), "One user identity for
   authorization and attribution"; [Glossary: Agent](../../../../../docs/glossary.md#backend).

   Use `pydantic_restricted` for selected native read tools and bounded execution
   on an explicitly approved model. This profile excludes HTTP bearers, remote
   tools, writes, tools requiring per-call approval, and native tools whose
   `openWorldHint` is not explicitly `false`. Every native tool declares the
   hint; the GraphQL tool compiler supplies the closed-world default. Declare
   the deployment's `model`, `provider`, `backend`, `native_model` and
   `endpoint` under `protected_chat` in
   `ANGEE_INFERENCE_APPROVED_DEPLOYMENTS`. Runtime
   `inference_approval_role` chooses that policy. The worker and every tool
   still act under the agent's service principal.

   Templates have `is_template: true`. Grant `instantiator` to people or
   groups who may call `AgentManager.create_from_template`. The factory creates
   a draft with a new service identity and curated catalogue defaults. Grant
   data access explicitly to each instance principal. An owner can use the
   same provision action for an in-process draft. External deployments are
   provisioned by platform administrators.

   A view envelope contains the resource type and selected public IDs.
   Addons contribute canonical types through
   `ANGEE_AGENT_PROTECTED_VIEW_RESOURCES:append` when even those identities
   require an approved destination.

4. **Select or add a runtime.** `runtime_class` is an `ImplClassField(AgentRuntime)` keyed by `ANGEE_AGENT_RUNTIME_CLASSES`
   (`none`, `claude_code`, `opencode` from agents; `pydantic` and `pydantic_restricted` from `agents_runtime_pydantic`). A runtime owns the operator
   service template, credential-to-env mapping (`auth_env`), the model-handle convention and, for in-process runtimes, a
   `session_runner_class`:

   ```python
   from angee.agents_runtime_pydantic.runtime import PydanticAIRuntime

   class ChatRuntime(PydanticAIRuntime):
       key = "chat"
       label = "In-process chat"
   ```

   A new runtime is its own addon contributing `"ANGEE_AGENT_RUNTIME_CLASSES.<key>"` in `autoconfig.py` and a `SessionRunner`
   implementing `run_turn` (`runners.py`). The runner states the current date on every model request with
   `render_current_date` (`context.py`) in Django's current time zone, resolved on the task thread: the project's
   `TIME_ZONE` unless a caller activated one. The Pydantic AI runner sends it as the named dynamic instruction
   `current_date`, appended on change: stored history keeps it in trusted instruction baseline and delta parts, never
   in a user prompt part or the agent's instructions. A runner that trims the history a request is sent does it in
   `before_model_request`, which Pydantic AI settles the instruction prefix against, never in `prepare_model_request`.
   **Owner rule:** the registry field selects behaviour over one persisted shape
   ([Rules](../../../../../docs/backend/guidelines.md#rules), "Choosing how a row selects per-variant behaviour").

   To extend the Pydantic AI loop, point `session_runner_class` at a subclass of
   [`PydanticAISessionRunner`](../../../agents_runtime_pydantic/runner.py). Extend the tuples from
   `super().agent_capabilities()` and `super().agent_output_type()` to keep the defaults.
   Both hooks install [trusted deployment code](../../../agents_runtime_pydantic/README.md#trust-boundary).
   Callable output tools run without tool admission.

5. **Select or add inference.** An `InferenceProvider` (an `integrate.Integration` child) selects `backend_class` from
   `ANGEE_INFERENCE_BACKEND_CLASSES`; the backend lists `InferenceModel` rows; `agent.model` points at one and
   `inference_credential` overrides the provider's credential. A vendor addon subclasses `SDKInferenceBackend`, sets
   `api_key_env`, client paths and `transient_error_paths`, and contributes `"ANGEE_INFERENCE_BACKEND_CLASSES.<key>"`
   (`SETTINGS` in `agents_integrate_anthropic/autoconfig.py`). **Owner rule:** `InferenceBackend` owns endpoint and transient-error
   classification, vendor addons SDK and transport policy ([Stack](../../../../../docs/stack.md#backend), pydantic-ai row).

6. **Attach tools and skills.** `mcp_servers`/`mcp_tools` select catalogue rows; the built-in `agents.mcp_angee` server is
   synced from the registered FastMCP tools (`MCPToolManager.sync_builtin` in `models.py`). The native `agents/tool_grant`
   definition derives `use` from `mcp_tools` selections and accepts explicit grants where the runtime admits them.
   `ToolGrantAccess` rechecks use per call. Skills are `Skill` rows discovered from an `integrate_vcs.Source`
   with `source_kind="skill"` (`SkillManager.sync_from_source`, SKILL.md frontmatter) and selected through `Agent.skills`;
   the operator mounts them. **Owner rule:** `angee.mcp` owns registration (`tool_registrar` in `src/angee/mcp/server.py`), agents the
   catalogue and grants; tool bodies are authored with [mcp-tools](../../../mcp/skills/mcp-tools/SKILL.md).

7. **Provision through the verbs.** `provision_agent`, `adopt_agent`, `replace_agent`, `reprovision_agent`, `deprovision_agent`
   take a saved `Agent`, return the outcome message and raise `ProvisioningError` on refusal; the GraphQL actions resolve
   the agent and format `ActionResult`. `Agent.provision_blocker()` says why one may not start; `lifecycle` moves through
   `StateTransitions`; secrets reach containers as `operator_secret_ref` placeholders, never values. **Owner rule:** the
   operator daemon owns instances, `provisioning.py` the orchestration (module docstring); stack operations are `angee-runtime`.

8. **Converse over ACP.** `AgentSession`/`AgentTurn` persist the chat; `run_session` (`tasks.py`) calls `run_next_turn`, which
   runs one claimed turn outside the transaction under the agent principal through the runtime's
   `SessionRunner.run_turn`. Enter `async with emit.runner(deadline) as work` first in the runner task.
   Delegate `runner` and `require_live` through sink wrappers. Put catalogue queries, credential refresh,
   model setup and all work inside `async with work`. Call `emit.require_live()` between blocking phases
   before starting the next external operation. For model binding that can refresh credentials, use
   `with credential_liveness.set(emit.require_live)` from `angee.integrate.credentials`.
   Enter and exit the runner in the same task. The sink starts one cleanup budget for all exits when
   a terminal cause is recorded and owns cooperative cancellation. Use an outer `AsyncExitStack`
   inside the runner to tear the model down after work. Publish buffered final text only after
   successful teardown, before leaving the runner. See the [runner](../../../agents_runtime_pydantic/runner.py)
   and [turn lease limits](../../README.md#turn-leases).
   Use the supplied [SessionUpdateSink](../../runners.py) for progress, pending proposals and results.
   Call `emit.checkpoint()` just before each model request. After argument validation call
   `admission = emit.open_call(call_id, title=tool, raw_input=args)`. Only this method records
   `in_progress`. Finish blocking preparation, then call
   `emit.dispatch(admission, call_id=call_id, tool=tool, args=args)` once before the effect.
   Only an identified SDK-internal read such as tool search can use `internal=True`
   and finish without dispatch. A skipped application function cannot report completion.
   Keep admission and execution within the handler's lifetime.
   Use the original identifiers and validated arguments throughout. Native writers call
   `emit.guard_mutation(admission=admission)` just before commit.
   Report unconfirmed calls as `failed` with `_meta["angee/outcome"] = "unknown"`.
   Call `emit.record_usage` as soon as the provider confirms counters, inside the native
   result iterator before any await or cleanup can interrupt the run.
   Let `angee.agents.runners.TurnStopped` propagate and finish emissions before returning.
   [TurnExecution](../../sessions.py) owns the journal and admission. `run_next_turn` owns settlement retries.
   Stop a group through `session.stop_turns`. A running turn stays `STOPPING` until acknowledged or expired
   by `agents.sweep_turns`. See [tool effects and recovery](../../README.md#tool-effects).
   The WebSocket route is `ACP_PATH` (`acp_server.py`).
   Sessions grant reader, contributor and inspector access independently of agent Call.
   The contributor can post and stop work. The creator manages sharing and closure.
   Committed direct grant and group membership changes refresh attached sessions.
   Earlier prompts stay with the conversation after a participant loses access.
   Both ACP versions consume inspection, updates, failure and notice from
   `AgentTurn.acp_projection` for live updates and replay. Readers receive settled replies, safe tool status, expressly
   published sources and a generic failure message. Inspect grants access to
   reasoning, tool details and saved failure diagnostics. A native
   `GraphQLTool` can opt into source
   publication with `result_metadata={"angee/sources": ("references", "queries")}`.
   Record links are filtered through the viewer's current source access. Each
   query link declares a non-empty private `requires_read` list of evidence
   identities covering its operands and source. Only viewers who can read every
   required record receive the link.
   **Owner rule:** agents owns the seam, runtime addons the loop (`runners.py` docstring); the SDK owns protocol and schemas
   ([Stack](../../../../../docs/stack.md#backend), agent-client-protocol row).

9. **Test with the composed models.** Use `FakeRunner` and the `runner` fixture in
   [testing/drivers.py](../../testing/drivers.py) for the runtime boundary.
   For manual execution in tests, retain the claim from `drivers.claim(session)`, pass it to
   `drivers.append` and `session.settle_turn`, and compare their result enums by identity.
   Use `RecordingSink` for direct runner tests. Use `drivers.make_claimed_row`
   for fixtures that need a stamped running or stopping turn. `drivers.freeze_current_date` fixes the date a
   request states without stopping Django's clock or the database clock that turn leases read.
   See `test_flush_and_final_batch_check_the_agent_principal` in [test_agent_sessions.py](../../tests/test_agent_sessions.py)
   and the [ACP socket tests](../../../agents_runtime_pydantic/tests/test_agents_acp.py).
   Follow the [source-addon test model rules](../../../../../docs/checks.md#source-addon-test-models).

## Do not

- Acting as `agent.owner` or under `system_context` for the agent's work: `principal_subject()` ([REBAC](../../../../../docs/backend/guidelines.md#rebac)).
- A `kind` column, dotted path or per-agent branch to pick a runtime or backend: `runtime_class`/`backend_class` registries ([Rules](../../../../../docs/backend/guidelines.md#rules)).
- A vendor SDK import or product OAuth client in `angee.agents`: the vendor backend addon (the `backends.py` module docstring, "Vendor-neutral").
- A secret value in a row, config file or browser payload: `operator_secret_ref` and the operator secret store (`runtimes.py`).
- Check tool grants at each call through `agents.grants.allowed_tools`. The catalogue owns approval requirements, and transports without an approval channel exclude those tools.
- An agent-local FastMCP server or tool table: the addon `mcp_tools.py` registrar (`tool_registrar` in `src/angee/mcp/server.py`).
- Running a turn inside `transaction.atomic` or retrying a crashed turn: `run_next_turn` refuses, no delivery reclaims (`run_next_turn` and the `sessions.py` module docstring).
- Creating agents with `Agent.objects.create` in seeds or commands: a resource row (`AgentResource`, `resources/__init__.py`).
- A caveated subject in the agents zed: `angee.E024` (`check_rebac_caveats` in `src/angee/base/checks.py`); field-backed conditional relations.

## Verify

Done means: the resource loads an `Agent` with `lifecycle=draft` and a `kind=service` user; registry checks for
`runtime_class`/`backend_class` are clean (`angee.E001`-`angee.E005`); `provision_blocker()` is `None` once a usable
credential is set; a `FakeRunner` turn settles `completed` with every captured actor equal to `principal_subject()`.

- In a lane, run focused modules on the [isolated addon test hosts](../../../../../docs/checks.md#isolated-addon-test-hosts)
  for `angee.agents` and `angee.agents_runtime_pydantic`, plus Ruff, mypy and `tests/test_layering.py`
  under [Python and composition contracts](../../../../../docs/checks.md#python-and-composition-contracts).
- Only on integrated `src`: provisioning against the running operator, the ACP socket through the stack, console pages and
  codegen — [composition and schema](../../../../../docs/checks.md#composition-and-schema); the agents GraphQL campaigns are
  among the heaviest CI files ([what CI actually runs](../../../../../docs/checks.md#what-ci-actually-runs)).
- Loop: [slice](../../../../../.agents/skills/slice/SKILL.md#workflow). False greens: `FakeRunner` and pydantic-ai's `TestModel`
  prove persistence and the loop, not vendor transport; a green lane never provisions.

## Pitfalls

- The agent YAML must use the nested `_meta`/`rows` form: the flat form's reserved `model` key collides with `Agent.model` (`095_agents.agent.yaml` header).
- Deleting an agent requires teardown and stopped turns on every collector path; deleting its owner only clears `owner` (`models.py` docstring).
- A configured `ANGEE_INFERENCE_APPROVED_DEPLOYMENTS` fails closed for a role it does not name or a deployment no entry matches, and a malformed one fails `agents.E001` at startup (`InferenceDeploymentApproval` in `constants.py`).
- Chat requires an active session user and the agent's `call` permission. The operator transport also requires platform-admin membership (`AgentRuntime.allows_chat_for` in `runtimes.py`).
- OAuth credentials are runtime-specific: a runtime lists its `supported_credential_kinds` and refuses the rest up front (`AgentRuntime.supports_credential` in `runtimes.py`).
- `inference_credential` overrides the provider chain only when set; provisioning is refused while the credential carries no secret (`095_agents.agent.yaml` header).

## Read next

- [REBAC](../../../../../docs/backend/guidelines.md#rebac), [Rules](../../../../../docs/backend/guidelines.md#rules), [Integration and worker contracts](../../../../../docs/backend/guidelines.md#integration-and-worker-contracts)
- [Glossary: Backend](../../../../../docs/glossary.md#backend) (Principal, Service account, Agent, Backend class), [Stack](../../../../../docs/stack.md#backend)
- [Workflows README](../../../workflows/README.md) for `workflows_agents` conversations
- Skills: `mcp-tools`, `angee-resources`, `angee-permissions`, `workflow-definitions`, `angee-runtime`, `slice`

## Sources

<!--
Docs: docs/glossary.md #backend (Backend class, Implementation, Agent entries); docs/backend/guidelines.md #rules (implementation-registry bullets), #direct-record-access; docs/stack.md #backend (pydantic-ai, anthropic, FastMCP rows); docs/checks.md #source-addon-test-models, #browser-verification; AGENTS.md.
Code: src/angee/agents/{pyproject.toml, autoconfig.py, apps.py, models.py, runtimes.py, backends.py, sdk_backends.py, runners.py, sessions.py, tasks.py, protocol.py, acp_server.py, grants.py, mcp_verifier.py, provisioning.py (def list + docstring), resources/__init__.py, context.py (def list), permissions.zed, signals.py, testing/models.py, testing/drivers.py (def list)}; src/angee/agents_runtime_pydantic/{pyproject.toml, autoconfig.py, runtime.py, runner.py, toolsets.py}; src/angee/agents_integrate_anthropic/{autoconfig.py, backend.py}; src/angee/workflows_agents/steps.py; src/angee/mcp/server.py; src/angee/iam/models.py (ServiceUserMixin); examples/src/example/notes/{pyproject.toml, resources/demo/095_agents.agent.yaml, mcp_tools.py}; src/angee/agents/tests/{test_agents.py, test_agent_sessions.py}.
Runtime tests in src/angee/agents_runtime_pydantic/tests/{test_agents_runtime_pydantic.py, test_agents_acp.py, test_agent_tooling.py}.
Setup and chat entry are documented in src/angee/agents/README.md. Tool authoring is owned by src/angee/mcp/skills/mcp-tools/SKILL.md.
Mismatches: none found between docstrings and the cited code.
-->
