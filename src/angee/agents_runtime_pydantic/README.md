# Pydantic AI session runner

Subclasses of [`PydanticAISessionRunner`](runner.py) can extend each run through
two hooks. Extend the tuple from `super()` to keep the inherited behavior.

- `agent_capabilities()` adds native capabilities after the outermost
  `ToolEvidence` and before the deployment check. `TurnCheckpoint` stays innermost.
- `agent_output_type()` supplies the complete set of output forms. The defaults
  are `str` and `DeferredToolRequests`. A turn's output schema replaces only
  `str` with the structured answer type, leaving callable output tools available.
  The runner accepts text, a dictionary or a deferred tool request.

## Trust boundary

The model, its tool choices and arguments, and remote MCP servers are untrusted.
The [tool admission and result guarantees](../agents/README.md#tool-effects)
cover the framework's handling of function tools. Runner subclasses, other
`SessionRunner` implementations, resolvers and the capabilities and output tools
supplied through these hooks are trusted deployment code outside those guarantees.
Pydantic AI calls a callable `ToolOutput` without tool admission. Use an admitted
function tool for work that requires an access check or a recorded effect.
