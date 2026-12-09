import { Column, Field, Form, Group, List, PaneToolbarHost, ResourceList, type FieldDescriptor } from "@angee/ui";
import { holdsPermission } from "@angee/metadata";

import { WORKFLOW_MODEL, WORKFLOW_VERSION_MODEL, WORKFLOW_STUDIO_TAB_ID } from "./catalogue/resources";
import { useWorkflowsT } from "./i18n";
import { WorkflowStudio } from "./WorkflowStudio";
import { RunsList } from "./RunsPage";
import { TriggersList } from "./TriggersPage";

/** The identity fields the workflow still lets a person change, as its owner projects them. */
function editable(row: Readonly<Record<string, unknown>>): string[] {
  return Array.isArray(row.editable_fields) ? row.editable_fields.filter((field: unknown): field is string => typeof field === "string") : [];
}

/** Editable on create, and on a saved workflow only while the owner lists it (no version yet). */
export const subjectModelField: NonNullable<FieldDescriptor["resolve"]> = (record) => ({
  // A saved workflow projects `editable_fields`; New has none yet, so the picker stays editable there.
  readOnly: Array.isArray(record.editable_fields) && !editable(record).includes("subject_model"),
});

/** Workflow identities: an admin starts one here (key, name, description); the Studio authors and publishes its graph. */
export function WorkflowsPage() {
  const t = useWorkflowsT();
  return <ResourceList resource={WORKFLOW_MODEL} placement="inline" routed defaultRecordTab={WORKFLOW_STUDIO_TAB_ID} recordTabs={[
    { id: WORKFLOW_STUDIO_TAB_ID, label: t("studio.title"), visibleWhen: (record) => holdsPermission(record, "read"),
      presentation: "full-bleed", keepMounted: true, // The studio's controls publish into this tab's own pane toolbar row.
      render: ({ recordId, active }) => <PaneToolbarHost align="record"><WorkflowStudio recordId={recordId} active={active} /></PaneToolbarHost> },
    { id: "versions", label: t("catalogue.versions"), render: ({ recordId }) =>
      <List resource={WORKFLOW_VERSION_MODEL} scope="local" presentation="embedded"
        baseFilter={{ workflow: { exact: recordId } }} order={{ number: "DESC" }} emptyContent={t("catalogue.noVersions")}>
        <Column field="number" header={t("catalogue.version")} />
        <Column field="created_at" header={t("catalogue.created")} />
        <Column field="published_by" header={t("catalogue.publishedBy")} />
      </List> },
    { id: "runs", label: t("catalogue.recentRuns"), render: ({ recordId }) =>
      <RunsList embedded baseFilter={{ "version.workflow": { exact: recordId } }} /> },
    { id: "triggers", label: t("trigger.plural"), render: ({ recordId }) => <TriggersList workflowId={recordId} /> },
  ]}>
    <List order={{ name: "ASC" }} emptyContent={t("catalogue.empty")}>
      <Column field="key" header={t("catalogue.key")} />
      <Column field="name" header={t("catalogue.name")} />
      <Column field="subject_model" header={t("catalogue.subjectModel")} />
      <Column field="published.number" header={t("catalogue.publishedVersion")} />
    </List>
    <Form eyebrow={t("catalogue.eyebrow")}>
      <Field name="name" label={t("catalogue.name")} title />
      {/* A normal full-width field, as on the agent sheet, not the form's auto-detected body. */}
      <Group columns={1}>
        <Field name="description" label={t("catalogue.description")} widget="textarea" body={false} />
      </Group>
      <Group columns={2}>
        <Field name="key" label={t("catalogue.key")} />
        {/* Empty read-only fields are hidden, as on the trigger and form-version sheets. */}
        {/* Optional on create; on a saved workflow editable until its first version, as the record says. */}
        <Field name="subject_model" label={t("catalogue.subjectModel")} resolve={subjectModelField}
          showWhen={(row) => Boolean(row.subject_model) || !Array.isArray(row.editable_fields) || editable(row).includes("subject_model")} />
        <Field name="editable_fields" hidden readOnly />
        <Field name="published.number" label={t("catalogue.publishedVersion")} readOnly
          showWhen={(row) => Boolean((row.published as { number?: number } | null | undefined)?.number)} />
      </Group>
    </Form>
  </ResourceList>;
}
