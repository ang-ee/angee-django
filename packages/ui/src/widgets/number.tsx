import type { ReactElement } from "react";

import { formatNumber } from "../lib/format-number";
import { NumberField } from "../ui/number-field";
import { textRoleVariants } from "../ui/text";
import { widgetLabel } from "./label";
import type { WidgetDefinition, WidgetRenderProps } from "./types";

type NumericWidgetValue = number | string | null;

/**
 * Numeric widgets show values ungrouped: ports, ids and years read as typed.
 * The edit control shares the read and cell rule, so "3143" never becomes "3,143".
 */
const UNGROUPED: Intl.NumberFormatOptions = { useGrouping: false };

function IntegerEdit({
  value,
  onChange,
  onCommit,
  field,
  readOnly,
  controlRef,
}: WidgetRenderProps<NumericWidgetValue>): ReactElement {
  return (
    <NumberField
      presentation={field?.controlProps?.presentation}
      className="w-full"
      value={normaliseNumber(value)}
      readOnly={readOnly}
      format={UNGROUPED}
      step={1}
      snapOnStep
      inputProps={{
        ref: controlRef,
        ...field?.controlProps,
        "aria-label": widgetLabel(field, "Integer"),
        inputMode: "numeric",
        onBlur: onCommit,
      }}
      onValueChange={(next, details) => onChange?.(
        details.reason === "input-clear"
          ? ""
          : next === null ? null : Math.trunc(next),
      )}
    />
  );
}

function FloatEdit({
  value,
  onChange,
  onCommit,
  field,
  readOnly,
  controlRef,
}: WidgetRenderProps<NumericWidgetValue>): ReactElement {
  return (
    <NumberField
      presentation={field?.controlProps?.presentation}
      className="w-full"
      value={normaliseNumber(value)}
      readOnly={readOnly}
      format={UNGROUPED}
      step={0.01}
      inputProps={{
        ref: controlRef,
        ...field?.controlProps,
        "aria-label": widgetLabel(field, "Decimal number"),
        inputMode: "decimal",
        onBlur: onCommit,
      }}
      onValueChange={(next, details) => onChange?.(
        details.reason === "input-clear" ? "" : next,
      )}
    />
  );
}

function NumberRead({
  value,
}: WidgetRenderProps<NumericWidgetValue>): ReactElement {
  return (
    <span className={textRoleVariants({ role: "value" })}>
      {formatNumber(value, { ...UNGROUPED, maximumFractionDigits: 20 })}
    </span>
  );
}

function NumberCell({ value }: WidgetRenderProps<NumericWidgetValue>): ReactElement {
  return <span className={textRoleVariants({ numeric: true })}>{formatNumber(value, { ...UNGROUPED, maximumFractionDigits: 20 }) || "—"}</span>;
}

function PercentRead({ value }: WidgetRenderProps<NumericWidgetValue>): ReactElement {
  const text = formatNumber(value, { style: "unit", unit: "percent", maximumFractionDigits: 2 });
  // An exact calculation can retain an unbounded percentage as a Decimal
  // infinity string. Keep that fact visible without changing numeric formatting's
  // general policy of omitting invalid or non-finite inputs.
  const infinity = value === Infinity || value === -Infinity || value === "Infinity" || value === "-Infinity";
  return <span className={textRoleVariants({ role: "value", numeric: true })}>{text || (infinity ? String(value) : "")}</span>;
}

export const integerWidget = {
  edit: IntegerEdit,
  read: NumberRead,
  cell: NumberCell,
} satisfies WidgetDefinition<NumericWidgetValue>;

export const floatWidget = {
  edit: FloatEdit,
  read: NumberRead,
  cell: NumberCell,
} satisfies WidgetDefinition<NumericWidgetValue>;

/** Read percentage points (65.687 means 65.69%), retaining the exact source value. */
export const percentWidget = {
  read: PercentRead,
  cell: PercentRead,
} satisfies WidgetDefinition<NumericWidgetValue>;

function normaliseNumber(value: NumericWidgetValue | undefined): number | null {
  if (typeof value === "number") return Number.isFinite(value) ? value : null;
  // Decimal columns arrive as exact strings on the wire (the Decimal scalar);
  // a numeric widget still renders and edits them as numbers.
  if (typeof value === "string" && value.trim() !== "") {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}
