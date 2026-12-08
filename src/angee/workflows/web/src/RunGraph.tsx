import { useCallback, useEffect, useMemo } from "react";
import { useNavigate } from "@tanstack/react-router";
import { useAuthoredQuery } from "@angee/refine";
import { Alert, Button, ErrorBanner, GraphView, InlineEmpty, JsonValueView, LoadingPanel, MetaGrid, MetaSection, RailPanel, RecordActionBar, StatusBadge, errorMessage, formatDateTime, optionToken, routeSearchParam, updateRouteSearch, useAppRuntime, useChatter, useChatterContent, useEnumOptions, useRouteSearch, useStatusTone, type GraphViewNode } from "@angee/ui";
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
      <RailPanel title={t("run.graphInspector")} empty={t("run.graphSelectNode")}>
        {selected ? <RunNodeInspector key={`${runId}:${selected.key}`} runId={runId} node={selected} graph={graph}
          detail={projected?.nodes.find((node) => node.id === selected.key)?.detail} /> : null}
      </RailPanel>,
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
      edgeStyles={RUN_GRAPH_EDGE_STYLES} status={projected.status} layout={{ rankdir: "LR" }} miniMap
      initialView={projected.anchorNodeId ? { anchorNodeId: projected.anchorNodeId } : undefined}
      ariaLabel={t("run.graph")} className="min-h-0 flex-1" onNodeClick={selectNode} />
  </div>;
}

/** Result first: status, outcome, time and where the step went, then its error, input and output, with Retry; machinery after. */
function RunNodeInspector({ runId, node, graph, detail }: {
  runId: string; node: RunGraphNode; graph: RunGraphData; detail: GraphViewNode["detail"];
}) {
  const t = useWorkflowsT();
  const { i18n } = useAppRuntime();
  const statuses = useEnumOptions(STEP_RUN_MODEL, "status");
  const retryActions = useStepRetryActions(true);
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
  return <>
    <MetaSection title={node.label}>
      <MetaGrid rows={[
        [t("run.status"), <StatusBadge value={row?.status ?? "unreached"} options={statuses}>{row ? undefined : t("run.graphPending")}</StatusBadge>],
        ...(row?.outcome_label ? [[t("run.outcome"), row.outcome_label] as const] : []),
        ...(took ? [[t("run.graphTook"), took] as const] : []),
        ...(wentTo.length ? [[t("run.graphWentTo"), wentTo.join(", ")] as const] : []),
        // Progress adds a map's tally or a live step's page; a settled step's reason or outcome already shows.
        ...(detail && detail !== row?.failure_reason && detail !== row?.outcome_label ? [[t("run.graphProgress"), detail] as const] : []),
      ]} />
    </MetaSection>
    {row?.failure_reason ? <Alert tone="danger">{row.failure_reason}</Alert> : null}
    {result ? <RecordActionBar record={result} actions={retryActions} /> : null}
    {result ? <MetaSection title={t("run.input")}><JsonValueView value={result.input} /></MetaSection> : null}
    {result ? <MetaSection title={t("run.output")}><JsonValueView value={result.output} /></MetaSection> : null}
    <MetaSection title={t("run.technical")}>
      <MetaGrid rows={[
        [t("run.graphStep"), node.step_label],
        ...(row ? [[t("step.attempts"), row.attempt], [t("step.page"), formatStepPage(row.page_index, t)],
          [t("step.created"), formatDateTime(row.created_at)], [t("step.updated"), formatDateTime(row.updated_at)],
          ...(row.deadline_at ? [[t("step.deadline"), formatDateTime(row.deadline_at)] as const] : []),
          ...(row.wake_at ? [[t("step.wake"), formatDateTime(row.wake_at)] as const] : [])] as const : []),
        ...(node.body_key ? [[t("step.mapSettled"), row?.map_settled ?? 0], [t("step.mapTotal"), row?.map_total ?? 0]] as const : []),
      ]} />
    </MetaSection>
    <StepRuns runId={runId} nodeKeys={node.body_key ? [node.key, node.body_key] : [node.key]} />
  </>;
}
