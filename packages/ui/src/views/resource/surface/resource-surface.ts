import * as React from "react";
import { type Row } from "@angee/metadata";
import { MAX_PAGE_SIZE } from "@angee/refine";
import { useReactTable, getCoreRowModel, getExpandedRowModel, getGroupedRowModel, type ColumnDef, type ExpandedState, type Table } from "@tanstack/react-table";
import { useResourceListQuery } from "./resource-list-query";
import { useBoardLaneState } from "../resource-view-board-lanes";
import { modelRowId } from "../resource-view-codecs";
import { useResourceViewPresentationSurfaceFromTable } from "./presentation";
import { listResultFromTable, useResourceRowsSnapshot, useResourceViewQueryFacts, useResourceViewTableState, useSettledPageClamp } from "./table-state";
import type { ResourceViewSurface, SurfaceMatching, UseResourceViewSurfaceProps } from "./types";
import { useCollectionQueryBatch } from "../collection-source";
import { EMPTY_ARRAY } from "./types";
export function useResourceViewSurface<TRow extends Row = Row>({
  source,
  relatedModels,
  columns,
  selectVisibleColumns,
  fields,
  filter,
  order,
  resourceView,
  modelMetadata = null,
  groupStack,
  laneSource,
  enabled = true,
  onListStateChange,
  selectAllMatching = false,
}: UseResourceViewSurfaceProps<TRow>): ResourceViewSurface<TRow> {
  const { requestedFields, mergedFilter, sortOrder } =
    useResourceViewQueryFacts({
      columns,
      fields,
      filter,
      order,
      resourceView,
      modelMetadata,
      laneSource,
      groupStack,
      selectVisibleColumns,
    });
  const rowGroupStack = groupStack ?? resourceView.state.groupStack;
  const [expanded, setExpanded] = React.useState<ExpandedState>({});
  const dataResource = modelMetadata?.resource ?? null;
  const tableState = useResourceViewTableState({
    query: source?.query,
    columns,
    resourceView,
    modelMetadata,
    groupStack:
      laneSource && resourceView.state.view === "board" ? [] : rowGroupStack,
    sortOrder,
    maxPageSize: MAX_PAGE_SIZE,
  });
  const {
    tableColumns,
    columnVisibility,
    effectiveColumnVisibility,
    setColumnVisibility,
    pagination: paginationState,
    sorting: sortingState,
    grouping,
    meta,
    rowSelection,
    handlePaginationChange,
    handleSortingChange,
    handleRowSelectionChange,
  } = tableState;
  const active = enabled && Boolean(source || dataResource);
  const listQuery = useResourceListQuery({
    resource: source ? null : dataResource,
    scope: {
      filter: mergedFilter,
      order: sortOrder,
      page: paginationState.pageIndex + 1,
      pageSize: paginationState.pageSize,
    },
    fields: requestedFields,
    relatedModels,
    enabled: active && !source,
  });
  const sourceRequests = React.useMemo(
    () =>
      active
        ? [
            {
              key: "root",
              filter: mergedFilter,
              order: sortOrder,
              page: paginationState.pageIndex + 1,
              pageSize: paginationState.pageSize,
            },
          ]
        : [],
    [
      active,
      mergedFilter,
      sortOrder,
      paginationState.pageIndex,
      paginationState.pageSize,
    ],
  );
  const authored = useCollectionQueryBatch(source?.rows, sourceRequests).get(
    "root",
  );
  const rows = (
    source ? authored?.data?.rows ?? EMPTY_ARRAY : listQuery.result.data
  ) as TRow[];
  const total = source ? authored?.data?.total : listQuery.result.total;
  const fetching = source
    ? authored?.fetching ?? active
    : listQuery.query.isFetching;
  const error = source ? authored?.error : listQuery.query.error;
  const refetchRows = source ? authored?.refetch : listQuery.query.refetch;
  const settled = source
    ? authored?.data !== undefined && !error
    : listQuery.query.isSuccess && !listQuery.query.isPlaceholderData;
  useSettledPageClamp(
    resourceView,
    total === undefined ? undefined : Math.max(1, Math.ceil(total / paginationState.pageSize)),
    active && settled && !fetching,
  );
  const table: Table<TRow> = useReactTable<TRow>({
    data: rows,
    columns: tableColumns as ColumnDef<TRow>[],
    rowCount: total,
    pageCount: total === undefined ? -1 : undefined,
    manualPagination: true,
    manualSorting: true,
    manualFiltering: true,
    enableMultiSort: false,
    meta,
    getCoreRowModel: getCoreRowModel(),
    state: {
      columnVisibility: effectiveColumnVisibility,
      expanded,
      grouping,
      pagination: paginationState,
      rowSelection,
      sorting: sortingState,
    },
    onColumnVisibilityChange: setColumnVisibility,
    onExpandedChange: setExpanded,
    onPaginationChange: handlePaginationChange,
    onRowSelectionChange: (updater) => handleRowSelectionChange(updater, table),
    onSortingChange: handleSortingChange,
    getRowId: (row, index) => modelRowId(row, index, dataResource),
    enableRowSelection: (row) => !row.getIsGrouped(),
    getGroupedRowModel: getGroupedRowModel(),
    getExpandedRowModel: getExpandedRowModel(),
    autoResetPageIndex: false,
    autoResetExpanded: false,
  });
  const boardLaneState = useBoardLaneState<TRow>({
    laneSource,
    modelMetadata,
    rows,
    enabled: active && resourceView.state.view === "board",
    refetchRows: refetchRows ?? (() => {}),
  });
  const list = React.useMemo(
    () => ({
      ...listResultFromTable(table, {
        error: error ?? null,
        fetching: fetching || boardLaneState.fetching,
        refetch: () => {
          refetchRows?.();
        },
        rows,
        total,
      }),
      summary: authored?.data?.summary,
    }),
    [
      authored?.data?.summary,
      boardLaneState.fetching,
      table,
      rows,
      total,
      error,
      fetching,
      refetchRows,
    ],
  );
  const listState = useResourceRowsSnapshot<TRow>(list, {
    navigation: { filter: mergedFilter, order: sortOrder },
    onListStateChange,
  });

  const presentation = useResourceViewPresentationSurfaceFromTable({
    table,
    columnVisibility,
    resourceView,
    groupStack,
    boardLaneState,
  });
  // The rows read counts its records; its `where` is what "Select all N" selects.
  const where = selectAllMatching && !source ? listQuery.where : undefined;
  const selects = React.useMemo<SurfaceMatching["selects"] | undefined>(
    () => where ? { unit: "records", read: { where } } : undefined, [where]);
  const matching = React.useMemo<SurfaceMatching | undefined>(() => selects ? {
    selects, total, loaded: presentation.pageIds,
    more: total !== undefined && total > presentation.pageIds.length,
  } : undefined, [selects, total, presentation.pageIds]);

  return {
    kind: "flat",
    list,
    listState,
    rows,
    requestedFields,
    mergedFilter,
    sortOrder,
    ...(matching ? { matching } : {}),
    ...presentation,
  };
}

/** Max rows a client resource fetches in one page; warn (never truncate silently) at the cap. */
export const CLIENT_ROW_MODEL_FETCH_CAP = 1000;
