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

`agent_call` is an IO step that asks one agent once for a JSON object. It
returns `{"output": <object>, "usage": <counters>}`. It opens no session,
keeps no history and offers no tools, whatever tools the agent has selected.
Configure these four fields.

- `agent` selects the agent by public id, just as `start_conversation` does.
- `prompt_template` uses the same plain text formatting as `start_conversation`.
  It can use the bound `input` and, when the run has a subject, its identity
  (`subject[type]` and `subject[sqid]`).
- `output` declares the JSON object schema the answer must satisfy.
- `fallback` supplies an object valid under `output` when there is no valid answer.

For example, `output: {type: object, properties: {relevant: {type: boolean}},
required: [relevant]}` with `fallback: {relevant: false}`. Publication refuses
an `output` that is not an object schema and a `fallback` it does not accept.
Later nodes bind a field as `{from: <node>, path: [output, relevant]}` or the
counter object as `{from: <node>, path: [usage]}`. Publication checks these
bindings by exact schema structure. Declare each field as its consumer does.
A zero counter is omitted, so a path such as `[usage, tool_calls]` can be
absent. A `map` collects usage per item. Older rows have no `usage` field.
Reprocessing that reuses such a row leaves the binding absent.

**Before the request.** Once the run actor and version publisher both have
`comment` on the agent and `agent.chat_blocker()` allows the call,
[`AgentCall.before_request(ctx, agent)`](steps.py) runs as the run actor.
The default renders the template. A blocked agent takes the fallback even
if the template is broken. To override the hook, register a subclass with
its own step key and label. Return the prompt, optionally building on
`super().before_request(ctx, agent)`, or refuse with
`self.fallback(ctx, reason)` for `no_answer` or `ctx.fail(reason)` for failure.
Either refusal ends the attempt before claim renewal, the effect marker or
any request.

The hook runs once per attempt, so a retry after a lost worker runs it again.
Limit it to reads and staging with `ctx.record` or `ctx.note`. Keep it short.
Time spent in the hook comes out of the worker's remaining IO budget and
can shorten the request timeout.

**Prompt privacy.** Bind text directly when every run reader may see it.
Step inputs and upstream outputs are visible to them. When the prompt needs
text they must not see, keep it out of those rows. Bind only record references
and read the text in the hook with `ctx.subject` or `ctx.load` under ordinary
read access, never `reference=True`. The step does not store the prompt.
Keep record labels, reasons, notes and exception messages safe for run readers.
The model can echo prompt text into a free-text field in `StepRun.output`.
For private prompts, the workflow author should prefer booleans and enums
in the `output` schema.

**Outcomes.** Both `done` (the answer) and `no_answer` (the fallback) succeed.
A warning note explains which condition led to `no_answer`.

- The hook chose the fallback.
- The runtime is stopped or runs out of process, the agent has no model,
  the deployment lacks approval, the credential is unusable or the inference
  configuration is invalid.
- The provider failed or timed out.
- The response could not be decoded as a JSON object or did not match `output`.

The step fails with `{"error": <reason>}` and no `usage` if the run actor or
version publisher lacks the [named `comment` grant](#conversations), the hook
returns `ctx.fail(reason)` or an exception such as a template error escapes.

The step asks through `Agent.infer`, one `InferenceModel.infer` request made as
the agent's principal with the agent's own model and credential, its
instructions as a static instruction part and the current date in Django's
current time zone, the project's `TIME_ZONE` unless a caller activated one, as a dynamic
one after it (`render_current_date` in [`agents/context.py`](../agents/context.py)),
its runtime's request settings (`AgentRuntime.model_settings`) and a timeout. The restricted runtime turns thinking off and caps output.
The deployment is checked again just before the request.

`infer` records usage through [`normalize_inference_usage`](../agents/models.py)
before decoding the response. The step keeps those non-zero integer counters
in `usage` alongside the answer or the fallback, including when the response
is cut short, cannot be decoded or fails validation against `output`. Every
response counts as one request even if the provider reports no token counts.
`usage: {}` means the step received no response.

The claim lasts up to ten minutes, because a local model may first have to load
or finish the requests before this one, and less where the worker's time
budget is shorter. The request times out two minutes before the claim ends
(half of a shorter claim), and the step renews its claim after the request, so
a late answer still settles. If renewal hits a database error, the step logs
it and settles on the remaining claim. The step is `effect_idempotent` and
makes up to two attempts. If the worker is lost before settlement, the reaper
times the attempt out and a second attempt asks the model again. If the
second attempt is lost as well, the step fails and the run stops there.
Only the attempt that settles contributes counters to the step. An earlier
attempt's usage may still appear in the `angee.agents.usage` log.

Cases are in `tests/test_agent_call.py`, on this addon's host with the
Pydantic AI runtime and a `FunctionModel`.
