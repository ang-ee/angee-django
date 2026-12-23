import { FILTER_OPERATORS, type FilterOperator } from "@angee/metadata";
import { DEFAULT_PAGE_SIZE, normalisePageSize } from "../page-size";
import type { ResourceViewInitialState } from "./filter";
/** The framework's own view kinds; addons contribute more through `<model>#views`.
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export const RESOURCE_VIEW_KINDS = ["list", "board", "gallery", "calendar", "gantt", "dashboard"] as const;

/** The calendar kind's window modes; `month` is the default period and `list` lists a month's occurrences by day.
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export const CALENDAR_VIEW_MODES = ["month", "week", "day", "list"] as const;
export type CalendarViewMode = (typeof CALENDAR_VIEW_MODES)[number];
/**
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export const DEFAULT_CALENDAR_VIEW_MODE: CalendarViewMode = "month";
/** The anchor date's serialized shape — a local `yyyy-MM-dd`.
 * @kind null
 * @reason Format utility: converts data to display or storage text.
 */
export const CALENDAR_ANCHOR_FORMAT = "yyyy-MM-dd";
/**
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export const DEFAULT_RESOURCE_VIEW_PAGE_SIZE = DEFAULT_PAGE_SIZE;

export type BuiltInResourceViewKind = (typeof RESOURCE_VIEW_KINDS)[number];
/** A view kind: a built-in one, or a contributed kind's namespaced id (`insights.graph`). */
export type ResourceViewKind = BuiltInResourceViewKind | `${string}.${string}`;

/**
 * @kind null
 * @reason Codec and transport infrastructure: translates runtime data and addresses.
 */
export function isBuiltInResourceViewKind(kind: string): kind is BuiltInResourceViewKind {
  return RESOURCE_VIEW_KINDS.includes(kind as BuiltInResourceViewKind);
}

/** A built-in kind, or a contributed kind's id (namespaced, so it never collides with one).
 * @kind null
 * @reason Codec and transport infrastructure: translates runtime data and addresses.
 */
export function isResourceViewKind(value: string): value is ResourceViewKind {
  return isBuiltInResourceViewKind(value) || /^[a-z0-9_-]+\.[a-z0-9_.-]+$/i.test(value);
}
export type ResourceListOrder = Record<string, unknown>;

/**
 * Which data-controls a kind can carry — the owner map on the kind. The toolbar
 * reads the active kind's applicability to gate the filter/search box, the pager,
 * the group-by picker, and the columns chooser rather than each page hiding them.
 * `requiresSources` marks a kind offered only where the composing page declares
 * the data it needs (the calendar's windowed occurrence sources).
 */
export interface ResourceViewKindCapabilities {
  /** The group-by picker + group/board lane renderers apply. */
  grouping: boolean;
  /** The pager applies. */
  pagination: boolean;
  /** The column show/hide chooser applies. */
  columns: boolean;
  /** The filter/search box applies. */
  filter: boolean;
  /** The kind is offered only where the page declares what it needs (its data source, or a card to draw). */
  requiresSources?: boolean;
}

/** The applicable data-controls per resource-view kind (the owner map on the kind).
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export const RESOURCE_VIEW_KIND_CAPABILITIES: Record<
  BuiltInResourceViewKind,
  ResourceViewKindCapabilities
> = {
  list: { grouping: true, pagination: true, columns: true, filter: true },
  // Board grouping may be backed by a declared laneSource; the kind still uses
  // the group control, but lanes can come from the relation owner instead of rows.
  board: { grouping: true, pagination: true, columns: false, filter: true },
  // The gallery pages the collection's records as cards; it never groups. It is
  // offered where the list has a card to draw (a page card, declared gallery fields
  // or the model's registered card) or a page or view opens on it.
  gallery: { grouping: false, pagination: true, columns: false, filter: true, requiresSources: true },
  gantt: { grouping: true, pagination: true, columns: false, filter: true, requiresSources: true },
  // A windowed occurrence fetch takes only window args in v1: no pagination, no
  // group-by, no columns chooser, and no filter/search (a filterable calendar is
  // a named follow-up needing backend query args).
  calendar: {
    grouping: false,
    pagination: false,
    columns: false,
    filter: false,
    requiresSources: true,
  },
  dashboard: {
    grouping: false,
    pagination: false,
    columns: false,
    filter: true,
    requiresSources: true,
  },
};

/** All applicable, for a surface (e.g. an in-memory rows list) that names no kind.
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export const FULL_RESOURCE_VIEW_KIND_CAPABILITIES: ResourceViewKindCapabilities = {
  grouping: true,
  pagination: true,
  columns: true,
  filter: true,
};

/**
 * The active kind's applicability: a built-in kind's own, a contributed kind's
 * declared capabilities, or all-applicable when no kind is named.
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export function resourceViewKindCapabilities(
  view: ResourceViewKind | undefined,
  contributed?: ResourceViewKindCapabilities,
): ResourceViewKindCapabilities {
  if (!view) return FULL_RESOURCE_VIEW_KIND_CAPABILITIES;
  if (isBuiltInResourceViewKind(view)) return RESOURCE_VIEW_KIND_CAPABILITIES[view];
  return contributed ?? FULL_RESOURCE_VIEW_KIND_CAPABILITIES;
}

/**
 * The kinds a page offers, in declaration order: every kind whose capability is
 * unconditional, plus each `requiresSources` kind whose data the page declares.
 * The switcher's options derive from this — never a hardcoded array.
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export function availableResourceViewKinds(
  declared: { calendar?: boolean; gantt?: boolean; dashboard?: boolean; gallery?: boolean } = {},
): readonly BuiltInResourceViewKind[] {
  return RESOURCE_VIEW_KINDS.filter((kind) => {
    if (!RESOURCE_VIEW_KIND_CAPABILITIES[kind].requiresSources) return true;
    if (kind === "gallery") return declared.gallery ?? false;
    if (kind === "calendar") return declared.calendar ?? false;
    if (kind === "gantt") return declared.gantt ?? false;
    if (kind === "dashboard") return declared.dashboard ?? false;
    return false;
  });
}

export type ResourceViewGroupGranularity = string;
/**
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export const RESOURCE_VIEW_SORT_DIRECTIONS = ["asc", "desc"] as const;
export type ResourceViewSortDirection =
  (typeof RESOURCE_VIEW_SORT_DIRECTIONS)[number];
export type ResourceViewOrderDirection = "ASC" | "DESC";
/**
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export const RESOURCE_VIEW_LOOKUP_OPERATORS = FILTER_OPERATORS;
export type ResourceViewLookupOperator = FilterOperator;
export type ResourceViewFacetLookupOperator = FilterOperator;

/** Whether a string is one of the supported lookup operators.
 * @kind null
 * @reason Codec and transport infrastructure: translates runtime data and addresses.
 */
export function isLookupOperator(value: string): value is ResourceViewLookupOperator {
  return (RESOURCE_VIEW_LOOKUP_OPERATORS as readonly string[]).includes(value);
}

export function defaultResourceViewPageSize(initial: ResourceViewInitialState): number {
  return normalisePageSize(initial.pageSize ?? DEFAULT_RESOURCE_VIEW_PAGE_SIZE);
}
