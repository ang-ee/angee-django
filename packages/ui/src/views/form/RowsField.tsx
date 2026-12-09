/**
 * Array-of-objects composition for the `rows` widget. By default the server owns
 * row count; `widgetOptions.addRemove` (off by default) lets the user add and
 * remove rows with the same actions and look as {@link EditableLines}. This view edits cells in place through immutable controlled-value
 * updates, renders every cell through the shared labeled descriptor/relation
 * path, and scopes validation by dotted paths such as `rows.0.target`.
 *
 * This is deliberately distinct from {@link EditableLines}: `RowsField` maps a
 * fixed server-computed value, while `EditableLines` owns variable-N document
 * lines through react-hook-form's `useFieldArray` and add/remove/reorder actions.
 * Relation cells here retain their form-spec relation config; the divergence
 * from EditableLines' metadata-derived relation-cell path is tracked for later
 * reconciliation outside this fixed-N contract.
 */
import type { ReactElement, ReactNode } from "react";

import { Glyph } from "../../chrome/Glyph";
import { DetailSection } from "../../fragments/DetailSurface";
import { useUiT } from "../../i18n";
import { Button } from "../../ui/button";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "../../ui/table";
import { RequiredMark } from "../../ui/field";
import { titleCase } from "../../lib/titleCase";
import type {
  WidgetDefinition,
  WidgetField,
  WidgetRenderProps,
} from "../../widgets/types";
import type { FormSpecFieldDescriptor } from "./form-spec";
import { LabeledDescriptorField } from "./DescriptorFieldList";
import { updatedRecord } from "./field-values";
import { isCompositeFieldDescriptor, isFieldControlVisible } from "./form-view-model";
import { messagesForDottedPath } from "./validation-errors";

export type RowsValue = readonly Record<string, unknown>[];

type RowsWidgetField = WidgetField & {
  rowTemplate?: readonly FormSpecFieldDescriptor[];
};

function RowsEdit(props: WidgetRenderProps<RowsValue>): ReactElement {
  return <RowsField {...props} />;
}

function RowsRead(props: WidgetRenderProps<RowsValue>): ReactElement {
  return <RowsField {...props} readOnly />;
}

/**
 * Render fixed-N object rows as a table, or titled sections with rowTitle.
 * Both layouts evaluate showWhen against each row. Tables retain empty cells
 * for hidden fields so the remaining values stay under their column headers.
 * @kind surface
 */
export function RowsField({
  value,
  field,
  messages = [],
  readOnly = false,
  disabled,
  onChange,
  onCommit,
  controlRef,
  rowTitle,
}: WidgetRenderProps<RowsValue> & {
  rowTitle?: (row: Readonly<Record<string, unknown>>, index: number) => ReactNode;
}): ReactElement {
  const t = useUiT();
  const rows = rowsValue(value);
  const fieldName = rowsFieldName(field);
  const addRemove = !readOnly && !rowTitle && field?.widgetOptions?.addRemove === true;
  const template = rowTemplate(field);
  const columns = template.filter((column) =>
    !rows.length ? !column.hidden : rows.some((row) => isFieldControlVisible(column, row)),
  );
  const rowFields = (row: Record<string, unknown>, rowIndex: number) => {
    const visibleColumns = columns.filter((column) => isFieldControlVisible(column, row));
    const focusColumn = visibleColumns.find((column) => !column.readOnly);
    return (rowTitle ? visibleColumns : columns).map((column) => {
      const cellPath = `${fieldName}.${rowIndex}.${column.name}`;
      const control = visibleColumns.includes(column) ? <LabeledDescriptorField
        field={{ ...column, name: cellPath, label: column.label ?? titleCase(column.name) }}
        value={row[column.name]}
        dialogValues={row}
        messages={messagesForDottedPath(messages, cellPath)}
        readOnly={readOnly || column.readOnly}
        disabled={disabled}
        showLabel={Boolean(rowTitle)}
        showDescription={Boolean(rowTitle)}
        onChange={(next) => onChange?.(rows.map((current, currentIndex) =>
          currentIndex === rowIndex ? updatedRecord(current, column.name, next) : current,
        ))}
        onCommit={onCommit}
        controlRef={rowIndex === 0 && column === focusColumn ? controlRef : undefined}
      /> : null;
      return rowTitle
        ? <div key={column.name} className={isCompositeFieldDescriptor(column) ? "md:col-span-2" : undefined}>{control}</div>
        : <TableCell key={column.name} className={readOnly ? "min-w-32 align-top" : "min-w-48 align-top"}>{control}</TableCell>;
    });
  };

  if (rowTitle) {
    return <div
      role="group"
      id={field?.controlProps?.id}
      aria-labelledby={field?.controlProps?.["aria-labelledby"]}
      aria-label={field?.controlProps?.["aria-labelledby"] ? undefined : typeof field?.label === "string" ? field.label : titleCase(fieldName)}
      aria-describedby={field?.controlProps?.["aria-describedby"]}
      className="space-y-4"
    >
      {rows.map((row, rowIndex) => <DetailSection key={rowIndex} title={rowTitle(row, rowIndex)} density="sm">
        <div className="grid gap-4 md:grid-cols-2">{rowFields(row, rowIndex)}</div>
      </DetailSection>)}
    </div>;
  }

  return (
    <div className="overflow-x-auto rounded-6 border border-border">
      <Table
        id={field?.controlProps?.id}
        aria-label={
          typeof field?.label === "string" ? field.label : titleCase(fieldName)
        }
        aria-describedby={field?.controlProps?.["aria-describedby"]}
        density={readOnly ? "compact" : "comfortable"}
        className="min-w-max"
      >
        <TableHeader>
          <TableRow>
            {columns.map((column) => (
              <TableHead
                key={column.name}
                scope="col"
                title={
                  typeof column.description === "string"
                    ? column.description
                    : undefined
                }
              >
                {column.label ?? titleCase(column.name)}
                <RequiredMark required={column.required} className="ml-1" />
              </TableHead>
            ))}
            {addRemove ? <TableHead scope="col"><span className="sr-only">{t("lines.remove")}</span></TableHead> : null}
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((row, rowIndex) => (
            // Rows are edited in place and never sorted; an added row goes last and a removed
            // row shifts the rest, so the index stays the row identity.
            <TableRow key={rowIndex}>
              {rowFields(row, rowIndex)}
              {addRemove ? <TableCell className="w-0 align-top">
                <Button type="button" variant="ghost" size="sm" aria-label={t("lines.remove")} disabled={disabled}
                  onClick={() => onChange?.(rows.filter((_row, index) => index !== rowIndex))}>
                  <Glyph name="trash" decorative />
                </Button>
              </TableCell> : null}
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {addRemove ? <Button type="button" variant="ghost" size="sm" disabled={disabled}
        onClick={() => onChange?.([...rows, emptyRow(template)])}>
        <Glyph name="plus" decorative />{t("lines.add")}
      </Button> : null}
    </div>
  );
}

function emptyRow(template: readonly FormSpecFieldDescriptor[]): Record<string, unknown> {
  return Object.fromEntries(template.flatMap((column) =>
    column.defaultValue === undefined ? [] : [[column.name, column.defaultValue]],
  ));
}

function rowsFieldName(field: WidgetField | undefined): string {
  if (!field?.name) {
    throw new Error('The "rows" widget requires a descriptor field name.');
  }
  return field.name;
}

function rowTemplate(
  field: WidgetField | undefined,
): readonly FormSpecFieldDescriptor[] {
  const descriptorField = field as RowsWidgetField | undefined;
  if (!descriptorField?.rowTemplate) {
    throw new Error('The "rows" widget requires field.rowTemplate.');
  }
  return descriptorField.rowTemplate;
}

function rowsValue(value: unknown): RowsValue {
  if (value == null) return [];
  if (
    !Array.isArray(value) ||
    value.some(
      (row) => !row || typeof row !== "object" || Array.isArray(row),
    )
  ) {
    throw new Error('The "rows" widget value must be an array of objects.');
  }
  return value as RowsValue;
}

export const rowsWidget = {
  acceptsRowTemplate: true,
  edit: RowsEdit,
  read: RowsRead,
} satisfies WidgetDefinition<RowsValue>;
