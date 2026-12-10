import { useWidget, type WidgetMap } from "../runtime";

import { booleanBadgeWidget } from "./booleanBadge";
import { booleanWidget } from "./boolean";
import { colorWidget } from "./color";
import { modelLabelWidget } from "./modelLabel";
import { comboboxWidget } from "./combobox";
import { dateWidget } from "./date";
import { datetimeWidget } from "./datetime";
import { lazyWidget } from "./lazy-widget";
import { many2manyWidget } from "./many2many";
import { many2oneWidget } from "./many2one";
import { floatWidget, integerWidget, percentWidget } from "./number";
import { ownerCellWidget } from "./ownerCell";
import { progressBarWidget } from "./progressBar";
import { emailWidget, passwordWidget, phoneWidget, urlWidget } from "./scalarText";
import { selectionWidget, selectWidget } from "./select";
import { slugWidget } from "./slug";
import { statusBadgeWidget } from "./statusBadge";
import { statusbarWidget } from "./statusbar";
import { booleanToggleWidget, switchWidget } from "./switch";
import { tagInputWidget } from "./tagInput";
import { textareaWidget } from "./textarea";
import { textWidget } from "./text";
import { timeWidget } from "./time";
import { toneWidget } from "./tone";
import { visibilityWidget } from "./visibility";
import { userRefWidget } from "./userRef";
import type { WidgetDefinition } from "./types";

export {
  WikilinkProvider,
  useWikilinkResolver,
  type WikilinkResolver,
  type WikilinkTarget,
} from "./wikilink";
export {
  SchemaFieldRemovalProvider,
  useSchemaFieldRemoval,
  type ConfirmSchemaFieldRemoval,
} from "./schema-field-removal";

export type {
  FieldPresentation,
  StatusDisplay,
  VisibilityBinding,
  VisibilityAction,
  WidgetDefinition,
  WidgetControlProps,
  WidgetField,
  WidgetOption,
  WidgetRenderProps,
  WidgetFocusTarget,
} from "./types";
export { canonicalOptionValue, optionLabel, optionTextLabel, optionToken, relationIdList, relationValueId } from "./types";
export { StatusbarSteps, StatusbarSkeleton, type StatusbarStep, type StatusbarStepsProps } from "./statusbar";
export { VisibilityControl } from "./visibility";
export type { VisibilityControlProps } from "./visibility";
export { JsonScalarSchema, JsonValueSchema } from "./json-value";
export { formatJson } from "./json-format";
export { widgetLabel } from "./label";
export { slugify } from "./slug";
export { useStatusTone } from "./use-status-tone";
export { StatusBadge, type StatusBadgeProps } from "./statusBadge";
export { STATUS_TONES, statusTone, type StatusToneMap, type StatusToneOptions } from "./status-tones";
export {
  DATE_STORAGE_FORMAT,
  DATETIME_STORAGE_FORMAT,
  TIME_INPUT_FORMAT,
  calendarDay,
  dateFromUnknown,
  dateFromValue,
  formatDate,
  formatDateRange,
  formatDateStorage,
  formatDateTime,
  formatDateTimeStorage,
  formatDayLabel,
  formatMonth,
  formatRelativeTime,
  formatTime,
  formatTimeInput,
  isStorageDate,
  setHumanDateLocale,
  valueLabel,
  type DateFormatValue,
  type DateWidgetValue,
  type HumanDateOptions,
} from "./date-format";
export { DatePopover, type DatePopoverProps } from "./date-popover";
export {
  RelationField,
  type RelationFieldProps,
  type RelationOption,
} from "./RelationField";

// The editor-heavy widgets (CodeMirror and react-markdown)
// are code-split: the registry holds a stable lazy wrapper, and the real module
// loads only when a field that uses it is first rendered — keeping those libs out
// of the boot bundle.
const jsonWidget = lazyWidget(() => import("./json").then((m) => m.jsonWidget), {
  edit: true,
  cell: true,
});
/** Lazy shared JSON presentations for authored surfaces outside descriptor forms.
 * @kind surface
 */
export const JsonValueView = jsonWidget.read;
/**
 * @kind surface
 */
export const JsonEditor = jsonWidget.edit!;
export {
  isJsonObject,
  jsonObjectFromUnknown,
  jsonValueFromUnknown,
  type JsonObject,
  type JsonValue,
} from "./json-value";
const markdownEditorWidget = lazyWidget(
  () => import("./markdown").then((m) => m.markdownEditorWidget),
  { edit: true, cell: true },
);
const markdownPreviewWidget = lazyWidget(
  () => import("./markdown").then((m) => m.markdownPreviewWidget),
  { edit: true, cell: true },
);
/**
 * Thin registry bridge to the view-owned fixed-N `rows` composer. Its controlled
 * array-of-objects value edits in place, cells use the shared descriptor/relation
 * path, and validation follows dotted cell paths. Variable-N `useFieldArray`
 * document lines remain owned by `EditableLines`.
 */
const rowsWidget = lazyWidget(
  () => import("../views/form/RowsField").then((m) => m.rowsWidget),
  { edit: true, acceptsRowTemplate: true },
);
const jsonSchemaFieldsWidget = lazyWidget(
  () => import("./jsonSchemaFields").then((m) => m.jsonSchemaFieldsWidget),
  { edit: true },
);
const objectWidget = lazyWidget(
  () => import("../views/form/StructuredField").then((m) => m.objectWidget),
  { edit: true },
);
const listWidget = lazyWidget(
  () => import("../views/form/StructuredField").then((m) => m.listWidget),
  { edit: true },
);

/**
 * @kind contribution
 */
export const defaultWidgets = {
  visibility: visibilityWidget,
  text: textWidget,
  textarea: textareaWidget,
  integer: integerWidget,
  float: floatWidget,
  percent: percentWidget,
  email: emailWidget,
  password: passwordWidget,
  url: urlWidget,
  phone: phoneWidget,
  boolean: booleanWidget,
  booleanBadge: booleanBadgeWidget,
  booleanToggle: booleanToggleWidget,
  color: colorWidget,
  modelLabel: modelLabelWidget,
  date: dateWidget,
  json: jsonWidget,
  jsonSchemaFields: jsonSchemaFieldsWidget,
  datetime: datetimeWidget,
  time: timeWidget,
  combobox: comboboxWidget,
  statusBadge: statusBadgeWidget,
  progressBar: progressBarWidget,
  statusbar: statusbarWidget,
  tagInput: tagInputWidget,
  tone: toneWidget,
  "markdown.editor": markdownEditorWidget,
  "markdown.preview": markdownPreviewWidget,
  select: selectWidget,
  selection: selectionWidget,
  slug: slugWidget,
  switch: switchWidget,
  userRef: userRefWidget,
  ownerCell: ownerCellWidget,
  many2one: many2oneWidget,
  many2many: many2manyWidget,
  rows: rowsWidget,
  object: objectWidget,
  list: listWidget,
} satisfies WidgetMap;

/**
 * @owner defaultWidgets
 */
export function useResolvedWidget(
  id: string,
): WidgetDefinition | undefined {
  return asWidgetDefinition(useWidget(id));
}

/**
 * @kind contribution
 */
export function asWidgetDefinition(
  value: unknown,
): WidgetDefinition | undefined {
  return isWidgetDefinition(value) ? value : undefined;
}

/**
 * @kind null
 * @reason Codec and transport infrastructure: translates runtime data and addresses.
 */
export function isWidgetDefinition(value: unknown): value is WidgetDefinition {
  if (!value || typeof value !== "object") return false;
  const record = value as Record<PropertyKey, unknown>;
  return (
    typeof record.edit === "function" ||
    typeof record.read === "function" ||
    typeof record.cell === "function"
  );
}
export { localTimeZone } from "./time-zone";
