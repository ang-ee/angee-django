# Workflow agents

Two ways for a workflow to use an agent: a persisted conversation where the
agent can use its tools (`start_conversation`) and one agent call without tools
(`agent_call`). Both share `AgentStep`: the agent, the prompt template, named
`inputs` and an `output` object schema. `agent_call` requires `output`; with it,
`start_conversation` ends the turn on a matching object instead of text.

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

`AgentSession.post` reserves a delivery when the turn reaches the head of
an idle queue. The workflow watches changes to turn status and keeps the
session and turn ids in its checkpoint. Transcript updates do not wake the
step. The watch adds no admission trigger source.

A post binds its turn to the run's current generation and a single admission
deadline, normally the worker time budget plus two minutes. Repair resends
lost deliveries without renewing the window. The [claim](../agents/README.md#turn-admission)
checks the run and deadline before starting. A pending turn at the step
deadline is canceled and the step fails. First observation of running or
legacy awaiting approval starts a separate execution budget. Overrunning
that budget requests Stop and fails the step. Check effects before retrying.

The persisted refusal determines what the step reports, regardless of wake
time. A late start reports that the turn did not start before its deadline.
A revoked start reports that the run ended. Unverified work reports the
upgrade and asks the operator to retry. A user Stop always reports cancellation.
Reopening the run never renews earlier turns. Operator Retry of a failed
conversation posts a fresh turn under the new generation.

On observing `STOPPING`, the step records `stopping_since` once and watches
for cancellation through the 60-second grace plus 30 seconds. It leaves the
original deadline alone and starts no execution budget. Cancellation or the
end of that observation period fails the wait. Operator Retry posts a new
turn behind any stopping predecessor on an open session, or starts a new
conversation after closure.

Settlement stops and run cleanup share one [run-lock scope](../workflows/signals.py).
Before commit the bridge checks the recorded terminal generations, skips
rolled-back endings and releases the whole tree once. It closes owned
sessions and stops only the run's turns on continued sessions. A busy lock
rolls back the transaction. If cleanup fails, the generation still protects
pending turns, including after deletion of the run or its step records.

Existing bridge hosts must install [W2 before A2](../agents/README.md#prepare-project-history).
W2 binds only provably uninterrupted pending work. It quarantines other
unverified turns and latches their watches. Direct upgrades from 4a also
need W1 to restore the original delivery markers and latch settled watches.

The run actor needs `comment` on the agent. Its owner or manager grants the
`commenter` relation to a named user, including a workflow's service user.
An addon can declare that grant through the resource loader:

```yaml
rows:
  - resource: <addon>.<agent xref>
    relation: commenter
    subject: <addon>.<workflow xref>
    subject_field: user
```

The grant admits that service user to agent reads and chat. It does not grant
access to everyone who can start the workflow. Each execution also checks that
the version's publisher still holds `comment` on the selected agent;
system-installed versions follow the engine's trusted installation rule.
Tool execution uses the agent's own service user and its tool and record grants.
For comment responding, the workflow's service user holds channel `comment`
while the agent holds read access and read tools. The `workflows_posts` step
owns scheduling the completed answer.

Sessions retain replay history for explicit continuation. Deferred
cancellation, including subject deletion, waits until its task owns the
run locks before cleanup.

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

For example, `output: {type: object, properties: {relevant: {type: boolean}},
required: [relevant]}` with `fallback: {relevant: false}`. Publication refuses
an `output` that is not an object schema and a `fallback` it does not accept.
The step's output schema nests `output` under `output`, so a later node binds a
field as `{from: <node>, path: [output, relevant]}` and publication checks that
binding against the configured schema; schemas compare by exact structure, so
declare a bound field exactly as its consumer declares it.

Outcomes, both successful: `done` carries the model's answer; `no_answer`
carries the fallback when the agent cannot answer: its runtime does not run in
process or is not running, it has no model, its deployment is not approved or
its credential cannot be used, its inference configuration is invalid, the
provider fails or times out, or the answer is not a JSON object or does not
match `output`. A warning note on the step says which. The step fails instead
only when the run actor or the version's publisher lacks `comment` on the agent
(the named grant described under Conversations).

The step asks through `Agent.infer`, one `InferenceModel.infer` request made as
the agent's principal with the agent's own model and credential, its
instructions, its runtime's request settings (`AgentRuntime.model_settings`;
the restricted runtime turns thinking off and caps output) and a request
timeout. The deployment is checked again just before the request. `infer`
decodes the object and records usage, also for an answer the step then
rejects; the step validates the object against `output`.

The claim lasts up to ten minutes, because a local model may first have to load
or finish the requests before this one, and less where the worker's time
budget is shorter. The request times out two minutes before the claim ends
(half of a shorter claim), and the step renews its claim after the request, so
a late answer still settles; a renewal that meets a database error is logged
and the step settles on the claim left. The step is `effect_idempotent` and
makes up to two attempts: when the worker is lost during the request, the
reaper times the attempt out and a second attempt asks the model again. If the
second attempt is lost as well, the step fails and the run stops there.

Cases are in `tests/test_agent_call.py`, on this addon's host with the
Pydantic AI runtime and a `FunctionModel`.
