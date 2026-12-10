import * as React from "react";
import * as v from "valibot";
import { holdsPermission } from "@angee/metadata";
import { publicGraphQLErrorsFromUnknown, useAuthoredQuery, stableSerialize } from "@angee/refine";
import type { DocumentType } from "@angee/gql/console";
import {
  ActionFormDialog, ActionFormProvider, ActionMenu, Glyph, Input, actionOutcomeSubmitResult, formSubmitOutcome, parseFormSpec, useActionResultRun, useIdempotencyKeys, ActionTrigger, Alert, Button, Chip, Code, Collapsible, Command, CommandEmpty, CommandGroup, CommandInput, CommandItem, CommandList, CommandSearch, DescriptorFieldList, Dialog, ErrorBanner, FieldValue, GraphEditor,
  JsonValueSchema, JsonValueView, LoadingPanel, MetaGrid, MetaSection, PaneToolbar, RecordIssues, SchemaFieldRemovalProvider, SectionEyebrow, Select, applyFormErrors, createKeyedEntry,
  placeGraphNodeBeside,
  deserializeFormSpec, errorMessage, formSubmitError, savedFormSubmitResult, useActionForm, useAppRuntime, useConfirm, useWatch, useFormState, useChatter, useChatterContent, useFormHistory,
  pathnameChanges, useRuntimeViewAs, useUnsavedChangesNavigationGuard,
  useResolvedWidget, type FormSpecFieldDescriptor, type GraphEditorControls, type GraphEditorLayout, type GraphEditorLink, type GraphEditorSelection, type GraphViewPosition,
  type ActionDescriptor, type ActionFormContext, type UseActionFormResult, type ValidationErrors,
  useAuthoredResourceMutation,
} from "@angee/ui";
import { jsonSchemaActionArgs } from "@angee/ui/views/json-schema";

import { RUN_MODEL, RUN_MODELS, PublishWorkflowDocument, SaveWorkflowDraftDocument, WorkflowStepOutcomesDocument, WorkflowStudioDocument } from "./documents.console";
import { useWorkflowsT } from "./i18n";
import { useStartWorkflow } from "./run-workflow-actions";
import { EMPTY_ISSUES, OutcomesProjection, captureStudioIssues, diagnosticErrors, dropStudioIssue, projectStudioIssues, studioSnapshot, studioValues,
  studioAncestors, studioBinding, studioBindField, studioBodyFor, studioBodyNode, studioOwnerNode, studioCanLink, studioFixField, studioInputMode, studioInputNames, studioInputRows, studioOutputPaths, type StudioInputRow, type StudioBindingSource, type StudioInputSource, studioFieldReaders, studioInputSources, studioPointNames, studioPredecessors, studioProblems, studioPublication, studioTargets,
  studioDeclarations, studioNodeExtras, studioRebase,
  type IssueOrigin, type StudioProblem, type StudioContribution, type StudioIssues, type StudioPublication, type StudioValues, type StudioNode, type StudioBody, studioBody } from "./studio-state";

const MODEL = "workflows.Workflow";
const INSPECTOR_TAB = "workflow-inspector";
type StudioRead = DocumentType<typeof WorkflowStudioDocument>;
type Choice = StudioRead["workflow_step_choices"][number];
type Acknowledgement = DocumentType<typeof SaveWorkflowDraftDocument>["save_workflow_draft"];
type Form = UseActionFormResult<StudioValues>["form"];
type Offered = ReadonlyMap<string, Record<string, string>>;
/** Where a new step goes: after a node's port, replacing one target or inserted on a route. */
type AddIntent = { from?: string; port?: string; replace?: string; link?: GraphEditorLink; position?: GraphViewPosition };
/** Route one port: drop `previous`, add `to`. */
type Route = (from: string, port: string, previous?: string, to?: string) => void;
/** GraphEditor's default node box, used to place a step added from the inspector beside its source. */
const NODE_SIZE = { width: 188, height: 100 };
const EMPTY_SELECTION: GraphEditorSelection = { nodes: [], link: null };
const ConfigDefaults = v.object({ config: v.optional(v.record(v.string(), v.unknown()), {}) });
const emptyConfigSchema = { type: "object", properties: {} };
const configurationsFor = (values: StudioValues, publication: StudioPublication) => [
  ...values.entries.flatMap((entry) => [
    { node: entry.clientId, step: entry.value.step, config: v.parse(JsonValueSchema, entry.value.config) },
    // A map's body is projected on its own, so its inspector lists the body's configured input contract.
    ...(entry.value.body ? [{ node: studioBodyNode(entry.clientId), step: entry.value.body.step,
      config: v.parse(JsonValueSchema, entry.value.body.config ?? {}) }] : []),
  ]),
  ...publication.contributions.map((entry) => ({
    node: entry.key, step: entry.value.step, config: v.parse(JsonValueSchema, entry.value.config),
  })),
];

/** Monitor readers inspect drafts; native permissions determine editing. */
export function WorkflowStudio({ recordId, active = true }: { recordId: string; active?: boolean }): React.ReactElement {
  const t = useWorkflowsT();
  const read = useAuthoredQuery(WorkflowStudioDocument, { id: recordId, target: recordId }, { models: [MODEL], enabled: active });
  if (!read.data) return read.error
    ? <ErrorBanner description={errorMessage(read.error, t("studio.loadFailed"))}
        actions={<Button onClick={() => void read.refetch()}>{t("studio.reload")}</Button>} />
    : <LoadingPanel loadingLabel={t("studio.loading")} />;
  const record = read.data.workflow_by_pk;
  if (record?.draft == null || record.draft_revision == null) return <ErrorBanner description={t("studio.unavailable")} />;
  return <StudioSession key={recordId} recordId={recordId} initial={read.data}
    initialValues={studioValues(record.draft, record.layout)} initialRevision={record.draft_revision}
    initialPublication={studioPublication(record.published?.document)}
    writable={holdsPermission(record, "write")} publishable={holdsPermission(record, "publish")}
    active={active} loadLatest={async () => {
      const latest = await read.refetch();
      if (latest.error) throw latest.error;
      if (!latest.data) throw new Error(t("studio.loadFailed"));
      return latest.data;
    }} />;
}

function StudioSession({ recordId, initial, initialValues, initialRevision, initialPublication, writable, publishable, loadLatest, active }: {
  recordId: string; initial: StudioRead; initialValues: StudioValues; initialRevision: number;
  initialPublication: StudioPublication; writable: boolean; publishable: boolean;
  loadLatest: () => Promise<StudioRead>; active: boolean;
}): React.ReactElement {
  const t = useWorkflowsT();
  const preview = useRuntimeViewAs();
  const confirm = useConfirm();
  const chatter = useChatter();
  const { widgets } = useAppRuntime();
  const configForm = React.useMemo(() => {
    const cache = new Map<string, { fields: readonly FormSpecFieldDescriptor[]; error?: string }>();
    return (step: string) => {
      let result = cache.get(step);
      if (!result) {
        try { result = { fields: deserializeFormSpec(initial.workflow_step_choices.find((choice) => choice.key === step)?.config_schema ?? emptyConfigSchema, widgets) }; }
        catch (cause) { result = { fields: [], error: errorMessage(cause, t("studio.configFailed")) }; }
        cache.set(step, result);
      }
      return result;
    };
  }, [initial.workflow_step_choices, widgets, t]);
  const configFields = React.useCallback((step: string) => configForm(step).fields, [configForm]);
  const displayLayout = React.useRef<GraphEditorLayout | null>(null);
  const layoutResolved = React.useCallback((layout: GraphEditorLayout) => { displayLayout.current = layout; }, []);
  const [selection, setSelection] = React.useState(EMPTY_SELECTION);
  const [intent, setIntent] = React.useState<AddIntent | null>(null);
  const [version, setVersion] = React.useState(initial.workflow_by_pk?.published?.number);
  // Run starts the published version on no record; the server refuses what it cannot start.
  const studioRun = useStudioRun(recordId, initial.workflow_by_pk?.published?.input_schema);
  const [published, setPublished] = React.useState(initialPublication);
  const [dependents, setDependents] = React.useState<readonly string[]>([]);
  const [loadingLatest, setLoadingLatest] = React.useState(false);
  const revision = React.useRef(initialRevision);
  // The draft this session last loaded or saved: what "Overwrite with mine" rebases from.
  const base = React.useRef(initialValues);
  const [declarationsOpen, setDeclarationsOpen] = React.useState(false);
  const [conflict, setConflict] = React.useState<{ message: string; revision: number | null } | null>(null);
  const [issues, setIssues] = React.useState<StudioIssues>(EMPTY_ISSUES);
  const [configurations, setConfigurations] = React.useState(() => configurationsFor(initialValues, initialPublication));
  const savedKeys = React.useRef(new Map(initialValues.entries.map((entry) => [entry.key, entry.clientId])));
  const usedKeys = React.useRef(new Set(initialValues.entries.map((entry) => entry.key)));
  const usedIds = React.useRef(new Set(initialValues.entries.map((entry) => entry.clientId)));
  const outcomes = useAuthoredQuery(WorkflowStepOutcomesDocument, { id: recordId, configurations }, {
    models: [MODEL], enabled: active, keepPreviousData: true,
  });
  const offered: Offered = React.useMemo(() => new Map((outcomes.data?.workflow_step_outcomes ?? [])
    .map((entry) => [entry.node, v.parse(OutcomesProjection, entry.outcomes)])), [outcomes.data]);
  // Each node's configured input and output schemas: the fields its bindings may name and offer.
  const schemas: NodeSchemas = React.useMemo(() => new Map((outcomes.data?.workflow_step_outcomes ?? [])
    .map((entry) => [entry.node, { input: entry.input_schema, output: entry.output_schema }])), [outcomes.data]);
  // Both refresh the workflow's own record views too, so its published version shows the new number.
  const [save] = useAuthoredResourceMutation(SaveWorkflowDraftDocument, { invalidateModels: [MODEL] });
  const [publish, publishing] = useAuthoredResourceMutation(PublishWorkflowDocument, { invalidateModels: [MODEL, "workflows.WorkflowVersion"] });
  const capture = (errors: ValidationErrors, keys: ReadonlyMap<string, string>, origin: IssueOrigin) => setIssues(captureStudioIssues(errors, keys, origin));
  function refusal(cause: unknown, keys: ReadonlyMap<string, string>, fallback: string, origin: IssueOrigin) {
    const result = formSubmitError(cause, fallback);
    if (result.status === "conflict") {
      const current = publicGraphQLErrorsFromUnknown(cause).find((error) => error.extensions.code === "STALE_REVISION")?.extensions.current_revision;
      setConflict({ message: result.message, revision: typeof current === "number" ? current : null });
    } else capture(result.issues, keys, origin);
    return result;
  }
  const action = useActionForm<StudioValues, Acknowledgement>({
    defaultValues: initialValues,
    shownFieldNames: [], genericErrorMessage: t("studio.saveFailed"),
    submit: async (values, options) => {
      setIssues(EMPTY_ISSUES);
      const snapshot = studioSnapshot({ ...values, layout: displayLayout.current ?? values.layout });
      if (snapshot.status !== "ok") {
        if (snapshot.status === "invalid") capture(snapshot.issues, new Map(values.entries.map((entry) => [entry.clientId, entry.clientId])), "local");
        return snapshot.status === "invalid" ? { ...snapshot, issues: { fieldErrors: {}, formErrors: [] } } : snapshot;
      }
      try {
        const response = await save({ id: recordId, draft: snapshot.data.draft, layout: snapshot.data.layout,
          nodeKeys: snapshot.data.nodeKeys, revision: revision.current }, options);
        const acknowledgement = response?.save_workflow_draft;
        if (acknowledgement && !acknowledgement.ok) {
          // A blocked save saved nothing: its issues show where the refusal used to put them.
          capture(diagnosticErrors(acknowledgement.diagnostics), snapshot.data.clientIdByKey, "save");
          return { status: "invalid", issues: { fieldErrors: {}, formErrors: [] } };
        }
        savedKeys.current = new Map(snapshot.data.clientIdByKey);
        const result = savedFormSubmitResult(acknowledgement, t("studio.saveFailed"));
        if (result.status === "invalid") capture(result.issues, snapshot.data.clientIdByKey, "save");
        return result.status === "invalid" ? { ...result, issues: { fieldErrors: {}, formErrors: [] } } : result;
      } catch (cause) {
        const result = refusal(cause, snapshot.data.clientIdByKey, t("studio.saveFailed"), "save");
        // Stable issues are applied below at current paths, once, by applyFormErrors.
        return result.status === "invalid" ? { ...result, issues: { fieldErrors: {}, formErrors: [] } } : result;
      }
    },
    onSuccess: (values, acknowledgement) => {
      revision.current = acknowledgement.revision;
      setConflict(null);
      base.current = { ...values, layout: displayLayout.current ?? values.layout };
      action.form.reset({ ...values, layout: displayLayout.current ?? values.layout });
      history.reset();
      capture(diagnosticErrors(acknowledgement.diagnostics), savedKeys.current, "saved");
    },
  });
  const form = action.form;
  const readOnly = !writable || Boolean(preview.viewAs || preview.pending);
  const disabled = readOnly || !active || action.submitting || publishing.fetching || loadingLatest;
  const isDirtyNow = React.useCallback(() => form.formState.isDirty, [form]);
  useUnsavedChangesNavigationGuard({ isDirty: form.formState.isDirty, isDirtyNow, readOnly, leaves: pathnameChanges });
  const history = useFormHistory(form, { readOnly: disabled });
  const topology = useWatch({ control: form.control, compute: (values: StudioValues) => JSON.stringify(values.entries.map(({ clientId, key, value }) => ({
    clientId, key, step: value.step, label: value.label, next: value.next, bodyStep: studioBody(value)?.step,
  }))) });
  const entryIds = useWatch({ control: form.control, compute: (values: StudioValues) => values.entries.map((entry) => entry.clientId) });
  const pointNames = useWatch({ control: form.control, compute: (values: StudioValues) => studioPointNames(values) });
  const projectedPaths = React.useRef<string[]>([]);
  const applyIssues = React.useCallback(() => {
    if (projectedPaths.current.length) form.clearErrors(projectedPaths.current as Parameters<typeof form.clearErrors>[0]);
    const entries = form.getValues().entries;
    const projected = projectStudioIssues(issues, entries, configFields);
    projectedPaths.current = Object.keys(projected.fieldErrors);
    applyFormErrors(form, { status: "invalid", issues: { fieldErrors: projected.fieldErrors, formErrors: [] } });
  }, [issues, configFields, form]);
  React.useEffect(() => { applyIssues(); }, [applyIssues, entryIds]);
  React.useEffect(() => {
    const subscription = form.watch((_values, { name, type }) => {
      if (type !== "change" || !name) return;
      const match = /^entries\.(\d+)\.(key|value\.(.+))$/.exec(name);
      if (!match) return;
      const entry = form.getValues().entries[Number(match[1])];
      if (entry) setIssues((current) => dropStudioIssue(current, entry.clientId, match[2] === "key" ? "[key]" : match[3]!));
    });
    return () => subscription.unsubscribe();
  }, [form]);
  const commitConfigurations = React.useCallback((nextPublication = published) => {
    const values = form.getValues();
    for (const entry of values.entries) usedKeys.current.add(entry.key);
    const next = configurationsFor(values, nextPublication);
    setConfigurations((current) => stableSerialize(current) === stableSerialize(next) ? current : next);
  }, [form, published]);
  const index = entryIds.indexOf(selection.nodes[0] ?? "");
  const contribution = published.contributions.find((entry) => entry.key === selection.nodes[0]);
  const select = React.useCallback((next: GraphEditorSelection) => {
    setSelection(next);
    if (next.nodes.length) { chatter.setCollapsed(false); chatter.setActiveTab(INSPECTOR_TAB); }
  }, [chatter.setCollapsed, chatter.setActiveTab]);
  const update = React.useCallback((change: (values: StudioValues) => void) => {
    history.perform(() => {
      const values = structuredClone(form.getValues());
      for (const entry of values.entries) usedKeys.current.add(entry.key);
      change(values);
      form.setValue("entries", values.entries, { shouldDirty: true });
      form.setValue("layout", values.layout, { shouldDirty: true });
      form.setValue("document", values.document, { shouldDirty: true });
    });
    commitConfigurations();
  }, [form, history.perform, commitConfigurations]);
  const add = React.useCallback((choice: Choice) => {
    const origin = intent;
    update((values) => {
      let key = choice.key;
      for (let number = 2; usedKeys.current.has(key); number++) key = `${choice.key}_${number}`;
      usedKeys.current.add(key);
      const value = { step: choice.key, label: choice.label, config: v.parse(ConfigDefaults, choice.defaults).config, next: {} };
      let entry = createKeyedEntry<StudioNode>(value, key);
      while (usedIds.current.has(entry.clientId)) entry = createKeyedEntry<StudioNode>(value, key);
      usedIds.current.add(entry.clientId);
      values.entries.push(entry);
      values.layout = { ...values.layout, [entry.clientId]: origin?.position ?? { x: values.entries.length * 220, y: 80 } };
      if (origin?.from && origin.port) {
        const parent = values.entries.find((node) => node.clientId === origin.from);
        if (parent) {
          const list = studioTargets(parent.value.next[origin.port]);
          parent.value.next[origin.port] = [...list.filter((id) => id !== (origin.link?.to ?? origin.replace)), entry.clientId];
        }
        if (origin.link) {
          const port = Object.keys(v.parse(OutcomesProjection, choice.outcomes)).find((name) => name !== "error");
          if (port) entry.value.next[port] = [origin.link.to];
        }
      }
      select({ nodes: [entry.clientId], link: null });
    });
    setIntent(null);
  }, [intent, update, select]);
  const route: Route = React.useCallback((from, port, previous, to) => update((values) => {
    const source = values.entries.find((entry) => entry.clientId === from);
    if (!source) return;
    const next = studioTargets(source.value.next[port]).filter((id) => id !== previous && id !== to);
    if (to) next.push(to);
    if (next.length) source.value.next[port] = next;
    else delete source.value.next[port];
  }), [update]);
  // An input binding is one structural edit, undone as one.
  const bind: Bind = React.useCallback((node, body, change) => update((values) => {
    const target = values.entries.find((entry) => entry.clientId === node)?.value;
    const declared = target && body ? studioBody(target) : target;
    if (declared) change(declared);
  }), [update]);
  const beside = React.useCallback((from: string): GraphViewPosition | undefined => {
    const layout = displayLayout.current ?? {};
    const anchor = layout[from];
    if (!anchor) return undefined;
    const occupied = Object.values(layout).map((position) => ({ ...position, ...NODE_SIZE }));
    return placeGraphNodeBeside({ ...anchor, ...NODE_SIZE }, NODE_SIZE, occupied, "right", { rankdir: "LR" });
  }, []);
  const usedSteps = React.useMemo(() => new Set((JSON.parse(topology) as { step: string }[]).map((entry) => entry.step)), [topology]);
  // Where a step added now lands: after the node and outcome the intent came from.
  const where = React.useMemo(() => {
    if (!intent?.from || !intent.port) return undefined;
    const node = form.getValues().entries.find((entry) => entry.clientId === intent.from);
    if (!node) return undefined;
    const step = initial.workflow_step_choices.find((choice) => choice.key === node.value.step)?.label ?? node.value.step;
    return `${node.value.label || step} › ${offered.get(node.clientId)?.[intent.port] ?? intent.port}`;
  }, [intent, form, offered, initial.workflow_step_choices]);
  const commit = React.useCallback((group: string) => { history.commit(group); commitConfigurations(); }, [history.commit, commitConfigurations]);
  const problems = React.useMemo(() => studioProblems(issues, (outcomes.data?.workflow_step_outcomes ?? [])
    .flatMap((node) => node.issues.map((issue) => ({ node: studioOwnerNode(node.node), message: issue.message })))), [issues, outcomes.data]);
  const inspector = React.useMemo(() => ({ tabs: [{ id: INSPECTOR_TAB, label: t("studio.inspector"), icon: "settings",
    children: <StudioInspector index={index} nodeId={selection.nodes[0]} form={form} configForm={configForm} choices={initial.workflow_step_choices}
      offered={offered} route={route} bind={bind} addStep={(next) => setIntent({ ...next, position: next.from ? beside(next.from) : undefined })}
      contribution={contribution} disabled={disabled} start={history.start} commit={commit} issues={issues} schemas={schemas} />,
  }] }), [form, index, selection.nodes, contribution, configForm, initial.workflow_step_choices, offered, route, bind, beside, disabled, history.start, commit, issues, schemas, t]);
  useChatterContent(active ? inspector : null);

  async function discard(): Promise<void> {
    // Discarding is destructive: the shared confirm ceremony names what is lost.
    if (!await confirm({ title: t("studio.discard"), body: t("studio.discardBody"), confirm: t("studio.discard"), danger: true })) return;
    setLoadingLatest(true);
    try {
      const latest = await loadLatest();
      const record = latest.workflow_by_pk;
      if (record?.draft == null || record.draft_revision == null) throw new Error(t("studio.unavailable"));
      const values = studioValues(record.draft, record.layout);
      base.current = values;
      form.reset(values);
      for (const entry of values.entries) { usedKeys.current.add(entry.key); usedIds.current.add(entry.clientId); }
      revision.current = record.draft_revision; setConflict(null); setIssues(EMPTY_ISSUES);
      savedKeys.current = new Map(values.entries.map((entry) => [entry.key, entry.clientId]));
      const nextPublication = studioPublication(record.published?.document);
      setPublished(nextPublication); setVersion(record.published?.number); history.reset(); commitConfigurations(nextPublication);
    } catch (cause) { form.setError("root.server", { type: "server", message: errorMessage(cause, t("studio.loadFailed")) }); }
    finally { setLoadingLatest(false); }
  }
  /** Rebase my node and layout edits onto the latest draft, naming any other writer's change this replaces. */
  async function overwrite(): Promise<void> {
    setLoadingLatest(true);
    let ready = false;
    try {
      const latest = await loadLatest();
      const record = latest.workflow_by_pk;
      if (record?.draft == null || record.draft_revision == null) throw new Error(t("studio.unavailable"));
      const theirs = studioValues(record.draft, record.layout);
      const mine = form.getValues();
      const rebased = studioRebase(base.current, { ...mine, layout: displayLayout.current ?? mine.layout }, theirs);
      if (rebased.replaced.length && !await confirm({ title: t("studio.overwriteTitle"),
        body: t("studio.overwriteReplaces", { names: rebased.replaced.join(", ") }), confirm: t("studio.overwrite"), danger: true })) return;
      for (const entry of rebased.values.entries) { usedKeys.current.add(entry.key); usedIds.current.add(entry.clientId); }
      form.setValue("entries", rebased.values.entries, { shouldDirty: true });
      form.setValue("layout", rebased.values.layout, { shouldDirty: true });
      form.setValue("document", rebased.values.document, { shouldDirty: true });
      displayLayout.current = rebased.values.layout;
      base.current = theirs;
      revision.current = record.draft_revision;
      commitConfigurations();
      ready = true;
    } catch (cause) { form.setError("root.server", { type: "server", message: errorMessage(cause, t("studio.loadFailed")) }); }
    finally { setLoadingLatest(false); }
    if (ready) void action.run();
  }
  async function publishSaved(): Promise<void> {
    if (disabled || !publishable || form.formState.isDirty || conflict) return;
    setIssues(EMPTY_ISSUES); form.clearErrors("root.server");
    try {
      const response = await publish({ id: recordId, revision: revision.current });
      if (!response) throw new Error(t("studio.publishFailed"));
      const nextPublication = studioPublication(response.publish_workflow.document);
      setPublished(nextPublication); commitConfigurations(nextPublication);
      setVersion(response.publish_workflow.number); setDependents(response.publish_workflow.dependents);
    } catch (cause) { refusal(cause, savedKeys.current, t("studio.publishFailed"), "publish"); }
  }
  const issueMessage = issues.origin === "saved" ? t("studio.savedWithIssues") : issues.origin === "publish"
    ? t("studio.publishRefused") : issues.origin === "local" ? t("studio.duplicateKeys")
    : issues.origin === "save" ? t("studio.saveRefused") : t("studio.problemsFound");
  return <ActionFormProvider {...form}>
    <div className="flex min-h-0 flex-1 flex-col gap-3">
      {!conflict || !action.saveConflict ? <ErrorBanner {...action.banner} messages={action.formErrors} /> : null}
      {problems.length ? <StudioProblems problems={problems} message={issueMessage} form={form}
        select={(node) => select({ nodes: [node], link: null })} openDeclarations={() => setDeclarationsOpen(true)} /> : null}
      {conflict ? <Alert tone="warning" title={conflict.message} actions={<>
        <Button type="button" size="sm" disabled={disabled} onClick={() => void overwrite()}>{t("studio.overwrite")}</Button>
        <Button type="button" size="sm" variant="danger" disabled={disabled} onClick={() => void discard()}>{t("studio.discard")}</Button>
      </>} /> : null}
      {dependents.length ? <Alert tone="info">{t("studio.dependents", { names: dependents.join(", ") })}</Alert> : null}
      <StudioDeclarations form={form} issues={issues} open={declarationsOpen} onOpenChange={setDeclarationsOpen} />
      <StudioGraph form={form} choices={initial.workflow_step_choices} ready={Boolean(outcomes.data)} outcomesError={outcomes.error} offered={offered}
        problemIds={problems.flatMap((problem) => problem.node === undefined ? [] : [problem.node])}
        topology={topology} publication={published} selection={selection}
        select={select} disabled={disabled} update={update} route={route} add={setIntent} layoutResolved={layoutResolved}
        toolbar={(controls) => <PaneToolbar
          // The studio's one band: the draft's state as scope, the editing verbs (the editor's own included) as the pane's actions.
          scope={<>
            <Chip tone={version == null ? "muted" : "neutral"}>{version == null ? t("studio.unpublished") : t("studio.version", { number: version })}</Chip>
            {pointNames.length ? <Chip tone="muted">{t("studio.extensionPoints", { names: pointNames.join(", ") })}</Chip> : null}
          </>}
          actions={[
            { icon: "undo-2", label: t("studio.undo"), disabled: disabled || !history.canUndo, onClick: () => { history.undo(); applyIssues(); commitConfigurations(); } },
            { icon: "redo-2", label: t("studio.redo"), disabled: disabled || !history.canRedo, onClick: () => { history.redo(); applyIssues(); commitConfigurations(); } },
            { icon: "layout-grid", label: t("studio.autoLayout"), disabled: !controls.canAutoLayout, onClick: controls.autoLayout },
            { icon: "trash", label: t("studio.deleteSelection"), disabled: !controls.canDelete, onClick: controls.deleteSelection },
            { icon: "plus", label: t("studio.addStep"), text: true, tone: "primary", disabled, onClick: () => setIntent({}) },
            { icon: "check", label: t("studio.save"), text: true, disabled: disabled || !form.formState.isDirty, onClick: () => void action.run() },
            { icon: "arrow-up-right", label: t("studio.publish"), text: true, disabled: disabled || !publishable || form.formState.isDirty || conflict !== null, onClick: () => void publishSaved() },
            { icon: "play", label: t("studio.run"), text: true, disabled: studioRun.pending, onClick: studioRun.start },
          ]}
        />} />
    </div>
    {studioRun.dialog}
    <Dialog.Root open={intent !== null} onOpenChange={(open) => { if (!open) setIntent(null); }}>
      <Dialog.Portal><Dialog.Backdrop /><Dialog.Content>
        <Dialog.Header><Dialog.Title>{t("studio.addAStep")}</Dialog.Title></Dialog.Header>
        <Dialog.Body className="h-[32rem] p-0">
          <StepPalette choices={initial.workflow_step_choices} used={usedSteps} where={where} disabled={disabled} add={add} />
        </Dialog.Body>
        <Dialog.Footer><Dialog.Close>{t("studio.close")}</Dialog.Close></Dialog.Footer>
      </Dialog.Content></Dialog.Portal>
    </Dialog.Root>
  </ActionFormProvider>;
}

/**
 * Step types grouped by their category, each group under its heading in the one listbox; groups with steps
 * in use come first and their steps in use lead. A search matches each step's key, label, category and
 * summary, as the server's `search` does.
 */
function StepPalette({ choices, used, where, disabled, add }: {
  choices: readonly Choice[]; used: ReadonlySet<string>; where?: string; disabled: boolean; add: (choice: Choice) => void;
}): React.ReactElement {
  const t = useWorkflowsT();
  const offered = React.useMemo(() => choices.filter((choice) => !choice.internal), [choices]);
  const groups = React.useMemo(() => {
    const grouped = new Map<string, Choice[]>();
    for (const choice of offered) {
      // The server names each category for readers (the addon's verbose name).
      const heading = choice.category || t("studio.otherSteps");
      grouped.set(heading, [...grouped.get(heading) ?? [], choice]);
    }
    const inUse = (members: readonly Choice[]) => members.some((choice) => used.has(choice.key));
    return [...grouped].map(([heading, members]) => [heading,
      // Steps in use lead their group.
      [...members].sort((a, b) => Number(used.has(b.key)) - Number(used.has(a.key)))] as const)
      .sort(([a, left], [b, right]) => Number(inUse(right)) - Number(inUse(left)) || a.localeCompare(b));
  }, [offered, used, t]);
  return <section aria-label={t("studio.palette")} className="flex h-full min-h-0 flex-col bg-sheet">
    {where ? <p className="px-3 py-2 text-13 text-fg-muted">{t("studio.addsAfter", { where })}</p> : null}
    <Command label={t("studio.palette")} className="min-h-0 flex-1">
      <CommandSearch>
        <CommandInput placeholder={t("studio.searchStepsCount", { count: offered.length })} />
      </CommandSearch>
      {/* The list takes the pane's height; the pane scrolls it once. */}
      <CommandList className="max-h-none flex-1">
        <CommandEmpty>{t("studio.noStepsFound")}</CommandEmpty>
        {groups.map(([heading, members]) => <CommandGroup key={heading} heading={heading}>
          {members.map((choice) => <CommandItem key={choice.key} value={choice.key}
            keywords={[choice.label, choice.category, choice.summary]} disabled={disabled} onSelect={() => add(choice)}>
            {/* One line per step, as in every shared list; search still matches the summary. */}
            {choice.label}
            {used.has(choice.key) ? <Chip tone="muted">{t("studio.inUse")}</Chip> : null}
          </CommandItem>)}
        </CommandGroup>)}
      </CommandList>
    </Command>
  </section>;
}

type ConfigForm = (step: string) => { fields: readonly FormSpecFieldDescriptor[]; error?: string };
type InspectorActions = { route: Route; addStep: (intent: AddIntent) => void; bind: Bind };
/** Edit one node's declaration, or its map body's, as one undoable change. */
type Bind = (node: string, body: boolean, change: (declared: StudioBody) => void) => void;
function StudioInspector({ index, nodeId, contribution, form, configForm, choices, offered, route, addStep, bind, disabled, start, commit, issues, schemas }: {
  index: number; nodeId?: string; contribution?: StudioContribution; form: Form; configForm: ConfigForm; disabled: boolean; issues: StudioIssues; schemas: NodeSchemas;
  choices: readonly Choice[]; offered: Offered;
  start: (group: string) => void; commit: (group: string) => void;
} & InspectorActions): React.ReactElement {
  const state = useFormState({ control: form.control });
  const t = useWorkflowsT();
  return <ActionFormProvider {...form} formState={state}>
    {/* The tab names the panel; the selected step's own header leads it. */}
    <div className="min-h-0">
      {contribution ? <div className="px-5 py-4"><MetaGrid rows={[
        [t("studio.label"), contribution.value.label || contribution.value.step],
        [t("studio.key"), contribution.key],
        [t("studio.addon"), contribution.sourceAddon],
        [t("studio.point"), contribution.point],
      ]} /></div> : index < 0 ? null : <NodeInspector key={nodeId} index={index} form={form} configForm={configForm} choices={choices} offered={offered}
        route={route} addStep={addStep} bind={bind} disabled={disabled} start={start} commit={commit} issues={issues} schemas={schemas} />}
      {!contribution && index < 0 ? <p className="px-5 py-6 text-center text-13 text-fg-muted">{t("studio.selectNode")}</p> : null}
    </div>
  </ActionFormProvider>;
}

/** The config field a step edits its output schema with, when its output comes from its config. */
const OUTPUT_SCHEMA_WIDGET = "jsonSchemaFields";
const NO_ROUTE = ":none";
const ADD_STEP = ":add";

/** One step, read the same way for every type: what it is, how it is set, what it receives and gives, where it leads. */
function NodeInspector({ index, form, configForm, choices, offered, route, addStep, bind, disabled, start, commit, issues, schemas }: {
  index: number; form: Form; configForm: ConfigForm; choices: readonly Choice[]; offered: Offered; issues: StudioIssues; schemas: NodeSchemas;
  disabled: boolean;
  start: (group: string) => void; commit: (group: string) => void;
} & InspectorActions): React.ReactElement {
  const t = useWorkflowsT();
  const entries = useWatch({ control: form.control, compute: (values: StudioValues) => values.entries });
  const entry = entries[index];
  const prefix = `entries.${index}`;
  const [adding, setAdding] = React.useState<string | null>(null);
  const stepLabel = (step: string) => choices.find((choice) => choice.key === step)?.label ?? step;
  if (!entry) return <></>;
  // An input binding or a named input is one edit: absent input restores the default.
  const setInput = (at: string) => (input: unknown) => bind(entry.clientId, at.endsWith(".body"), (declared) => {
    if (input === undefined) delete declared.input;
    else declared.input = input;
  });
  const setNames = (at: string) => (names: readonly string[]) => bind(entry.clientId, at.endsWith(".body"), (declared) => {
    const removed = studioInputNames(declared.config).filter((name) => !names.includes(name));
    declared.config = { ...(declared.config ?? {}), inputs: [...names] };
    // A removed name's binding goes with it.
    if (studioInputMode(declared.input) === "fields") {
      const fields = { ...(declared.input as Record<string, unknown>) };
      for (const name of removed) delete fields[name];
      declared.input = fields;
    }
  });
  const choice = choices.find((candidate) => candidate.key === entry.value.step);
  const body = studioBody(entry.value);
  const extras = studioNodeExtras(entry.value);
  const extraMessages = extras.flatMap(([key]) => [...issueMessages(issues, entry.clientId, key)]);
  const links = entries.flatMap((node) => Object.values(node.value.next).flatMap((targets) =>
    studioTargets(targets).map((to) => ({ from: node.clientId, to: entries.find((other) => other.key === to)?.clientId ?? to }))));
  const title = (node: StudioValues["entries"][number]) => `${node.value.label || stepLabel(node.value.step)} (${node.key})`;
  const nextRows = Object.entries(offered.get(entry.clientId) ?? {}).flatMap(([outcome, label]) => {
    const targets = studioTargets(entry.value.next[outcome]);
    // One outcome may lead to several steps that then run side by side; "Also go to" opens one more row.
    const rows: (string | undefined)[] = targets.length ? [...targets] : [undefined];
    if (adding === outcome && targets.length) rows.push(undefined);
    return rows.map((target) => ({ id: `${outcome}:${target ?? ""}`, label,
      value: <span className="flex min-w-0 items-center gap-1">
        <Select className="min-w-0 flex-1" size="sm" disabled={disabled} aria-label={t("studio.routeTarget", { outcome: label })}
          value={target ?? NO_ROUTE} options={[
            ...entries.filter((node) => node.clientId !== entry.clientId).map((node) => ({ value: node.clientId, label: title(node),
              disabled: node.clientId !== target && !studioCanLink(links, entry.clientId, node.clientId) })),
            { value: ADD_STEP, label: t("studio.addNewStep") },
            { value: NO_ROUTE, label: outcome === "error" ? t("studio.endsRun") : t("studio.noRoute") },
          ]}
          onValueChange={(value) => {
            if (target === undefined) setAdding(null);
            if (value === ADD_STEP) addStep({ from: entry.clientId, port: outcome, replace: target });
            else route(entry.clientId, outcome, target, value === NO_ROUTE ? undefined : value);
          }} />
        <ActionMenu label={null} size="iconSm" align="end" disabled={disabled} aria-label={t("studio.routeActions", { outcome: label })}>
          <ActionTrigger disabled={!target} onClick={() => target && addStep({ from: entry.clientId, port: outcome,
            link: { from: entry.clientId, port: outcome, to: target } })}>{t("studio.insertStep")}</ActionTrigger>
          <ActionTrigger disabled={!target} onClick={() => route(entry.clientId, outcome, target)}>{t("studio.removeRoute")}</ActionTrigger>
          <ActionTrigger disabled={!target || adding === outcome} onClick={() => setAdding(outcome)}>{t("studio.alsoRoute")}</ActionTrigger>
        </ActionMenu>
      </span> }));
  });
  return <div className="grid gap-4 p-3" onFocusCapture={() => start(prefix)}
    onBlurCapture={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) commit(prefix); }}>
    <header className="grid gap-1">
      <h3 className="text-13 font-semibold text-fg">{entry.value.label || stepLabel(entry.value.step)}</h3>
      <Code tone="muted">{entry.key}</Code>
      {choice?.summary ? <p className="text-13 text-fg-muted">{choice.summary}</p> : null}
      <DescriptorFieldList fields={[
        { name: `${prefix}.value.label`, label: t("studio.label"), widget: "text" },
        { name: `${prefix}.key`, label: t("studio.key"), widget: "text" },
      ]} readOnly={disabled} />
    </header>
    <StepSections key={entry.clientId} path={`${prefix}.value`} value={entry.value} clientId={entry.clientId} entries={entries}
      issues={issueMessages(issues, entry.clientId, "input")} setInput={setInput(`${prefix}.value`)} setNames={setNames(`${prefix}.value`)} schemas={schemas}
      configForm={configForm} choices={choices} disabled={disabled} />
    {entry.value.step === MAP_STEP ? <MetaSection title={t("studio.forEachSection")}>
      {/* The body is one more step, set the same way, that runs once per item; it has no routes of its own. */}
      <Select size="sm" disabled={disabled} aria-label={t("studio.bodyStep")} value={body?.step ?? NO_BODY}
        options={[{ value: NO_BODY, label: t("studio.chooseBodyStep"), disabled: true },
          ...choices.filter((candidate) => !candidate.internal && candidate.key !== MAP_STEP)
            .map((candidate) => ({ value: candidate.key, label: candidate.label }))]}
        onValueChange={(step) => {
          if (step === NO_BODY || step === body?.step) return;
          const picked = choices.find((candidate) => candidate.key === step);
          form.setValue(`entries.${index}.value.body`, studioBodyFor(step, picked?.defaults, body?.input), { shouldDirty: true });
          commit(prefix);
        }} />
      {body ? <p className="text-13 text-fg-muted">{t("studio.mapCollects", { step: stepLabel(body.step) })}</p> : null}
      {body ? <StepSections key={`${entry.clientId}:body`} path={`${prefix}.value.body`} value={body} clientId={entry.clientId} entries={entries} item
        issues={issueMessages(issues, entry.clientId, "body.input")} setInput={setInput(`${prefix}.value.body`)} setNames={setNames(`${prefix}.value.body`)} schemas={schemas}
        configForm={configForm} choices={choices} disabled={disabled} /> : null}
    </MetaSection> : null}
    {nextRows.length ? <MetaSection title={t("studio.nextSection")}><MetaGrid rows={nextRows} /></MetaSection> : null}
    {extras.length ? <MetaSection title={t("studio.otherDeclarations")}>
      {/* The keys this step carries that the inspector does not edit, shown so a save sends nothing unseen. */}
      <MetaGrid rows={extras.map(([key, value]) => ({ id: key, label: key === "join" ? t("studio.join") : key,
        value: key === "join" ? (value === "all" ? t("studio.joinAll") : t("studio.joinAny")) : <JsonValueView value={value} /> }))} />
      {extraMessages.length ? <ErrorBanner messages={extraMessages} /> : null}
    </MetaSection> : null}
  </div>;
}


const MAP_STEP = "map";
const NO_BODY = ":none";

/**
 * How one step is set, what it receives and what it gives: a node's own, or a map body's under
 * `path`, the same sections either way. A body's input reads from the current item by default.
 */
function StepSections({ path, value, clientId, entries, configForm, choices, disabled, issues, setInput, setNames, schemas, item = false }: {
  path: string; value: StudioBody; clientId: string; entries: StudioValues["entries"];
  issues: readonly string[]; setInput: (input: unknown) => void; setNames: (names: readonly string[]) => void; schemas: NodeSchemas;
  configForm: ConfigForm; choices: readonly Choice[]; disabled: boolean; item?: boolean;
}): React.ReactElement {
  const t = useWorkflowsT();
  const confirm = useConfirm();
  const outputWidget = useResolvedWidget(OUTPUT_SCHEMA_WIDGET);
  const [editingOutput, setEditingOutput] = React.useState(false);
  const config = configForm(value.step);
  const choice = choices.find((candidate) => candidate.key === value.step);
  const entry = entries.find((candidate) => candidate.clientId === clientId)!;
  const name = (ref: string) => {
    if (ref === "input") return t("studio.runInput");
    if (ref === "item") return t("studio.currentItem");
    const node = entries.find((candidate) => candidate.key === ref || candidate.clientId === ref);
    return node ? node.value.label || node.key : ref;
  };
  const inputRows = (): readonly (readonly [string, React.ReactNode])[] => {
    const sources = studioInputSources(value.input);
    if (sources === undefined) return [[t("studio.inputFrom"), t("studio.inputUnreadable")]];
    if (sources === null) {
      if (item) return [[t("studio.inputFrom"), t("studio.currentItem")]];
      const before = studioPredecessors(entries, entry.clientId);
      return [[t("studio.inputFrom"), before.length === 0 ? t("studio.runInput")
        : before.length === 1 ? t("studio.previousOutput", { step: name(before[0]!.clientId) }) : t("studio.inputNeedsBinding")]];
    }
    // Each bound input reads as its source, "node / field", or its fixed value.
    return sources.map((source) => [source.field ?? t("studio.wholeInput"), source.kind === "value"
      ? t("studio.fixedValue", { value: JSON.stringify(source.value) })
      : <span className="flex flex-wrap gap-1">{source.sources.map((from) => <Chip key={from} tone="neutral">
        {[name(from), source.path.map(String).join(".")].filter(Boolean).join(" / ")}</Chip>)}</span>]);
  };
  const defaultLabel = () => {
    if (item) return t("studio.currentItem");
    const before = studioPredecessors(entries, entry.clientId);
    return before.length === 0 ? t("studio.runInput") : before.length === 1
      ? t("studio.previousOutput", { step: name(before[0]!.clientId) }) : t("studio.inputNeedsBinding");
  };
  // What an input can read: the current item in a map body, then every step that ran before, with its output's fields.
  const bindingSources = (): readonly BindingOption[] => [
    ...(item ? [{ from: "item", path: [], label: t("studio.currentItem") }] : []),
    ...studioAncestors(entries, entry.clientId).flatMap((node) => studioOutputPaths(schemas.get(node.clientId)?.output
      ?? choices.find((candidate) => candidate.key === node.value.step)?.output_schema)
      .map((path) => ({ from: node.key, path, label: [name(node.clientId), path.join(".")].filter(Boolean).join(" / ") }))),
    { from: "input", path: [], label: t("studio.runInput") },
  ];
  // Output comes from the step type, or from the config field that edits an output schema.
  const outputField = config.fields.find((field) => field.widget === OUTPUT_SCHEMA_WIDGET);
  // A field the output editor shows as its value column is not edited a second time.
  const valueField = outputField?.widgetOptions?.valueField;
  // The output schema and its value column are edited in the Output section, not with the settings.
  // A list setting clears by removing its tags, so it shows no separate "Not set" action.
  // Named inputs are added and bound in the Input section, not listed again with the settings.
  const namesField = config.fields.find((field) => field.name === "inputs" && field.kind === "array");
  const settings = config.fields.filter((field) => field.name !== valueField && field.name !== outputField?.name && field !== namesField)
    .map((field) => field.kind === "array" ? { ...field, hideOmitAction: true } : field);
  const configured = value.config as Record<string, unknown> | undefined;
  // Removing an output field a later step reads asks first, naming those steps.
  const confirmRemoval = async (field: string) => {
    const readers = studioFieldReaders(entries, entry.clientId, field);
    return readers.length === 0 || await confirm({ title: t("studio.removeUsedField", { field }),
      body: t("studio.removeUsedFieldBody", { steps: readers.map((node) => node.value.label || node.key).join(", ") }),
      confirm: t("studio.removeField"), danger: true });
  };
  const OutputRead = outputWidget?.read;
  const output = outputField ? configured?.[outputField.name] : choice?.schema_depends_on_config ? undefined : choice?.output_schema;
  return <>
    {config.fields.length || config.error ? <MetaSection title={t("studio.settingsSection")}>
      {config.fields.length
        ? <SchemaFieldRemovalProvider confirm={confirmRemoval}>
          {/* One object field owns the config value (omitted settings stay absent); the section heading
              names it, so the object draws no label or frame of its own. */}
          <DescriptorFieldList showLabels={false} fields={[{ name: `${path}.config`, label: t("studio.settingsSection"), widget: "object",
            objectTemplate: settings, widgetOptions: { frame: false } }]} readOnly={disabled} />
        </SchemaFieldRemovalProvider>
        : null}
      {config.error ? <ErrorBanner description={config.error} /> : null}
    </MetaSection> : null}
    <MetaSection title={t("studio.inputSection")}>
      {disabled || studioInputMode(value.input) === "custom" ? <MetaGrid rows={inputRows()} />
        : <InputBindings key={clientId} input={value.input} rows={studioInputRows(schemas.get(item ? studioBodyNode(clientId) : clientId)?.input ?? choice?.input_schema, value.config, value.input)}
          names={namesField ? studioInputNames(value.config) : null} onNames={setNames}
          sources={bindingSources()} defaultLabel={defaultLabel()} onChange={setInput} />}
      {issues.length ? <ErrorBanner messages={[...issues]} /> : null}
    </MetaSection>
    {/* An output with no fields (a map's collected list) has nothing to list; a map says what it collects instead. */}
    {/* An output the config declares is editable even before it has a field: a new Transform data starts empty. */}
    {outputField || (output != null && fieldCount(output) > 0) ? <section className="grid gap-2">
      {outputField ? <>
        {/* An output the step's config declares reads as a table; Edit opens the field editor. */}
        <div className="flex items-center gap-2">
          <SectionEyebrow as="h3">{t("studio.outputSection")} · {t("studio.fieldCount", { count: fieldCount(output) })}</SectionEyebrow>
          {!disabled ? <Button type="button" variant="link" size="sm" aria-expanded={editingOutput}
            onClick={() => setEditingOutput((value) => !value)}>{editingOutput ? t("studio.done") : t("studio.edit")}</Button> : null}
        </div>
        {editingOutput && !disabled
          ? <SchemaFieldRemovalProvider confirm={confirmRemoval}>
            <DescriptorFieldList showLabels={false} fields={[{ name: `${path}.config`, label: t("studio.outputSection"), widget: "object", widgetOptions: { frame: false },
              objectTemplate: config.fields.filter((field) => field.name === outputField.name) }]} />
          </SchemaFieldRemovalProvider>
          : OutputRead ? <OutputRead value={output} row={configured} field={{ label: outputField.label, widgetOptions: outputField.widgetOptions }} readOnly />
          : <FieldValue value={v.parse(JsonValueSchema, output)} widget={OUTPUT_SCHEMA_WIDGET} />}
      </> : <Collapsible.Root>
        {/* A step type's fixed output is reference: read-only and closed until asked for. */}
        <SectionEyebrow as="h3"><Collapsible.Trigger><Collapsible.Icon />{t("studio.outputSection")} · {t("studio.fieldCountReadOnly", { count: fieldCount(output) })}</Collapsible.Trigger></SectionEyebrow>
        <Collapsible.Panel><FieldValue value={v.parse(JsonValueSchema, output)} widget={OUTPUT_SCHEMA_WIDGET} /></Collapsible.Panel>
      </Collapsible.Root>}
    </section> : null}
  </>;
}

/** How many fields an object schema declares; zero for any other shape. */
function fieldCount(schema: unknown): number {
  const properties = typeof schema === "object" && schema !== null ? (schema as { properties?: unknown }).properties : undefined;
  return typeof properties === "object" && properties !== null ? Object.keys(properties).length : 0;
}

const DECLARATION = "declaration:";

/** The draft's problems in one list; choosing one opens its step, or the declarations its path names. */
function StudioProblems({ problems, message, form, select, openDeclarations }: {
  problems: readonly StudioProblem[]; message: string; form: Form; select: (node: string) => void;
  openDeclarations: () => void;
}): React.ReactElement {
  const t = useWorkflowsT();
  const entries = form.getValues().entries;
  const label = (field: string) => {
    if (field.startsWith(DECLARATION)) return declarationLabel(field.slice(DECLARATION.length).split(".")[0]!, t);
    const entry = entries.find((candidate) => candidate.clientId === field);
    return entry ? `${entry.value.label || entry.key} (${entry.key})` : undefined;
  };
  return <section aria-label={t("studio.problems")} className="grid gap-2">
    <SectionEyebrow as="h2">{message}</SectionEyebrow>
    <RecordIssues items={problems.map((problem, position) => ({ id: String(position), tone: "danger",
      message: problem.message, field: problem.node ?? (problem.declaration ? `${DECLARATION}${problem.declaration}` : undefined) }))}
      onFocusField={(field) => { if (field.startsWith(DECLARATION)) openDeclarations(); else select(field); }} fieldLabel={label} />
  </section>;
}

/** The names a reader knows the draft's top-level declarations by; any other key reads as written. */
const DECLARATION_LABELS = {
  results: "studio.declarationResults",
  outcome_labels: "studio.declarationOutcomeLabels",
  outcome_reads_as: "studio.declarationOutcomeReadsAs",
  blocks: "studio.declarationBlocks",
  points: "studio.declarationPoints",
  contributions: "studio.declarationContributions",
  reference_permissions: "studio.declarationReferencePermissions",
} as const;

function declarationLabel(key: string, t: ReturnType<typeof useWorkflowsT>): string {
  return Object.hasOwn(DECLARATION_LABELS, key) ? t(DECLARATION_LABELS[key as keyof typeof DECLARATION_LABELS]) : key;
}

/** Messages retained at a declaration's key or under it. */
function messagesAt(issues: Record<string, readonly string[]>, key: string): string[] {
  return Object.entries(issues).flatMap(([path, messages]) => path === key || path.startsWith(`${key}.`) ? [...messages] : []);
}

/**
 * Every top-level declaration the draft carries beside its nodes, read-only: the Studio saves the whole draft,
 * so a person sees each key a save or a publish sends, and a refusal of one stays beside it.
 */
function StudioDeclarations({ form, issues, open, onOpenChange }: {
  form: Form; issues: StudioIssues; open: boolean; onOpenChange: (open: boolean) => void;
}): React.ReactElement | null {
  const t = useWorkflowsT();
  const declarations = useWatch({ control: form.control, compute: (values: StudioValues) => studioDeclarations(values) });
  if (!declarations.length) return null;
  return <Collapsible.Root open={open} onOpenChange={onOpenChange} variant="section">
    <Collapsible.Trigger><Collapsible.Icon />{t("studio.declarations", { count: declarations.length })}</Collapsible.Trigger>
    <Collapsible.Panel>
      <MetaGrid rows={declarations.map(([key, value]) => {
        const messages = messagesAt(issues.declarations, key);
        return { id: key, label: declarationLabel(key, t), value: <span className="grid min-w-0 gap-1">
          <JsonValueView value={value} />
          {messages.length ? <ErrorBanner messages={messages} /> : null}
        </span> };
      })} />
    </Collapsible.Panel>
  </Collapsible.Root>;
}

const StructureProjection = v.array(v.object({
  clientId: v.string(), key: v.string(), step: v.string(), label: v.string(), bodyStep: v.optional(v.string()),
  next: v.record(v.string(), v.union([v.string(), v.array(v.string())])),
}));
function StudioGraph({ form, choices, ready, outcomesError, offered, problemIds, topology, publication, selection, select, disabled, update, route, add, layoutResolved, toolbar }: {
  form: Form; choices: readonly Choice[]; ready: boolean; outcomesError: unknown; offered: Offered; problemIds: readonly string[];
  topology: string; selection: GraphEditorSelection;
  publication: StudioPublication;
  select: (value: GraphEditorSelection) => void; disabled: boolean;
  layoutResolved: (layout: GraphEditorLayout) => void;
  toolbar: (controls: GraphEditorControls) => React.ReactNode;
  update: (change: (values: StudioValues) => void) => void; route: Route; add: (intent: AddIntent) => void;
}): React.ReactElement {
  const t = useWorkflowsT();
  const layout = useWatch({ control: form.control, compute: (values: StudioValues) => values.layout });
  const graph = React.useMemo(() => {
    const authored = v.parse(StructureProjection, JSON.parse(topology));
    const authoredIdByKey = new Map(authored.map((entry) => [entry.key, entry.clientId]));
    const contributionIds = new Set(publication.contributions.map((entry) => entry.key));
    const remapTargets = (next: StudioNode["next"]) => Object.fromEntries(Object.entries(next).map(([port, targets]) => [port,
      typeof targets === "string" ? (authoredIdByKey.get(targets) ?? targets) : targets.map((target) => authoredIdByKey.get(target) ?? target),
    ]));
    const entries = [
      ...authored.map((entry) => {
        const publishedNode = publication.nodes[entry.key];
        const contributedRoute = publishedNode !== undefined
          && Object.values(publishedNode.next).some((targets) => studioTargets(targets)
            .some((target) => contributionIds.has(target)));
        return {
          ...entry,
          next: contributedRoute && publishedNode !== undefined ? remapTargets(publishedNode.next) : entry.next,
          sourceAddon: undefined,
        };
      }),
      ...publication.contributions.map((entry) => ({
        clientId: entry.key, key: entry.key, step: entry.value.step, label: entry.value.label, bodyStep: studioBody(entry.value)?.step,
        next: remapTargets(entry.value.next), sourceAddon: entry.sourceAddon,
      })),
    ];
    const ids = new Set(entries.map((entry) => entry.clientId));
    return {
      nodes: entries.map((entry) => {
        // One title, free to wrap: the node's label, else its step type. The type goes on the detail line, not a
        // badge beside the title (the shared node hides its badge when it repeats the title).
        const stepChoice = choices.find((choice) => choice.key === entry.step);
        const stepLabel = stepChoice?.label ?? entry.step;
        const title = entry.label || stepLabel;
        return { id: entry.clientId, kind: entry.step, kindLabel: title, title, icon: stepChoice?.icon || "versions", ariaLabel: `${title} (${entry.key})`,
          // A map names the step it runs for each item in the node's existing detail line.
          code: entry.key, detail: entry.sourceAddon !== undefined ? t("studio.contributedBy", { addon: entry.sourceAddon })
            : entry.bodyStep !== undefined ? t("studio.forEach", { step: choices.find((choice) => choice.key === entry.bodyStep)?.label ?? entry.bodyStep })
            : title !== stepLabel ? stepLabel : undefined,
          readOnly: entry.sourceAddon !== undefined,
          // An unrouted error ends the run; it gets a port only once the draft routes it.
          ports: Object.entries(offered.get(entry.clientId) ?? {})
            .filter(([id]) => id !== "error" || studioTargets(entry.next[id]).length > 0)
            .map(([id, label]) => ({ id, label })) };
      }),
      links: entries.flatMap((entry) => Object.entries(entry.next).flatMap(([port, targets]) =>
        Object.hasOwn(offered.get(entry.clientId) ?? {}, port) ? studioTargets(targets)
          .filter((to) => ids.has(to)).map((to) => ({ from: entry.clientId, port, to })) : [])),
    };
  }, [topology, publication, offered, choices, t]);
  const status = Object.fromEntries(problemIds.map((id) => [id, { label: t("studio.issues"), tone: "danger" as const }]));
  const canLink = React.useCallback((from: string, _port: string, to: string) => studioCanLink(graph.links, from, to), [graph.links]);
  return <div className="flex min-h-0 flex-1 flex-col" data-testid="workflow-studio-canvas">
    {outcomesError ? <ErrorBanner description={errorMessage(outcomesError, t("studio.outcomesFailed"))} /> : null}
    <GraphEditor {...graph} layoutOptions={{ rankdir: "LR" }} initialView={{ minZoom: 1, align: "start", ready }} connectionList={false} toolbar={toolbar} layout={layout} selected={selection} onSelectionChange={select} readOnly={disabled || !ready}
      className="min-h-0 flex-1" status={status} canLink={canLink} onLink={(value) => route(value.from, value.port, value.to, value.to)} onUnlink={(value) => route(value.from, value.port, value.to)}
      onLayoutResolved={(value) => layoutResolved(Object.fromEntries(Object.entries(value).filter(([id]) => !contributionIds(publication).has(id))))}
      onLayoutChange={(value) => update((values) => { values.layout = Object.fromEntries(Object.entries(value).filter(([id]) => !contributionIds(publication).has(id))); })}
      onDelete={(ids) => update((values) => {
        values.entries = values.entries.filter((entry) => !ids.includes(entry.clientId));
        for (const entry of values.entries) for (const [port, targets] of Object.entries(entry.value.next)) {
          const next = studioTargets(targets).filter((id) => !ids.includes(id));
          if (next.length) entry.value.next[port] = next;
          else delete entry.value.next[port];
        }
        values.layout = Object.fromEntries(Object.entries(values.layout).filter(([id]) => !ids.includes(id)));
      })} onAddFromPort={(from, port, position) => add({ from, port, position })}
      onInsertOnLink={(value, position) => add({ from: value.from, port: value.port, link: value, position })} />
  </div>;
}

function contributionIds(publication: StudioPublication): ReadonlySet<string> {
  return new Set(publication.contributions.map((entry) => entry.key));
}

/** Each node's configured schemas, by client id, as the outcomes query resolves them. */
type NodeSchemas = ReadonlyMap<string, { input: unknown; output: unknown }>;

/** One place an input may read, as the picker lists it. */
type BindingOption = StudioBindingSource & { label: string };

/** The messages of one node's refusals at or under a path, such as its input or its body's input. */
function issueMessages(issues: StudioIssues, id: string, path: string): readonly string[] {
  return Object.entries(issues.nodes[id] ?? {}).flatMap(([at, messages]) =>
    at === path || at.startsWith(`${path}.`) ? messages : []);
}

const DEFAULT_INPUT = ":default";
const NO_INPUT = ":none";
const UNBOUND = ":unbound";
const FIXED = ":fixed";
const sourceValue = (source: StudioBindingSource) => JSON.stringify([source.from, ...source.path]);

/**
 * Where each input a step declares comes from, one row per input: a picker of earlier steps' outputs and
 * their fields (the whole output among them). With no declared inputs one row picks the whole input.
 * Named inputs are added and removed here; a path the schemas do not know is typed under "Advanced".
 */
function InputBindings({ input, rows, names, onNames, sources, defaultLabel, onChange }: {
  input: unknown; rows: readonly StudioInputRow[]; names: readonly string[] | null; onNames: (names: readonly string[]) => void;
  sources: readonly BindingOption[]; defaultLabel: string; onChange: (input: unknown) => void;
}): React.ReactElement {
  const t = useWorkflowsT();
  const [advanced, setAdvanced] = React.useState<ReadonlySet<string>>(new Set());
  const [adding, setAdding] = React.useState("");
  // Picking "Fixed value" opens an empty box; the binding changes only once a value is typed.
  const [fixing, setFixing] = React.useState<ReadonlySet<string>>(new Set());
  const mode = studioInputMode(input);
  const bound = new Map((studioInputSources(input) ?? []).map((source) => [source.field, source]));
  const options = sources.map((source) => ({ value: sourceValue(source), label: source.label }));
  const parse = (value: string): StudioBindingSource => {
    const [from, ...path] = JSON.parse(value) as string[];
    return { from: from!, path };
  };
  // The option a source binding shows as, adding it when the schemas do not list its path.
  const chosen = (source: StudioInputSource | undefined) => {
    if (source?.kind !== "source") return { value: undefined, extra: [] };
    const value = JSON.stringify([source.sources[0], ...source.path.map(String)]);
    return { value, extra: options.some((option) => option.value === value) ? []
      : [{ value, label: [sources.find((candidate) => candidate.from === source.sources[0])?.label ?? source.sources[0], ...source.path].join(" / ") }] };
  };
  const toggle = (key: string) => setAdvanced((open) => {
    const next = new Set(open);
    if (!next.delete(key)) next.add(key);
    return next;
  });
  const freePath = (key: string, source: StudioInputSource | undefined, bind: (source: StudioBindingSource) => void) =>
    advanced.has(key) && source?.kind === "source" ? <Input key={JSON.stringify([key, source.sources[0], ...source.path])} size="sm"
      aria-label={t("studio.inputFieldPath", { field: key })}
      placeholder={t("studio.inputPathPlaceholder")} defaultValue={source.path.join(".")}
      onBlur={(event) => bind({ from: source.sources[0]!,
        path: event.currentTarget.value.split(".").map((part) => part.trim()).filter(Boolean) })} /> : null;
  const advancedToggle = (key: string, source: StudioInputSource | undefined) => source?.kind === "source"
    ? <Button type="button" variant="link" size="sm" aria-expanded={advanced.has(key)} onClick={() => toggle(key)}>{t("studio.inputAdvanced")}</Button> : null;

  const grid: (readonly [React.ReactNode, React.ReactNode])[] = [];
  if (!rows.length || mode === "whole") {
    // No declared inputs (or one whole source): the step takes the previous output, nothing, or one source.
    const whole = bound.get(undefined);
    const picked = chosen(whole);
    grid.push([t("studio.inputFrom"), <span className="grid min-w-0 gap-1">
      <Select size="sm" aria-label={t("studio.inputFrom")}
        value={mode === "default" ? DEFAULT_INPUT : mode === "fields" ? NO_INPUT : picked.value ?? DEFAULT_INPUT}
        options={[{ value: DEFAULT_INPUT, label: defaultLabel }, { value: NO_INPUT, label: t("studio.inputNothing") }, ...options, ...picked.extra]}
        onValueChange={(value) => onChange(value === DEFAULT_INPUT ? undefined : value === NO_INPUT ? {} : studioBinding(parse(value)))} />
      {advancedToggle("", whole)}
      {freePath("", whole, (source) => onChange(studioBinding(source)))}
    </span>]);
  } else for (const row of rows) {
    const source = bound.get(row.key);
    const label = <span className="grid gap-0.5"><span>{row.label}</span>
      {row.label !== row.key ? <Code tone="muted">{row.key}</Code> : null}</span>;
    const fixed = source?.kind === "value" || fixing.has(row.key);
    const picked = chosen(source);
    const bind = (next: StudioBindingSource | undefined) => onChange(studioBindField(input, row.key, next));
    grid.push([label, <span className="grid min-w-0 gap-1">
      <span className="flex min-w-0 items-center gap-1">
        <Select className="min-w-0 flex-1" size="sm" aria-label={t("studio.inputFieldSource", { field: row.label })}
          value={mode === "default" ? DEFAULT_INPUT : fixed ? FIXED : picked.value ?? UNBOUND}
          options={[
            ...(mode === "default" ? [{ value: DEFAULT_INPUT, label: defaultLabel }] : []),
            { value: UNBOUND, label: t("studio.inputUnbound") }, { value: FIXED, label: t("studio.inputFixed") },
            ...options, ...picked.extra,
          ]}
          onValueChange={(value) => value === DEFAULT_INPUT ? undefined
            : value === FIXED ? setFixing((open) => new Set(open).add(row.key))
            : (setFixing((open) => { const next = new Set(open); next.delete(row.key); return next; }),
              bind(value === UNBOUND ? undefined : parse(value)))} />
        {row.named && names ? <Button type="button" variant="ghost" size="iconSm" aria-label={t("studio.inputRemove", { field: row.label })}
          onClick={() => onNames(names.filter((name) => name !== row.key))}><Glyph name="x" /></Button> : null}
      </span>
      {fixed ? <Input key={source?.kind === "value" ? JSON.stringify(source.value) : ":new"} size="sm"
        aria-label={t("studio.inputFixedValue", { field: row.label })}
        defaultValue={source?.kind !== "value" ? "" : typeof source.value === "string" ? source.value : JSON.stringify(source.value)}
        onBlur={(event) => {
          const text = event.currentTarget.value;
          // An empty or unchanged box writes nothing: the binding it shows stays as stored.
          if (text === event.currentTarget.defaultValue || (text === "" && source?.kind !== "value")) return;
          onChange(studioFixField(input, row.key, text));
        }} /> : null}
      {advancedToggle(row.key, source)}
      {freePath(row.key, source, bind)}
    </span>]);
  }
  const addName = () => {
    const name = adding.trim();
    if (!names || !name || names.includes(name)) return;
    onNames([...names, name]);
    setAdding("");
  };
  return <div className="grid gap-2">
    <MetaGrid rows={grid} />
    {names ? <div className="flex items-center gap-1">
      <Input size="sm" aria-label={t("studio.inputNewName")} placeholder={t("studio.inputNewName")} value={adding}
        onChange={(event) => setAdding(event.currentTarget.value)}
        onKeyDown={(event) => { if (event.key === "Enter") { event.preventDefault(); addName(); } }} />
      <Button type="button" size="sm" variant="ghost" disabled={!adding.trim()} onClick={addName}>{t("studio.inputAdd")}</Button>
    </div> : null}
  </div>;
}

const NO_RECORD: ActionFormContext = { record: null, selectedIds: [] };

/**
 * The Studio's Run: start the published version with no record on the record actions' start path
 * (`useStartWorkflow`), one idempotency draft per workflow, disabled while an attempt is pending. A
 * published input that asks for fields is collected by its JSON-schema form first; the server refuses
 * what it cannot start (no published version, a subject model, no `comment`) in band.
 */
function useStudioRun(recordId: string, inputSchema: unknown): { start: () => void; pending: boolean; dialog: React.ReactNode } {
  const t = useWorkflowsT();
  const { widgets } = useAppRuntime();
  const keys = useIdempotencyKeys();
  const start = useStartWorkflow("start_workflow_run_without_subject", RUN_MODELS, t("studio.startedEarlier"));
  const settle = useActionResultRun({ linkTo: RUN_MODEL, noResultTitle: t("action.startFailed") });
  const [pending, setPending] = React.useState(false);
  const [open, setOpen] = React.useState(false);
  const scope = `workflows.start:${recordId}:none`;
  const action = React.useMemo<ActionDescriptor | null>(() => {
    if (inputSchema == null || !Object.keys(parseFormSpec(inputSchema).properties ?? {}).length) return null;
    return { id: "studio-run", label: t("studio.run"),
      args: () => jsonSchemaActionArgs(inputSchema, widgets),
      // The dialog holds the draft's key (`idempotencyScope`); without one there is nothing to send.
      submit: (values: Record<string, unknown>, context: ActionFormContext) => context.idempotencyKey
        ? start(recordId, { input: values }, context.idempotencyKey) : { ok: false, message: t("action.startFailed") },
      idempotencyScope: () => scope };
  }, [inputSchema, recordId, scope, start, t, widgets]);
  const begin = React.useCallback(() => {
    if (action) { setOpen(true); return; }
    setPending(true);
    void settle(() => keys.send(scope, (key) => start(recordId, { input: {} }, key),
      (outcome) => formSubmitOutcome(actionOutcomeSubmitResult(outcome)))).finally(() => setPending(false));
  }, [action, keys, recordId, scope, settle, start]);
  const dialog = action ? <ActionFormDialog action={action} context={NO_RECORD} open={open} onOpenChange={setOpen}
    onSucceeded={(outcome) => void settle(async () => outcome)} /> : null;
  return { start: begin, pending: pending || open, dialog };
}
