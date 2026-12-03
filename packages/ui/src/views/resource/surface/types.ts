import * as React from "react";
import { type ModelMetadata, type QueryFilter, type Row } from "@angee/metadata";
import { type BaseRecord } from "@refinedev/core";
import { type ColumnDef, type Row as TableRowModel, type Table as TableModel, type VisibilityState } from "@tanstack/react-table";
import { type Virtualizer } from "@tanstack/react-virtual";
import { type AggregateBucket, type AngeeListBatchEntry } from "@angee/refine";
import type { ResourceQuery } from "@angee/metadata";
import type { ResourceViewContextValue } from "../resource-view-context";
import { type ResourceListOrder, type ResourceViewFilter, type ResourceViewGroup } from "../resource-view-model";
import { type GroupedListItem, type GroupMeasure, type RowGroup, type VisibleFieldOption } from "../resource-view-list-body";
import type { ColumnDescriptor } from "../../page";
import { type ResolvedBoardLaneSource } from "../resource-view-board-lanes";
import type { AllMatchingGroups, AllMatchingRecords, BoardCardPlacement, BoardOrder } from "../resource-view-types";
import type { CollectionSource } from "../collection-source";
import type { GroupedRenderShown } from "../resource-view-grouped-model";
export type RowRecord = BaseRecord & Row;
export type ResourceFilterInput = Record<string, unknown>;

export type StringIdRow = Row & { id: string };

/**
 * The records behind pages that are not records (a grouped client list pages its
 * root groups): their total and how many precede the current page.
 */
export interface ListRecordFacts {
  total: number;
  before: number;
}

export interface ResourceListSnapshot<TRow extends Row = Row> {
  rows: readonly TRow[];
  total: number | undefined;
  page: number;
  pageSize: number;
  pageCount: number | undefined;
  hasNext: boolean;
  hasPrev: boolean;
  /** Present only when pages are not records. */
  records?: ListRecordFacts;
  fetching: boolean;
  error?: Error | null;
  navigationScope?: ListViewNavigationScope;
}

export interface ListViewNavigationScope {
  filter: ResourceViewFilter | undefined;
  order: ResourceListOrder | undefined;
  page: number;
  pageSize: number;
}

export interface UseResourceViewSurfaceProps<TRow extends Row = Row> {
  resource: string;
  relatedModels?: readonly string[];
  source?: CollectionSource<TRow>;
  columns: readonly ColumnDescriptor<TRow>[];
  /** Server tables fetch visible display columns. Other row renderers can read all declared columns. */
  selectVisibleColumns?: boolean;
  fields?: readonly string[];
  filter?: ResourceFilterInput;
  order?: ResourceListOrder;
  resourceView: ResourceViewContextValue;
  modelMetadata?: ModelMetadata | null;
  groupStack?: readonly ResourceViewGroup[];
  defaultExpandedGroups?: "all" | "none";
  laneSource?: ResolvedBoardLaneSource | null;
  enabled?: boolean;
  onListStateChange?: (state: ResourceListSnapshot<TRow>) => void;
  /** The list offers "Select all N" (`ListViewProps.selectAllMatching`): the surface states its `matching`. */
  selectAllMatching?: boolean;
}

export interface UseRowsResourceViewSurfaceProps<
  TRow extends StringIdRow = StringIdRow,
> {
  rows: readonly TRow[];
  query?: ResourceQuery;
  columns: readonly ColumnDescriptor<TRow>[];
  resourceView: ResourceViewContextValue;
  modelMetadata?: ModelMetadata | null;
  groupStack?: readonly ResourceViewGroup[];
  fetching?: boolean;
  error?: Error | null;
  onListStateChange?: (state: ResourceListSnapshot<TRow>) => void;
}

export interface ResourceListResult {
  summary?: string;
  rows: readonly Row[];
  total: number | undefined;
  pageCount: number | undefined;
  page: number;
  pageSize: number;
  pageInfo: undefined;
  hasNext: boolean;
  hasPrev: boolean;
  /**
   * What one page counts: records, or root groups (a server grouped surface, or a
   * grouping client table). The surface that pages decides it; views read it.
   */
  pageUnit: "records" | "groups";
  /** Present only when pages are not records. */
  records?: ListRecordFacts;
  setPage: (page: number) => void;
  firstPage: () => void;
  nextPage: () => void;
  prevPage: () => void;
  lastPage: () => void;
  fetching: boolean;
  error: Error | null;
  refetch: () => void;
}

export interface ResourceViewPresentationSurface<TRow extends Row = Row> {
  tableColumns: readonly ColumnDef<TRow>[];
  table: TableModel<TRow>;
  columnVisibility: VisibilityState;
  visibleColumnCount: number;
  visibleFields: readonly VisibleFieldOption[];
  toggleVisibleField: (id: string, visible: boolean) => void;
  rowModels: readonly TableRowModel<TRow>[];
  selectedIds: ReadonlySet<string>;
  tableScrollRef: React.RefObject<HTMLDivElement | null>;
  rowVirtualizer: Virtualizer<HTMLDivElement, Element>;
}

export interface FlatResourceViewPresentationSurface<TRow extends Row = Row>
  extends ResourceViewPresentationSurface<TRow> {
  pageIds: readonly string[];
  allPageSelected: boolean;
  somePageSelected: boolean;
  setPageSelection: (checked: boolean) => void;
  groupedRows: readonly RowGroup<TRow>[];
  boardDragEnabled: boolean;
  boardRankField?: string;
  boardRankInputField?: string;
  boardOptimisticPlacementByRowId: ReadonlyMap<string, BoardCardPlacement>;
  onBoardCardMove?: (
    row: TRow,
    laneId: string | null,
    order?: BoardOrder,
  ) => void | Promise<void>;
}

interface ResourceViewSurfaceBase<TRow extends Row = Row> {
  list: ResourceListResult;
  listState: ResourceListSnapshot<TRow>;
  rows: readonly TRow[];
  requestedFields: readonly string[];
  mergedFilter: QueryFilter;
  sortOrder: ResourceListOrder | undefined;
  /**
   * What "Select all N" would select (`bulkActions` → `allMatching`), on a list that
   * offers it where the pager counts what a verb acts on: a flat native read, or a
   * native read grouped by one level. Present whether or not the read has settled.
   */
  matching?: SurfaceMatching;
}

export interface SurfaceMatching {
  /**
   * The pager's unit and the read whose matches it counts, as this surface's own request
   * holds it: the public member less its total, held from the request value it is taken
   * from, so it changes only when that request does.
   */
  selects: Omit<AllMatchingRecords, "total"> | Omit<AllMatchingGroups, "total">;
  /** The read's settled total (`list.total`); undefined while its page loads or after it failed. */
  total: number | undefined;
  /** The loaded records' ids. */
  loaded: readonly string[];
  /** The read matches records beyond the loaded ones; false until its total has settled. */
  more: boolean;
}

export interface ResourceViewSurface<TRow extends Row = Row>
  extends ResourceViewSurfaceBase<TRow>,
    FlatResourceViewPresentationSurface<TRow> {
  kind: "flat";
}

/** Fields owned only by the server-grouped render stream. */
export interface GroupedResourceViewSurface<TRow extends Row = Row>
  extends ResourceViewSurfaceBase<TRow>,
    ResourceViewPresentationSurface<TRow> {
  kind: "grouped";
  /** Grand-total measure footer for the grouped result. */
  footerAggregate: AggregateBucket | null;
  /** Resolved measures shared by grouped queries and the rendered footer. */
  measures: readonly GroupMeasure[];
  /** Set a server-grouped sub-group/leaf scope's page. */
  setScopePage: (key: string, page: number) => void;
  /** Change a group's native page size and reset it to the first page. */
  setScopePageSize: (key: string, pageSize: number) => void;
  /** The windowed server-grouped render stream. */
  groupedItems: readonly GroupedListItem<TRow>[];
  /** The pages that stream shows, for checking a selection's captured places against it. */
  shown: GroupedRenderShown;
  /** Server `_groups` bucket expansion keys. */
  expandedKeys: ReadonlySet<string>;
  toggleGroup: (key: string) => void;
  /** Expand or collapse several buckets at once, for example every visible group. */
  setGroupsExpanded: (keys: readonly string[], expanded: boolean) => void;
}

export const EMPTY_ARRAY = [] as const;
export const EMPTY_BOARD_PLACEMENTS: ReadonlyMap<string, BoardCardPlacement> = new Map();
export const EMPTY_SELECTED_IDS: ReadonlySet<string> = new Set();
export const EMPTY_EXPANDED_KEYS: ReadonlySet<string> = new Set();
export const EMPTY_LEAF_RESULTS: ReadonlyMap<string, AngeeListBatchEntry> = new Map();

export interface RowsResourceViewSurface<TRow extends StringIdRow = StringIdRow>
  extends FlatResourceViewPresentationSurface<TRow> {
  kind: "flat";
  list: ResourceListSnapshot<TRow>;
  listState: ResourceListSnapshot<TRow>;
  rows: readonly TRow[];
  sourceRows: readonly TRow[];
  /** The normalized filter applied by this surface's native row model. */
  mergedFilter: QueryFilter;
}

export interface ResourceRowsSnapshotSource {
  rows: readonly Row[];
  total: number | undefined;
  page: number;
  pageSize: number;
  pageCount: number | undefined;
  hasNext: boolean;
  hasPrev: boolean;
  records?: ListRecordFacts;
  fetching: boolean;
  error: Error | null;
}

export interface UseResourceRowsSnapshotOptions<TRow extends Row> {
  navigation?: Pick<ListViewNavigationScope, "filter" | "order">;
  onListStateChange?: (state: ResourceListSnapshot<TRow>) => void;
}
