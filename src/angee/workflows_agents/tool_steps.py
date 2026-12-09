"""Run one built-in assistant tool as a workflow step, under the run's actor."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from asgiref.sync import async_to_sync
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field, JsonValue
from rebac import actor_context
from rebac.actors import to_subject_ref

from angee.base.permissions import actor_user_id
from angee.mcp.graphql import require_actor_tool
from angee.mcp.protocol import WRITTEN_RECORDS_META
from angee.mcp.server import mcp_server
from angee.provenance.evidence import EvidenceReference, readable_evidence_records
from angee.workflows.steps import Settlement, Step, StepMode


class CallToolConfig(BaseModel):
    """Name the built-in tool; the bound input is its arguments."""

    model_config = ConfigDict(extra="forbid")
    tool: str = Field(min_length=1, max_length=120)


def native_tool(name: str) -> Any:
    """Return the registered built-in tool that declares actor-only execution, or refuse readably."""
    tool = async_to_sync(mcp_server().get_tool)(name)
    if tool is None:
        raise ValidationError(f"No assistant tool is named {name!r}.")
    try:
        require_actor_tool(tool)
    except ImproperlyConfigured as error:
        raise ValidationError(f"The assistant tool {name!r} cannot run in a workflow.") from error
    return tool


class CallTool(Step[dict[str, JsonValue], Any, CallToolConfig]):
    """Call one built-in assistant tool once, as the run's actor, and return its structured result.

    The tool runs the same actor-scoped operation the assistant would, so its own
    permission checks decide. The graph, not a model, decides that it runs.
    """

    key = "call_tool"
    icon = "terminal"
    label = "Call assistant tool"
    summary = "Run one assistant tool with the arguments bound to it, as the run's actor."
    mode = StepMode.IO
    timeout = timedelta(seconds=60)

    @classmethod
    def input_schema(cls, *, config: Any = None) -> dict[str, Any]:
        """Accept exactly the tool's arguments, so each binding is checked against them."""
        if config is None:
            return super().input_schema()
        return dict(native_tool(config.tool).parameters or {})

    @classmethod
    def output_schema(cls, *, config: Any = None, outcomes: set[str] | None = None) -> dict[str, Any]:
        """Use the tool's declared output schema so later bindings are checked against it."""
        if config is None:
            return {}
        try:
            return dict(native_tool(config.tool).output_schema or {})
        except ValidationError:
            return {}

    def run(self, ctx: Any) -> Settlement:
        tool = native_tool(ctx.config.tool)
        version = ctx.run.version
        read_only = bool(tool.annotations is not None and tool.annotations.readOnlyHint)
        runner = actor_user_id(to_subject_ref(ctx.actor))
        if not read_only and version.published_by_id is not None and runner != version.published_by_id:
            # A write runs as the run's actor; only the author of these arguments may spend that authority.
            raise PermissionDenied(
                f"The write tool {ctx.config.tool!r} runs only when its workflow's publisher runs it.")
        ctx.begin_effect()

        async def call() -> Any:
            with actor_context(ctx.actor):
                return await tool.run(dict(ctx.input))

        try:
            result = async_to_sync(call)()
        except ToolError as error:
            raise ValidationError(f"The tool {ctx.config.tool!r} failed: {error}") from error
        output = result.structured_content
        if output is None:
            raise ValidationError(f"The tool {ctx.config.tool!r} returned no structured result.")
        self._record_written(ctx, result.meta or {})
        ctx.note(f"Called {ctx.config.tool}.")
        return ctx.done(output)

    @staticmethod
    def _record_written(ctx: Any, meta: dict[str, Any]) -> None:
        """Retain each record the tool says it created or changed, and the actor can read, as a run record."""
        written = meta.get(WRITTEN_RECORDS_META)
        references = written.get("references", []) if isinstance(written, dict) else []
        operations = {(item["model"].lower(), item["id"]): item for item in references}
        refs = [EvidenceReference(model=item["model"], id=item["id"]) for item in references]
        for ref, record in readable_evidence_records(refs, ctx.actor):
            item = operations[(ref.model.lower(), ref.id)]
            ctx.record(record, str(item.get("label") or ""), operation=item["operation"])
