import type { ReactNode } from "react";
import type { QueryField, RelationRepresentationSelection } from "@angee/metadata";
import { developmentMode } from "../../lib/development-mode";
import type { Tone } from "../../lib/tones";
import type { FieldPresentation, StatusDisplay, WidgetOption } from "../../widgets/types";

import { PAGE_ELEMENT_SLOT } from "./types";

export type PageColumnAlign = "left" | "center" | "right";
export type ColumnAggregate =
  | "count"
  | "sum"
  | "avg"
  | "min"
  | "max"
  | (string & {});

export interface ColumnProps<TRow extends object = Record<string, unknown>> extends Pick<FieldPresentation, "fractionDigitsField"> {
  field: string;
  /** Native table identity when multiple presentations select the same field. */
  id?: string;
  /** Concrete GraphQL leaf paths selected for a computed object field. */
  selectionPaths?: readonly string[];
  header?: ReactNode;
  /** Keep an accessible table header while visually hiding its label. */
  headerVisuallyHidden?: boolean;
  widget?: string;
  /** Options passed to enum-like cell widgets; derived from SDL when omitted. */
  options?: readonly WidgetOption[];
  sortable?: boolean;
  /** Optional display columns start hidden until chosen in the header menu. */
  hiddenByDefault?: boolean;
  /** Required columns remain visible and cannot be hidden in the header menu. */
  hideable?: boolean;
  minWidth?: number;
  aggregate?: ColumnAggregate;
  align?: PageColumnAlign;
  /** The cell owns interactive controls; the row supplies keyboard activation without wrapping them. */
  interactive?: boolean;
  render?: (row: TRow) => ReactNode;
  /** Render this cell only when the row predicate matches; the column remains aligned. */
  showWhen?: (row: TRow) => boolean;
  tone?: Record<string, Tone>;
  /** Path of a second field rendered beneath the value as a stacked label/value pair. */
  subline?: string;
  /** Money widget: path to the FK owning the row's currency (see `WidgetField.currencyField`). */
  currencyField?: string;
  /** Status widget shape projected from the field unless explicitly authored. */
  statusDisplay?: StatusDisplay;
}

export interface ColumnDescriptor<
  TRow extends object = Record<string, unknown>,
> extends Pick<FieldPresentation, "fractionDigitsField"> {
  field: string;
  /** Native table identity retained when metadata projects a relation's display path. */
  id?: string;
  /** Native query metadata for a resolved column's projected values. */
  queryField?: QueryField;
  /** Concrete GraphQL leaf paths selected when `field` names an object relation or list. */
  selectionPaths?: readonly string[];
  /** Related record presentation resolved from resource metadata for an object list. */
  relationList?: NonNullable<RelationRepresentationSelection["relationList"]>;
  header?: ReactNode;
  /** Keep an accessible table header while visually hiding its label. */
  headerVisuallyHidden?: boolean;
  widget?: string;
  /** Options passed to enum-like cell widgets; derived from SDL when omitted. */
  options?: readonly WidgetOption[];
  sortable?: boolean;
  /** Optional display columns start hidden until chosen in the header menu. */
  hiddenByDefault?: boolean;
  /** Required columns remain visible and cannot be hidden in the header menu. */
  hideable?: boolean;
  minWidth?: number;
  aggregate?: ColumnAggregate;
  align?: PageColumnAlign;
  /** The cell owns interactive controls; the row supplies keyboard activation without wrapping them. */
  interactive?: boolean;
  render?: (row: TRow) => ReactNode;
  /** Render this cell only when the row predicate matches; the column remains aligned. */
  showWhen?: (row: TRow) => boolean;
  tone?: Record<string, Tone>;
  /** Path of a second field rendered beneath the value as a stacked label/value pair. */
  subline?: string;
  /** Metadata-resolved descriptor for {@link subline}. */
  sublineColumn?: ColumnDescriptor<TRow>;
  /** Money widget: path to the FK owning the row's currency (see `WidgetField.currencyField`). */
  currencyField?: string;
  /** Status widget shape projected from the field unless explicitly authored. */
  statusDisplay?: StatusDisplay;
}

/**
 * The tone a column's `tone` map assigns to a cell value: the descriptor answers
 * about its own value→tone vocabulary (a nullish value reads as the empty label),
 * falling back to `neutral`. The one owner of the `column.tone[label] ?? "neutral"`
 * read — both the table cell and the board lane dot route through it. Returns
 * `undefined` when the column declares no tone map (the caller renders plainly).
 */
export function columnTone<TRow extends object>(
  column: ColumnDescriptor<TRow>,
  value: unknown,
): Tone | undefined {
  if (!column.tone) return undefined;
  const label = value == null ? "" : String(value);
  return column.tone[label] ?? "neutral";
}

/**
 * A column's resolved table identity: its declared `id`, else its `field`. The one owner of that
 * fallback: table definitions, visibility, selections and relation projection all read it.
 */
export function columnId(column: Pick<ColumnDescriptor, "id" | "field">): string {
  return column.id ?? column.field;
}

/**
 * Each column with its resolved identity ({@link columnId}), in their order. Two columns with one
 * identity would share their visibility, sizing and sorting state, so in development a repeated
 * identity throws.
 */
export function resolvedColumns<TColumn extends Pick<ColumnDescriptor, "id" | "field">>(
  columns: readonly TColumn[],
): { id: string; column: TColumn }[] {
  const resolved = columns.map((column) => ({ id: columnId(column), column }));
  if (developmentMode()) {
    const seen = new Set<string>();
    for (const { id } of resolved) {
      if (seen.has(id)) throw new Error(`Duplicate column identity: ${id}`);
      seen.add(id);
    }
  }
  return resolved;
}

function ColumnMarker<
  TRow extends object = Record<string, unknown>,
>(_props: ColumnProps<TRow>): null {
  return null;
}

/**
 * @kind contribution
 */
export const Column = Object.assign(ColumnMarker, {
  [PAGE_ELEMENT_SLOT]: "column" as const,
});
