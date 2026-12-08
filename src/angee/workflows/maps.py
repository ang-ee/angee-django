"""Bounded map bodies and the typed partial-result contract consumers import."""

import copy
from dataclasses import dataclass
from typing import Any, Self

from pydantic import MISSING, BaseModel, ConfigDict, Field, model_validator

from angee.workflows.schemas import embed_schema
from angee.workflows.states import ERROR_OUTCOME, Outcome, WaitingKind
from angee.workflows.steps import EmptyOutput, Settlement, Step
from angee.workflows.values import DONE_OUTCOME, MAP_FAILED_OUTCOME


class MapInput(BaseModel):
    """The admitted list; the definition refines its element schema from the body."""

    model_config = ConfigDict(extra="forbid")
    items: list[Any]


class MapItem[O](BaseModel):
    """One ordered result: success carries output; failure carries a reader-facing error.

    Consumers declare ``list[MapItem[TheirOutput]]`` as their input or a field of
    it. Exactly one of output/error is present, and failed items use ``error``
    as their outcome. The absent alternative is omitted from serialized JSON.
    ``transient`` is present, and true, on a failed item whose step ran out of
    attempts on a failure it may retry (a timeout, a lock it could not take, a
    deadlock): the same item run again later may succeed, where any other
    failure says something about the item.
    """

    model_config = ConfigDict(extra="forbid")
    index: int = Field(ge=0)
    outcome: Outcome
    output: O | MISSING = MISSING  # type: ignore[valid-type]
    error: str | MISSING = MISSING  # type: ignore[valid-type]
    transient: bool | MISSING = MISSING  # type: ignore[valid-type]

    @model_validator(mode="after")
    def check_result(self) -> Self:
        """Keep the two result alternatives exclusive and outcome-consistent."""
        if (self.output is MISSING) == (self.error is MISSING):
            raise ValueError("A map item requires exactly one of output and error.")
        if self.error is not MISSING and self.outcome != ERROR_OUTCOME:
            raise ValueError("A failed map item requires the error outcome.")
        if self.transient is not MISSING and (self.error is MISSING or self.transient is not True):
            raise ValueError("Only a failed map item is transient, and it says so with true.")
        return self


@dataclass(frozen=True)
class _MapWait(Settlement):
    """Park the containing step while the graph planner admits its body rows."""

    def transition(self, rows: Any, step_run: Any, attempt: Any) -> int:
        return rows.to_waiting(kind=WaitingKind.MAP)


class Map(Step[MapInput, list[MapItem[Any]], None]):
    """Run a list body, then collect it in a second ordinary fenced attempt.

    Planning and wakeup belong to Definition.ready_nodes and advance; this body
    never inserts execution rows or changes statuses. A handled item failure is
    reported as ``failed`` with partial results after every item settles.
    """

    key = "map"
    icon = "list-ordered"
    label = "Map"
    summary = "Run one step for each item of a list and collect the results in order."
    outcomes = {DONE_OUTCOME: "Done", MAP_FAILED_OUTCOME: "Failed"}

    @classmethod
    def output_schema_for(cls, body_step: type[Step], config: Any = None) -> dict[str, Any]:
        """Project the body's output, including its declared empty-output outcomes.

        Bodies with declared empty outcomes collect ``MapItem[Output | EmptyOutput]``.
        A body whose output contract reads its config (an agent step's answer schema)
        contributes its configured schema as each item's ``output``.
        """
        empty = body_step.empty_outcomes - {ERROR_OUTCOME}
        if config is None or not body_step.schema_depends_on_config():
            model = body_step.output_model or Any
            if body_step.output_model is not None and empty:
                model = model | EmptyOutput
            return cls._schema(list[MapItem[model]], "serialization")  # type: ignore[valid-type]
        schema = copy.deepcopy(cls._schema(list[MapItem[Any]], "serialization"))
        definitions = schema.setdefault("$defs", {})
        item = schema["items"]
        if "$ref" in item:
            item = definitions[item["$ref"].rsplit("/", 1)[-1]]
        output = embed_schema(body_step.output_schema(config=config), definitions)
        if empty:
            output = {"anyOf": [output, embed_schema(cls._schema(EmptyOutput, "serialization"), definitions)]}
        item["properties"]["output"] = output
        return schema

    def run(self, ctx: Any) -> Settlement:
        """Wait for bodies or return ordered typed evidence."""
        items = ctx.step_run.map_rows().collect_map(len(ctx.input.items))
        return _MapWait() if items is None else self.done(
            items, outcome=MAP_FAILED_OUTCOME if any("error" in item for item in items) else DONE_OUTCOME,
        )
