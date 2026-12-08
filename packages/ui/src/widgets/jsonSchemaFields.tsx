import { useEffect, useState, type ReactElement } from "react";

import { useUiT } from "../i18n";
import { Button } from "../ui/button";
import { Checkbox } from "../ui/checkbox";
import { Code } from "../ui/code";
import { Input } from "../ui/input";
import { Select } from "../ui/select";
import { jsonWidget } from "./json";
import { widgetLabel } from "./label";
import type { WidgetDefinition, WidgetFocusTarget, WidgetRenderProps } from "./types";

/** The field types a row edits; any other property schema is kept as written. */
export const SCHEMA_FIELD_TYPES = ["text", "number", "integer", "boolean", "textList"] as const;
export type SchemaFieldType = (typeof SCHEMA_FIELD_TYPES)[number];

/** One property of an object schema, read for editing. ``schema`` is the property as read, kept while its type is unchanged. */
export type SchemaFieldRow = { name: string; type: SchemaFieldType | "custom"; required: boolean; schema?: unknown };

type ObjectSchema = Record<string, unknown> & { properties?: Record<string, unknown>; required?: unknown };

const TYPE_SCHEMAS: Record<SchemaFieldType, Record<string, unknown>> = {
  text: { type: "string" },
  number: { type: "number" },
  integer: { type: "integer" },
  boolean: { type: "boolean" },
  textList: { type: "array", items: { type: "string" } },
};

const TYPE_LABELS = {
  text: "schemaFields.type.text",
  number: "schemaFields.type.number",
  integer: "schemaFields.type.integer",
  boolean: "schemaFields.type.boolean",
  textList: "schemaFields.type.textList",
} as const satisfies Record<SchemaFieldType, string>;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function rowType(schema: unknown): SchemaFieldType | "custom" {
  if (!isRecord(schema)) return "custom";
  if (schema.type === "array") return isRecord(schema.items) && schema.items.type === "string" ? "textList" : "custom";
  return SCHEMA_FIELD_TYPES.find((type) => TYPE_SCHEMAS[type].type === schema.type) ?? "custom";
}

/** Read an object schema as rows; null when it is not an object schema the rows can edit. */
export function schemaFieldRows(value: unknown): readonly SchemaFieldRow[] | null {
  if (value === null || value === undefined) return [];
  if (!isRecord(value) || value.type !== "object") return null;
  const properties = value.properties ?? {};
  if (!isRecord(properties)) return null;
  const required = Array.isArray(value.required) ? value.required : [];
  return Object.entries(properties).map(([name, schema]) => ({ name, type: rowType(schema), required: required.includes(name), schema }));
}

/** The property a row writes: its read schema while the type is unchanged (keeping constraints), else the type's plain schema. */
function rowSchema(row: SchemaFieldRow): unknown {
  if (row.type === "custom" || rowType(row.schema) === row.type) return row.schema;
  const description = isRecord(row.schema) && typeof row.schema.description === "string" ? { description: row.schema.description } : {};
  return { ...TYPE_SCHEMAS[row.type], ...description };
}

/** Write rows (with unique, non-empty names) back into ``base``, keeping its other keywords. */
export function schemaFromFieldRows(base: unknown, rows: readonly SchemaFieldRow[]): ObjectSchema {
  const kept: ObjectSchema = isRecord(base) && base.type === "object" ? { ...base } : { additionalProperties: false };
  const properties = Object.fromEntries(rows.map((row) => [row.name, rowSchema(row)]));
  return { ...kept, type: "object", properties, required: rows.filter((row) => row.required).map((row) => row.name) };
}

/** The first ``field_N`` no row uses. */
export function newFieldName(rows: readonly SchemaFieldRow[]): string {
  const names = new Set(rows.map((row) => row.name));
  let number = rows.length + 1;
  while (names.has(`field_${number}`)) number += 1;
  return `field_${number}`;
}

/** A field's name, edited as a draft and written on blur; an empty or repeated name is refused and the name restored. */
function FieldName({ name, taken, readOnly, label, controlRef, onRename }: {
  name: string; taken: (name: string) => boolean; readOnly?: boolean; label: string;
  controlRef?: (target: WidgetFocusTarget | null) => void; onRename: (name: string) => void;
}): ReactElement {
  const [draft, setDraft] = useState(name);
  useEffect(() => setDraft(name), [name]);
  const next = draft.trim();
  const invalid = next === "" || (next !== name && taken(next));
  return <Input ref={controlRef} className="basis-full" aria-label={label} placeholder={label} value={draft} readOnly={readOnly}
    invalid={invalid} onChange={(event) => setDraft(event.target.value)}
    onBlur={() => { if (invalid) setDraft(name); else if (next !== name) onRename(next); }} />;
}

function SchemaFieldsEdit(props: WidgetRenderProps<unknown>): ReactElement {
  const { value, onChange, onCommit, field, readOnly } = props;
  const t = useUiT();
  const rows = schemaFieldRows(value);
  const [raw, setRaw] = useState(rows === null);
  const label = widgetLabel(field, t("schemaFields.label"));
  if (raw || rows === null) {
    return <div className="grid gap-2">
      <jsonWidget.edit {...props} />
      {rows !== null ? <Button type="button" size="sm" variant="ghost" onClick={() => setRaw(false)}>
        {t("schemaFields.editFields")}</Button> : null}
    </div>;
  }
  const write = (next: readonly SchemaFieldRow[]) => { onChange?.(schemaFromFieldRows(value, next)); onCommit?.(); };
  const change = (index: number, patch: Partial<SchemaFieldRow>) =>
    write(rows.map((row, position) => position === index ? { ...row, ...patch } : row));
  const options = SCHEMA_FIELD_TYPES.map((type) => ({ value: type, label: t(TYPE_LABELS[type]) }));
  return <div className="grid gap-2" role="group" aria-label={label} aria-invalid={field?.controlProps?.["aria-invalid"]}
    aria-describedby={field?.controlProps?.["aria-describedby"]}>
    {rows.length === 0 ? <p className="text-13 text-fg-muted">{t("schemaFields.empty")}</p> : null}
    {rows.map((row, index) => <div key={row.name} className="flex flex-wrap items-center gap-2">
      <FieldName name={row.name} readOnly={readOnly} label={t("schemaFields.name")} controlRef={index === 0 ? props.controlRef : undefined}
        taken={(name) => rows.some((other) => other.name === name)} onRename={(name) => change(index, { name })} />
      {row.type === "custom"
        ? <p className="text-13 text-fg-muted">{t("schemaFields.type.custom")}</p>
        : <Select aria-label={t("schemaFields.type")} value={row.type} options={options} disabled={readOnly}
          onValueChange={(next) => change(index, { type: next as SchemaFieldType })} />}
      <label className="inline-flex items-center gap-2 text-13">
        <Checkbox aria-label={t("schemaFields.required")} checked={row.required} disabled={readOnly} onCheckedChange={(checked) => change(index, { required: checked === true })} />
        <span aria-hidden="true">{t("schemaFields.required")}</span>
      </label>
      <Button type="button" size="sm" variant="ghost" disabled={readOnly} aria-label={t("schemaFields.remove", { name: row.name })}
        onClick={() => write(rows.filter((_, position) => position !== index))}>{t("schemaFields.removeShort")}</Button>
    </div>)}
    <div className="flex gap-2">
      <Button type="button" size="sm" disabled={readOnly}
        onClick={() => write([...rows, { name: newFieldName(rows), type: "text", required: true }])}>{t("schemaFields.add")}</Button>
      <Button type="button" size="sm" variant="ghost" onClick={() => setRaw(true)}>{t("schemaFields.editJson")}</Button>
    </div>
  </div>;
}

/** The fields read as name, type and whether each is required; any other shape reads as JSON. */
function SchemaFieldsRead(props: WidgetRenderProps<unknown>): ReactElement {
  const t = useUiT();
  const rows = schemaFieldRows(props.value);
  if (rows === null) return <jsonWidget.read {...props} />;
  if (rows.length === 0) return <p className="text-13 text-fg-muted">{t("schemaFields.empty")}</p>;
  return <ul className="grid gap-1 text-13">
    {rows.map((row) => <li key={row.name} className="flex min-w-0 flex-wrap items-baseline gap-x-2">
      <Code>{row.name}</Code>
      <span className="text-fg-muted">{t(row.type === "custom" ? "schemaFields.type.customRead" : TYPE_LABELS[row.type])}</span>
      {row.required ? <span className="text-fg-muted">{t("schemaFields.required")}</span> : null}
    </li>)}
  </ul>;
}

/** An object JSON schema edited as a list of fields (name, type, required), with raw JSON for any other shape. */
export const jsonSchemaFieldsWidget = {
  edit: SchemaFieldsEdit,
  read: SchemaFieldsRead,
  cell: jsonWidget.cell,
} satisfies WidgetDefinition<unknown>;
