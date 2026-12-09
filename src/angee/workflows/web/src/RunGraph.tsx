import { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate } from "@tanstack/react-router";
import { useAuthoredQuery } from "@angee/refine";
import { Alert, Button, Code, Collapsible, ErrorBanner, Tabs, GraphView, InlineEmpty, JsonValueView, LoadingPanel, MetaGrid, MetaSection, RecordActionBar, StatusBadge, errorMessage, formatDateTime, optionToken, routeSearchParam, updateRouteSearch, useAppRuntime, useChatter, useChatterContent, useEnumOptions, useRouteSearch, useStatusTone, type GraphViewNode } from "@angee/ui";
import { RUN_MODEL, STEP_RUN_MODEL, StepRunResultDocument, WorkflowRunGraphDocument } from "./documents.console";
import { useWorkflowsT } from "./i18n";
import { joinStepRuns, projectRunGraph, RUN_GRAPH_EDGE_STYLES, stepDuration, type RunGraphData, type RunGraphNode } from "./run-graph";
import { StepRuns } from "./StepRuns";
import { formatStepPage } from "./step-page";
import { useStepRetryActions } from "./step-retry";

export const RUN_GRAPH_INSPECTOR_TAB = "run-graph-inspector";

/** A retained read-only canvas; only the active run tab publishes its inspector and reads. */
export function RunGraph({ runId, active = true }: { runId: string; active?: boolean }) {
  const t = useWorkflowsT();
  const search = useRouteSearch();
  const navigate = useNavigate();
  const selectedKey = routeSearchParam(search, "node");
  const { i18n } = useAppRuntime();
  const locale = i18n?.language;
  const chatter = useChatter();
  const resolveTone = useStatusTone();
  const statusOptions = useEnumOptions(STEP_RUN_MODEL, "status");
  const waitOptions = useEnumOptions(STEP_RUN_MODEL, "waiting_kind");
  const read = useAuthoredQuery(WorkflowRunGraphDocument, { id: runId }, {
    dataProviderName: "console", models: [RUN_MODEL, STEP_RUN_MODEL],
    records: [{ model: RUN_MODEL, id: runId }], relatedModels: [STEP_RUN_MODEL],
    enabled: active,
  });
  const run = read.data?.workflowrun_by_pk;
  const graph = useMemo(() => run?.id === runId && run.graph
    ? { ...run.graph, nodes: joinStepRuns(run.graph.nodes, run.graph_step_runs) } : undefined, [run, runId]);
  const projected = useMemo(() => graph ? projectRunGraph(graph, selectedKey, { t, statusOptions, waitOptions, resolveTone, locale }) : null,
    [graph, selectedKey, t, statusOptions, waitOptions, resolveTone, locale]);
  const selected = graph?.nodes.find((node) => node.key === selectedKey);
  const inspector = useMemo(() => active && graph ? { tabs: [{ id: RUN_GRAPH_INSPECTOR_TAB,
    label: t("run.graphInspector"), icon: "info", children:
      // The pane tab names the inspector; its content needs no card or title of its own.
      selected ? <RunNodeInspector key={`${runId}:${selected.key}`} runId={runId} node={selected} graph={graph}
        detail={projected?.nodes.find((node) => node.id === selected.key)?.detail} />
        : <InlineEmpty label={t("run.graphSelectNode")} />,
  }] } : null, [active, graph, selected, projected, runId, t]);
  useChatterContent(inspector);
  const graphReady = graph != null;
  useEffect(() => {
    if (active && graphReady && selectedKey) {
      chatter.setCollapsed(false);
      chatter.setActiveTab(RUN_GRAPH_INSPECTOR_TAB);
    }
  }, [active, graphReady, selectedKey, chatter.setCollapsed, chatter.setActiveTab]);
  const selectNode = useCallback((node: GraphViewNode) => {
    void navigate({ to: ".", search: updateRouteSearch({ node: node.id }) });
    chatter.setCollapsed(false);
    chatter.setActiveTab(RUN_GRAPH_INSPECTOR_TAB);
  }, [navigate, chatter.setCollapsed, chatter.setActiveTab]);
  const errorPanel = read.error ? <ErrorBanner description={errorMessage(read.error, t("run.graphLoadFailed"))}
    actions={<Button onClick={() => void read.refetch()}>{t("run.graphReload")}</Button>} /> : null;
  if (!graph || !projected) return errorPanel ?? (read.data && !run
    ? <InlineEmpty label={t("run.graphUnavailable")} /> : <LoadingPanel loadingLabel={t("run.graphLoading")} />);
  return <div data-testid="run-graph-canvas" className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
    {errorPanel}
    <GraphView nodes={projected.nodes} edges={projected.edges} nodeStyles={projected.nodeStyles}
      edgeStyles={RUN_GRAPH_EDGE_STYLES} status={projected.status} layout={{ rankdir: "LR" }}
      // As the Studio opens: the flow's start at the top-left at a readable zoom.
      initialView={{ minZoom: 1, align: "start" }}
      ariaLabel={t("run.graph")} className="min-h-0 flex-1" onNodeClick={selectNode} />
  </div>;
}

/** A value short enough to read in its row. */
function inlineValue(value: unknown): string | null {
  if (value == null || typeof value === "number" || typeof value === "boolean") return String(value ?? "");
  return typeof value === "string" && value.length <= 80 && !value.includes("\n") ? value : null;
}

/** One field of a step's input or output: short values inline, longer ones summarised with Show. */
function ValueRows({ value }: { value: unknown }) {
  const t = useWorkflowsT();
  const fields = value && typeof value === "object" && !Array.isArray(value) ? Object.entries(value) : null;
  if (!fields) return <JsonValueView value={value} />;
  // A value wrapped in one object field (an agent's `output`) lists that object's own fields.
  const [only] = fields;
  if (fields.length === 1 && only![1] && typeof only![1] === "object" && !Array.isArray(only![1])) return <ValueRows value={only![1]} />;
  if (!fields.length) return <InlineEmpty label={t("run.noFields")} />;
  return <MetaGrid rows={fields.map(([name, entry]) => {
    const inline = inlineValue(entry);
    return { id: name, label: name, value: inline ?? <ShowValue value={entry} /> };
  })} />;
}

function ShowValue({ value }: { value: unknown }) {
  const t = useWorkflowsT();
  const [open, setOpen] = useState(false);
  const summary = typeof value === "string" ? t("run.summaryText", { count: value.length })
    : Array.isArray(value) ? t("run.summaryItems", { count: value.length })
    : t("run.summaryFields", { count: Object.keys(value as object).length });
  return <Collapsible.Root open={open} onOpenChange={setOpen}>
    <span className="text-fg-muted">{summary} · </span>
    <Collapsible.Trigger render={<Button size="sm" variant="link" />}>{open ? t("run.hide") : t("run.show")}</Collapsible.Trigger>
    <Collapsible.Panel>{open ? typeof value === "string"
      ? <p className="whitespace-pre-wrap">{value}</p> : <JsonValueView value={value} /> : null}</Collapsible.Panel>
  </Collapsible.Root>;
}

/** The step, then Result | Input | Output: what happened and where it went, its error and Retry, the
 * fields it answered and the input it got; the raw values in their own tabs; machinery collapsed last. */
function RunNodeInspector({ runId, node, graph, detail }: {
  runId: string; node: RunGraphNode; graph: RunGraphData; detail: GraphViewNode["detail"];
}) {
  const t = useWorkflowsT();
  const { i18n } = useAppRuntime();
  const statuses = useEnumOptions(STEP_RUN_MODEL, "status");
  const retryActions = useStepRetryActions(true);
  const [technical, setTechnical] = useState(false);
  const row = node.step_run;
  // A map's items each carry their own result; the step list below reads them.
  const single = row && !node.body_key ? row : null;
  const result = useAuthoredQuery(StepRunResultDocument, { id: single?.id ?? "" }, {
    dataProviderName: "console", models: [STEP_RUN_MODEL], records: single ? [{ model: STEP_RUN_MODEL, id: single.id }] : [],
    enabled: single != null,
  }).data?.steprun_by_pk;
  const settled = row && !["ready", "running", "waiting", "skipped"].includes(optionToken(row.status));
  const took = row && settled ? stepDuration(row, i18n?.language) : undefined;
  const labels = new Map(graph.nodes.map((other) => [other.key, other.label]));
  const wentTo = graph.edges.filter((edge) => edge.source === node.key && edge.taken).map((edge) => labels.get(edge.target) ?? edge.target);
  const failed = Boolean(row?.failure_reason);
  // Progress adds a map's tally or a live step's page; a settled step's reason or outcome already shows.
  const progress = detail && detail !== row?.failure_reason && detail !== row?.outcome_label ? detail : null;
  const line = [
    row?.outcome_label, took,
    wentTo.length ? t("run.wentTo", { steps: wentTo.join(", ") }) : settled && failed ? t("run.endedRun") : null,
  ].filter(Boolean).join(" · ");
  return <div className="grid gap-4 p-3">
    <header className="grid gap-1">
      <h3 className="text-13 font-semibold text-fg">{node.label}</h3>
      <Code tone="muted">{[node.key, row ? t("run.attempt", { number: row.attempt }) : null,
        row ? formatDateTime(row.updated_at) : null].filter(Boolean).join(" · ")}</Code>
    </header>
    <Tabs defaultValue="result">
      <Tabs.List aria-label={node.label}>
        <Tabs.Tab value="result">{t("run.result")}</Tabs.Tab>
        <Tabs.Tab value="input" disabled={!result}>{t("run.input")}</Tabs.Tab>
        <Tabs.Tab value="output" disabled={!result}>{t("run.output")}</Tabs.Tab>
      </Tabs.List>
      <Tabs.Panel value="result" className="grid gap-4 pt-3">
        <div className="flex flex-wrap items-center gap-2 text-13">
          <StatusBadge value={row?.status ?? "unreached"} options={statuses}>{row ? undefined : t("run.graphPending")}</StatusBadge>
          {line ? <span className="text-fg-muted">{line}</span> : null}
        </div>
        {row?.failure_reason ? <Alert tone="danger">{row.failure_reason}</Alert> : null}
        {progress ? <p className="text-13 text-fg-muted">{progress}</p> : null}
        {result ? <RecordActionBar record={result} actions={retryActions} /> : null}
        {result && result.output != null && !failed ? <MetaSection title={t("run.output")}><ValueRows value={result.output} /></MetaSection> : null}
        {result && result.input != null ? <MetaSection title={t("run.inputGot")}><ValueRows value={result.input} /></MetaSection> : null}
      </Tabs.Panel>
      <Tabs.Panel value="input" className="pt-3">{result ? <JsonValueView value={result.input} /> : null}</Tabs.Panel>
      <Tabs.Panel value="output" className="pt-3">{result ? <JsonValueView value={result.output} /> : null}</Tabs.Panel>
    </Tabs>
    <Collapsible.Root open={technical} onOpenChange={setTechnical} variant="section">
      <Collapsible.Trigger><Collapsible.Icon />{t("run.technical")}</Collapsible.Trigger>
      <Collapsible.Panel>{technical ? <div className="grid gap-4">
        <MetaGrid rows={[
          [t("run.graphStep"), node.step_label],
          ...(row ? [[t("step.attempts"), row.attempt], [t("step.page"), formatStepPage(row.page_index, t)],
            [t("step.created"), formatDateTime(row.created_at)], [t("step.updated"), formatDateTime(row.updated_at)],
            ...(row.deadline_at ? [[t("step.deadline"), formatDateTime(row.deadline_at)] as const] : []),
            ...(row.wake_at ? [[t("step.wake"), formatDateTime(row.wake_at)] as const] : [])] as const : []),
          ...(node.body_key ? [[t("step.mapSettled"), row?.map_settled ?? 0], [t("step.mapTotal"), row?.map_total ?? 0]] as const : []),
        ]} />
        <StepRuns runId={runId} nodeKeys={node.body_key ? [node.key, node.body_key] : [node.key]} />
      </div> : null}</Collapsible.Panel>
    </Collapsible.Root>
  </div>;
}
