# Agent workflow steps

## One-shot inference

`infer` is an IO step for one structured inference request. Config supplies a
plain `prompt_template`, a framework-validated JSON `output_schema`, and an
optional catalogue `model`; an empty model uses the catalogue default. Bound
JSON is exposed as `input`, and `subject` (`type`, `sqid`) is available only
when the run has a subject. The configured output schema is also the step's
declared output contract, so downstream bindings can select paths from it.

The deployment-approval role is exactly `workflow_inference`. It accepts the
catalogue's text inference model uses and must be named by deployments whose
approval lock is enabled.

The request is a repeatable workflow effect: it changes no external state, so a
transient failure retries without an operator duplicate-effect hold. A retry can
repeat a paid provider request and consume tokens again. Each workflow request
attempt is bounded to four minutes, inside the step's five-minute IO claim;
retries performed inside a provider client are outside that workflow bound.

The agents owner's raw `InferenceModel.infer` contract remains available to
direct callers. Framework adapters use `classified_inference`, which adds a
reader-safe diagnostic for declared request failures, output-limit responses and
undecodable structured output while retaining private detail and paid response
accounting for operators.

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
Input may bind an explicit `label`; a non-blank string names that conversation's
row. An unclaimed map row with an explicit body binding has no prepared input yet,
so it temporarily uses the body's numbered fallback label until a worker claims it.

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

Grant the workflow principal the agent's `caller` relation through
`Agent.grant_record_access`. This allows opening and posting sessions without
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
