# Pydantic AI session runner

The [runner](runner.py) composes `ToolEvidence`, the deployment check when applicable,
and `TurnCheckpoint`. It accepts text or a schema-validated object as the answer
and uses `DeferredToolRequests` for approvals.

## Trust boundary

The model, its tool choices and arguments, and remote MCP servers are untrusted.
The [tool admission and result guarantees](../agents/README.md#tool-effects) cover
the framework's own composition and this model-controlled surface. Runner subclasses,
`SessionRunner` implementations, Pydantic AI capabilities and resolvers are trusted
deployment code. Code that bypasses admission is outside those guarantees.
