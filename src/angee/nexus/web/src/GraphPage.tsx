import { TIMELINE_TAB_ID } from "@angee/timeline";
import * as React from "react";
import { useAuthoredQuery } from "@angee/refine";
import {
  Button, Chip, EmptyState, ErrorBanner, GraphView, InlineEmpty, LoadingPanel, MiniCard,
  NavLink, Page, PageBody, PageHeader, RailPanel, RelationPicker, SegmentedControl,
  formatNumber, updateRouteSearch, useChatter, useChatterContent, useContainer, useInAppNavigator,
  useResourceRecordHrefLookup, useRouteHref, useRouteSearch, type ChatterContent,
  type ResourceRecordHrefLookup, type RouteHref,
} from "@angee/ui";
import { useNavigate } from "@tanstack/react-router";

import { NexusGraphParties, NexusPartyGraph } from "./documents";
import {
  edgeStyles,
  graphEdges,
  graphNodes,
  isPartyNode,
  nodeStyles,
  type NexusEdge,
  type NexusNode,
} from "./graph-data";
import { useNexusT, type NexusT } from "./i18n";
import { GRAPH_MODES, type GraphModeContribution } from "./graph-modes";

const ROOT_LIMIT = 200;
const GRAPH_LIMIT = 60;
const GRAPH_LAYOUT = { rankdir: "LR" } as const;
const INSPECTOR_TAB = "graph-inspector";

type GraphLens = "ego" | "circle" | "identity";

/** The graph route selects an existing relationship lens or a contributed mode. */
export function GraphPage(): React.ReactElement {
  const t = useNexusT();
  const search = useRouteSearch();
  const navigate = useNavigate();
  const modes = useContainer<GraphModeContribution>(GRAPH_MODES);
  const mode = modes.find(({ id }) => id === search.lens);
  const lens = isLens(search.lens) ? search.lens : "ego";
  const setSearch = React.useCallback(
    (patch: Record<string, unknown>) => {
      void navigate({ to: ".", search: updateRouteSearch(patch), state: true });
    },
    [navigate],
  );
  const lenses = (
    <SegmentedControl
      aria-label={t("graph.lens")}
      value={mode?.id ?? lens}
      options={[
        { value: "ego", label: t("graph.lens.ego") },
        { value: "circle", label: t("graph.lens.circle") },
        { value: "identity", label: t("graph.lens.identity") },
        ...modes.map(({ id, content }) => ({ value: id, label: content.label })),
      ]}
      onValueChange={(next) => setSearch({ lens: next })}
    />
  );
  if (mode) {
    const Mode = mode.content.component;
    return (
      <Page>
        <PageHeader title={t("graph.modeTitle")} actions={lenses} />
        <PageBody gutter="none" scroll="hidden"><Mode key={mode.id} /></PageBody>
      </Page>
    );
  }
  return (
    <RelationshipGraph lens={lens} lenses={lenses} root={search.root} onRootChange={(root) => setSearch({ root })} />
  );
}

function RelationshipGraph({ lens, lenses, root, onRootChange }: {
  lens: GraphLens;
  lenses: React.ReactNode;
  root: unknown;
  onRootChange: (root: string) => void;
}): React.ReactElement {
  const t = useNexusT();
  const navigate = useNavigate();
  const navigateInApp = useInAppNavigator();
  const routeHref = useRouteHref();
  const recordHref = useResourceRecordHrefLookup();
  const { setActiveTab, setCollapsed } = useChatter();
  const roots = useAuthoredQuery(
    NexusGraphParties,
    { limit: ROOT_LIMIT },
    { models: ["parties.Party", "parties.Circle"] },
  );
  const options = React.useMemo(
    () => [
      ...(roots.data?.parties ?? []).map((party) => ({
        value: `party:${party.id}`,
        label: party.display_name,
      })),
      ...(roots.data?.circles ?? []).map((circle) => ({
        value: `circle:${circle.id}`,
        label: `${t("graph.circlePrefix")} · ${circle.name}`,
      })),
    ],
    [roots.data, t],
  );
  const searchedRoot = typeof root === "string" ? root : "";
  const selectedRoot = options.some((option) => option.value === searchedRoot)
    ? searchedRoot
    : (options[0]?.value ?? "");
  const [rootKind, rootId = ""] = selectedRoot.split(":", 2);
  const graph = useAuthoredQuery(
    NexusPartyGraph,
    {
      rootId: rootKind === "party" ? rootId : null,
      circleId: rootKind === "circle" ? rootId : null,
      lenses: [lens],
      depth: 1,
      limit: GRAPH_LIMIT,
    },
    {
      enabled: Boolean(rootId),
      models: [
        "nexus.Tie",
        "nexus.Cadence",
        "parties.Party",
        "parties.Relationship",
        "parties.CircleMember",
        "parties.PartyStatement",
        "parties.Handle",
      ],
    },
  );
  const nodes = React.useMemo(() => graphNodes(graph.data?.party_graph?.nodes), [graph.data]);
  const edges = React.useMemo(() => graphEdges(graph.data?.party_graph?.edges), [graph.data]);
  const [selectedNodeIds, setSelectedNodeIds] = React.useState<readonly string[]>([]);
  const [selectedEdgeId, setSelectedEdgeId] = React.useState<string | null>(null);

  React.useEffect(() => {
    setSelectedNodeIds([]);
    setSelectedEdgeId(null);
  }, [lens, selectedRoot]);

  const selectedNodes = React.useMemo(
    () => selectedNodeIds
      .map((id) => nodes.find((node) => node.id === id))
      .filter((node): node is NexusNode => Boolean(node)),
    [nodes, selectedNodeIds],
  );
  const selectedEdge = edges.find((edge) => edge.id === selectedEdgeId) ?? null;
  const openTimeline = React.useCallback((node: NexusNode) => {
    setActiveTab(TIMELINE_TAB_ID);
    setCollapsed(false);
    const path = recordPath(recordHref, node);
    if (path) {
      if (navigateInApp) navigateInApp(path);
      else void navigate({ href: path });
    }
  }, [navigate, navigateInApp, recordHref, setActiveTab, setCollapsed]);
  const showInspector = React.useCallback(() => {
    setCollapsed(false);
    setActiveTab(INSPECTOR_TAB);
  }, [setActiveTab, setCollapsed]);
  // The inspector is a chatter tab: the shell's secondary pane owns the aside.
  const ready = options.length > 0;
  const inspector = React.useMemo<ChatterContent | null>(() => ready ? { tabs: [{
    id: INSPECTOR_TAB, label: t("graph.inspector"), icon: "info",
    children: <Inspector nodes={selectedNodes} edge={selectedEdge} routeHref={routeHref}
      recordHref={recordHref} openTimeline={openTimeline} />,
  }] } : null, [ready, selectedNodes, selectedEdge, routeHref, recordHref, openTimeline, t]);
  useChatterContent(inspector);

  return (
    <Page>
      <PageHeader
        title={t("graph.title")}
        description={t("graph.description")}
        actions={
          <div className="flex flex-wrap items-center justify-end gap-2">
            {ready ? (
              <div className="w-64">
                <RelationPicker
                  aria-label={t("graph.root")}
                  value={selectedRoot}
                  options={options}
                  searchPlaceholder={t("graph.searchRoots")}
                  onChange={onRootChange}
                />
              </div>
            ) : null}
            {lenses}
          </div>
        }
      />
      <PageBody gutter="none" scroll="hidden">
        {roots.isFetching && !ready ? (
          <LoadingPanel />
        ) : roots.error ? (
          <div className="p-5"><ErrorBanner title={t("graph.rootsUnavailable")} description={roots.error.message} /></div>
        ) : !ready ? (
          <EmptyState fill icon="users" title={t("graph.empty.title")} description={t("graph.empty.description")} />
        ) : graph.isFetching && !graph.data ? (
          <LoadingPanel />
        ) : graph.error ? (
          <div className="p-5"><ErrorBanner description={graph.error.message} /></div>
        ) : (
          <div className="relative h-full min-h-0">
            {nodes.length === 0 ? (
              <EmptyState fill icon="radar" title={t("graph.noResults")} />
            ) : (
              <GraphView
                className="h-full"
                nodes={nodes}
                edges={edges}
                nodeStyles={nodeStyles}
                edgeStyles={edgeStyles}
                layout={GRAPH_LAYOUT}
                onNodesSelect={(selected) => {
                  setSelectedNodeIds(selected.map((node) => node.id));
                  if (selected.length > 0) {
                    setSelectedEdgeId(null);
                    showInspector();
                  }
                }}
                onEdgeSelect={(edge) => {
                  setSelectedEdgeId(edge?.id ?? null);
                  if (edge) {
                    setSelectedNodeIds([]);
                    showInspector();
                  }
                }}
              />
            )}
            {graph.data?.party_graph?.truncated ? (
              <Chip className="absolute left-3 top-3" tone="warning">{t("graph.truncated")}</Chip>
            ) : null}
          </div>
        )}
      </PageBody>
    </Page>
  );
}

function Inspector({
  nodes,
  edge,
  routeHref,
  recordHref,
  openTimeline,
}: {
  nodes: readonly NexusNode[];
  edge: NexusEdge | null;
  routeHref: RouteHref;
  recordHref: ResourceRecordHrefLookup;
  openTimeline: (node: NexusNode) => void;
}): React.ReactElement {
  const t = useNexusT();
  const [left, right] = nodes.filter(isPartyNode).map((node) => node.meta?.record_id);
  const mergeHref = left && right
    ? routeHref.maybe("parties.merge", { left, right })
    : undefined;
  return (
    <RailPanel title={t("graph.inspector")} count={nodes.length || (edge ? 1 : undefined)} empty={t("graph.inspector.empty")}>
      {edge ? <EdgeDetails edge={edge} recordHref={recordHref} /> : null}
      {!edge && nodes.length > 0 ? (
        <div className="grid gap-3">
          {nodes.map((node) => {
            const path = recordPath(recordHref, node);
            return (
              <MiniCard
                key={node.id}
                title={node.title}
                primaryTag={{ label: nodeKindLabel(t, node.kind), tone: "neutral" }}
                tags={node.meta?.cadence?.cadence_days ? (
                  <Chip tone="warning">{t("graph.cadenceDays", { count: node.meta.cadence.cadence_days })}</Chip>
                ) : undefined}
                meta={<span className="flex flex-wrap gap-2">
                  {path ? <Button asChild size="sm" variant="link"><NavLink href={path} variant="inline">{t("graph.openRecord")}</NavLink></Button> : null}
                  {isPartyNode(node) || isCircleNode(node) ? (
                    <Button size="sm" variant="link" onClick={() => openTimeline(node)}>{t("graph.openTimeline")}</Button>
                  ) : null}
                </span>}
              />
            );
          })}
          {nodes.length === 2 && mergeHref ? (
            <Button asChild variant="primary">
              <NavLink href={mergeHref} variant="inline">
                {t("graph.merge")}
              </NavLink>
            </Button>
          ) : (
            <InlineEmpty label={t("graph.mergeHint")} />
          )}
        </div>
      ) : null}
    </RailPanel>
  );
}

function EdgeDetails({
  edge,
  recordHref,
}: {
  edge: NexusEdge;
  recordHref: ResourceRecordHrefLookup;
}): React.ReactElement {
  const t = useNexusT();
  const path = recordPath(recordHref, edge);
  const relationshipLabel = edge.kind === "relationship" && edge.meta?.kind_name
    ? [edge.meta.kind_name, edge.meta.kind_inverse_name].filter(Boolean).join(" ↔ ")
    : null;
  return (
    <div className="grid gap-2 text-13">
      <div className="font-medium text-fg">{relationshipLabel ?? edge.label ?? edgeKindLabel(t, edge.kind)}</div>
      <div className="flex flex-wrap gap-1.5">
        <Chip tone={edge.kind === "tie_fading" ? "warning" : "neutral"}>{edgeKindLabel(t, edge.kind)}</Chip>
        {typeof edge.meta?.gravity === "number" ? <Chip tone="brand">{t("ties.gravity")} {formatNumber(edge.meta.gravity, { maximumFractionDigits: 2 })}</Chip> : null}
      </div>
      {path ? <Button asChild size="sm"><NavLink href={path} variant="inline">{t("graph.openRecord")}</NavLink></Button> : null}
    </div>
  );
}

function recordPath(
  recordHref: ResourceRecordHrefLookup,
  item: NexusNode | NexusEdge,
): string | undefined {
  const model = typeof item.meta?.model === "string" ? item.meta.model : "";
  const recordId = typeof item.meta?.record_id === "string" ? item.meta.record_id : "";
  return model && recordId ? recordHref(model, recordId) : undefined;
}

/** The graph's node kinds and edge kinds as copy; the wire kind never reaches the chip. */
function nodeKindLabel(t: NexusT, kind: NexusNode["kind"]): string {
  switch (kind) {
    case "root": return t("graph.node.root");
    case "party": return t("graph.node.party");
    case "circle": return t("graph.node.circle");
    case "identity": return t("graph.node.identity");
    case "relationship_target": return t("graph.node.relationshipTarget");
  }
}

function edgeKindLabel(t: NexusT, kind: NexusEdge["kind"]): string {
  switch (kind) {
    case "tie_weak": return t("graph.edge.tieWeak");
    case "tie_medium": return t("graph.edge.tieMedium");
    case "tie_strong": return t("graph.edge.tieStrong");
    case "tie_fading": return t("graph.edge.tieFading");
    case "relationship": return t("graph.edge.relationship");
    case "membership": return t("graph.edge.membership");
    case "identity": return t("graph.edge.identity");
  }
}

function isLens(value: unknown): value is GraphLens {
  return value === "ego" || value === "circle" || value === "identity";
}

function isCircleNode(node: NexusNode): boolean {
  return node.meta?.model === "parties.Circle";
}
