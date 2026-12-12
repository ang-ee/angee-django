import { useMemo, useState, type ReactElement } from "react";

import { useUiT } from "../i18n";
import { Button } from "../ui/button";
import { Checkbox } from "../ui/checkbox";
import { Code } from "../ui/code";
import { Input } from "../ui/input";
import { Select } from "../ui/select";
import { createJsonSchemaAjv } from "../views/form/json-schema-validator";
import { jsonWidget } from "./json";
import { widgetLabel } from "./label";
import { useSchemaFieldRemoval } from "./schema-field-removal";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "../ui/table";
import type { WidgetDefinition, WidgetField, WidgetFocusTarget, WidgetRenderProps } from "./types";

/** The field types a row edits; any other property schema is kept as written. */
export const SCHEMA_FIELD_TYPES = ["text", "number", "integer", "boolean", "textList", "object", "objectList"] as const;
export type SchemaFieldType = (typeof SCHEMA_FIELD_TYPES)[number];

/** The deepest field table: an object row nests a table one level down, to this depth at most. */
export const MAX_SCHEMA_FIELD_DEPTH = 3;

const NESTED_TYPES: ReadonlySet<SchemaFieldType> = new Set(["object", "objectList"]);

/** One property of an object schema, read for editing. ``schema`` is the property as read, kept while its type is unchanged. */
export type SchemaFieldRow = { name: string; type: SchemaFieldType | "custom"; required: boolean; schema?: unknown };

type ObjectSchema = Record<string, unknown> & { properties?: Record<string, unknown>; required?: unknown };

const TYPE_SCHEMAS: Record<SchemaFieldType, Record<string, unknown>> = {
  text: { type: "string" },
  number: { type: "number" },
  integer: { type: "integer" },
  boolean: { type: "boolean" },
  textList: { type: "array", items: { type: "string" } },
  object: { type: "object", additionalProperties: false, properties: {}, required: [] },
  objectList: { type: "array", items: { type: "object", additionalProperties: false, properties: {}, required: [] } },
};

const TYPE_LABELS = {
  text: "schemaFields.type.text",
  number: "schemaFields.type.number",
  integer: "schemaFields.type.integer",
  boolean: "schemaFields.type.boolean",
  textList: "schemaFields.type.textList",
  object: "schemaFields.type.object",
  objectList: "schemaFields.type.objectList",
} as const satisfies Record<SchemaFieldType, string>;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** An object schema whose fields a nested table edits: it names its properties. */
function isFieldObject(schema: unknown): schema is ObjectSchema {
  return isRecord(schema) && schema.type === "object" && isRecord(schema.properties);
}

/** A property's row type in a table at ``depth``; an object nests only above the deepest table. */
function rowType(schema: unknown, depth: number): SchemaFieldType | "custom" {
  if (!isRecord(schema)) return "custom";
  const nests = depth < MAX_SCHEMA_FIELD_DEPTH;
  if (schema.type === "array") {
    if (isRecord(schema.items) && schema.items.type === "string") return "textList";
    return nests && isFieldObject(schema.items) ? "objectList" : "custom";
  }
  if (schema.type === "object") return nests && isFieldObject(schema) ? "object" : "custom";
  return SCHEMA_FIELD_TYPES.find((type) => !NESTED_TYPES.has(type) && TYPE_SCHEMAS[type].type === schema.type) ?? "custom";
}

/** Read an object schema as rows of a table at ``depth`` (1 is the top); null when the rows cannot edit it. */
export function schemaFieldRows(value: unknown, depth = 1): readonly SchemaFieldRow[] | null {
  if (value === null || value === undefined) return [];
  if (!isRecord(value) || value.type !== "object") return null;
  const properties = value.properties ?? {};
  if (!isRecord(properties)) return null;
  const required = Array.isArray(value.required) ? value.required : [];
  return Object.entries(properties).map(([name, schema]) => ({ name, type: rowType(schema, depth), required: required.includes(name), schema }));
}

/** The object schema whose fields a nested row's table edits: the object itself, or a list's item. */
export function nestedFieldSchema(row: SchemaFieldRow): unknown {
  if (row.type === "object") return row.schema;
  if (row.type === "objectList" && isRecord(row.schema)) return row.schema.items;
  return undefined;
}

/** A nested row with its table's rows written back, keeping the row's other keywords. */
export function withNestedFieldRows(row: SchemaFieldRow, rows: readonly SchemaFieldRow[]): SchemaFieldRow {
  const inner = schemaFromFieldRows(nestedFieldSchema(row), rows);
  const schema = row.type === "objectList" && isRecord(row.schema) ? { ...row.schema, items: inner } : inner;
  return { ...row, schema };
}

/** The property a row writes: its read schema while the type is unchanged (keeping constraints), else the type's plain schema. */
function rowSchema(row: SchemaFieldRow): unknown {
  // The top table allows every type, so this asks only whether the read schema already has the row's type.
  if (row.type === "custom" || rowType(row.schema, 1) === row.type) return row.schema;
  const description = isRecord(row.schema) && typeof row.schema.description === "string" ? { description: row.schema.description } : {};
  return { ...TYPE_SCHEMAS[row.type], ...description };
}

/** Write rows (with unique, non-empty names) back into ``base``, keeping its other keywords. */
export function schemaFromFieldRows(base: unknown, rows: readonly SchemaFieldRow[]): ObjectSchema {
  const kept: ObjectSchema = isRecord(base) && base.type === "object" ? { ...base } : { additionalProperties: false };
  const properties = Object.fromEntries(rows.map((row) => [row.name, rowSchema(row)]));
  return { ...kept, type: "object", properties, required: rows.filter((row) => row.required).map((row) => row.name) };
}

/**
 * The sibling field holding one value per schema field, from ``widgetOptions.valueField``
 * (a fallback answer, defaults); its values show as a column beside each field.
 */
function valueFieldOf(field: WidgetField | undefined): string | undefined {
  const valueField = field?.widgetOptions?.valueField;
  return typeof valueField === "string" && valueField ? valueField : undefined;
}

/** The sibling values object; an absent or other value reads as no values. */
function siblingValues(row: unknown, valueField: string | undefined): Record<string, unknown> | undefined {
  if (!valueField) return undefined;
  const values = isRecord(row) ? row[valueField] : undefined;
  return isRecord(values) ? values : {};
}

/** Each row's value after an edit of the rows: renamed values follow their field, others are dropped. */
export function valuesForFieldRows(values: Readonly<Record<string, unknown>>, before: readonly SchemaFieldRow[],
  after: readonly SchemaFieldRow[]): Record<string, unknown> {
  // Rows keep their position on rename, type and required edits; a removal or addition changes the length.
  const sameRows = before.length === after.length;
  return Object.fromEntries(after.flatMap((row, index) => {
    const previous = sameRows ? before[index] : before.find((candidate) => candidate.name === row.name);
    if (!previous || previous.type !== row.type || !Object.hasOwn(values, previous.name)) return [];
    return [[row.name, values[previous.name]]];
  }));
}

/** Whether ``value`` is valid under ``schema``: null when it is, else the first problem. */
function useValidity(schema: unknown, value: unknown, enabled: boolean): string | null | undefined {
  const validate = useMemo(() => {
    if (!enabled || !isRecord(schema)) return undefined;
    try { return createJsonSchemaAjv().compile(schema); } catch (error) { return error instanceof Error ? error.message : String(error); }
  }, [enabled, schema]);
  if (validate === undefined) return undefined;
  if (typeof validate === "string") return validate;
  if (validate(value)) return null;
  const error = validate.errors?.[0];
  return error ? `${error.instancePath || "/"} ${error.message ?? ""}`.trim() : "";
}

/** One row's value: typed for text, numbers and yes/no, JSON otherwise. */
function FieldValueControl({ row, value, has, readOnly, label, onChange }: {
  row: SchemaFieldRow; value: unknown; has: boolean; readOnly?: boolean; label: string;
  onChange: (value: unknown) => void;
}): ReactElement {
  if (row.type === "boolean") {
    return <Checkbox aria-label={label} checked={value === true} disabled={readOnly} onCheckedChange={(checked) => onChange(checked === true)} />;
  }
  if (row.type === "text" || row.type === "number" || row.type === "integer") {
    const numeric = row.type !== "text";
    return <Input className="min-w-0 flex-1" aria-label={label} placeholder={label} readOnly={readOnly}
      type={numeric ? "number" : "text"} value={has && value !== null ? String(value) : ""}
      onChange={(event) => {
        const text = event.target.value;
        onChange(numeric ? (text === "" ? undefined : Number(text)) : text);
      }} />;
  }
  return <Code tone="muted">{has ? JSON.stringify(value) : "—"}</Code>;
}

/** The first ``field_N`` no row uses. */
export function newFieldName(rows: readonly SchemaFieldRow[]): string {
  const names = new Set(rows.map((row) => row.name));
  let number = rows.length + 1;
  while (names.has(`field_${number}`)) number += 1;
  return `field_${number}`;
}

/**
 * A field's name, edited as a draft and written on blur; an empty or repeated name is refused and the name
 * restored. Its caller keys it by the name, so a renamed field starts a new draft.
 */
function FieldName({ name, taken, readOnly, label, controlRef, onRename }: {
  name: string; taken: (name: string) => boolean; readOnly?: boolean; label: string;
  controlRef?: (target: WidgetFocusTarget | null) => void; onRename: (name: string) => void;
}): ReactElement {
  const [draft, setDraft] = useState(name);
  const next = draft.trim();
  const invalid = next === "" || (next !== name && taken(next));
  return <Input ref={controlRef} className="basis-full" aria-label={label} placeholder={label} value={draft} readOnly={readOnly}
    invalid={invalid} onChange={(event) => setDraft(event.target.value)}
    onBlur={() => { if (invalid) setDraft(name); else if (next !== name) onRename(next); }} />;
}

/** The validity of the sibling values under the schema, in one line. */
function ValidityLine({ problem }: { problem: string | null | undefined }): ReactElement | null {
  const t = useUiT();
  if (problem === undefined) return null;
  return <p role="status" className={problem === null ? "text-13 text-fg-muted" : "text-13 text-danger-text"}>
    {problem === null ? t("schemaFields.valuesValid") : t("schemaFields.valuesInvalid", { problem })}</p>;
}

/** One table of fields at ``depth``; an object row nests the same table for its own fields one level down. */
function FieldRowsEditor({ rows, depth, label, owner, readOnly, removalField, controlRef, values, onWrite, onSetValue }: {
  rows: readonly SchemaFieldRow[]; depth: number; label: string; owner?: string; readOnly?: boolean; removalField?: string;
  controlRef?: (target: WidgetFocusTarget | null) => void; values?: Record<string, unknown>;
  onWrite: (rows: readonly SchemaFieldRow[]) => void; onSetValue?: (name: string, value: unknown) => void;
}): ReactElement {
  const t = useUiT();
  const confirmRemoval = useSchemaFieldRemoval();
  const change = (index: number, patch: Partial<SchemaFieldRow>) =>
    onWrite(rows.map((row, position) => position === index ? { ...row, ...patch } : row));
  const remove = async (index: number) => {
    const name = rows[index]!.name;
    if (confirmRemoval && !await confirmRemoval(name, removalField)) return;
    onWrite(rows.filter((_, position) => position !== index));
  };
  const nests = depth < MAX_SCHEMA_FIELD_DEPTH;
  const options = SCHEMA_FIELD_TYPES.filter((type) => nests || !NESTED_TYPES.has(type))
    .map((type) => ({ value: type, label: t(TYPE_LABELS[type]) }));
  return <div className="grid gap-2" role="group" aria-label={label}>
    {rows.length === 0 ? <p className="text-13 text-fg-muted">{t("schemaFields.empty")}</p> : null}
    {rows.map((row, index) => {
      const nested = NESTED_TYPES.has(row.type as SchemaFieldType) ? schemaFieldRows(nestedFieldSchema(row), depth + 1) : null;
      return <div key={row.name} className="grid gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <FieldName key={row.name} name={row.name} readOnly={readOnly} label={t("schemaFields.name")} controlRef={index === 0 ? controlRef : undefined}
            taken={(name) => rows.some((other) => other.name === name)} onRename={(name) => change(index, { name })} />
          {row.type === "custom"
            ? <p className="text-13 text-fg-muted">{t("schemaFields.type.custom")}</p>
            : <Select aria-label={t("schemaFields.type")} value={row.type} options={options} disabled={readOnly}
              onValueChange={(next) => change(index, { type: next as SchemaFieldType })} />}
          <label className="inline-flex items-center gap-2 text-13">
            <Checkbox aria-label={t("schemaFields.required")} checked={row.required} disabled={readOnly} onCheckedChange={(checked) => change(index, { required: checked === true })} />
            <span aria-hidden="true">{t("schemaFields.required")}</span>
          </label>
          {values !== undefined && onSetValue ? <FieldValueControl row={row} value={values[row.name]} has={Object.hasOwn(values, row.name)} readOnly={readOnly}
            label={t("schemaFields.value", { name: row.name })} onChange={(next) => onSetValue(row.name, next)} /> : null}
          <Button type="button" size="sm" variant="ghost" disabled={readOnly} aria-label={t("schemaFields.remove", { name: row.name })}
            onClick={() => void remove(index)}>{t("schemaFields.removeShort")}</Button>
        </div>
        {nested !== null ? <div className="border-l border-border-subtle pl-4">
          <FieldRowsEditor rows={nested} depth={depth + 1} label={t("schemaFields.nested", { name: row.name })} owner={row.name} readOnly={readOnly}
            removalField={removalField} onWrite={(next) => change(index, withNestedFieldRows(row, next))} />
        </div> : null}
      </div>;
    })}
    <div className="flex gap-2">
      <Button type="button" size="sm" disabled={readOnly} aria-label={owner ? t("schemaFields.addTo", { name: owner }) : undefined}
        onClick={() => onWrite([...rows, { name: newFieldName(rows), type: "text", required: true }])}>{t("schemaFields.add")}</Button>
    </div>
  </div>;
}

function SchemaFieldsEdit(props: WidgetRenderProps<unknown>): ReactElement {
  const { value, onChange, onRowChange, onCommit, field, readOnly } = props;
  const t = useUiT();
  const rows = schemaFieldRows(value);
  const [raw, setRaw] = useState(rows === null);
  const label = widgetLabel(field, t("schemaFields.label"));
  // A value column needs a host that writes siblings; without one the option is ignored.
  const valueField = onRowChange || readOnly ? valueFieldOf(field) : undefined;
  const values = siblingValues(props.row, valueField);
  const problem = useValidity(value, values, values !== undefined);
  const writeValues = (next: Record<string, unknown>) => { if (valueField) onRowChange?.({ [valueField]: next }); };
  if (raw || rows === null) {
    return <div className="grid gap-2">
      <jsonWidget.edit {...props} />
      {values !== undefined && valueField ? <jsonWidget.edit value={values} readOnly={readOnly} disabled={props.disabled}
        field={{ label: t("schemaFields.valuesJson") }}
        onChange={(next) => writeValues(isRecord(next) ? next : {})} onCommit={onCommit} /> : null}
      <ValidityLine problem={problem} />
      {rows !== null ? <Button type="button" size="sm" variant="ghost" onClick={() => setRaw(false)}>
        {t("schemaFields.editFields")}</Button> : null}
    </div>;
  }
  // The schema first, then the values: the host composes both into one change.
  const write = (next: readonly SchemaFieldRow[]) => {
    onChange?.(schemaFromFieldRows(value, next));
    if (values !== undefined) writeValues(valuesForFieldRows(values, rows, next));
    onCommit?.();
  };
  const setValue = (name: string, next: unknown) => {
    if (!values) return;
    const { [name]: _, ...rest } = values;
    writeValues(next === undefined ? rest : { ...values, [name]: next });
    onCommit?.();
  };
  return <div className="grid gap-2" aria-invalid={field?.controlProps?.["aria-invalid"]}
    aria-describedby={field?.controlProps?.["aria-describedby"]}>
    <FieldRowsEditor rows={rows} depth={1} label={label} readOnly={readOnly} removalField={field?.name}
      controlRef={props.controlRef} values={values} onWrite={write} onSetValue={setValue} />
    <div className="flex gap-2">
      <Button type="button" size="sm" variant="ghost" onClick={() => setRaw(true)}>{t("schemaFields.editJson")}</Button>
    </div>
    <ValidityLine problem={problem} />
  </div>;
}

/** One table of fields read as name and type; an object row shows its own fields' table beneath its type. */
function FieldRowsTable({ rows, depth, values, valueLabel }: {
  rows: readonly SchemaFieldRow[]; depth: number; values?: Record<string, unknown>; valueLabel?: string;
}): ReactElement {
  const t = useUiT();
  return <Table density="compact">
    <TableHeader><TableRow>
      <TableHead>{t("schemaFields.column.name")}</TableHead>
      <TableHead>{t("schemaFields.column.type")}</TableHead>
      {values ? <TableHead>{valueLabel}</TableHead> : null}
    </TableRow></TableHeader>
    <TableBody>{rows.map((row) => {
      const nested = NESTED_TYPES.has(row.type as SchemaFieldType) ? schemaFieldRows(nestedFieldSchema(row), depth + 1) : null;
      return <TableRow key={row.name}>
        <TableCell><Code>{row.name}</Code></TableCell>
        <TableCell wrap={nested !== null}>{row.required
          ? t("schemaFields.typeRequired", { type: t(row.type === "custom" ? "schemaFields.type.customRead" : TYPE_LABELS[row.type]) })
          : t(row.type === "custom" ? "schemaFields.type.customRead" : TYPE_LABELS[row.type])}
          {nested !== null && nested.length > 0 ? <FieldRowsTable rows={nested} depth={depth + 1} /> : null}</TableCell>
        {values ? <TableCell wrap>{Object.hasOwn(values, row.name)
          ? typeof values[row.name] === "string" ? values[row.name] as string : JSON.stringify(values[row.name]) : null}</TableCell> : null}
      </TableRow>;
    })}</TableBody>
  </Table>;
}

/** The fields read as name, type and whether each is required; any other shape reads as JSON. */
function SchemaFieldsRead(props: WidgetRenderProps<unknown>): ReactElement {
  const t = useUiT();
  const rows = schemaFieldRows(props.value);
  const values = siblingValues(props.row, valueFieldOf(props.field));
  if (rows === null) return <jsonWidget.read {...props} />;
  if (rows.length === 0) return <p className="text-13 text-fg-muted">{t("schemaFields.empty")}</p>;
  const valueLabel = typeof props.field?.widgetOptions?.valueLabel === "string" ? props.field.widgetOptions.valueLabel : t("schemaFields.column.value");
  // A table: name, type (with "required" when it is), and the value column when the field has one.
  return <FieldRowsTable rows={rows} depth={1} values={values} valueLabel={valueLabel} />;
}

/**
 * An object JSON schema edited as a list of fields (name, type, required), with raw JSON for any other shape.
 * ``widgetOptions.valueField`` names a sibling object holding one value per field, shown and edited beside it.
 * Register as ``jsonSchemaFields`` from ``@angee/ui/views/json-schema`` to opt into schema validation.
 */
export const jsonSchemaFieldsWidget = {
  edit: SchemaFieldsEdit,
  read: SchemaFieldsRead,
  cell: jsonWidget.cell,
} satisfies WidgetDefinition<unknown>;
