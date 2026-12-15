"""Run one built-in assistant tool as a workflow step, under the run's actor."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from asgiref.sync import async_to_sync
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from fastmcp.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationInfo, field_validator
from rebac import actor_context
from rebac.actors import to_subject_ref

from angee.agents.grants import allowed_tools
from angee.mcp.graphql import MutationOutcome, mutation_boundary
from angee.mcp.protocol import WRITTEN_RECORDS_META
from angee.provenance.evidence import EvidenceReference, readable_evidence_records
from angee.workflows.steps import Done, Settlement, Step, StepMode


class CallToolConfig(BaseModel):
    """Name the built-in tool; the bound input is its arguments."""

    model_config = ConfigDict(extra="forbid")
    tool: str = Field(min_length=1, max_length=120)

    @field_validator("tool")
    @classmethod
    def usable_by_publisher(cls, name: str, info: ValidationInfo) -> str:
        """At publication, the publisher must be able to run the tool here (:func:`usable_tool`)."""
        actor = (info.context or {}).get("actor")
        if actor is not None:
            try:
                usable_tool(name, actor)
            except (ValidationError, PermissionDenied) as error:
                raise ValueError(_message(error)) from None
        return name


def _message(error: Exception) -> str:
    return error.messages[0] if isinstance(error, ValidationError) else str(error)


def native_tool(name: str) -> Any:
    """Return the registered built-in tool that declares actor-only execution, or refuse readably."""
    tools = apps.get_model("agents", "MCPTool").objects
    try:
        tool = async_to_sync(tools.registered_native_tool)(name, restricted=False)
    except ImproperlyConfigured as error:
        raise ValidationError(f"The assistant tool {name!r} cannot run in a workflow.") from error
    if tool is None:
        raise ValidationError(f"No assistant tool is named {name!r}.")
    return tool


def usable_tool(name: str, actor: Any) -> Any:
    """Return the built-in tool ``actor`` may run in a workflow, through the assistant's own tool gate.

    The tool is registered with the actor-only contract, enabled in the built-in
    catalogue, held as ``use`` by the actor, and needs no approval: a workflow has no
    one to ask (``agents.grants.allowed_tools`` with ``allows_approval=False``).
    """
    tool = native_tool(name)
    server = apps.get_model("agents", "MCPServer").objects.builtin(required=False)
    allowed = {} if server is None else allowed_tools(
        to_subject_ref(actor), str(server.sqid), [name], allows_approval=False,
    )
    if name not in allowed:
        raise PermissionDenied(
            f"The assistant tool {name!r} is not enabled for this user to run without approval.",
        )
    return tool


def _mutation_error(name: str, outcome: MutationOutcome) -> ValidationError:
    message = (
        "saved its change, but its result could not be read."
        if outcome is MutationOutcome.COMMITTED
        else "may have saved its change, but this could not be confirmed."
    )
    return ValidationError(f"The tool {name!r} {message} Check the records before running it again.")


class _CommittedToolResult(Done):
    """Keep the commit evidence through the workflow's single output check."""

    def check(self, step: type[Step], *, config: Any = None) -> Done:
        try:
            return super().check(step, config=config)
        except Exception as error:
            raise _mutation_error(config.tool, MutationOutcome.COMMITTED) from error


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
    schema_depends_on_config = True

    @classmethod
    def input_schema(cls, *, config: Any = None) -> dict[str, Any]:
        """Accept exactly the tool's arguments, so each binding is checked against them; a retired tool takes any."""
        if config is None:
            return super().input_schema()
        try:
            return dict(native_tool(config.tool).parameters or {})
        except ValidationError:
            return super().input_schema()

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
        # Any tool runs as the run's actor, and its result flows into a run the publisher can read; only the
        # author of these arguments may spend that authority, for reads as for writes.
        ctx.run.version.require_publisher_runs(ctx.actor, f"The tool {ctx.config.tool!r}")
        tool = usable_tool(ctx.config.tool, ctx.actor)
        ctx.begin_effect()

        async def call() -> Any:
            with actor_context(ctx.actor):
                return await tool.run(dict(ctx.input))

        with mutation_boundary() as boundary:
            try:
                result = async_to_sync(call)()
                output = result.structured_content
                if output is None:
                    raise ValidationError(f"The tool {ctx.config.tool!r} returned no structured result.")
                self._record_written(ctx, result.meta or {})
                ctx.note(f"Called {ctx.config.tool}.")
                if boundary.outcome is MutationOutcome.COMMITTED:
                    return _CommittedToolResult(output=output)
                return ctx.done(output)
            except Exception as error:
                if boundary.may_have_written(error):
                    raise _mutation_error(ctx.config.tool, boundary.outcome) from error
                if isinstance(error, ToolError):
                    raise ValidationError(f"The tool {ctx.config.tool!r} failed: {error}") from error
                raise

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
