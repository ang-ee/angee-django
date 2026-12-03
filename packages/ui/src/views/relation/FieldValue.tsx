import { useMemo, type ReactElement } from "react";
import { modelMetadataForLabel, relationModelLabelForField, useSchemaFieldMetadata } from "@angee/metadata";

import { useUiT } from "../../i18n";
import { EMPTY_VALUE } from "../../lib/empty-value";
import { titleCase } from "../../lib/titleCase";
import { useResolvedWidget } from "../../widgets";
import type { JsonValue } from "../../widgets/json-value";
import { fieldsWithMetadataDefaults } from "../resource/model-metadata-defaults";
import type { RecordTargetSearch } from "../resource/record-navigation-context";
import { RecordReference } from "./RecordReference";

export interface FieldValueProps extends RecordTargetSearch {
  value: JsonValue;
  /**
   * The field the value belongs to. Its relation, its choices and its widget then
   * decide how the value reads, as they do on the record's own form.
   */
  model?: string;
  field?: string;
  /** The widget of a value that belongs to no field. */
  widget?: string | null;
  /** The related model where no field names it. */
  relationModel?: string | null;
  /** The values beside this one, for a widget that reads a sibling (an amount's currency). */
  row?: Record<string, JsonValue>;
  /** A related record's retained label, which saves its read. */
  label?: string;
  emptyLabel?: string;
}

/**
 * A value as a person reads it, wherever it is quoted outside its record's form:
 * a question's facts, a statement in History. A related record reads by its name
 * and links to it, a choice by its label, a date in the reader's locale, an amount
 * through its field's own widget, yes or no for a flag, and a dash for nothing.
 * @kind fragment
 */
export function FieldValue({
  value, model, field, widget, relationModel, row, label, tab, search, emptyLabel = EMPTY_VALUE,
}: FieldValueProps): ReactElement {
  const t = useUiT();
  const schema = useSchemaFieldMetadata();
  const owner = model && field ? modelMetadataForLabel(schema, model) : null;
  const facts = owner && field ? owner.fields[field] : undefined;
  // The field as its form declares it: the widget for its kind, its label and its choices.
  const descriptor = useMemo(
    () => owner && field && facts ? fieldsWithMetadataDefaults([{ name: field }], owner, schema)[0] : undefined,
    [facts, field, owner, schema],
  );
  const related = (facts ? relationModelLabelForField(facts, owner) : undefined) ?? relationModel ?? undefined;
  const widgetId = related ? undefined : descriptor?.widget ?? widget ?? undefined;
  const definition = useResolvedWidget(widgetId ?? "text");
  if (value === null || value === "") return <span>{emptyLabel}</span>;
  if (related && typeof value === "string") return <RecordReference model={related} id={value} label={label} tab={tab} search={search} />;
  if (Array.isArray(value) && (related || !widgetId)) return <span>{value.map((item, index) =>
    <span key={index}>{index ? "; " : ""}<FieldValue value={item} relationModel={related} emptyLabel={emptyLabel} /></span>)}</span>;
  // A flag reads as a word; its form control (a switch) is for setting it.
  if (typeof value === "boolean" && !facts?.widget && !widget) return <span>{t(value ? "list.yes" : "list.no")}</span>;
  if (widgetId && definition) return <definition.read value={value} row={row} field={descriptor} readOnly />;
  if (typeof value === "object") return <span>{Object.entries(value).filter(([, item]) => item !== null && item !== "").map(([name, item], index) =>
    <span key={name}>{index ? " · " : ""}<span className="text-fg-muted">{titleCase(name)} </span><FieldValue value={item as JsonValue} emptyLabel={emptyLabel} /></span>,
  )}</span>;
  return <span>{typeof value === "boolean" ? t(value ? "list.yes" : "list.no") : value}</span>;
}
