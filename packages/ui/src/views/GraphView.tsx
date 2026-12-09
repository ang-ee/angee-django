/// <reference path="./css.d.ts" />
import * as React from "react";
import {
  Background,
  MiniMap,
  Panel,
  getIncomers,
  getViewportForBounds,
  MarkerType,
  Position,
  ReactFlow,
  ReactFlowProvider,
  Handle,
  useUpdateNodeInternals,
  useNodesInitialized,
  useReactFlow,
  useStore,
  type Edge,
  type FitViewOptions,
  type Node,
  type NodeProps,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";

import { DEFAULT_GRAPH_LAYOUT as DEFAULT_LAYOUT, layoutGraph } from "./graph-layout";
import { useUiT } from "../i18n";
import { cn } from "../lib/cn";
import { useValueStable } from "../lib/use-value-stable";
import { type Tone } from "../lib/tones";
import { Chip } from "../ui/chip";
import { Code } from "../ui/code";
import { Glyph } from "../chrome/Glyph";
import { Button } from "../ui/button";
import { textRoleVariants } from "../ui/text";

export interface GraphViewNode<
  TKind extends string = string,
  TMeta extends Record<string, unknown> = Record<string, unknown>,
> {
  id: string;
  kind: TKind;
  kindLabel?: React.ReactNode;
  /** Icon registry name drawn in a tile before the title. */
  icon?: string;
  ariaLabel?: string;
  title: React.ReactNode;
  code?: React.ReactNode;
  detail?: React.ReactNode;
  /** Controlled native React Flow selection, drawn as a ring around the node. */
  selected?: boolean;
  /** Emphasize this node's border and background independently of selection. */
  highlighted?: boolean;
  /** Keep this node visible and selectable while disabling graph mutations. */
  readOnly?: boolean;
  position?: GraphViewPosition;
  /** Named output handles; omitted preserves the default unnamed output. */
  ports?: readonly GraphViewPort[];
  meta?: TMeta;
}

export interface GraphViewEdge<
  TKind extends string = string,
  TMeta extends Record<string, unknown> = Record<string, unknown>,
> {
  id: string;
  source: string;
  target: string;
  sourceHandle?: string | null;
  targetHandle?: string | null;
  kind: TKind;
  ariaLabel?: string;
  label?: React.ReactNode;
  /** Controlled native React Flow selection state. */
  selected?: boolean;
  meta?: TMeta;
}

export interface GraphViewPort {
  id: string;
  label?: string;
}

export interface GraphViewStatus {
  label: React.ReactNode;
  tone?: Tone;
}

export interface GraphViewNodeStyle {
  width: number;
  height: number;
  borderColor: string;
  highlightedBorderColor?: string;
  background?: string;
  highlightedBackground?: string;
  color?: string;
  badgeTone?: Tone;
  type?: "default" | "input" | "output";
}

/** Project theme colors and node chrome into the GraphView style contract.
 * @kind token
 */
export function graphNodeStyle(
  borderColor: string,
  badgeTone: GraphViewNodeStyle["badgeTone"],
  options: Partial<Omit<GraphViewNodeStyle, "borderColor" | "badgeTone">> = {},
): GraphViewNodeStyle {
  const {
    width = 188,
    height = 76,
    highlightedBorderColor = "var(--brand)",
    ...style
  } = options;
  return { width, height, borderColor, highlightedBorderColor, badgeTone, ...style };
}

export interface GraphViewEdgeStyle {
  stroke?: string;
  /** Rendered line width; graph consumers can encode edge strength without custom edges. */
  strokeWidth?: number;
  labelColor?: string;
  /** Bezier curves read as flow between ports; steps suit diagrams. Defaults to step. */
  curve?: "step" | "bezier";
}

export interface GraphViewLayout {
  rankdir?: "TB" | "BT" | "LR" | "RL";
  nodesep?: number;
  ranksep?: number;
  edgesep?: number;
  marginx?: number;
  marginy?: number;
}

export interface GraphViewPosition {
  x: number;
  y: number;
}

export interface GraphViewConnection {
  source: string;
  target: string;
  sourceHandle?: string | null;
  targetHandle?: string | null;
}

export interface GraphViewInitialView {
  /** Defer the initial viewport while an asynchronous graph projection is incomplete. */
  ready?: boolean;
  /** Start the flow axis at this node when the graph does not fit; defaults to a source node, then the first node. */
  anchorNodeId?: string;
  /** Readable initial zoom floor: the whole graph shows when it fits at or above this zoom, else the
   * anchor starts the flow axis at this zoom. Does not restrict subsequent whole-graph fits. Defaults to 0.65. */
  minZoom?: number;
}

export interface GraphViewProps<
  TNodeKind extends string = string,
  TEdgeKind extends string = string,
  TNodeMeta extends Record<string, unknown> = Record<string, unknown>,
  TEdgeMeta extends Record<string, unknown> = Record<string, unknown>,
> {
  nodes: readonly GraphViewNode<TNodeKind, TNodeMeta>[];
  edges: readonly GraphViewEdge<TEdgeKind, TEdgeMeta>[];
  nodeStyles: Readonly<Record<TNodeKind, GraphViewNodeStyle>>;
  edgeStyles?: Readonly<Partial<Record<TEdgeKind, GraphViewEdgeStyle>>>;
  defaultEdgeStyle?: GraphViewEdgeStyle;
  layout?: GraphViewLayout;
  status?: Readonly<Record<string, GraphViewStatus | undefined>>;
  fitViewOptions?: FitViewOptions;
  /** Change this token to request another fit after the initial measured fit. */
  fitViewRequest?: number;
  /** Initially fit the graph's cross-axis and anchor its flow-axis, using measured native bounds. */
  initialView?: GraphViewInitialView;
  /** Native overview with pan and zoom navigation. */
  miniMap?: boolean;
  /** Floating controls drawn beside the zoom group at the canvas's bottom left. */
  actions?: React.ReactNode;
  /** Accessible name for the focusable graph surface. */
  ariaLabel?: string;
  className?: string;
  onNodeClick?: (node: GraphViewNode<TNodeKind, TNodeMeta>, activation: GraphViewActivation) => void;
  onEdgeClick?: (edge: GraphViewEdge<TEdgeKind, TEdgeMeta>, activation: GraphViewActivation) => void;
  nodesDraggable?: boolean;
  onConnect?: (edge: GraphViewConnection) => void;
  isValidConnection?: (edge: GraphViewConnection) => boolean;
  onReconnect?: (edge: GraphViewEdge<TEdgeKind, TEdgeMeta>, connection: GraphViewConnection) => void;
  /** Reports settled pointer and keyboard positions in one batch to the controlled owner. */
  onNodesPositionChange?: (positions: Readonly<Record<string, GraphViewPosition>>) => void;
  /** Full current selection for graph actions that require more than one node. */
  onNodesSelect?: (nodes: readonly GraphViewNode<TNodeKind, TNodeMeta>[]) => void;
  onEdgeSelect?: (edge: GraphViewEdge<TEdgeKind, TEdgeMeta> | null) => void;
}

export interface GraphViewActivation {
  /** Keyboard includes native zero-detail assistive activation; it does not assert hardware provenance. */
  source: "keyboard" | "pointer";
}

interface GraphViewNodeData<
  TKind extends string,
  TMeta extends Record<string, unknown>,
> extends Record<string, unknown> {
  node: GraphViewNode<TKind, TMeta>;
  label: React.ReactNode;
  style: GraphViewNodeStyle;
  status?: GraphViewStatus;
  /** Ports with an edge, drawn filled; the others are hollow. */
  routed: readonly string[];
}

interface GraphViewEdgeData<
  TKind extends string,
  TMeta extends Record<string, unknown>,
> extends Record<string, unknown> {
  edge: GraphViewEdge<TKind, TMeta>;
}

type RenderNode<
  TKind extends string,
  TMeta extends Record<string, unknown>,
> = Node<GraphViewNodeData<TKind, TMeta>>;

type RenderEdge<
  TKind extends string,
  TMeta extends Record<string, unknown>,
> = Edge<GraphViewEdgeData<TKind, TMeta>>;

const DEFAULT_EDGE_STYLE: Required<GraphViewEdgeStyle> = {
  stroke: "var(--border-strong)",
  strokeWidth: 1,
  labelColor: "var(--text-muted)",
  curve: "step",
};
const NO_PORTS: readonly string[] = [];
const EMPTY_EDGE_STYLES = {} as Readonly<Partial<Record<string, GraphViewEdgeStyle>>>;
const DEFAULT_FIT_VIEW_OPTIONS: FitViewOptions = { padding: 0.18, minZoom: 0.05 };
const HANDLE_POSITIONS = {
  TB: { source: Position.Bottom, target: Position.Top },
  BT: { source: Position.Top, target: Position.Bottom },
  LR: { source: Position.Right, target: Position.Left },
  RL: { source: Position.Left, target: Position.Right },
};
const NO_EDGES: never[] = [];
/** Screen pixels between the canvas edge and the anchor when the graph does not fit. */
const INITIAL_INSET = 24;

const NODE_TYPES = { angee: GraphNode };
/** One floating canvas group: a bordered sheet holding ghost buttons. */
const FLOATING_GROUP = "flex items-center gap-0.5 rounded-10 border border-border bg-sheet p-1 shadow-xs";
const PORT_STYLE: React.CSSProperties = { width: 10, height: 10, border: "2px solid var(--border-strong)" };
/** Attribution is shown in the about page; the canvas stays chrome-free. */
const PRO_OPTIONS = { hideAttribution: true };

function nodeColor(node: Node): string {
  return node.style?.borderColor ?? "var(--border-strong)";
}

/**
 * @kind surface
 */
export function GraphView<
  TNodeKind extends string = string,
  TEdgeKind extends string = string,
  TNodeMeta extends Record<string, unknown> = Record<string, unknown>,
  TEdgeMeta extends Record<string, unknown> = Record<string, unknown>,
>(props: GraphViewProps<TNodeKind, TEdgeKind, TNodeMeta, TEdgeMeta>): React.ReactElement {
  return <ReactFlowProvider><GraphCanvas {...props} /></ReactFlowProvider>;
}

function GraphCanvas<
  TNodeKind extends string = string,
  TEdgeKind extends string = string,
  TNodeMeta extends Record<string, unknown> = Record<string, unknown>,
  TEdgeMeta extends Record<string, unknown> = Record<string, unknown>,
>({
  nodes,
  edges,
  nodeStyles,
  edgeStyles = EMPTY_EDGE_STYLES as Readonly<Partial<Record<TEdgeKind, GraphViewEdgeStyle>>>,
  defaultEdgeStyle,
  layout,
  status,
  fitViewOptions = DEFAULT_FIT_VIEW_OPTIONS,
  fitViewRequest = 0,
  initialView,
  miniMap = false,
  actions,
  ariaLabel,
  className,
  onNodeClick,
  onEdgeClick,
  nodesDraggable = false,
  onConnect,
  isValidConnection,
  onReconnect,
  onNodesPositionChange,
  onNodesSelect,
  onEdgeSelect,
}: GraphViewProps<
  TNodeKind,
  TEdgeKind,
  TNodeMeta,
  TEdgeMeta
>): React.ReactElement {
  const t = useUiT();
  const nodeDescription = t(nodesDraggable ? "graph.nodeMoveDescription" : "graph.nodeDescription");
  const ariaLabelConfig = React.useMemo(() => ({
    "node.a11yDescription.default": nodeDescription,
    "node.a11yDescription.keyboardDisabled": nodeDescription,
    "node.a11yDescription.ariaLiveMessage": ({ direction, x, y }: { direction: string; x: number; y: number }) =>
      t("graph.nodeMoved", { direction, x, y }),
    "edge.a11yDescription.default": t("graph.edgeDescription"),
    "controls.ariaLabel": t("graph.controls"),
    "controls.zoomIn.ariaLabel": t("graph.zoomIn"),
    "controls.zoomOut.ariaLabel": t("graph.zoomOut"),
    "controls.fitView.ariaLabel": t("graph.fitView"),
    "controls.interactive.ariaLabel": t("graph.toggleInteraction"),
    "minimap.ariaLabel": t("graph.minimap"),
    "handle.ariaLabel": t("graph.port"),
  }), [nodeDescription, t]);
  // Consumers pass `layout` as an inline literal; resolve it by value so a
  // parent re-render with unchanged settings cannot re-run the dagre layout.
  const {
    rankdir = DEFAULT_LAYOUT.rankdir,
    nodesep = DEFAULT_LAYOUT.nodesep,
    ranksep = DEFAULT_LAYOUT.ranksep,
    edgesep = DEFAULT_LAYOUT.edgesep,
    marginx = DEFAULT_LAYOUT.marginx,
    marginy = DEFAULT_LAYOUT.marginy,
  } = layout ?? DEFAULT_LAYOUT;
  const resolvedLayout = React.useMemo(
    () => ({ rankdir, nodesep, ranksep, edgesep, marginx, marginy }),
    [rankdir, nodesep, ranksep, edgesep, marginx, marginy],
  );
  // Style declarations are small semantic records. Consumers commonly build
  // them inline; preserve identity while their values are unchanged so a
  // cosmetic parent render cannot invoke Dagre again.
  const resolvedNodeStyles = useValueStable(nodeStyles);
  const resolvedEdgeStyles = useValueStable(edgeStyles);
  const resolvedDefaultEdgeStyle = useValueStable(defaultEdgeStyle);
  const [measured, setMeasured] = React.useState<Readonly<Record<string, { width: number; height: number }>>>({});
  const geometryNodes = useValueStable(nodes.map((node) => {
    const style = nodeStyleFor(node.kind, nodeStyles);
    return {
      id: node.id,
      width: measured[node.id]?.width ?? style.width,
      height: measured[node.id]?.height ?? style.height,
    };
  }));
  const geometryEdges = useValueStable(edges.map((edge) => ({
    id: edge.id,
    source: edge.source,
    target: edge.target,
  })));
  const needsLayout = nodes.some((node) => node.position === undefined);
  const geometryLayout = React.useMemo(
    () =>
      needsLayout ? layoutGraph({
        nodes: geometryNodes,
        edges: geometryEdges,
        layout: resolvedLayout,
      }) : null,
    [needsLayout, geometryEdges, geometryNodes, resolvedLayout],
  );
  // Only transient selection/dragging is local; records and settled positions stay controlled.
  const [selection, setSelection] = React.useState<Readonly<Record<string, boolean>>>({});
  const [edgeSelection, setEdgeSelection] = React.useState<Readonly<Record<string, boolean>>>({});
  const [dragging, setDragging] = React.useState<Readonly<Record<string, GraphViewPosition>>>({});
  const nodeSet = JSON.stringify(nodes.map((node) => node.id).sort());
  const edgeSet = JSON.stringify(edges.map((edge) => edge.id).sort());
  const [previousNodeSet, setPreviousNodeSet] = React.useState(nodeSet);
  const [previousEdgeSet, setPreviousEdgeSet] = React.useState(edgeSet);
  // A changed data set starts a new local selection; retained nodes keep their measurements.
  if (nodeSet !== previousNodeSet) {
    setPreviousNodeSet(nodeSet);
    setSelection({});
    setDragging({});
    setMeasured(Object.fromEntries(nodes.flatMap((node) => {
      const dimensions = measured[node.id];
      return dimensions ? [[node.id, dimensions] as const] : [];
    })));
  }
  if (edgeSet !== previousEdgeSet) {
    setPreviousEdgeSet(edgeSet);
    setEdgeSelection({});
  }
  const routedPorts = React.useMemo(() => {
    const routed = new Map<string, string[]>();
    for (const edge of edges) if (edge.sourceHandle) routed.set(edge.source, [...routed.get(edge.source) ?? [], edge.sourceHandle]);
    return routed;
  }, [edges]);
  const nodeCache = React.useRef(new Map<string, RenderNode<TNodeKind, TNodeMeta>>());
  const renderNodes = React.useMemo(() => {
    const next = new Map<string, RenderNode<TNodeKind, TNodeMeta>>();
    const result = nodes.map((node) => {
      const selected = node.selected ?? selection[node.id] ?? false;
      const position = dragging[node.id] ?? node.position ?? geometryLayout!.positions.get(node.id)!;
      const previous = nodeCache.current.get(node.id);
      const style = resolvedNodeStyles[node.kind];
      const overlay = status?.[node.id];
      const routed = routedPorts.get(node.id) ?? NO_PORTS;
      if (previous && sameNodeContent(previous.data.node, node)
        && previous.data.routed.join("\n") === routed.join("\n")
        && previous.data.style === style && sameStatus(previous.data.status, overlay)
        && previous.sourcePosition === HANDLE_POSITIONS[rankdir].source
        && previous.targetPosition === HANDLE_POSITIONS[rankdir].target
        && previous.selected === selected && previous.measured === measured[node.id]
        && previous.position.x === position.x && previous.position.y === position.y) {
        next.set(node.id, previous);
        return previous;
      }
      const rendered = {
        ...toReactFlowNode(node, resolvedNodeStyles, HANDLE_POSITIONS[rankdir], overlay, selected, routed),
        position, measured: measured[node.id],
      };
      next.set(node.id, rendered);
      return rendered;
    });
    nodeCache.current = next;
    return result;
  }, [nodes, resolvedNodeStyles, status, selection, dragging, measured, geometryLayout, rankdir, routedPorts]);
  // Declared handles are authoritative. An impossible link cannot stall other
  // edges or fitting, even if React Flow retains bounds from an older render.
  const invalidEdges = React.useMemo(() => edges.filter((edge) => {
    const source = nodes.find((node) => node.id === edge.source);
    const target = nodes.find((node) => node.id === edge.target);
    if (!source || !target) return true;
    const sourceExists = source.ports
      ? source.ports.some((port) => port.id === (edge.sourceHandle ?? null))
      : (edge.sourceHandle ?? null) === null && nodeStyles[source.kind].type !== "output";
    return !sourceExists || (edge.targetHandle ?? null) !== null || nodeStyles[target.kind].type === "input";
  }), [edges, nodes, nodeStyles]);
  const warnedEdges = React.useRef(new Set<string>());
  React.useEffect(() => {
    for (const edge of invalidEdges) {
      if (warnedEdges.current.has(edge.id)) continue;
      warnedEdges.current.add(edge.id);
      console.warn(`GraphView excluded edge "${edge.id}": its declared source or target handle does not exist.`);
    }
  }, [invalidEdges]);
  const renderEdges = React.useMemo(() => edges
    .filter((edge) => !invalidEdges.includes(edge))
    .map((edge) => ({
      ...toReactFlowEdge(edge, resolvedEdgeStyles, resolvedDefaultEdgeStyle),
      selected: edge.selected ?? edgeSelection[edge.id] ?? false,
    })), [edges, invalidEdges, resolvedDefaultEdgeStyle, resolvedEdgeStyles, edgeSelection]);
  // A primitive selector stays stable when unrelated store state changes.
  const handlesReady = useStore((state) => renderEdges.every((edge) => {
    const source = state.nodeLookup.get(edge.source)?.internals.handleBounds?.source;
    const target = state.nodeLookup.get(edge.target)?.internals.handleBounds?.target;
    return source?.some((handle) => (handle.id ?? null) === (edge.sourceHandle ?? null))
      && target?.some((handle) => (handle.id ?? null) === (edge.targetHandle ?? null));
  }));
  const initialized = useNodesInitialized();
  // Valid links mount together once every handle is measured. Mounting them one
  // by one re-filters the edge set as bounds land, and React Flow's edge-label
  // measurement then loops ("Maximum update depth exceeded" in EdgeText).
  // Impossible links are already excluded above, so they cannot hold this back.
  const readyRenderEdges = React.useMemo(
    () => (initialized && handlesReady ? renderEdges : NO_EDGES),
    [initialized, handlesReady, renderEdges],
  );
  const width = useStore((state) => state.width);
  const height = useStore((state) => state.height);
  const { fitView, getNode, getEdge, getNodes, getNodesBounds, setViewport, viewportInitialized } = useReactFlow<RenderNode<TNodeKind, TNodeMeta>, RenderEdge<TEdgeKind, TEdgeMeta>>();
  const fittedRequest = React.useRef<number | undefined>(undefined);
  React.useEffect(() => {
    if (!initialized || fittedRequest.current === fitViewRequest) return;
    if (fittedRequest.current === undefined && initialView) {
      if (initialView.ready === false || !viewportInitialized || width <= 0 || height <= 0) return;
      const measuredNodes = getNodes();
      const anchor = measuredNodes.find((node) => node.id === initialView.anchorNodeId)
        ?? measuredNodes.find((node) => getIncomers(node, measuredNodes, renderEdges).length === 0)
        ?? measuredNodes[0];
      if (!anchor) return;
      const bounds = getNodesBounds(measuredNodes);
      const anchorBounds = getNodesBounds([anchor]);
      const horizontal = rankdir === "LR" || rankdir === "RL";
      const padding = fitViewOptions.padding ?? 0.18;
      const floor = initialView.minZoom ?? 0.65;
      // The whole graph when it fits at a readable zoom.
      // A fixed inset rather than the proportional padding, so a wide graph is not shrunk twice.
      const whole = getViewportForBounds(bounds, width, height, DEFAULT_FIT_VIEW_OPTIONS.minZoom!, fitViewOptions.maxZoom ?? 1, `${INITIAL_INSET}px`);
      if (whole.zoom >= floor) void setViewport(whole);
      else {
        // Otherwise the readable floor, with the anchor at the start of the flow axis
        // and the cross-axis centred, or on the anchor when even that is cropped.
        // Zero extent on the flow axis lets the native fitter consider only the cross-axis.
        const crossAxisBounds = horizontal
          ? { ...bounds, x: anchorBounds.x + anchorBounds.width / 2, width: 0 }
          : { ...bounds, y: anchorBounds.y + anchorBounds.height / 2, height: 0 };
        const zoom = getViewportForBounds(crossAxisBounds, width, height, floor, fitViewOptions.maxZoom ?? 1, padding).zoom;
        const inset = INITIAL_INSET;
        const cropped = horizontal ? bounds.height * zoom > height : bounds.width * zoom > width;
        const cross = cropped ? anchorBounds : bounds;
        void setViewport(horizontal
          ? { zoom, x: rankdir === "LR" ? inset - anchorBounds.x * zoom : width - inset - (anchorBounds.x + anchorBounds.width) * zoom,
              y: height / 2 - (cross.y + cross.height / 2) * zoom }
          : { zoom, y: rankdir === "TB" ? inset - anchorBounds.y * zoom : height - inset - (anchorBounds.y + anchorBounds.height) * zoom,
              x: width / 2 - (cross.x + cross.width / 2) * zoom });
      }
    } else {
      void fitView({ ...DEFAULT_FIT_VIEW_OPTIONS, ...fitViewOptions });
    }
    fittedRequest.current = fitViewRequest;
  }, [initialized, viewportInitialized, width, height, fitViewRequest, fitView, fitViewOptions, initialView, getNodes, getNodesBounds, setViewport, rankdir, renderEdges]);
  // React Flow re-emits selection state whenever its store adopts replaced
  // nodes. Consumers set state from these callbacks, so re-emitting an
  // unchanged selection loops: setState → re-render → store resync → re-emit
  // ("Maximum update depth exceeded" in StoreUpdater). Emit only on change.
  const lastNodeSelection = React.useRef<string | null>(null);
  const lastEdgeSelection = React.useRef<string | null>(null);
  const controlledNodeSelection = nodes.some((node) => node.selected !== undefined);
  const controlledEdgeSelection = edges.some((edge) => edge.selected !== undefined);
  function emitNodeSelection(selected: readonly GraphViewNode<TNodeKind, TNodeMeta>[]): void {
    const signature = JSON.stringify(selected.map((node) => node.id));
    if (!controlledNodeSelection && lastNodeSelection.current === signature) return;
    lastNodeSelection.current = signature;
    onNodesSelect?.(selected);
  }
  function emitEdgeSelection(selected: readonly GraphViewEdge<TEdgeKind, TEdgeMeta>[]): void {
    const signature = JSON.stringify(selected.map((edge) => edge.id));
    if (!controlledEdgeSelection && lastEdgeSelection.current === signature) return;
    lastEdgeSelection.current = signature;
    onEdgeSelect?.(selected[0] ?? null);
  }

  return (
    <div
      tabIndex={-1}
      role={ariaLabel ? "region" : undefined}
      aria-label={ariaLabel}
      className={cn("relative min-h-0 outline-none", className)}
    >
      {/* React Flow sizes its root to 100% of its parent, which collapses to
          zero under a min-height or flexed wrapper; an absolutely filled box
          gives it a definite size however the caller sizes the wrapper. */}
      <div className="absolute inset-0">
        <ReactFlow<RenderNode<TNodeKind, TNodeMeta>, RenderEdge<TEdgeKind, TEdgeMeta>>
          nodeTypes={NODE_TYPES}
          ariaLabelConfig={ariaLabelConfig}
          deleteKeyCode={null}
          nodes={renderNodes}
          edges={readyRenderEdges}
          onKeyDown={(event) => {
            if (!isGraphActivationKey(event.key)) return;
            if (!(event.target instanceof Element)) return;
            const nodeId = event.target.getAttribute("data-graph-node-id");
            const edgeId = event.target.getAttribute("data-graph-edge-id");
            if (nodeId) {
              const node = getNode(nodeId);
              if (node) {
                event.preventDefault();
                onNodeClick?.(node.data.node, { source: "keyboard" });
              }
            } else if (edgeId) {
              const edge = getEdge(edgeId);
              if (edge?.data?.edge) {
                event.preventDefault();
                onEdgeClick?.(edge.data.edge, { source: "keyboard" });
              }
            }
          }}
          onNodesChange={(changes) => {
            const positions: Record<string, GraphViewPosition> = {};
            const nextSelection = new Map(renderNodes.map((node) => [node.id, node.selected]));
            let selectionChanged = false;
            for (const change of changes) {
              if (change.type === "select") {
                setSelection((current) => ({ ...current, [change.id]: change.selected }));
                nextSelection.set(change.id, change.selected);
                selectionChanged = true;
              }
              if (change.type === "position" && change.position) {
                if (!change.dragging) positions[change.id] = change.position;
                setDragging((current) => {
                  const next = { ...current };
                  if (change.dragging) next[change.id] = change.position!;
                  else delete next[change.id];
                  return next;
                });
              }
              if (change.type === "dimensions" && change.dimensions) {
                const dimensions = change.dimensions;
                setMeasured((current) => current[change.id]?.width === dimensions.width
                  && current[change.id]?.height === dimensions.height
                  ? current : { ...current, [change.id]: dimensions });
              }
            }
            if (Object.keys(positions).length) onNodesPositionChange?.(positions);
            if (selectionChanged && controlledNodeSelection) emitNodeSelection(nodes.filter((node) => nextSelection.get(node.id)));
          }}
          onEdgesChange={(changes) => {
            const nextSelection = new Map(renderEdges.map((edge) => [edge.id, edge.selected]));
            let selectionChanged = false;
            for (const change of changes) {
              if (change.type === "select") {
                setEdgeSelection((current) => ({ ...current, [change.id]: change.selected }));
                nextSelection.set(change.id, change.selected);
                selectionChanged = true;
              }
            }
            if (selectionChanged && controlledEdgeSelection) emitEdgeSelection(edges.filter((edge) => nextSelection.get(edge.id)));
          }}
          minZoom={fitViewOptions.minZoom ?? DEFAULT_FIT_VIEW_OPTIONS.minZoom}
          fitView={false}
          proOptions={PRO_OPTIONS}
          fitViewOptions={fitViewOptions}
          nodesDraggable={nodesDraggable}
          nodesConnectable={Boolean(onConnect)}
          elementsSelectable={Boolean(onNodesSelect || onEdgeSelect)}
          onNodeClick={
            onNodeClick
              ? (event, node) => onNodeClick(node.data.node, graphActivation(event))
              : undefined
          }
          onEdgeClick={
            onEdgeClick
              ? (event, edge) => {
                  if (edge.data?.edge) onEdgeClick(edge.data.edge, graphActivation(event));
                }
              : undefined
          }
          isValidConnection={isValidConnection}
          edgesReconnectable={Boolean(onReconnect)}
          onReconnect={onReconnect ? (edge, connection) => {
            if (edge.data?.edge && (!isValidConnection || isValidConnection(connection))) onReconnect(edge.data.edge, connection);
          } : undefined}
          onConnect={
            onConnect
              ? (connection) => {
                  if (!connection.source || !connection.target || (isValidConnection && !isValidConnection(connection))) return;
                  onConnect({
                    source: connection.source,
                    target: connection.target,
                    sourceHandle: connection.sourceHandle,
                    targetHandle: connection.targetHandle,
                  });
                }
              : undefined
          }
          onSelectionChange={
            onNodesSelect || onEdgeSelect
              ? ({ nodes: selectedNodes, edges: selectedEdges }) => {
                  if (!controlledNodeSelection) emitNodeSelection(selectedNodes.map((node) => node.data.node));
                  if (!controlledEdgeSelection) emitEdgeSelection(selectedEdges.flatMap((edge) => edge.data ? [edge.data.edge] : []));
                }
              : undefined
          }
        >
          <Background color="var(--border-strong)" gap={16} />
          <Panel position="bottom-left" className="flex items-center gap-3">
            <ZoomBar />
            {actions ? <div className={FLOATING_GROUP}>{actions}</div> : null}
          </Panel>
          {miniMap ? <MiniMap<RenderNode<TNodeKind, TNodeMeta>> pannable zoomable
            nodeColor={nodeColor} nodeStrokeColor={nodeColor} /> : null}
        </ReactFlow>
      </div>
    </div>
  );
}

function graphActivation(event?: React.MouseEvent): GraphViewActivation {
  return { source: event?.detail === 0 ? "keyboard" : "pointer" };
}

function isGraphActivationKey(key: string): boolean {
  return key === "Enter" || key === " ";
}

function toReactFlowNode<
  TKind extends string,
  TMeta extends Record<string, unknown>,
>(
  node: GraphViewNode<TKind, TMeta>,
  nodeStyles: Readonly<Record<TKind, GraphViewNodeStyle>>,
  positions: { source: Position; target: Position },
  status?: GraphViewStatus,
  selected = node.selected,
  routed: readonly string[] = NO_PORTS,
): RenderNode<TKind, TMeta> {
  const style = nodeStyleFor(node.kind, nodeStyles);
  const emphasized = node.highlighted;
  return {
    id: node.id,
    domAttributes: { "data-graph-node-id": node.id } as RenderNode<TKind, TMeta>["domAttributes"],
    selected,
    draggable: node.readOnly ? false : undefined,
    connectable: node.readOnly ? false : undefined,
    ariaLabel: node.ariaLabel,
    type: "angee",
    position: { x: 0, y: 0 },
    sourcePosition: positions.source,
    targetPosition: positions.target,
    data: {
      node,
      label: <GraphNodeLabel node={node} style={style} status={status} />,
      style,
      status,
      routed,
    },
    style: {
      width: style.width,
      minHeight: style.height,
      // Selected is a 2px brand border; the padding gives back the extra pixel.
      borderColor: selected ? "var(--brand)" : emphasized
        ? style.highlightedBorderColor ?? "var(--brand)"
        : style.borderColor,
      borderWidth: selected ? 2 : 1,
      padding: selected ? 13 : 14,
      background: emphasized
        ? style.highlightedBackground ?? "var(--brand-soft)"
        : style.background ?? "var(--surface-sheet)",
      color: style.color ?? "var(--text-primary)",
      boxShadow: "var(--elevation-xs)",
      borderStyle: "solid",
      borderRadius: 12,
    },
  };
}

function toReactFlowEdge<
  TKind extends string,
  TMeta extends Record<string, unknown>,
>(
  edge: GraphViewEdge<TKind, TMeta>,
  edgeStyles: Readonly<Partial<Record<TKind, GraphViewEdgeStyle>>>,
  defaultEdgeStyle: GraphViewEdgeStyle | undefined,
): RenderEdge<TKind, TMeta> {
  const style = {
    ...DEFAULT_EDGE_STYLE,
    ...defaultEdgeStyle,
    ...edgeStyles[edge.kind],
  };
  return {
    id: edge.id,
    domAttributes: { "data-graph-edge-id": edge.id } as RenderEdge<TKind, TMeta>["domAttributes"],
    selected: edge.selected,
    ariaLabel: edge.ariaLabel,
    source: edge.source,
    target: edge.target,
    sourceHandle: edge.sourceHandle,
    targetHandle: edge.targetHandle,
    type: style.curve === "bezier" ? "default" : "smoothstep",
    data: { edge },
    label: edge.label,
    markerEnd: { type: MarkerType.ArrowClosed, color: edge.selected ? "var(--brand)" : style.stroke },
    style: {
      stroke: edge.selected ? "var(--brand)" : style.stroke,
      strokeWidth: edge.selected ? Math.max(2, (style.strokeWidth ?? 1) + 1) : style.strokeWidth,
    },
    labelStyle: { fill: style.labelColor, fontSize: 11 },
  };
}

function GraphNodeLabel<TKind extends string>({
  node,
  style,
  status,
}: {
  node: GraphViewNode<TKind>;
  style: GraphViewNodeStyle;
  status?: GraphViewStatus;
}): React.ReactElement {
  const kindLabel = node.kindLabel ?? node.kind;
  return (
    <div className="relative min-w-0 text-left">
      <div className="flex min-h-10 min-w-0 items-center gap-2.5">
        {node.icon ? <span className="grid size-7 shrink-0 place-items-center rounded-8 bg-brand-soft text-brand-soft-text">
          <Glyph name={node.icon} className="size-3.5" />
        </span> : null}
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 items-center justify-between gap-2">
            <span className="line-clamp-2 min-w-0 flex-1 break-words text-sm font-semibold text-fg">
              {node.title}
            </span>
            {kindLabel !== node.title ? <Chip className="max-w-[50%]" tone={style.badgeTone ?? "neutral"}>
              <span className="min-w-0 truncate">{kindLabel}</span>
            </Chip> : null}
          </div>
          {node.code ? (
            <Code truncate tone="muted" className="block text-2xs">
              {node.code}
            </Code>
          ) : null}
        </div>
      </div>
      {status ? <Chip className="absolute -top-6 right-0" mark="icon" tone={status.tone ?? "neutral"}>{status.label}</Chip> : null}
      {node.detail !== undefined ? (
        <div className={cn(textRoleVariants({ role: "caption", truncate: true }), "mt-1 min-h-[1lh]")}>
          {node.detail}
        </div>
      ) : null}
    </div>
  );
}

/** Zoom out, the zoom level, zoom in and fit, as one floating group at the canvas's bottom left. */
function ZoomBar(): React.ReactElement {
  const t = useUiT();
  const { zoomIn, zoomOut, fitView } = useReactFlow();
  const zoom = useStore((state) => state.transform?.[2] ?? 1);
  return (
    <div role="group" aria-label={t("graph.controls")} className={FLOATING_GROUP}>
      <Button type="button" variant="ghost" size="sm" aria-label={t("graph.zoomOut")} onClick={() => void zoomOut()}>−</Button>
      <span className="min-w-10 px-1 text-center text-13 font-medium text-fg-2 tabular-nums">{Math.round(zoom * 100)}%</span>
      <Button type="button" variant="ghost" size="sm" aria-label={t("graph.zoomIn")} onClick={() => void zoomIn()}>+</Button>
      <Button type="button" variant="ghost" size="sm" aria-label={t("graph.fitView")} onClick={() => void fitView(DEFAULT_FIT_VIEW_OPTIONS)}>{t("graph.fit")}</Button>
    </div>
  );
}

function GraphNode({
  id, data, isConnectable, sourcePosition = Position.Bottom, targetPosition = Position.Top,
}: NodeProps<RenderNode<string, Record<string, unknown>>>): React.ReactElement {
  const t = useUiT();
  const updateNodeInternals = useUpdateNodeInternals();
  const portsSignature = JSON.stringify(data.node.ports?.map((port) => port.id));
  const previousHandles = React.useRef({ portsSignature, type: data.style.type });
  const horizontal = sourcePosition === Position.Right || sourcePosition === Position.Left;
  // XYFlow measures mounted nodes and orientation changes. Only our dynamic
  // handle declarations need an explicit update when their shape changes.
  React.useEffect(() => {
    const previous = previousHandles.current;
    if (previous.portsSignature === portsSignature && previous.type === data.style.type) return;
    previousHandles.current = { portsSignature, type: data.style.type };
    updateNodeInternals(id);
  }, [id, portsSignature, data.style.type, updateNodeInternals]);
  return (
    <>
      {data.style.type !== "input" ? <Handle type="target" position={targetPosition} isConnectable={isConnectable} aria-label={t("graph.input")}
        // Level with the title row: 14px padding plus half the 40px header.
        style={{ ...PORT_STYLE, background: "var(--border-strong)", ...(horizontal ? { top: 34 } : {}) }} /> : null}
      {data.label}
      {data.node.ports ? <div className={cn("mt-2.5 flex text-12 text-fg-2", horizontal ? "flex-col" : "justify-around gap-1")}>
        {data.node.ports.map((port, index, ports) => <span key={port.id} className={horizontal ? cn("relative flex h-[26px] w-full items-center px-1", sourcePosition === Position.Right ? "justify-end" : "justify-start") : undefined}>
          {port.label ?? port.id}
          <Handle id={port.id} type="source" position={sourcePosition} isConnectable={isConnectable} aria-label={port.label ?? port.id}
            data-routed={data.routed.includes(port.id) || undefined} style={{
              ...(horizontal
                // Centred on the node's edge: the node's 14px padding plus half the 10px port.
                ? { top: "50%", [sourcePosition === Position.Right ? "right" : "left"]: -19 }
                : { left: ((index + 1) / (ports.length + 1)) * 100 + "%" }),
              // A routed outcome is filled; an unrouted one stays hollow.
              ...PORT_STYLE,
              background: data.routed.includes(port.id) ? "var(--border-strong)" : "var(--surface-sheet)",
            }} />
        </span>)}
      </div> : data.style.type !== "output" ? <Handle type="source" position={sourcePosition} isConnectable={isConnectable} aria-label={t("graph.output")}
        style={{ ...PORT_STYLE, background: "var(--border-strong)" }} /> : null}
    </>
  );
}

function nodeStyleFor<TKind extends string>(
  kind: TKind,
  nodeStyles: Readonly<Record<TKind, GraphViewNodeStyle>>,
): GraphViewNodeStyle {
  const style = nodeStyles[kind];
  if (!style) throw new Error(`Missing graph node style for "${kind}".`);
  return style;
}

function sameNodeContent(left: GraphViewNode, right: GraphViewNode): boolean {
  return left.kind === right.kind && left.kindLabel === right.kindLabel
    && left.title === right.title && left.code === right.code && left.detail === right.detail
    && left.ariaLabel === right.ariaLabel && left.highlighted === right.highlighted
    && left.readOnly === right.readOnly
    && left.meta === right.meta && (left.ports === right.ports || (left.ports?.length === right.ports?.length
      && Boolean(left.ports?.every((port, index) => port.id === right.ports?.[index]?.id && port.label === right.ports?.[index]?.label))))
    && left.selected === right.selected && left.position?.x === right.position?.x && left.position?.y === right.position?.y;
}

function sameStatus(left: GraphViewStatus | undefined, right: GraphViewStatus | undefined): boolean {
  return left?.label === right?.label && left?.tone === right?.tone;
}
