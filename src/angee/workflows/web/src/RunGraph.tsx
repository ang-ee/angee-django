import { useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import { useNavigate } from "@tanstack/react-router";
import { useAuthoredQuery } from "@angee/refine";
import { ActionFormProvider, Alert, Button, Code, Collapsible, Combobox, DescriptorFieldList, ErrorBanner, deserializeFormSpec, parseFormSpec, useActionForm, type FormSpecFieldDescriptor, Tabs, GraphView, InlineEmpty, JsonValueView, LoadingPanel, MetaGrid, MetaSection, RecordActionBar, StatusBadge, errorMessage, formatDateTime, optionToken, routeSearchParam, updateRouteSearch, useAppRuntime, useChatter, useChatterContent, useEnumOptions, useRouteSearch, useStatusTone, type GraphViewNode } from "@angee/ui";
import { RUN_MODEL, STEP_RUN_MODEL, StepRunResultDocument, WorkflowRunGraphDocument } from "./documents.console";
import { useWorkflowsT } from "./i18n";
import { LIVE_STEP_STATUSES } from "./status-tones";
import { joinStepRuns, projectRunGraph, RUN_GRAPH_EDGE_STYLES, stepDuration, type RunGraphData, type RunGraphNode } from "./run-graph";
import { useRecordTimelineQuery } from "./RecordTimeline";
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

/** An item's answer in a few words, "10 items · 1.2s": its server-projected output size and how long it took. */
function ItemSummary({ row }: { row: MapItem }) {
  const t = useWorkflowsT();
  const { i18n } = useAppRuntime();
  const size = row.output_size == null ? null : row.output_size.kind === "items"
    ? t("run.summaryItems", { count: row.output_size.count }) : t("run.summaryFields", { count: row.output_size.count });
  const took = stepDuration(row, i18n?.language);
  const text = [size, took].filter(Boolean).join(" · ");
  return text ? <span className="text-fg-muted">{text}</span> : null;
}

/** A value short enough to read in its row. */
function inlineValue(value: unknown): string | null {
  if (value == null || typeof value === "number" || typeof value === "boolean") return String(value ?? "");
  return typeof value === "string" && value.length <= 80 && !value.includes("\n") ? value : null;
}

/** One field of a step's input or output: short values inline, longer ones summarised with Show. */
export function ValueRows({ value }: { value: unknown }) {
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

const ALL_ITEMS = "";

type MapItem = {
  id: string; label: string; node_label: string; map_index: number; status: string; outcome_label: string; failure_reason: string;
  created_at: string; updated_at: string; output_size: { kind: string; count: number } | null;
};

/** A map's items as the run's progress read lists them. */
function useMapItems(runId: string, mapStepId: string | undefined): readonly MapItem[] {
  const record = useMemo(() => ({ model: RUN_MODEL, id: runId }), [runId]);
  const query = useRecordTimelineQuery(record, Boolean(mapStepId), 20, runId);
  return useMemo(() => {
    const run = query.data?.record_timeline?.records.flatMap((entry) => entry.runs).find((entry) => entry.id === runId);
    const steps = run?.graph_step_runs.find((step) => step.id === mapStepId)?.map_steps ?? [];
    return steps.map((step) => ({ id: step.id, label: step.label ?? "", node_label: step.node_label ?? "", map_index: step.map_index ?? 0, status: String(step.status),
      outcome_label: step.outcome_label ?? "", failure_reason: step.failure_reason ?? "",
      created_at: String(step.created_at), updated_at: String(step.updated_at), output_size: step.output_size ?? null }));
  }, [query.data, runId, mapStepId]);
}

/** A map's body step as its version published it: its settings read-only through the step's own FormSpec. */
function BodySettings({ body }: { body: NonNullable<RunGraphNode["body"]> }) {
  const t = useWorkflowsT();
  const { widgets } = useAppRuntime();
  const parsed = useMemo((): { fields: readonly FormSpecFieldDescriptor[]; error?: string } => {
    if (!body.config_schema) return { fields: [] };
    try { return { fields: deserializeFormSpec(parseFormSpec(body.config_schema), widgets) }; }
    catch (cause) { return { fields: [], error: errorMessage(cause, t("run.bodySettingsFailed")) }; }
  }, [body.config_schema, widgets, t]);
  const settings = useActionForm<Record<string, unknown>>({
    defaultValues: isRecord(body.config) ? body.config : {}, shownFieldNames: [],
    // A published body is read, never submitted.
    submit: () => ({ status: "invalid", issues: { fieldErrors: {}, formErrors: [] } }),
  });
  if (!parsed.fields.length && !parsed.error) return null;
  return <MetaSection title={t("run.bodySettings", { step: body.step_label })}>
    {parsed.error ? <ErrorBanner description={parsed.error} /> : null}
    {parsed.fields.length ? <ActionFormProvider {...settings.form}>
      <DescriptorFieldList fields={parsed.fields} readOnly />
    </ActionFormProvider> : null}
  </MetaSection>;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function useStepRunResult(id: string | undefined) {
  return useAuthoredQuery(StepRunResultDocument, { id: id ?? "" }, {
    dataProviderName: "console", models: [STEP_RUN_MODEL], records: id ? [{ model: STEP_RUN_MODEL, id }] : [],
    enabled: id != null,
  }).data?.steprun_by_pk;
}

type StepRunResult = ReturnType<typeof useStepRunResult>;

/** Result | Input | Output for one step run: what happened, its error and Retry, the fields it answered and the
 * input it got; the raw values in their own tabs, shown only when the step run holds them. */
function StepResultTabs({ label, status, line, failureReason, progress, result, resultId, children }: {
  label: string; status?: unknown; line?: string | null; failureReason?: string | null; progress?: ReactNode;
  /** The result already read; `undefined` with a `resultId` reads it here. */
  result: StepRunResult; resultId?: string; children?: ReactNode;
}) {
  const t = useWorkflowsT();
  const statuses = useEnumOptions(STEP_RUN_MODEL, "status");
  const retryActions = useStepRetryActions(true);
  const own = useStepRunResult(result === undefined ? resultId : undefined);
  const value = result ?? own;
  const failed = Boolean(failureReason);
  return <Tabs defaultValue="result">
    <Tabs.List aria-label={label}>
      <Tabs.Tab value="result">{t("run.result")}</Tabs.Tab>
      {value ? <Tabs.Tab value="input">{t("run.input")}</Tabs.Tab> : null}
      {value ? <Tabs.Tab value="output">{t("run.output")}</Tabs.Tab> : null}
    </Tabs.List>
    <Tabs.Panel value="result" className="grid gap-4 pt-3">
      <div className="flex flex-wrap items-center gap-2 text-13">
        <StatusBadge value={status ? String(status) : "unreached"} options={statuses}>{status ? undefined : t("run.graphPending")}</StatusBadge>
        {line ? <span className="text-fg-muted">{line}</span> : null}
      </div>
      {failureReason ? <Alert tone="danger">{failureReason}</Alert> : null}
      {progress ? <p className="text-13 text-fg-muted">{progress}</p> : null}
      {value ? <RecordActionBar record={value} actions={retryActions} /> : null}
      {children}
      {children == null && value && value.output != null && !failed ? <MetaSection title={t("run.output")}><ValueRows value={value.output} /></MetaSection> : null}
      {children == null && value && value.input != null ? <MetaSection title={t("run.inputGot")}><ValueRows value={value.input} /></MetaSection> : null}
    </Tabs.Panel>
    {value ? <Tabs.Panel value="input" className="pt-3"><JsonValueView value={value.input} /></Tabs.Panel> : null}
    {value ? <Tabs.Panel value="output" className="pt-3"><JsonValueView value={value.output} /></Tabs.Panel> : null}
  </Tabs>;
}

/** The step, then Result | Input | Output: what happened and where it went, its error and Retry, the
 * fields it answered and the input it got; the raw values in their own tabs; machinery collapsed last. */
function RunNodeInspector({ runId, node, graph, detail }: {
  runId: string; node: RunGraphNode; graph: RunGraphData; detail: GraphViewNode["detail"];
}) {
  const t = useWorkflowsT();
  const { i18n } = useAppRuntime();
  const statuses = useEnumOptions(STEP_RUN_MODEL, "status");
  const [technical, setTechnical] = useState(false);
  const [itemId, setItemId] = useState<string | null>(null);
  const row = node.step_run;
  const result = useStepRunResult(row?.id);
  // A map's items, from the run's progress read the Progress tab already holds.
  const items = useMapItems(runId, node.body_key ? row?.id : undefined);
  const item = items.find((entry) => entry.id === itemId) ?? null;
  // A skipped step ran nothing, so it has no duration either.
  const settled = row && !LIVE_STEP_STATUSES.has(optionToken(row.status)) && optionToken(row.status) !== "skipped";
  const took = row && settled ? stepDuration(row, i18n?.language) : undefined;
  const labels = new Map(graph.nodes.map((other) => [other.key, other.label]));
  const wentTo = graph.edges.filter((edge) => edge.source === node.key && edge.taken).map((edge) => labels.get(edge.target) ?? edge.target);
  const failed = Boolean(row?.failure_reason);
  // Progress adds a live step's page; a map lists its items instead, and a settled step's reason or outcome already shows.
  const progress = !node.body_key && detail && detail !== row?.failure_reason && detail !== row?.outcome_label ? detail : null;
  const line = [
    row?.outcome_label, took,
    wentTo.length ? t("run.wentTo", { steps: wentTo.join(", ") }) : settled && failed ? t("run.endedRun") : null,
  ].filter(Boolean).join(" · ");
  const itemLabel = (entry: MapItem) => entry.label || t("run.itemN", { number: entry.map_index + 1 });
  return <div className="grid gap-4 p-3">
    <header className="grid gap-1">
      <h3 className="text-13 font-semibold text-fg">{node.label}</h3>
      <Code tone="muted">{[node.key, row ? t("run.attempt", { number: row.attempt }) : null,
        row ? formatDateTime(row.updated_at) : null].filter(Boolean).join(" · ")}</Code>
    </header>
    {items.length ? <MapItemPicker items={items} value={item?.id ?? ALL_ITEMS} label={itemLabel}
      onChange={(value) => setItemId(value === ALL_ITEMS ? null : value)} /> : null}
    {item ? <h4 className="text-13 font-semibold text-fg">{item.node_label || itemLabel(item)}</h4> : null}
    {item && node.body ? <BodySettings body={node.body} /> : null}
    {item ? <StepResultTabs key={item.id} label={itemLabel(item)} status={item.status} line={item.outcome_label}
      failureReason={item.failure_reason} result={undefined} resultId={item.id} />
      : <StepResultTabs label={node.label} status={row?.status} line={line} failureReason={row?.failure_reason}
        progress={progress} result={result} resultId={row?.id}>
        {/* A map lists its items in place of its own answer. */}
        {node.body_key ? <>
        {items[0]?.node_label ? <p className="text-13 text-fg-muted">{t("run.mapRuns", { step: items[0].node_label, count: items.length })}</p> : null}
        {node.body ? <BodySettings body={node.body} /> : null}
        {items.length ? <MetaSection title={t("run.items")}>
          <MetaGrid rows={items.map((entry) => ({ id: entry.id, label: itemLabel(entry), value: <span className="flex flex-wrap items-center gap-2">
            <StatusBadge value={entry.status} options={statuses} />
            {entry.outcome_label ? <span className="text-fg-muted">{entry.outcome_label}</span> : null}
            <ItemSummary row={entry} />
            <Button size="sm" variant="link" onClick={() => setItemId(entry.id)}>{t("run.show")}</Button>
          </span> }))} />
        </MetaSection> : null}
        </> : null}
      </StepResultTabs>}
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
        {/* A map's items are listed above; a single step keeps its attempts here. */}
        {node.body_key ? null : <StepRuns runId={runId} nodeKeys={[node.key]} />}
      </div> : null}</Collapsible.Panel>
    </Collapsible.Root>
  </div>;
}

/** Pick one map item, or all of them, from a searchable list: a map can run hundreds of items. */
function MapItemPicker({ items, value, label, onChange }: {
  items: readonly MapItem[]; value: string; label: (item: MapItem) => string; onChange: (value: string) => void;
}) {
  const t = useWorkflowsT();
  const byId = useMemo(() => new Map(items.map((entry) => [entry.id, entry])), [items]);
  const values = useMemo(() => [ALL_ITEMS, ...items.map((entry) => entry.id)], [items]);
  const title = (id: string) => {
    const entry = byId.get(id);
    return entry ? label(entry) : t("run.allItems", { count: items.length });
  };
  return <Combobox.Root items={values} value={value} onValueChange={(next) => onChange(String(next ?? ALL_ITEMS))}
    filter={(id, query) => !query.trim() || title(String(id)).toLowerCase().includes(query.trim().toLowerCase())}>
    <Combobox.Trigger aria-label={t("run.mapItem")}>
      <Combobox.Value>{(current) => title(String(current ?? ALL_ITEMS))}</Combobox.Value>
      <Combobox.Icon />
    </Combobox.Trigger>
    <Combobox.Popup size="sm">
      <Combobox.Search />
      <Combobox.List>
        {(id: string) => <Combobox.Item key={id || ":all"} value={id} size="sm">
          <Combobox.ItemText>{title(id)}</Combobox.ItemText>
          <Combobox.ItemIndicator />
        </Combobox.Item>}
      </Combobox.List>
      <Combobox.Empty />
    </Combobox.Popup>
  </Combobox.Root>;
}
