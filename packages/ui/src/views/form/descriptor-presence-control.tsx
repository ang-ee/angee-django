import type { ReactElement, ReactNode } from "react";
import type { WidgetFocusTarget } from "../../widgets";

import { useUiT } from "../../i18n";
import { Button } from "../../ui/button";
import type { FieldDescriptor } from "../page";
import { NUMBER_WIDGETS, emptyValueForField } from "./field-values";
import { initialFormSpecValue, type FormSpecFieldDescriptor } from "./form-spec";

/**
 * The value a field's control shows: what it holds, or, holding nothing, its default. Omitting a field
 * with a default means that default, so the control shows it instead of a "Not set" placeholder.
 */
export function presentedValue(field: FieldDescriptor, value: unknown): unknown {
  return value === undefined && hasShownDefault(field) ? field.defaultValue : value;
}

/** A default other than `null`: a `null` default is the field left empty, which keeps its own affordances. */
function hasShownDefault(field: FieldDescriptor): boolean {
  return Boolean(field.hasDefault) && field.defaultValue !== null && field.defaultValue !== undefined;
}

/**
 * Shared omission/null affordances around either form owner's native control. "Set value" writes the
 * field's empty value, or its default with "Use default"; a field holding nothing that shows its own
 * control (`showsOwnControl`) offers neither, so neither ever writes a value the field already holds.
 */
export function DescriptorPresenceControl({ field, value, readOnly, onChange, onCommit, controlRef, children }: {
  field: FieldDescriptor;
  value: unknown;
  readOnly?: boolean;
  onChange: (value: unknown) => void;
  onCommit?: () => void;
  controlRef?: (target: WidgetFocusTarget | null) => void;
  children: ReactNode;
}): ReactElement {
  const t = useUiT();
  // A field holding nothing shows its default (`presentedValue`); omitting it again would change nothing.
  if (value === undefined && hasShownDefault(field)) return <>{children}</>;
  if (showsOwnControl(field, value)) {
    return <>{children}{!readOnly ? <div className="mt-1 flex flex-wrap items-center gap-1 text-12 text-fg-subtle">
      <span>{value === null ? t("form.value.leftEmpty") : field.omittable ? t("form.value.optional") : t("form.value.notSet")}</span>
      {field.nullable && value !== null ? <Button type="button" size="sm" variant="ghost"
        onClick={() => { onChange(null); onCommit?.(); }}>{t("form.value.leaveEmpty")}</Button> : null}
      {field.omittable && value !== undefined ? <Button type="button" size="sm" variant="ghost"
        onClick={() => { onChange(undefined); onCommit?.(); }}>{t("form.value.omit")}</Button> : null}
    </div> : null}</>;
  }
  if ((field.omittable || field.nullable) && value === undefined) {
    return <div className="flex items-center gap-2">
      <span className="text-13 text-fg-subtle">{t("form.value.notSet")}</span>
      {!readOnly ? <Button ref={controlRef} type="button" size="sm" variant="secondary"
        onClick={() => { onChange(presentValue(field, Boolean(field.hasDefault))); onCommit?.(); }}>
        {field.hasDefault ? t("form.value.useDefault") : t("form.value.set")}
      </Button> : null}
      {!readOnly && field.nullable ? <Button type="button" size="sm" variant="ghost"
        onClick={() => { onChange(null); onCommit?.(); }}>{t("form.value.leaveEmpty")}</Button> : null}
    </div>;
  }
  if (field.nullable && value === null) {
    return <>
      <span className="text-13 text-fg-subtle">{t("form.value.leftEmpty")}</span>
      {!readOnly ? <div className="mt-1 flex flex-wrap gap-1">
        <Button ref={controlRef} type="button" size="sm" variant="ghost"
          onClick={() => { onChange(presentValue(field, false)); onCommit?.(); }}>
          {t("form.value.set")}
        </Button>
        {field.omittable ? <Button type="button" size="sm" variant="ghost"
          onClick={() => { onChange(undefined); onCommit?.(); }}>{t("form.value.notSet")}</Button> : null}
      </div> : null}
    </>;
  }
  const omit = field.omittable && !hasShownDefault(field) && !field.hideOmitAction;
  return <>{children}{!readOnly && (omit || field.nullable) ? <div className="mt-1 flex flex-wrap gap-1">
    {field.nullable ? <Button type="button" size="sm" variant="ghost"
      onClick={() => { onChange(null); onCommit?.(); }}>{t("form.value.leaveEmpty")}</Button> : null}
    {omit ? <Button type="button" size="sm" variant="ghost"
      onClick={() => { onChange(undefined); onCommit?.(); }}>{t("form.value.notSet")}</Button> : null}
  </div> : null}</>;
}

/**
 * Whether `field`, holding nothing (`undefined`) or `null`, shows its own control with a hint rather
 * than a placeholder: a plain optional input (`isCompactOptionalScalar`), or a field whose empty value
 * is `null` (`emptyValueForField`: a number, a date, a relation, an untyped value), which has no
 * "present but empty" state, holding `null`, or nothing with no default other than `null` to use.
 */
function showsOwnControl(field: FieldDescriptor, value: unknown): boolean {
  if (value !== undefined && value !== null) return false;
  if (isCompactOptionalScalar(field)) return true;
  // A nullable field whose default is `null` (an optional relation) holds nothing either way: its control shows it empty.
  if (value === undefined && field.nullable && field.hasDefault && field.defaultValue === null) return true;
  return Boolean(field.omittable || field.nullable) && emptyValueForField(field) === null
    && (value === null || !hasShownDefault(field));
}

/** Plain optional inputs stay usable while retaining distinct omitted/null values. */
function isCompactOptionalScalar(field: FieldDescriptor): boolean {
  const numericInput = isNumericInput(field);
  return Boolean(
    field.omittable
    && (
      !field.hasDefault
      || (field.defaultValue === null && numericInput)
    )
    && !field.presenceRequired
    && !field.objectTemplate
    && !field.itemTemplate
    && (field.kind === "string" || numericInput),
  );
}

/**
 * What "Use default" writes, the field's default, or "Set value": its empty value or its template's
 * seeds, never `null`, since a field whose empty value is `null` shows its own control instead.
 */
function presentValue(field: FieldDescriptor, useDefault: boolean): unknown {
  return initialFormSpecValue({
    ...field,
    nullable: useDefault ? field.nullable : false,
    hasDefault: useDefault,
  } as FormSpecFieldDescriptor);
}

/** A number by its kind or by its own widget (`NUMBER_WIDGETS`); numeric widgets also render exact Decimal strings from JSON Schema unions. */
function isNumericInput(field: FieldDescriptor): boolean {
  return field.kind === "integer" || field.kind === "number" || NUMBER_WIDGETS.has(field.widget ?? "");
}
