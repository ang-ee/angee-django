import * as React from "react";
import {
  ResourceQuery,
  resourceLifecycle,
  isClientRowModel,
  modelMetadataForLabel,
  useModelMetadata,
  useSchemaFieldMetadata,
} from "@angee/metadata";
import type { ModelMetadata, Row } from "@angee/metadata";
import { useUiT } from "../../../i18n";
import { useValueStable } from "../../../lib/use-value-stable";
import { modelChain, useAppRuntime, useContainer, useResourceRecordMatchFields, type ResourceCardContent, type ResourceViewKindContent } from "../../../runtime";
import { useContainerAdmission } from "../../form/container-admission";
import type { CardFrame } from "../../../ui/card";
import { withResourceViewScope, useResourceViewMaybe, type ResourceViewContextValue } from "../resource-view-context";
import { ResourceViewArchiveScopeContext, useArchiveScopeFilter } from "../surface/archive-scope";
import { useRecordChromeContextMaybe } from "../record-chrome-context";
import { DEFAULT_TEXT_FILTER_FIELD, Filter, isBuiltInResourceViewKind, resourceViewKindCapabilities } from "../resource-view-model";
import { ResourceViewKindsProvider, useOfferedResourceViewKinds, useResourceViewKindContent } from "../resource-view-kinds";
import { ContributedViewSurface } from "./contributed-view-surface";
import { GanttCollectionSurface } from "../../gantt/gantt-collection-surface";
import { LinkedGanttCollectionSurface } from "../../gantt/linked-gantt-collection-surface";
import { CalendarCollectionSurface } from "../../calendar/calendar-collection-surface";
import { type GroupedResourceViewSurface, type ResourceViewSurface, type UseResourceViewSurfaceProps } from "../resource-view-surface";
import type { ResolvedBoardLaneSource } from "../resource-view-board-lanes";
import type { CardRenderer, ListViewProps } from "../resource-view-types";
import type { WithPlacedBulkActions } from "../bulk-action";
import { resolveResourceViewGroup } from "../resource-view-utils";
import { columnsWithMetadataDefaults, relationFieldInfo } from "../model-metadata-defaults";
import { useRelationFacets } from "../../relation/relation-facet";
import { useScalarFacets } from "../../relation/scalar-facet";
import { declaredGroupDefaults, useAppliedRepeated, validateDeclaredGroupDefaults } from "../search/group-defaults";
import { initialResourceSorting } from "../resource-view-codecs";
import { useRowActionsSurface } from "../RowActions";
import { isBoardFoldField, isBoardRankField, ListViewContent } from "./content";
import { ClientSurfaceBody, GroupedServerSurfaceBody, ServerSurfaceBody } from "./surface-adapters";
import { ResourceQueryError } from "../ResourceQueryError";
import { validateResourceViewState } from "../model/state";
import { ErrorBanner } from "../../../fragments/ErrorBanner";
import { DashboardCollectionSurface } from "../../../dashboard/surface";
/**
 * @kind surface
 */
export function ListView<TRow extends Row = Row>(
  props: ListViewProps<TRow>,
): React.ReactElement {
  if (props.boardCard && (!props.boardCard.title || (props.boardCard.fields?.length ?? 0) > 4)) {
    throw new Error("ListView boardCard needs a title and at most four detail fields.");
  }
  // Below the public surface a page's bulk actions are held narrowed: no call can leave the split out.
  return <ListViewFrame<TRow> {...props} />;
}

/** `ListView`'s props as everything under it holds them. */
type ListViewSurfaceProps<TRow extends Row> = WithPlacedBulkActions<ListViewProps<TRow>, TRow>;

function ListViewFrame<TRow extends Row = Row>(
  props: ListViewSurfaceProps<TRow>,
): React.ReactElement {
  const resourceView = useResourceViewMaybe();
  const recordChrome = useRecordChromeContextMaybe();
  const archiveScope = props.presentation !== "embedded" || recordChrome === null;
  const metadata = useModelMetadata(props.source ? "" : props.resource);
  const modelMetadata = props.source ? null : metadata;
  const initial = React.useMemo(() => {
    try {
      return {
        state: {
          pageSize: props.pageSize,
          view: props.defaultView,
          sorting: initialResourceSorting(modelMetadata, props.order),
          ...declaredGroupDefaults(props.defaultGroup, props.defaultGroups),
        },
        error: null,
      };
    } catch (error) {
      return {
        state: {},
        error:
          error instanceof Error ? error : new Error("Invalid declared query."),
      };
    }
  }, [props.defaultView, props.pageSize, props.order, props.defaultGroup, props.defaultGroups, modelMetadata]);
  if (initial.error) return <ErrorBanner description={initial.error.message} />;
  return withResourceViewScope({
    ambient: resourceView,
    resource: props.source ? undefined : props.resource,
    baseFilter: props.baseFilter,
    presetIds: props.presetIds,
    scope: props.scope,
    presentation: props.presentation,
    initialState: initial.state,
    children: (scopedResourceView) => (
      <ResourceViewArchiveScopeContext.Provider value={archiveScope}>
        <ValidatedListViewBody<TRow> {...props} resourceView={scopedResourceView} />
      </ResourceViewArchiveScopeContext.Provider>
    ),
  });
}

function ValidatedListViewBody<TRow extends Row>(
  props: ListViewSurfaceProps<TRow> & { resourceView: ResourceViewContextValue },
): React.ReactElement {
  const t = useUiT();
  const metadata = useModelMetadata(props.source ? "" : props.resource);
  const query =
    props.source?.query ?? (metadata ? ResourceQuery.from(metadata) : null);
  // How this list groups its stored stack, decided once: lanes from a declared
  // relation, or the server group read (an authored source's groups document
  // included), whose native form is the one read that applies `GroupSpec.repeated`.
  const { view } = props.resourceView.state;
  const group = (view === "board" || view === "gantt") && props.laneSource ? { field: props.laneSource.field } : null;
  const serverGroups = !isClientRowModel(metadata?.resource) && (view === "list" || (view === "board" && !props.laneSource));
  const appliesRepeated = serverGroups && !props.source;
  // Lanes and a kind that never groups leave the stored stack unrendered.
  const acceptsRepeated = Boolean(group) || !resourceViewKindCapabilities(view).grouping || appliesRepeated;
  const resourceView = useAppliedRepeated(props.resourceView, acceptsRepeated);
  try {
    validateDeclaredGroupDefaults("ListView", props.defaultGroup, props.defaultGroups, resourceView.defaultState, t);
  } catch (error) {
    return <ErrorBanner description={error instanceof Error ? error.message : String(error)} />;
  }
  let error = resourceView.state.queryError;
  if (!error && props.renderPaneRow && view !== "list") {
    error = new Error(`Pane lists support only the list view.`);
  }
  if (!error && query) {
    try {
      const defaults = declaredGroupDefaults(props.defaultGroup, props.defaultGroups);
      query.groupsFrom(defaults.groupStack);
      for (const stack of Object.values(defaults.groupStacks)) query.groupsFrom(stack);
      // A flag left by a view switch or a URL is dropped above; only an authored default asking for it is refused.
      error = validateResourceViewState(resourceView.state, query, { appliesRepeated: acceptsRepeated }).queryError;
      query.toWhere(resourceView.baseFilter, resourceView.state.filter);
      if (group) query.group(group);
      const groups = query.groupsFrom(resourceView.state.groupStack);
      if (
        props.maxGroupDepth !== undefined &&
        groups.length > props.maxGroupDepth
      ) {
        throw new Error(
          `This collection supports at most ${props.maxGroupDepth} grouping levels.`,
        );
      }
      const effectiveGroups = group ? [group] : groups;
      if (effectiveGroups.length > 0) {
        if (serverGroups) {
          query.toGroupBy(effectiveGroups);
        } else {
          query.selection(effectiveGroups);
        }
      }
    } catch (cause) {
      error =
        cause instanceof Error ? cause : new Error("Invalid resource query.");
    }
  }
  return (
    <ResourceViewKinds resource={props.source ? "" : props.resource}>
      {error ? (
        <ResourceQueryError error={error} onReset={() => {
          if (props.renderPaneRow) resourceView.setView("list");
          resourceView.resetQuery();
        }} />
      ) : (
        <ListViewBody<TRow> {...props} resourceView={resourceView} serverGroups={serverGroups} appliesRepeated={appliesRepeated} />
      )}
    </ResourceViewKinds>
  );
}

/** The collection's `#views` children (its model and MTI parent), for the switcher, toolbar and body. */
function ResourceViewKinds({ resource, children }: { resource: string; children: React.ReactNode }): React.ReactElement {
  const metadata = useModelMetadata(resource);
  const models = useResourceModels(resource, metadata?.resource?.canonicalLabel);
  const kinds = useContainer<ResourceViewKindContent>("resource#views", { models });
  const composed = Boolean(useAppRuntime().containers?.declared["resource#views"]);
  const contents = React.useMemo(() => new Map(kinds.map((kind) => [kind.id, kind.content])), [kinds]);
  // Outside a composed app (a story, an embed) the built-in kinds stand.
  if (!composed) return <>{children}</>;
  return <ResourceViewKindsProvider value={contents}>{children}</ResourceViewKindsProvider>;
}

function useResourceModels(resource: string, canonical: string | null | undefined): readonly string[] {
  return React.useMemo(() => modelChain(canonical, resource), [canonical, resource]);
}

/**
 * The model's registered card (`<app.Model>#card`) as one renderer: per row, the
 * most specific model's card the row admits (its `impl` child or variant for the
 * row's implementation, else the original), the MTI parent's when the model has
 * none. Its frame is the model's original card's; the list selects every
 * candidate's `requiredFields` and the implementation fields. A page that declares
 * a card of its own (`renderCard`, `boardCard` or `gallery`) keeps it.
 */
function useModelCard(
  resource: string,
  modelMetadata: ModelMetadata | null,
  pageDeclaresCard: boolean,
): { render: CardRenderer; frame?: CardFrame; fields: readonly string[] } | undefined {
  const models = useResourceModels(resource, modelMetadata?.resource?.canonicalLabel);
  const implFields = modelMetadata?.resource?.implFields;
  const candidates = useContainer<ResourceCardContent>("resource#card", { models, projection: true });
  const admits = useContainerAdmission("resource#card", models, implFields);
  return React.useMemo(() => {
    if (pageDeclaresCard || candidates.length === 0) return undefined;
    const specific = [...models].reverse();
    const original = specific.map((model) => candidates.find((child) =>
      child.address === `${model}#card` && child.impl === undefined && !child.variant)).find(Boolean);
    const cardFor = (row: Row): ResourceCardContent | undefined => {
      for (const model of specific) {
        const admitted = candidates.filter((child) => child.address === `${model}#card` && admits(child.id, row));
        const card = admitted.find((child) => child.impl !== undefined || child.variant) ?? admitted[0];
        if (card) return card.content;
      }
      return undefined;
    };
    return {
      render: (row, context) => cardFor(row)?.render(row, context) ?? null,
      ...(original?.content.frame ? { frame: original.content.frame } : {}),
      fields: [...new Set([...candidates.flatMap((child) => child.requiredFields ?? []), ...(implFields ?? [])])],
    };
  }, [admits, candidates, implFields, models, pageDeclaresCard]);
}

const NO_GROUPS: readonly never[] = [];

function ListViewBody<TRow extends Row = Row>({
  resource,
  relatedModels,
  source,
  availableViews: declaredViews,
  textFilterField: declaredTextField,
  maxGroupDepth,
  toolbarWrap,
  tableLayout,
  headerVisibility,
  selectable: declaredSelectable,
  selectAllMatching = false,
  renderGroupLabel,
  renderPaneRow,
  pane,
  columns,
  fields,
  baseFilter,
  filterOptions: explicitFilterOptions,
  search: searchDeclaration,
  facets,
  customFilterFields: explicitCustomFilterFields,
  groupOptions: explicitGroupOptions,
  order,
  defaultView,
  defaultGroup,
  defaultGroups,
  defaultExpandedGroups,
  calendar,
  gantt,
  laneSource,
  boardCard,
  gallery,
  onCreate,
  onCreateInLane,
  createLabel,
  onRowClick,
  onListStateChange,
  rowHref,
  rowActions,
  draggableRow,
  toolbarActions,
  bulkActions,
  cardActions,
  renderCard: pageRenderCard,
  cardFrame: pageCardFrame,
  emptyContent,
  className,
  presentation = "page",
  chrome,
  resourceView,
  serverGroups,
  appliesRepeated,
}: ListViewSurfaceProps<TRow> & {
  resourceView: ResourceViewContextValue;
  /** The view groups its stored stack through the server group read (`ValidatedListViewBody`). */
  serverGroups: boolean;
  /** That read is the native one, which applies `GroupSpec.repeated`. */
  appliesRepeated: boolean;
}): React.ReactElement {
  const t = useUiT();
  const rowActionSurface = useRowActionsSurface(rowActions);
  const filtered = Object.keys(resourceView.state.filter).length > 0;
  const resolvedEmptyContent = filtered
    ? {
        title: t("list.noMatchingRecords"),
        description: t("list.noMatchingRecordsHint"),
        action: {
          label: t("resourceToolbar.clearQuery"),
          onClick: resourceView.resetQuery,
        },
      }
    : emptyContent ?? t("list.empty");
  const discoveredMetadata = useModelMetadata(source ? "" : resource);
  const modelMetadata = source ? null : discoveredMetadata;
  const textFilterField = declaredTextField === undefined && !modelMetadata ? DEFAULT_TEXT_FILTER_FIELD : declaredTextField;
  const recordMatchFields = useResourceRecordMatchFields(source ? "" : resource);
  const modelCard = useModelCard(source ? "" : resource, modelMetadata, Boolean(pageRenderCard || boardCard || gallery));
  const renderCard = pageRenderCard ?? modelCard?.render;
  const cardFrame = pageCardFrame ?? modelCard?.frame;
  // A declared filter option names the fields its rows need while its filter is active.
  const activeFilter = Filter.from(Filter.combineOptional(resourceView.baseFilter, resourceView.state.filter));
  const filterOptionFields = (explicitFilterOptions ?? []).flatMap(
    (option) => option.fields?.length && activeFilter.hasPreset(option.filter) ? option.fields : [],
  );
  const queryFields = useValueStable([
    ...(fields ?? []), ...filterOptionFields, ...recordMatchFields,
    ...(boardCard ? [boardCard.title, ...(boardCard.fields ?? [])] : []),
    ...[gallery?.image, gallery?.title, gallery?.subtitle].filter((field): field is string => Boolean(field)),
    ...(modelCard?.fields ?? []),
  ]);
  // The Calendar kind is offered only where the page declares occurrence sources and
  // the gallery where there is a card to draw (or a page or view opens on it); the
  // switcher's options derive from that (list and board always).
  const ganttAvailable = !source && Boolean(gantt && (laneSource || gantt.linked) && modelMetadata);
  const calendarAvailable = (calendar?.sources.length ?? 0) > 0;
  const dashboardAvailable = !source && Boolean(modelMetadata?.resource?.roots.aggregate);
  const galleryAvailable = Boolean(renderCard || gallery)
    || defaultView === "gallery" || resourceView.state.view === "gallery";
  const declaredSources = React.useMemo(
    () => ({ calendar: calendarAvailable, gantt: ganttAvailable, dashboard: dashboardAvailable, gallery: galleryAvailable }),
    [calendarAvailable, ganttAvailable, dashboardAvailable, galleryAvailable],
  );
  const offered = useOfferedResourceViewKinds(declaredSources);
  // A page's own list of views is narrowed by what the layers offer; otherwise the container decides.
  const availableViews = React.useMemo(
    () => declaredViews ? declaredViews.filter((kind) => offered.includes(kind)) : offered,
    [declaredViews, offered],
  );
  const contributedKind = useResourceViewKindContent(resourceView.state.view);
  const schemaMetadata = useSchemaFieldMetadata();
  const resolvedLaneSource =
    React.useMemo<ResolvedBoardLaneSource | null>(() => {
      if (!laneSource) return null;
      const fieldMetadata = modelMetadata?.fields[laneSource.field];
      const relation = relationFieldInfo(
        laneSource.field,
        modelMetadata,
        schemaMetadata,
      );
      if (!relation) {
        if (modelMetadata) {
          throw new Error(
            `ListView laneSource field "${laneSource.field}" must resolve to a relation.`,
          );
        }
        return null;
      }
      if (!fieldMetadata) return null;
      const rankFieldMetadata = laneSource.rankField
        ? modelMetadata?.fields[laneSource.rankField]
        : undefined;
      if (
        laneSource.rankField &&
        modelMetadata &&
        !isBoardRankField(rankFieldMetadata)
      ) {
        throw new Error(
          `ListView laneSource rankField "${laneSource.rankField}" must resolve to a non-null Float field.`,
        );
      }
      const laneModelMetadata = modelMetadataForLabel(
        schemaMetadata,
        relation.resource,
      );
      const foldFieldMetadata = laneSource.foldField
        ? laneModelMetadata?.fields[laneSource.foldField]
        : undefined;
      if (
        laneSource.foldField &&
        laneModelMetadata &&
        !isBoardFoldField(foldFieldMetadata)
      ) {
        throw new Error(
          `ListView laneSource foldField "${laneSource.foldField}" must resolve to a Boolean field on "${relation.resource}".`,
        );
      }
      return {
        ...laneSource,
        relation,
        fieldMetadata,
        ...(rankFieldMetadata ? { rankFieldMetadata } : {}),
        ...(foldFieldMetadata ? { foldFieldMetadata } : {}),
      };
    }, [laneSource, modelMetadata, schemaMetadata]);
  const resolvedColumns = React.useMemo(
    () => columnsWithMetadataDefaults(columns, modelMetadata, schemaMetadata),
    [columns, modelMetadata, schemaMetadata],
  );
  const mergedFilter = React.useMemo(
    () => Filter.combineOptional(resourceView.baseFilter, resourceView.state.filter),
    [resourceView.state.filter, resourceView.baseFilter],
  );
  const facetFilter = useArchiveScopeFilter(modelMetadata?.resource, mergedFilter);
  const lifecycle = resourceLifecycle(modelMetadata?.resource, modelMetadata);
  const hasSelectionAction = Boolean(bulkActions) || (!source && Boolean(
    lifecycle.archiveFlag || lifecycle.trashFlag || lifecycle.canDelete || modelMetadata?.resource.grantable?.length,
  ));
  const selectable = declaredSelectable ?? (presentation !== "embedded" && hasSelectionAction);
  const declaredFacets = useRelationFacets(
    source ? "" : resource,
    facets,
    facetFilter,
  );
  const scalarFacets = useScalarFacets(
    resource,
    resolvedColumns,
    modelMetadata,
    facetFilter,
  );
  const laneSourceGroup = React.useMemo(
    () =>
      resolvedLaneSource
        ? resolveResourceViewGroup({ field: resolvedLaneSource.field }, modelMetadata)
        : null,
    [modelMetadata, resolvedLaneSource],
  );
  const boardGroupingPinned =
    (resourceView.state.view === "board" || resourceView.state.view === "gantt") && laneSourceGroup !== null;
  // The gallery never groups: it pages the collection's records as cards.
  const ungrouped = resourceView.state.view === "gallery";
  const effectiveGroupStack = React.useMemo(() => ungrouped ? NO_GROUPS : boardGroupingPinned
    ? [laneSourceGroup!] : resourceView.state.groupStack,
  [ungrouped, boardGroupingPinned, laneSourceGroup, resourceView.state.groupStack]);

  // A client resource holds the whole set in the browser, so it groups through
  // TanStack row models — never the server _groups/GroupedListBody path (the
  // aggregate it would query does not exist).
  const clientRowModel = isClientRowModel(modelMetadata?.resource);
  const serverGroupedMode = serverGroups && effectiveGroupStack.length > 0;
  const surfaceSelectable = renderPaneRow ? false : selectable;
  const surfaceProps: UseResourceViewSurfaceProps<TRow> = {
    resource,
    relatedModels,
    source,
    columns: resolvedColumns,
    selectVisibleColumns: !clientRowModel && !source && resourceView.state.view === "list" && !renderPaneRow,
    fields: queryFields,
    filter: baseFilter,
    order,
    resourceView,
    modelMetadata,
    groupStack: effectiveGroupStack,
    defaultExpandedGroups,
    laneSource: resolvedLaneSource,
    enabled: !serverGroupedMode,
    onListStateChange,
    // The selection bar offers it over page verbs; lanes place no rows the pager counts.
    selectAllMatching: selectAllMatching && surfaceSelectable && Boolean(bulkActions) && !boardGroupingPinned,
  };
  const content = (
    surface: ResourceViewSurface<TRow> | GroupedResourceViewSurface<TRow>,
  ) => (
    <ListViewContent<TRow>
      surface={surface}
      resource={resource}
      source={source}
      textFilterField={textFilterField}
      maxGroupDepth={maxGroupDepth}
      toolbarWrap={toolbarWrap}
      tableLayout={tableLayout}
      headerVisibility={headerVisibility}
      selectable={surfaceSelectable}
      renderGroupLabel={renderGroupLabel}
      renderPaneRow={renderPaneRow}
      pane={pane}
      resolvedColumns={resolvedColumns}
      modelMetadata={modelMetadata}
      resourceView={resourceView}
      availableViews={availableViews}
      effectiveGroupStack={effectiveGroupStack}
      effectiveFilter={mergedFilter}
      boardGroupingPinned={boardGroupingPinned}
      clientRowModel={clientRowModel}
      serverGroupedMode={serverGroupedMode}
      appliesRepeated={appliesRepeated}
      declaredFacets={declaredFacets}
      scalarFacets={scalarFacets}
      explicitGroupOptions={explicitGroupOptions}
      explicitFilterOptions={explicitFilterOptions}
      searchDeclaration={searchDeclaration}
      explicitCustomFilterFields={explicitCustomFilterFields}
      defaultGroup={defaultGroup}
      defaultGroups={defaultGroups}
      onCreate={onCreate}
      onCreateInLane={onCreateInLane}
      createLabel={createLabel}
      onRowClick={onRowClick}
      onListStateChange={onListStateChange}
      rowHref={rowHref}
      renderRowActions={
        rowActionSurface.hasActions ? rowActionSurface.render : undefined
      }
      draggableRow={draggableRow}
      toolbarActions={toolbarActions}
      bulkActions={bulkActions}
      cardActions={cardActions}
      boardCard={boardCard}
      gallery={gallery}
      renderCard={renderCard}
      cardFrame={cardFrame}
      emptyContent={resolvedEmptyContent}
      className={className}
      presentation={presentation}
      chrome={chrome}
    />
  );
  const searchInput = {
    columns: resolvedColumns, modelMetadata, resourceView, search: searchDeclaration,
    query: source?.query, inferOptions: !source,
    defaultGroup, defaultGroups, textFilterField, groupOptions: explicitGroupOptions,
    declaredFacets, scalarFacets, filterOptions: explicitFilterOptions,
    customFilterFields: explicitCustomFilterFields,
  };
  if (resourceView.state.view === "gantt") {
    if (!ganttAvailable || !gantt || (!resolvedLaneSource && !gantt.linked)) {
      return <ErrorBanner description={t("gantt.requiresSource")} />;
    }
    if (gantt.linked) return <LinkedGanttCollectionSurface
      surfaceProps={surfaceProps} gantt={gantt} availableViews={availableViews}
      presentation={presentation} className={className} onCreate={onCreate} createLabel={createLabel}
      onRowClick={onRowClick} rowHref={rowHref} toolbarActions={toolbarActions} toolbarWrap={toolbarWrap}
      maxGroupDepth={maxGroupDepth}
      selectable={selectable}
      searchInput={searchInput}
    />;
    return (
      <GanttCollectionSurface
        surfaceProps={surfaceProps}
        gantt={gantt}
        groupingPinned={boardGroupingPinned}
        laneSource={resolvedLaneSource!}
        availableViews={availableViews}
        presentation={presentation}
        className={className}
        onCreate={onCreate}
        createLabel={createLabel}
        onRowClick={onRowClick}
        rowHref={rowHref}
        toolbarActions={toolbarActions}
        toolbarWrap={toolbarWrap}
        maxGroupDepth={maxGroupDepth}
        searchInput={searchInput}
      />
    );
  }
  if (!isBuiltInResourceViewKind(resourceView.state.view)) {
    const Body = availableViews.includes(resourceView.state.view) ? contributedKind?.render : undefined;
    if (!Body) return <ErrorBanner description={t("list.unknownView", { view: resourceView.state.view })} />;
    return (
      <ContributedViewSurface
        searchInput={searchInput}
        resource={resource}
        resourceView={resourceView}
        body={Body}
        availableViews={availableViews}
        createLabel={createLabel}
        onCreate={onCreate}
        toolbarActions={toolbarActions}
        className={className}
      />
    );
  }
  if (resourceView.state.view === "dashboard") {
    if (!dashboardAvailable) {
      return <ErrorBanner description="This resource does not expose the aggregate operations required by dashboards." />;
    }
    return (
      <DashboardCollectionSurface
        resource={resource}
        filter={mergedFilter}
        className={className}
        onReturnToList={() => resourceView.setView("list")}
      />
    );
  }
  // A client resource fetches once and pages in the browser; a server resource
  // queries Hasura per page; the calendar fetches a window over authored sources.
  // Each data path calls different hooks, so the choice is a component boundary
  // (never a conditional hook): a view/metadata flip remounts the matching surface
  // rather than reordering hooks. The calendar surface never calls `useList`.
  if (calendar && resourceView.state.view === "calendar" && calendarAvailable) {
    return (
      <CalendarCollectionSurface
        resource={resource}
        resourceView={resourceView}
        calendar={calendar}
        availableViews={availableViews}
        createLabel={createLabel}
        onCreate={onCreate}
        toolbarActions={toolbarActions}
        className={className}
      />
    );
  }
  if (clientRowModel) {
    return (
      <ClientSurfaceBody<TRow> surfaceProps={surfaceProps}>
        {content}
      </ClientSurfaceBody>
    );
  }
  if (serverGroupedMode) {
    return (
      <GroupedServerSurfaceBody<TRow> surfaceProps={surfaceProps}>
        {content}
      </GroupedServerSurfaceBody>
    );
  }
  return (
    <ServerSurfaceBody<TRow> surfaceProps={surfaceProps}>
      {content}
    </ServerSurfaceBody>
  );
}
