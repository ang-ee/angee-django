import type { DocumentType } from "@angee/gql/console";
import {
  formatNumber, graphNodeStyle, optionLabel, optionTextLabel, optionToken,
  type GraphViewEdge, type GraphViewEdgeStyle, type GraphViewNode, type GraphViewStatus, type Tone, type UiTranslate, type WidgetOption,
} from "@angee/ui";
import { toneColorVar } from "@angee/ui/lib/tones";
import type { WorkflowRunGraphDocument } from "./documents.console";
import { formatStepPage } from "./step-page";

type RunGraphRead = NonNullable<DocumentType<typeof WorkflowRunGraphDocument>["workflowrun_by_pk"]>;
type RunGraphTopology = NonNullable<RunGraphRead["graph"]>;
export type RunGraphStepRun = RunGraphRead["graph_step_runs"][number];
/** A topology node joined with the step row it names, or null before the node ran. */
export type JoinedRunNode<N, S> = N & { step_run: S | null };
/** The run's pinned topology, each node joined with its step row from `graph_step_runs`. */
export type RunGraphData = Omit<RunGraphTopology, "nodes"> & { nodes: JoinedRunNode<RunGraphTopology["nodes"][number], RunGraphStepRun>[] };
export type RunGraphNode = RunGraphData["nodes"][number];

/** Join a run's topology nodes with the step rows they name by id. */
export function joinStepRuns<N extends { step_run_id?: string | null }, S extends { id: string }>(
  nodes: readonly N[], stepRuns: readonly S[],
): JoinedRunNode<N, S>[] {
  const byId = new Map(stepRuns.map((stepRun) => [stepRun.id, stepRun]));
  return nodes.map((node) => ({ ...node, step_run: (node.step_run_id ? byId.get(node.step_run_id) : undefined) ?? null }));
}

/** How long a settled step took, from its row's creation to its last update, in the reader's locale. */
export function stepDuration(row: RunGraphStepRun, locale?: string): string | undefined {
  const took = Date.parse(row.updated_at) - Date.parse(row.created_at);
  if (!Number.isFinite(took) || took < 0) return undefined;
  const [value, unit] = took < 60_000 ? [took / 1000, "second"] : took < 3_600_000 ? [took / 60_000, "minute"] : [took / 3_600_000, "hour"];
  return formatNumber(value, { locale, style: "unit", unit, unitDisplay: "narrow", maximumFractionDigits: value < 10 ? 1 : 0 });
}

const current = (node: RunGraphNode) => ["ready", "running", "waiting"].includes(optionToken(node.step_run?.status));

/** A taken route stands out; an untaken one fades. Both curve from port to input, as in the Studio. */
export const RUN_GRAPH_EDGE_STYLES = {
  taken: { stroke: "var(--brand)", strokeWidth: 2, curve: "bezier" },
  idle: { stroke: "var(--border-subtle)", strokeWidth: 1, curve: "bezier" },
} satisfies Record<string, GraphViewEdgeStyle>;

/**
 * A map card's one line: how many items, then "all done" or the count per status, then retries only when
 * an item ran more than once ("3 items · all done", "119/122 items · 118 Succeeded, 3 Running · 19 retries").
 */
function mapSummary(row: NonNullable<RunGraphData["nodes"][number]["step_run"]>, node: RunGraphData["nodes"][number],
  t: UiTranslate, statusOptions: readonly WidgetOption[], list: Intl.ListFormat): string {
  const started = node.item_counts.reduce((sum, { count }) => sum + count, 0);
  const allDone = row.map_settled === row.map_total
    && node.item_counts.every(({ status }) => optionToken(status) === "succeeded");
  const retries = Math.max(0, node.item_attempts - started);
  return [
    row.map_settled === row.map_total ? t("run.graphEdgeItems", { count: row.map_total })
      : t("run.graphItemsOf", { settled: row.map_settled, count: row.map_total }),
    allDone ? t("run.graphAllDone") : list.format(node.item_counts.map(({ status, count }) => t("run.graphStatusCount", {
      count, status: optionTextLabel(optionLabel(statusOptions, status), status) }))),
    ...(retries ? [t("run.graphRetries", { count: retries })] : []),
  ].filter(Boolean).join(" · ");
}

/** Project the server's pinned topology and complete aggregates into the shared canvas. */
export function projectRunGraph(graph: RunGraphData, selected: string | undefined, options: {
  t: UiTranslate; statusOptions: readonly WidgetOption[]; waitOptions: readonly WidgetOption[];
  resolveTone: (value: string, override?: Record<string, Tone>) => Tone; locale?: string;
}) {
  const { t, statusOptions, waitOptions, resolveTone, locale } = options;
  const list = new Intl.ListFormat(locale, { style: "short", type: "unit" });
  const status: Record<string, GraphViewStatus> = {};
  const nodes: GraphViewNode[] = graph.nodes.map((node) => {
    const row = node.step_run;
    const kind = row ? optionToken(row.status) : "unreached";
    const label = row ? optionLabel(statusOptions, row.status) : t("run.graphPending");
    // A step that ran shows how long it took; a skipped one never ran.
    const took = row && !current(node) && kind !== "skipped" ? stepDuration(row, locale) : undefined;
    status[node.key] = { label: took ? t("run.graphStatusTime", { status: optionTextLabel(label, kind), time: took }) : label, tone: resolveTone(kind) };
    const summary = node.body_key
      ? (row && row.map_total > 0 ? mapSummary(row, node, t, statusOptions, list) : undefined)
      : row?.failure_reason || row?.wait_reason || (row?.waiting_kind
        ? optionTextLabel(optionLabel(waitOptions, row.waiting_kind), row.waiting_kind) : row?.outcome_label);
    const page = row && current(node) && row.page_index > 0
      ? formatStepPage(row.page_index, t) : undefined;
    const detail = list.format([...(page ? [page] : []), ...(summary ? [summary] : [])]);
    return { id: node.key, kind, title: node.label, kindLabel: node.step_label,
      highlighted: current(node), selected: node.key === selected, detail,
      ariaLabel: list.format([node.label, optionTextLabel(label, kind), ...(took ? [took] : []), ...(detail ? [detail] : [])]),
      ports: node.outcomes.map(({ outcome, label }) => ({ id: outcome, label })) };
  });
  const edges: GraphViewEdge<"taken" | "idle">[] = graph.edges.map((edge) => ({
    id: JSON.stringify([edge.source, edge.outcome, edge.target]), source: edge.source, target: edge.target,
    sourceHandle: edge.outcome, kind: edge.taken ? "taken" : "idle",
    // A taken route says how many items it carried; an untaken one carries none.
    ...(edge.taken && edge.item_count != null ? { label: t("run.graphEdgeItems", { count: edge.item_count }) } : {}),
  }));
  const kinds = new Set(["unreached", ...statusOptions.map((option) => optionToken(option.value)), ...nodes.map((node) => node.kind)]);
  const nodeStyles = Object.fromEntries([...kinds].map((kind) => {
    const tone = resolveTone(kind);
    const border = ["unreached", "skipped", "canceled"].includes(kind)
      ? `color-mix(in srgb, ${toneColorVar(tone)} 40%, var(--surface-sheet))` : toneColorVar(tone);
    return [kind, graphNodeStyle(border, tone, { width: 244, height: 100,
      highlightedBorderColor: toneColorVar(tone), highlightedBackground: "var(--surface-sheet-2)" })];
  }));
  return { nodes, edges, nodeStyles, status };
}

/**
 * A step's answer that names a record the run produced (``sqid`` plus ``kind`` or ``title``) already shows as that
 * record's link above; drop those naming fields so the rest of the answer reads alone.
 */
export function withoutProducedReference(output: unknown, produced: readonly string[]): unknown {
  if (!output || typeof output !== "object" || Array.isArray(output)) return output;
  const value = output as Record<string, unknown>;
  if (typeof value.sqid !== "string" || !produced.includes(value.sqid)) return output;
  const { sqid: _sqid, kind: _kind, title: _title, ...rest } = value;
  return Object.keys(rest).length ? rest : null;
}
