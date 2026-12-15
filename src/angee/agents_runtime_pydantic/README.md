# Pydantic AI session runner

The [runner](runner.py) composes `ToolEvidence`, the deployment check when applicable,
and `TurnCheckpoint`. It accepts text or a schema-validated object as the answer
and uses `DeferredToolRequests` for approvals.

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
The [tool admission and result guarantees](../agents/README.md#tool-effects) cover
the framework's own composition and this model-controlled surface. Runner subclasses,
`SessionRunner` implementations, Pydantic AI capabilities and resolvers are trusted
deployment code. Code that bypasses admission is outside those guarantees.
