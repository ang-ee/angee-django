"""Reshape bound JSON: map the fields of one object, or of each item of a list, and cap the count."""

from __future__ import annotations

from typing import Any

from django.core.exceptions import ValidationError
from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator
from pydantic.json_schema import JsonDict

from angee.base.validators import validate, validator
from angee.workflows.formatting import render_format_value
from angee.workflows.schemas import InputName, embed_schema, named_input_schema, unique_input_names
from angee.workflows.steps import Settlement, Step

_LINE: JsonDict = {"widget": "textarea", "widgetOptions": {"template": {"inputs": "inputs", "singleLine": True}}}


class TransformInput(BaseModel):
    """The JSON to reshape as ``data``; configured named inputs arrive beside it as ``input[name]``."""

    model_config = ConfigDict(extra="allow")
    data: JsonValue = Field(title="Data to reshape")


class TransformConfig(BaseModel):
    """Where the list is, how each output field is read, and how many items continue."""

    model_config = ConfigDict(extra="forbid")
    inputs: list[InputName] = Field(default=[], json_schema_extra={"widget": "tagInput"})
    """Named inputs beside ``data``, each bound on its own; settings read them as ``input[name]``."""
    list_path: str = Field(default="", json_schema_extra=_LINE)
    """Optional dotted path to a list in ``data``; empty reads the whole of ``data``. An object (an API that
    answers with one record) is one item, so the output is ``items`` with one element. One placeholder may give
    a list of keys."""
    fields: dict[str, Any] = Field(
        json_schema_extra={"widget": "jsonSchemaFields", "widgetOptions": {"valueField": "map", "valueLabel": "From"}},
    )
    """The object schema of each output item, edited with ``map`` beside it."""
    map: dict[str, str] = Field(default={})
    """Per field: a dotted path in the item, or a constant after ``=``. Placeholders render first."""
    limit: int = Field(default=100, ge=1, le=1000)

    @field_validator("inputs")
    @classmethod
    def unique_inputs(cls, names: list[str]) -> list[str]:
        """Refuse repeated or reserved input names at publication."""
        return unique_input_names(names)

    @field_validator("fields")
    @classmethod
    def object_schema(cls, schema: dict[str, Any]) -> dict[str, Any]:
        """Require a checked object schema the step's output schema can embed."""
        if schema.get("type") != "object":
            raise ValueError("The fields schema must have type object.")
        try:
            embed_schema(schema, {})
        except ValidationError as error:
            raise ValueError("; ".join(error.messages)) from None
        return schema

    @model_validator(mode="after")
    def map_names_fields(self) -> TransformConfig:
        """Refuse a map entry for a field the schema does not declare."""
        unknown = set(self.map) - set(self.fields.get("properties", {}))
        if unknown:
            raise ValueError(f"The map names unknown fields: {', '.join(sorted(unknown))}.")
        return self


def read_path(value: Any, path: str | list[Any]) -> Any:
    """Read a dotted path or key list; a step into a list reads its first element. ``None`` when absent."""
    keys = [part for part in path.split(".") if part] if isinstance(path, str) else list(path)
    for key in keys:
        if isinstance(value, list):
            value = value[0] if value else None
        value = value.get(str(key)) if isinstance(value, dict) else None
        if value is None:
            return None
    return value


class TransformData(Step[TransformInput, None, TransformConfig]):
    """Read ``data`` (or the list at ``list_path``), build one object per entry from ``map``, keep at most ``limit``.

    A single object, at the path or as the whole of ``data``, is one entry: the output is always ``items``.

    An entry missing a required field, or not valid under ``fields``, is skipped and counted in a note.
    """

    key = "transform_data"
    icon = "filter"
    label = "Transform data"
    summary = "Map the fields of one object, or of each item in a list, and limit how many continue."

    @classmethod
    def input_schema(cls, *, config: Any = None) -> dict[str, Any]:
        """Expose ``data`` and the configured named inputs as the step's input contract."""
        base = {**super().input_schema(), "additionalProperties": False}
        return named_input_schema(base, config.inputs, keep_data=True) if config is not None and config.inputs else base

    @classmethod
    def output_schema(cls, *, config: Any = None, outcomes: set[str] | None = None) -> dict[str, Any]:
        """Give ``items`` the configured field schema, so publication checks later bindings against it."""
        if config is None:
            return {}
        definitions: dict[str, Any] = {}
        item = embed_schema(config.fields, definitions)
        schema = {
            "type": "object", "properties": {"items": {"type": "array", "items": item}},
            "required": ["items"], "additionalProperties": False,
        }
        return {**schema, "$defs": definitions} if definitions else schema

    def run(self, ctx: Any) -> Settlement:
        config = ctx.config
        values = {"input": ctx.input.model_dump(mode="json")}
        path = render_format_value(config.list_path, values=values, label="list path")
        if not isinstance(path, (str, list)):
            raise ValidationError("The list path must be text or a list of keys.")
        entries = read_path(ctx.input.data, path) if path else ctx.input.data
        if isinstance(entries, dict):
            entries = [entries]
        if not isinstance(entries, list):
            raise ValidationError(f"The data has no list at {path or 'its root'}.")
        sources = {}
        for name, text in config.map.items():
            source = render_format_value(text, values=values, label=f"map for {name}")
            sources[name] = "" if source is None else source if isinstance(source, str) else str(source)
        required = set(config.fields.get("required", []))
        check = validator(config.fields)
        items: list[dict[str, Any]] = []
        skipped = 0
        for entry in entries:
            if len(items) >= config.limit:
                break
            item = {}
            for name, source in sources.items():
                value = source[1:] if source.startswith("=") else read_path(entry, source) if source else None
                value = value.strip() if isinstance(value, str) else value
                if value is not None and value != "":
                    item[name] = value
            try:
                if not required <= item.keys():
                    raise ValidationError("missing")
                validate(check, item)
            except ValidationError:
                skipped += 1
                continue
            items.append(item)
        if skipped:
            ctx.note(f"{skipped} items skipped.", tone="warning")
        ctx.note(f"{len(items)} items.")
        return ctx.done({"items": items})


class ReadTableInput(BaseModel):
    """The Markdown text that holds the table, a page body say."""

    model_config = ConfigDict(extra="forbid")
    text: str = Field(title="Text with the table")


class ReadTableConfig(BaseModel):
    """Name the columns later steps read, so publication checks their bindings."""

    model_config = ConfigDict(extra="forbid")
    columns: list[str] = Field(default=[], json_schema_extra={"widget": "tagInput"})
    """Header names later steps read, as the table spells them; every other column still arrives as text."""


def markdown_table(text: str) -> list[dict[str, str]]:
    """The rows of the first Markdown table in ``text``, keyed by its header; empty cells are left out."""
    header: list[str] | None = None
    rows: list[dict[str, str]] = []
    for line in text.splitlines():
        row = line.strip()
        if not row.startswith("|"):
            if header is not None:
                break
            continue
        cells = [cell.strip() for cell in row.strip("|").split("|")]
        if header is None:
            header = cells
        elif not all(set(cell) <= set("-: ") for cell in cells):
            rows.append({name: value for name, value in zip(header, cells, strict=False) if name and value})
    return rows


class ReadTable(Step[ReadTableInput, None, ReadTableConfig]):
    """Return the rows of the first Markdown table in the text as ``{"rows": [{column: text}]}``.

    Any columns arrive; ``columns`` only declares the ones later bindings read.
    """

    key = "read_table"
    icon = "table"
    label = "Read table"
    summary = "Read the rows of the first table in a page's text, one object per row."
    outcomes = {"done": "Rows read", "empty": "No table"}

    @classmethod
    def output_schema(cls, *, config: Any = None, outcomes: set[str] | None = None) -> dict[str, Any]:
        """Declare each named column as text beside any others."""
        columns = config.columns if config is not None else []
        row = {"type": "object", "properties": {name: {"type": "string"} for name in columns},
               "additionalProperties": {"type": "string"}}
        return {"type": "object", "properties": {"rows": {"type": "array", "items": row}},
                "required": ["rows"], "additionalProperties": False}

    def run(self, ctx: Any) -> Settlement:
        rows = markdown_table(ctx.input.text)
        ctx.note(f"{len(rows)} rows." if rows else "The text has no table.")
        return ctx.done({"rows": rows}, outcome="done" if rows else "empty")
