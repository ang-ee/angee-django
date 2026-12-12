import type { ActionFieldName } from "@angee/gql/console/actions";
import { holdsPermission, rowValueAtPath } from "@angee/metadata";
import {
  Action, Column, Facet, Field, Form, Group, List, RecordReference, ResourceList,
  useRecordActionMutation, useRouteHref, type ResourceListProps, type StringIdRow,
} from "@angee/ui";
import { RUN_MODEL, RUN_MODELS } from "./documents.console";
import { useWorkflowsT } from "./i18n";
import { RecordTimeline } from "./RecordTimeline";
import { StepRuns } from "./StepRuns";
import { RunGraph } from "./RunGraph";
import { RunHeaderRecords } from "./RunHeaderRecords";
import { RunResult } from "./RunResult";
import { useRunCancelActions } from "./run-cancel";

export function RunsPage() {
  return <RunsList />;
}

/** Whoever may write the run reads its machinery: raw input and output, attempts, traces and the graph. */
const operates = (record: Parameters<typeof holdsPermission>[0]) => holdsPermission(record, "write");

/** One collection declaration for the routed page and all contextual run lists. */
export function RunsList({ baseFilter, embedded = false }: {
  baseFilter?: ResourceListProps["baseFilter"]; embedded?: boolean;
}) {
  const t = useWorkflowsT();
  const href = useRouteHref();
  const cancelActions = useRunCancelActions();
  const [reprocess] = useRecordActionMutation<ActionFieldName>("reprocess_workflow_run", {
    dataProviderName: "console", invalidateModels: RUN_MODELS, linkTo: RUN_MODEL,
  });
  return <ResourceList<StringIdRow> resource={RUN_MODEL} hideCreate baseFilter={baseFilter}
    placement="inline" routed={!embedded} scope={embedded ? "local" : undefined}
    rowHref={embedded ? (row) => href("workflows.runs.record", { id: row.id }) : undefined}
    fields={["subject_model"]} defaultRecordTab={embedded ? undefined : "progress"} recordTabs={[
      // What the run did and waits on, in words; the first thing every reader sees.
      { id: "progress", label: t("run.progress"), render: ({ recordId }) =>
        <RecordTimeline record={{ model: RUN_MODEL, id: recordId }} runId={recordId} bare /> },
      { id: "graph", label: t("run.graph"), presentation: "full-bleed", keepMounted: true, visibleWhen: operates,
        render: ({ recordId, active }) => <RunGraph runId={recordId} active={active} /> },
      { id: "steps", label: t("run.steps"), visibleWhen: operates,
        render: ({ recordId }) => <StepRuns runId={recordId} /> },
      { id: "children", label: t("run.children"), render: ({ recordId }) =>
        <RunsList embedded baseFilter={{ "parent_step.run": { exact: recordId } }} /> },
      { id: "evidence", label: t("run.evidence"), render: ({ recordId }) =>
        <List resource="workflows.StepRecord" scope="local" presentation="embedded"
          baseFilter={{ run: { exact: recordId } }} fields={["record_model"]} emptyContent={t("run.noEvidence")}>
          <Column field="record_id" header={t("run.evidence")} render={(row) =>
            typeof row.record_model === "string" && typeof row.record_id === "string"
              ? <RecordReference model={row.record_model} id={row.record_id} /> : t("run.redactedEvidence")} />
        </List> },
    ]}>
    <List order={{ created_at: "DESC" }} defaultGroups={{ list: { field: "status" }, board: { field: "status" } }}
      emptyContent={t("runs.empty")}>
      <Facet field="version.workflow" label={t("run.workflow")} />
      <Facet field="origin" label={t("run.origin")} />
      <Column field="version.workflow" selectionPaths={["display_name"]}
        header={t("run.workflow")}
        render={(row) => typeof row.display_name === "string" ? row.display_name : null} />
      <Column field="status" header={t("run.status")} widget="statusBadge" />
      <Column field="hold" header={t("run.hold")} widget="statusBadge" />
      <Column field="subject_id" header={t("run.subject")} render={(row) => typeof row.subject_id === "string" && typeof row.subject_model === "string"
        ? <RecordReference model={row.subject_model} id={row.subject_id} /> : null} />
      <Column field="origin" header={t("run.origin")} widget="statusBadge" />
      <Column field="created_at" header={t("run.started")} />
      <Column field="finished_at" header={t("run.finished")} />
      <Column field="outcome_label" header={t("run.outcome")} />
    </List>
    <Form readOnly eyebrow={t("run.eyebrow")}
      returning={["can_cancel", "can_reprocess", "subject_model", "subject_id", "version.workflow.name", "created_at", "permissions"]}
      // The run's subject is its workflow; the start time is a fact, never part of the title.
      title={({ record }) => {
        const name = record ? rowValueAtPath(record, "version.workflow.name") : undefined;
        return typeof name === "string" && name ? name : typeof record?.display_name === "string" ? record.display_name : t("run.eyebrow");
      }}
      contextFields={["created_at"]}
      // The source the run started from and the record it produced, beside the title.
      headerExtras={({ record }) => typeof record?.id === "string" ? <RunHeaderRecords runId={record.id} /> : null}
      // What the run delivered leads the sheet.
      beforeBody={({ record }) => typeof record?.id === "string" ? <RunResult runId={record.id} /> : null}>
      <Field name="status" widget="statusbar" status />
      <Group label={t("run.facts")} columns={2}>
        <Field name="outcome" hidden readOnly />
        <Field name="permissions" hidden readOnly />
        <Field name="version.workflow" label={t("run.workflow")} />
        <Field name="run_as" label={t("run.runAs")} />
        <Field name="created_at" label={t("run.started")} />
        <Field name="finished_at" label={t("run.finished")} showWhen={(row) => Boolean(row.finished_at)} />
        <Field name="outcome_label" label={t("run.outcome")} showWhen={(row) => Boolean(row.outcome)} />
        {/* Where the run came from is a link a reader follows, so it stays among the facts. */}
        <Field name="reprocess_of" label={t("run.reprocessOf")} showWhen={(row) => Boolean(row.reprocess_of)} />
        <Field name="parent_step.run" label={t("run.parent")} showWhen={(row) => Boolean(rowValueAtPath(row, "parent_step.run"))} />
        <Field name="trigger_event" label={t("trigger.event")} showWhen={(row) => operates(row) && Boolean(row.trigger_event)} />
      </Group>
      <Field name="failure_reason" label={t("run.failureReason")} widget="textarea" body={false}
        showWhen={(row) => row.outcome === "error"} />
      {/* Machinery, closed by default and only for those who may write the run. */}
      <Group label={t("run.technical")} columns={2} collapsible>
        <Field name="version.number" label={t("run.version")} showWhen={operates} />
        <Field name="origin" label={t("run.origin")} widget="statusBadge" showWhen={operates} />
        <Field name="input" label={t("run.input")} widget="json" showWhen={operates} />
        <Field name="output" label={t("run.output")} widget="json" showWhen={operates} />
      </Group>
      {cancelActions.map((action) => <Action key={action.id} {...action} />)}
      <Action id="reprocess" label={t("action.reprocess_workflow_run")}
        visibleWhen={(record) => record.can_reprocess === true} run={reprocess}
        confirm={{ title: t("action.reprocess_workflow_run"), body: t("action.reprocessDescription") }} />
    </Form>
  </ResourceList>;
}
