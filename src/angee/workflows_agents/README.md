# Workflow agents

Two ways for a workflow to use an agent: a persisted conversation
(`start_conversation`, `close_conversation`) and one agent call that returns a
typed object (`agent_call`).

## Conversations

`start_conversation` is a DATABASE step over ACP's persisted session API. Config
selects an agent by public id and a plain `prompt_template`. The engine binds
JSON into input `data`; `str.format_map` exposes only `subject` (`type`, `sqid`)
and that JSON as `input`. For example: `Answer {subject[sqid]} in
{input[language]}.` No model instances or workflow rows enter the template.
The agent runtime renders the subject identity through `render_view_context`.
Tools read the subject under the agent service user's permissions.

Input may name a `session` to continue; omission opens a session whose user is
the run actor. Continuations must have the same agent and subject context. Output
names the exact `session` and completed `turn`, with `text` from `AgentTurn.text`.
An empty or whitespace answer selects `no_reply`; other answers select `done`.
Input may also bind a string `label`; a non-blank value names that mapped
conversation row once the row is claimed.

Config `grounding` may require evidence before a non-empty answer counts. For
example, `grounding: {search: [web_search], fetch: [fetch_url]}` names, for each
requirement, the tools that satisfy it, by the name the agent calls them. One
completed call to a named tool meets a requirement; failed calls beside it do not
count against it. The workflow authorizes the saved tool names and statuses
through `AgentTurn.tool_progress` as the run actor. A requirement that
names no tool asks nothing, which is the default, and an empty answer takes its
`no_reply` route without the check.

A completed call proves only that the named function tool returned without
raising during this turn. Each tool decides what counts as success, so a tool
used for grounding raises (`ModelRetry`, or FastMCP's `ToolError` in a
registered tool) on empty results or HTTP errors, and the prompt asks the agent
to search and fetch. Provider-native tools, such as a model's built-in web
search, are not saved as tool calls and cannot meet the policy.

An answer that leaves a requirement unmet fails the step with each unmet
requirement and every call the turn made, so a tool-name mismatch shows.
Operator Retry asks again with another turn whose prompt ends with that reason.
A continued session (input `session`) stays open when the run fails, so the
retry posts on it, and the reason keeps it from repeating the same prompt.

`AgentSession.post` queues `agents.run_session` after commit. The workflow watches
that turn and retains its ids in the checkpoint, so waking does not post again.
Only status changes wake the step; transcript flushes do not. A watch-only
registration observes the turn without adding an admission trigger source.
Config `timeout` defaults to the worker task time budget plus two minutes for
queueing. A pending turn is re-enqueued at most twice, with a fresh deadline for
each delivery. Celery expiry ends the previous delivery before a replacement
can execute, so queue backlogs do not accumulate executable copies. First
observation of a claimed turn (running or awaiting approval) starts a separate
execution deadline. Exhaustion or a claimed turn past its deadline cancels it as
the run actor and fails readably. Provider failure and Stop also fail. Operator Retry posts another turn
on the retained session while it remains open, or starts a new session after cleanup.

The run actor needs `call` on the agent, in either of two ways:

- an operator shares Call with the run actor: the agent's `caller`
  relation, through Share or `Agent.grant_record_access`;
- an addon declares it: a grants resource row whose resource is the agent, whose
  relation is `workflow_caller` and whose subject is the workflow row. This
  addon's `permissions.extends.zed` adds that relation to `agents/agent` and
  admits the people already allowed to start that workflow to `call` this agent.

  ```yaml
  rows:
    - resource: <addon>.<agent xref>
      relation: workflow_caller
      subject: <addon>.<workflow xref>
  ```

Either way the run actor opens and posts sessions and calls the agent without
agent-definition read or editing. Every execution also checks that the version's
publisher still holds `call` on the selected agent; system-installed versions
without a publisher follow the engine's trusted installation rule. Tool execution uses the
agent's distinct service user; its tool grants and record access remain required.
For comment responding, the workflow holds channel `replier` authority and the
agent holds only read access and read tools. Scheduling belongs to the
`workflows_posts` step that consumes the completed answer.

Sessions retain replay history for explicit continuation. Route completed
conversation output through `close_conversation` when finished; it invokes
`AgentSession.close` and forwards the completed answer. Route `no_reply` through
the same close step to release an empty conversation. Workflow
terminal transitions close all sessions the run created and cancel their open
turns. Deferred cancellation, including subject deletion, waits until its task
owns the run locks before cleanup. Explicitly continued sessions stay open;
cleanup cancels only open turns that this run created on them. Cleanup receivers
are idempotent, and each receiver's failure is logged and isolated in a savepoint
so the terminal write and other receivers can finish.

Native flow and recovery cases are in `tests/native_workflows_posts.py`, collected
through the `posts` profile of `tests/test_composed_workflows.py` on SQLite and PostgreSQL.

## Agent call

`agent_call` is an IO step that asks one agent once for a JSON object and
returns it as `{"output": <object>}`. It opens no session, keeps no history and
offers no tools, whatever tools the agent has selected. Config:

- `agent`: the agent's public id, as `start_conversation` selects it;
- `prompt_template`: plain format text over `subject` (`type`, `sqid`) and the
  bound `input` data, rendered as `start_conversation` renders it; the run needs
  a subject;
- `output`: a JSON schema of type object that the answer must satisfy;
- `fallback`: the object used when there is no valid answer; it must be valid
  under `output`.

For example, `output: {type: object, properties: {bill_in_text: {type:
boolean}}, required: [bill_in_text]}` with `fallback: {bill_in_text: true}`.
Publication refuses an `output` that is not an object schema and a `fallback`
it does not accept. The step's output schema nests `output` under `output`, so a
later node binds a field as `{from: <node>, path: [output, bill_in_text]}` and
publication checks that binding against the configured schema; schemas compare
by exact structure, so declare a bound field exactly as its consumer declares it.

Outcomes, both successful: `done` carries the model's answer; `no_answer`
carries the fallback when the agent is not running, has no model or no approved
deployment, the provider fails, the call times out, or the answer is not a JSON
object or does not match `output`. A warning note on the step says which. The
missing-model check runs first, so a fresh installed agent tells its operator to
select a model before provisioning it. The
step fails instead when the run actor or the version's publisher lacks `call`
on the agent (the share or the declared `workflow_caller` row described under
Conversations), or when the agent's runtime has no one-shot call.

The call goes through the agent runtime's `CallRunner`
(`AgentRuntime.call_runner_class`); the Pydantic AI runtimes provide it. It
runs as the agent's principal on the model `Agent.inference_model()` binds,
which checks the deployment again just before the request, with the agent's
instructions, one request (`retries=0`, `UsageLimits(request_limit=1)`) and the
restricted runtime's thinking-off and output cap. Pydantic AI's `StructuredDict`
checks only that the answer is an object, so the step validates it against
`output`. Usage is recorded through `InferenceModel.record_usage` for every
request, a rejected answer included. The step marks its effect before the
request. Its claim lasts ten minutes, because a local model may first have to
load or to finish the requests queued before this one; the request ends two
minutes before the claim does, and the step renews the claim before it settles.
A request that ends only seconds before its claim loses the settlement to a
busy database, and the engine then fails the run instead of settling the
fallback. It makes one attempt and is `effect_idempotent`: a step redelivered
after a lost worker asks the model again.

Cases are in `tests/test_agent_call.py`, on this addon's host with the
Pydantic AI runtime and a `FunctionModel`.
