# Pydantic AI session runner

Each run sends the agent's instructions followed by the current date, with its
weekday, ISO date, time zone name and UTC offset (`render_current_date` in
[`agents/context.py`](../agents/context.py)). The zone is Django's current time
zone on the task thread: the project's `TIME_ZONE` unless a caller activated
one. Angee stores no person's time zone, so a turn reads in the project's.

The date is a named dynamic instruction, `current_date`, recomputed for every
model request and appended on change (Pydantic AI's `on_change='append'`). The
first request of a conversation records it in an instruction baseline part and
a later date in an instruction delta part, so a new day keeps the instruction
prefix a provider has cached. Both are trusted instruction parts in the stored
history, never a user prompt part.

A bounded run (`pydantic_restricted`) trims each request to its byte budget in
`before_model_request`, before Pydantic AI settles the instruction prefix
against the history that request is sent: a trim that drops the date's baseline
or latest change opens a window from today's date. The request budget counts the
instructions it is sent once. History budgets measure messages without the
instructions each request recorded, which a later run never sends again. The
trim shapes the request only; the stored history keeps every turn the history
budget allows.

Subclasses of [`PydanticAISessionRunner`](runner.py) can extend each run through
two hooks. Extend the tuple from `super()` to keep the inherited behavior.

- `agent_capabilities()` adds native capabilities after the outermost
  `ToolEvidence` and before the deployment check. `TurnCheckpoint` stays innermost.
- `agent_output_type()` supplies the complete set of output forms. The defaults
  are `str` and `DeferredToolRequests`. A turn's output schema replaces only
  `str` with the structured answer type, leaving callable output tools available.
  The runner accepts text, a dictionary or a deferred tool request.

If delivery stops during parallel tool execution, [the checkpoint](acp.py)
matches captured returns to admissions by SDK run, request position,
tool name and call ID. This keeps an earlier structured output retry
from consuming a later tool's reservation when the model reuses an ID.
The checkpoint uses the same event filter as ordinary delivery. Custom
sink wrappers must forward `recover_result(update, admission=admission)`
with the original handle. Only that outstanding invocation can consume
its result reservation before settlement freezes the journal.

## Trust boundary

The model, its tool choices and arguments, and remote MCP servers are untrusted.
The [tool admission and result guarantees](../agents/README.md#tool-effects)
cover the framework's handling of function tools. Runner subclasses, other
`SessionRunner` implementations, resolvers and the capabilities and output tools
supplied through these hooks are trusted deployment code outside those guarantees.
Pydantic AI calls a callable `ToolOutput` without tool admission. Use an admitted
function tool for work that requires an access check or a recorded effect.
