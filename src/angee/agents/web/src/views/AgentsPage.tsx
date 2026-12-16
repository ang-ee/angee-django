import * as React from "react";
import { USER_MODEL, usePrincipalAccessRecordTab } from "@angee/iam";
import { holdsPermission, rowPublicId, rowValueAtPath, useModelMetadata, type Row } from "@angee/metadata";
import { useAuthoredQuery } from "@angee/refine";
import {
  Column, ErrorBanner, InlineEmpty, LoadingPanel, RecordReference, ResourceList, Field, Form, Group, List,
  relationValueId,
  useRecordChromeContextMaybe, type RecordPanelContext, type RecordTabDescriptor,
} from "@angee/ui";

import { AgentCataloguePermissions, type AgentChatView } from "../documents";
import { useAgentsT } from "../i18n";
import { AGENT_LIFECYCLE_FIELDS, AGENT_MODEL as MODEL, useAgentInstantiateAction, useAgentLifecycleActions } from "./agent-actions";
import { AGENT_TOOLS_TAB, booleanField, stringField } from "./agent-record";
import { AgentChat } from "./AgentChat";
import { AgentProvisioning } from "./AgentProvisioning";

const CREATE_PERMISSION = `${MODEL}#create`;
const NATIVE_READ_TOOLS = [{ field: "native_read_eligible", operator: "eq", value: true }] as const;
const CATALOGUE_RECORD_FIELDS = ["permissions", "model_configured"] as const;
const AGENT_RECORD_FIELDS = [
  ...CATALOGUE_RECORD_FIELDS,
  "name", "lifecycle", "runtime_status", "last_error", "workspace", "service",
  "expects_service", "runs_in_process", "workspace_template.path", "can_chat", "assignment_subject",
  ...AGENT_LIFECYCLE_FIELDS,
] as const;

function canDeleteAgent(record: Row): boolean {
  return booleanField(record, "can_delete");
}

function panelRecord({ form, recordId }: RecordPanelContext): Row | null {
  return rowPublicId(form.displayRecord) === recordId ? form.displayRecord : null;
}

function canConnect(record: Row): boolean {
  return holdsPermission(record, "comment");
}

function defaultAgentRecordTab(record: Row): string | undefined {
  return canConnect(record) && booleanField(record, "can_chat") ? "chat" : undefined;
}

function toolFieldAccess(values: Row): { readOnly: boolean } {
  return { readOnly: !holdsPermission(values, "manage") };
}

function showsAdditionalToolSettings(values: Row): boolean {
  return values.native_read_tools_only === false;
}

/** Describe the saved assignment without changing the editable relation's visibility. */
function ModelConfigurationHint(): React.ReactNode {
  const t = useAgentsT();
  const record = useRecordChromeContextMaybe()?.record;
  return record?.model_configured === true && record.model === null ? t("agent.modelPrivate") : null;
}

/** Use the form's authorized record and let the ACP endpoint authorize the connection. */
function AgentChatPanel({ agentId, record }: { agentId: string; record: Row | null }): React.ReactElement | null {
  const t = useAgentsT();
  const resourceType = useModelMetadata(MODEL)?.resource.resourceType;
  if (!record) return <LoadingPanel />;
  if (!canConnect(record)) return null;
  if (!booleanField(record, "can_chat")) {
    return <>
      {booleanField(record, "runs_in_process") ? <ErrorBanner description={stringField(record, "last_error") || null} /> : null}
      <InlineEmpty icon="agent" label={t("agent.chatUnavailable")} />
    </>;
  }
  const view: AgentChatView | undefined = resourceType ? { kind: "record", type: resourceType, sqid: agentId } : undefined;
  return <AgentChat draftSurface="agent-page" agentId={agentId} agentName={stringField(record, "name")} view={view} />;
}

// One model, two list tabs. Templates create personal instances. Agents carry
// the lifecycle actions and their own status and chat panes.
function AgentResourceListPage({
  isTemplate,
}: {
  isTemplate: boolean;
}): React.ReactElement {
  const t = useAgentsT();
  const userLabelPath = useModelMetadata(MODEL)?.resource.query.fields.user?.relation?.labelPath;
  const accessTab = usePrincipalAccessRecordTab();
  const lifecycleActions = useAgentLifecycleActions();
  const instantiateAction = useAgentInstantiateAction();
  const creation = useAuthoredQuery(AgentCataloguePermissions, { refs: [CREATE_PERMISSION] }, { errorNotification: false });
  const canCreate = !creation.error && creation.data?.current_user?.permitted.includes(CREATE_PERMISSION) === true;
  const recordTabs: readonly RecordTabDescriptor[] | undefined = isTemplate
    ? undefined
    : [
        {
          id: "service",
          label: t("agent.tabService"),
          visibleWhen: (record) => booleanField(record, "expects_service"),
          render: (panel) => <AgentProvisioning agent={panelRecord(panel)} pane="service" />,
        },
        {
          id: "workspace",
          label: t("agent.tabWorkspace"),
          visibleWhen: (record) => record.runs_in_process === false,
          render: (panel) => <AgentProvisioning agent={panelRecord(panel)} pane="workspace" />,
        },
        {
          id: "chat",
          label: t("agent.tabChat"),
          visibleWhen: canConnect,
          render: (panel) => <AgentChatPanel agentId={panel.recordId} record={panelRecord(panel)} />,
        },
        accessTab,
      ];
  return (
    <ResourceList
      resource={MODEL}
      placement="inline"
      routed
      baseFilter={{ is_template: { exact: isTemplate } }}
      hideCreate={!canCreate}
      createDefaults={{ is_template: isTemplate }}
      recordTabs={recordTabs}
      defaultRecordTab={isTemplate ? undefined : defaultAgentRecordTab}
      returning={[...(isTemplate ? CATALOGUE_RECORD_FIELDS : AGENT_RECORD_FIELDS)]}
    >
      <List resource={MODEL}>
        <Column field="name" />
        {!isTemplate && <>
          <Column field="owner" />
          <Column field="user" interactive render={(row) => {
            const id = relationValueId(row.user);
            const label = userLabelPath ? rowValueAtPath(row, userLabelPath) : null;
            return id ? <RecordReference model={USER_MODEL} id={id} label={typeof label === "string" && label ? label : id} /> : null;
          }} />
          <Column field="runtime_class" header={t("agent.columnRuntime")} />
        </>}
        <Column field="lifecycle" widget="statusBadge" />
        <Column field="runtime_status" />
        <Column field="updated_at" />
      </List>
      <Form resource={MODEL} eyebrow={t(isTemplate ? "agent.eyebrowTemplate" : "agent.eyebrow")} deleteVisibleWhen={isTemplate ? undefined : canDeleteAgent}>
        {isTemplate ? instantiateAction : lifecycleActions}
        <Field name="name" title />
        <Field name="lifecycle" widget="statusbar" status readOnly />
        <Field name="permissions" hidden readOnly />
        <Field name="native_read_tools_only" hidden readOnly />
        <Field name="runs_in_process" hidden readOnly />
        {/* Description then instructions lead the sheet as full-width
            textareas; `body={false}` keeps `description` a normal field rather than
            the form's auto-detected body. */}
        <Group columns={1}>
          <Field name="description" widget="textarea" body={false} />
        </Group>
        <Group columns={1}>
          <Field name="instructions" widget="textarea" body={false} />
        </Group>
        <Group label={t("agent.modelTemplates")} columns={2} hint={<ModelConfigurationHint />}>
          <Field name="model" />
          <Field name="inference_credential" />
          <Field name="runtime_class" />
          <Field name="workspace_template" />
        </Group>
        <Group label={t("agent.tools")} columns={1} pane={AGENT_TOOLS_TAB} savedOnly>
          <Field name="mcp_tools" resolve={(values) => {
            const nativeReadsOnly = booleanField(values, "native_read_tools_only");
            return {
              ...toolFieldAccess(values),
              filters: nativeReadsOnly ? NATIVE_READ_TOOLS : undefined,
              description: `${t(nativeReadsOnly ? "agent.nativeReadToolsOnly" : "agent.toolRuntimeEligibility")} ${t("agent.toolDataAccess")}`,
            };
          }} />
          <Field name="mcp_servers" description={t("agent.mcpServersDescription")}
            resolve={toolFieldAccess} showWhen={showsAdditionalToolSettings} />
          <Field name="resource_reader" description={t("agent.resourceReaderDescription")}
            resolve={toolFieldAccess} showWhen={(values) => showsAdditionalToolSettings(values) && booleanField(values, "runs_in_process")} />
        </Group>
        <Group label={t("agent.provisioningInputs")} columns={2}>
          <Field name="service_inputs" widget="json" />
          <Field name="workspace_inputs" widget="json" />
        </Group>
        <Group columns={1}>
          <Field name="is_template" />
        </Group>
      </Form>
    </ResourceList>
  );
}

export function AgentsPage(): React.ReactElement {
  return <AgentResourceListPage isTemplate={false} />;
}

export function TemplatesPage(): React.ReactElement {
  return <AgentResourceListPage isTemplate />;
}
