import { TIMELINE_TAB_ID } from "@angee/timeline";
import * as React from "react";
import { useAuthoredQuery } from "@angee/refine";
import {
  Button, Chip, EmptyState, ErrorBanner, GraphView, InlineEmpty, LoadingPanel, MiniCard,
  NavLink, Page, PageBody, PageHeader, RailPanel, RelationPicker, SegmentedControl,
  buttonVariants, formatNumber, updateRouteSearch, useChatter, useChatterContent, useInAppNavigator,
  useRelationPickerOptions, useResourceRecordHrefLookup, useRouteHref, useRouteSearch, type ChatterContent,
  type ResourceRecordHrefLookup, type RouteHref,
} from "@angee/ui";
import { useNavigate } from "@tanstack/react-router";

import { NexusGraphDefaultRoot, NexusPartyGraph } from "./documents";
import {
  edgeStyles,
  graphEdges,
  graphNodes,
  isPartyRecord,
  nodeStyles,
  type NexusEdge,
  type NexusNode,
} from "./graph-data";
import { useNexusT, type NexusT } from "./i18n";

const GRAPH_LIMIT = 60;
const GRAPH_LAYOUT = { rankdir: "LR" } as const;
const INSPECTOR_TAB = "graph-inspector";

type GraphLens = "ego" | "circle" | "identity";
type RootKind = "party" | "circle";
type GraphRoot = { kind: RootKind; id: string };

const ROOT_RELATIONS = {
  party: { resource: "parties.Party", labelField: "display_name", canCreate: false },
  circle: { resource: "parties.Circle", labelField: "name", canCreate: false },
};

/** Explore the native relationship, circle, and identity lenses. */
export function GraphPage(): React.ReactElement {
  const t = useNexusT();
  const search = useRouteSearch();
  const navigate = useNavigate();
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
      value={lens}
      options={[
        { value: "ego", label: t("graph.lens.ego") },
        { value: "circle", label: t("graph.lens.circle") },
        { value: "identity", label: t("graph.lens.identity") },
      ]}
      onValueChange={(next) => setSearch({ lens: next })}
    />
  );
  const navigateInApp = useInAppNavigator();
  const routeHref = useRouteHref();
  const recordHref = useResourceRecordHrefLookup();
  const { setActiveTab, setCollapsed } = useChatter();
  const useDefaultRoot = search.root === undefined;
  const defaultRoot = useAuthoredQuery(NexusGraphDefaultRoot, {}, {
    enabled: useDefaultRoot,
    models: ["parties.Party", "parties.Circle"],
  });
  const firstParty = defaultRoot.data?.parties[0]?.id;
  const firstCircle = defaultRoot.data?.circles[0]?.id;
  const root: GraphRoot | undefined = useDefaultRoot
    ? firstParty ? { kind: "party", id: firstParty }
      : firstCircle ? { kind: "circle", id: firstCircle } : undefined
    : parseRoot(search.root);
  const selectedRoot = root ? `${root.kind}:${root.id}` : undefined;
  const graph = useAuthoredQuery(
    NexusPartyGraph,
    {
      rootId: root?.kind === "party" ? root.id : null,
      circleId: root?.kind === "circle" ? root.id : null,
      lenses: [lens],
      depth: 1,
      limit: GRAPH_LIMIT,
    },
    {
      enabled: Boolean(root),
      models: [
        "nexus.Tie",
        "nexus.Cadence",
        "parties.Party",
        "parties.Circle",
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
  const openTimeline = React.useCallback((path: string) => {
    setActiveTab(TIMELINE_TAB_ID);
    setCollapsed(false);
    if (navigateInApp) navigateInApp(path);
    else void navigate({ href: path });
  }, [navigate, navigateInApp, setActiveTab, setCollapsed]);
  const showInspector = React.useCallback(() => {
    setCollapsed(false);
    setActiveTab(INSPECTOR_TAB);
  }, [setActiveTab, setCollapsed]);
  // The inspector is a chatter tab: the shell's secondary pane owns the aside.
  const ready = Boolean(root && graph.data && !graph.error);
  const rootTitle = nodes.find((node) => node.id === root?.id)?.title;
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
            <RootPicker kind="party"
              value={root?.kind === "party" ? root.id : undefined}
              label={root?.kind === "party" ? rootTitle : undefined}
              onChange={(id) => setSearch({ root: `party:${id}` })} />
            <RootPicker kind="circle"
              value={root?.kind === "circle" ? root.id : undefined}
              label={root?.kind === "circle" ? rootTitle : undefined}
              onChange={(id) => setSearch({ root: `circle:${id}` })} />
            {lenses}
          </div>
        }
      />
      <PageBody gutter="none" scroll="hidden">
        {useDefaultRoot && defaultRoot.isFetching && !root ? (
          <LoadingPanel />
        ) : useDefaultRoot && defaultRoot.error ? (
          <div className="p-5"><ErrorBanner title={t("graph.rootsUnavailable")} description={defaultRoot.error.message} /></div>
        ) : !root ? (
          useDefaultRoot
            ? <EmptyState fill icon="users" title={t("graph.empty.title")} description={t("graph.empty.description")} />
            : <div className="p-5"><ErrorBanner title={t("graph.invalidRoot")} /></div>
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

function parseRoot(value: unknown): GraphRoot | undefined {
  if (typeof value !== "string") return undefined;
  const [kind, id, extra] = value.split(":");
  if ((kind === "party" || kind === "circle") && id && extra === undefined) return { kind, id };
  return undefined;
}

function RootPicker({ kind, value, label, onChange }: {
  kind: RootKind;
  value?: string;
  label?: string;
  onChange: (id: string) => void;
}): React.ReactElement {
  const t = useNexusT();
  const picker = useRelationPickerOptions(ROOT_RELATIONS[kind], {
    value,
    selectedOption: value && label ? { value, label } : undefined,
  });
  const caption = t(kind === "party" ? "graph.partyRoot" : "graph.circleRoot");
  return <div className="w-48 max-w-full">
    <RelationPicker aria-label={caption} placeholder={caption}
      value={value} options={picker.options} onChange={onChange}
      onOpenChange={picker.onOpenChange} onSearchChange={picker.onSearchChange} searchState={picker.searchState} />
  </div>;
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
  openTimeline: (path: string) => void;
}): React.ReactElement {
  const t = useNexusT();
  const [left, right] = nodes.map((node) => node.meta?.record).filter(isPartyRecord).map((record) => record.id);
  const mergeHref = left && right
    ? routeHref.maybe("parties.merge", { left, right })
    : undefined;
  return (
    <RailPanel title={t("graph.inspector")} count={nodes.length || (edge ? 1 : undefined)} empty={t("graph.inspector.empty")}>
      {edge ? <EdgeDetails edge={edge} recordHref={recordHref} /> : null}
      {!edge && nodes.length > 0 ? (
        <div className="grid gap-3">
          {nodes.map((node) => {
            const record = node.meta?.record;
            const path = record && recordHref(record.model, record.id);
            return (
              <MiniCard
                key={node.id}
                title={node.title}
                primaryTag={{ label: nodeKindLabel(t, node.kind), tone: "neutral" }}
                tags={node.meta?.cadence?.cadence_days ? (
                  <Chip tone="warning">{t("graph.cadenceDays", { count: node.meta.cadence.cadence_days })}</Chip>
                ) : undefined}
                meta={<span className="flex flex-wrap gap-2">
                  {path ? <NavLink href={path} className={buttonVariants({ size: "sm", variant: "link" })}>{t("graph.openRecord")}</NavLink> : null}
                  {path && (isPartyRecord(record) || record?.model === "parties.Circle") ? (
                    <Button size="sm" variant="link" onClick={() => openTimeline(path)}>{t("graph.openTimeline")}</Button>
                  ) : null}
                </span>}
              />
            );
          })}
          {nodes.length === 2 && mergeHref ? (
            <NavLink href={mergeHref} className={buttonVariants({ variant: "primary" })}>
              {t("graph.merge")}
            </NavLink>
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
  const record = edge.meta?.record;
  const path = record && recordHref(record.model, record.id);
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
      {path ? <NavLink href={path} className={buttonVariants({ size: "sm" })}>{t("graph.openRecord")}</NavLink> : null}
    </div>
  );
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
