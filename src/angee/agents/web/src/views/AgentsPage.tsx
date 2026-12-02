import * as React from "react";
import type {
  Row,
} from "@angee/metadata";
import { useOne, type BaseRecord, type HttpError, } from "@refinedev/core";
import {
  Column, ErrorBanner, InlineEmpty, LoadingPanel, ResourceList, Field, Form, Group, List, type RecordTabDescriptor } from "@angee/ui";
import {
  useModelMetadata,
} from "@angee/metadata";
import {
  refineFieldsFromPaths,
  useAuthoredQuery,
} from "@angee/refine";
import {
  refineResourceName,
} from "@angee/metadata";
import { usePrincipalAccessRecordTab } from "@angee/iam";

import { useAgentsT } from "../i18n";
import { AGENT_LIFECYCLE_FIELDS, AGENT_MODEL as MODEL, useAgentInstantiateAction, useAgentLifecycleActions } from "./agent-actions";
import { booleanField } from "./agent-record";
import { AgentChat } from "./AgentChat";
import { AgentProvisioning } from "./AgentProvisioning";
import { AgentCataloguePermissions, type AgentChatView } from "../documents";

// (`sqid` is not a GraphQL field — the agent's public id is carried by `id` for
// the view envelope; see below.)
const CHAT_FIELDS = ["id", "can_chat"] as const;
const CREATE_PERMISSION = `${MODEL}#create`;

function canDeleteAgent(record: Row): boolean {
  return booleanField(record, "can_delete");
}

/**
 * The agent detail's Chat tab: the agent's ACP chat when the record allows chat.
 */
function AgentChatPanel({ agentId }: { agentId: string }): React.ReactElement {
  const t = useAgentsT();
  const metadata = useModelMetadata(MODEL);
  const resource = metadata?.resource ?? null;
  const fields = React.useMemo(
    () => refineFieldsFromPaths([...CHAT_FIELDS]),
    [],
  );
  const run = useOne<RowRecord, HttpError>({
    resource: refineResourceName(resource),
    id: agentId,
    dataProviderName: resource?.schemaName,
    meta: { fields },
    queryOptions: {
      enabled: Boolean(agentId) && resource !== null,
    },
  });
  if (run.query.isPending) return <LoadingPanel />;
  if (run.query.error) return <ErrorBanner description={run.query.error.message} />;
  const record = (run.result as Row | undefined) ?? null;
  if (!booleanField(record, "can_chat")) {
    return <InlineEmpty icon="agent" label={t("agent.chatUnavailable")} />;
  }
  const view: AgentChatView = { kind: "record", type: "agents/agent", sqid: agentId };
  return <AgentChat agentId={agentId} view={view} />;
}

type RowRecord = BaseRecord & Row;

// Translated copy resolved at a component's render top level (where hooks belong)
// and threaded into the plain `agentResourceListPage` builder below.
interface AgentLabels {
  eyebrowAgent: string;
  eyebrowTemplate: string;
  modelTemplates: string;
  provisioningInputs: string;
  tabService: string;
  tabWorkspace: string;
  tabChat: string;
}

function useAgentLabels(): AgentLabels {
  const t = useAgentsT();
  return {
    eyebrowAgent: t("agent.eyebrow"),
    eyebrowTemplate: t("agent.eyebrowTemplate"),
    modelTemplates: t("agent.modelTemplates"),
    provisioningInputs: t("agent.provisioningInputs"),
    tabService: t("agent.tabService"),
    tabWorkspace: t("agent.tabWorkspace"),
    tabChat: t("agent.tabChat"),
  };
}

// One model, two list tabs. Templates create personal instances. Agents carry
// the lifecycle actions and the Service/Workspace/Chat tabs.
function AgentResourceListPage({
  isTemplate,
}: {
  isTemplate: boolean;
}): React.ReactElement {
  const labels = useAgentLabels();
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
          label: labels.tabService,
          render: ({ recordId }) => <AgentProvisioning agentId={recordId} pane="service" />,
        },
        {
          id: "workspace",
          label: labels.tabWorkspace,
          render: ({ recordId }) => <AgentProvisioning agentId={recordId} pane="workspace" />,
        },
        {
          id: "chat",
          label: labels.tabChat,
          render: ({ recordId }) => <AgentChatPanel agentId={recordId} />,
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
      returning={
        isTemplate
          ? ["permissions"]
          : ["permissions", "lifecycle", "runtime_status", "workspace", "service", ...AGENT_LIFECYCLE_FIELDS, "assignment_subject"]
      }
    >
      <List resource={MODEL} pageSize={50}>
        <Column field="name" />
        <Column field="lifecycle" widget="statusBadge" />
        <Column field="runtime_status" />
        <Column field="updated_at" />
      </List>
      <Form resource={MODEL} eyebrow={isTemplate ? labels.eyebrowTemplate : labels.eyebrowAgent} deleteVisibleWhen={isTemplate ? undefined : canDeleteAgent}>
        {isTemplate ? instantiateAction : lifecycleActions}
        <Field name="name" title />
        <Field name="lifecycle" widget="statusbar" status readOnly />
        {/* Description then instructions lead the Overview tab as full-width
            textareas; `body={false}` keeps `description` a normal field rather than
            the form's auto-detected body. */}
        <Group columns={1}>
          <Field name="description" widget="textarea" body={false} />
        </Group>
        <Group columns={1}>
          <Field name="instructions" widget="textarea" body={false} />
        </Group>
        <Group label={labels.modelTemplates} columns={2}>
          <Field name="model" />
          <Field name="inference_credential" />
          <Field name="runtime_class" />
          <Field name="workspace_template" />
        </Group>
        <Group label={labels.provisioningInputs} columns={2}>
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
