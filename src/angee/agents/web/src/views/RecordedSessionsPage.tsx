import * as React from "react";
import { StorageUploadTasks, useStorageT } from "@angee/storage";
import { Column, Facet, Field, Form, Group, List, ResourceList, useRouteHref, type ResourceListProps } from "@angee/ui";

import { AGENT_SESSION_MODEL } from "../documents";
import { useAgentsT } from "../i18n";
import { RecordedConversation } from "./RecordedConversation";
import { RefusedSessionFiles } from "./RefusedSessionFiles";
import { SessionUploadButtons, useSessionTools, useSessionUpload } from "./SessionUpload";

/** Conversations imported from other AI tools. A subagent's is reached from the one that started it. */
export function RecordedSessionsPage(): React.ReactElement {
  const storageT = useStorageT();
  const { uploads, upload } = useSessionUpload();
  return (
    <div className="flex h-full min-h-0 flex-col">
      {uploads.tasks.length > 0 ? <StorageUploadTasks uploads={uploads} t={storageT} /> : null}
      <RefusedSessionFiles />
      <div className="min-h-0 flex-1">
        <RecordedSessions toolbarActions={<SessionUploadButtons upload={upload} />} />
      </div>
    </div>
  );
}

function RecordedSessions({ parentId, toolbarActions }: {
  parentId?: string; toolbarActions?: ResourceListProps["toolbarActions"];
}): React.ReactElement {
  const t = useAgentsT();
  const routeHref = useRouteHref();
  const embedded = parentId !== undefined;
  const baseFilter = React.useMemo<NonNullable<ResourceListProps["baseFilter"]>>(() => ({
    recorded: { exact: true }, parent: parentId === undefined ? { isNull: true } : { exact: parentId },
  }), [parentId]);
  const tools = useSessionTools();
  const filterOptions = React.useMemo<NonNullable<ResourceListProps["filterOptions"]>>(() => tools.map((tool) => ({
    id: `tool:${tool.value}`, label: tool.label, group: t("recorded.tool"), filter: { tool: { exact: tool.value } },
  })), [tools, t]);
  const search = React.useMemo<NonNullable<ResourceListProps["search"]>>(() => ({
    box: true,
    shortcuts: [
      { kind: "text", field: "workspace_path", label: t("recorded.workspace") },
      { kind: "clause", field: "last_activity_at", label: t("recorded.lastActivity") },
    ],
  }), [t]);
  return (
    <ResourceList resource={AGENT_SESSION_MODEL} hideCreate placement="inline" routed={!embedded}
      scope={embedded ? "local" : undefined} baseFilter={baseFilter} filterOptions={filterOptions}
      search={embedded ? undefined : search} toolbarActions={toolbarActions}
      rowHref={embedded ? (row) => routeHref("agents.recorded-session", { id: String(row.id) }) ?? "" : undefined}
      defaultRecordTab={embedded ? undefined : "conversation"}
      recordTabs={embedded ? undefined : [
        { id: "conversation", label: t("recorded.conversation"),
          render: ({ recordId }) => <RecordedConversation key={recordId} sessionId={recordId} /> },
        { id: "subagents", label: t("recorded.subagents"),
          render: ({ recordId }) => <RecordedSessions parentId={recordId} /> },
      ]}>
      <List resource={AGENT_SESSION_MODEL} order={{ last_activity_at: "DESC" }}
        emptyContent={t(embedded ? "recorded.noSubagents" : "recorded.empty")}>
        <Facet field="workspace_path" label={t("recorded.workspace")} />
        <Column field="title" />
        <Column field="workspace_path" header={t("recorded.workspace")} />
        <Column field="vcs_ref" header={t("recorded.branch")} />
        <Column field="started_at" header={t("recorded.started")} />
        <Column field="last_activity_at" header={t("recorded.lastActivity")} />
      </List>
      <Form resource={AGENT_SESSION_MODEL} readOnly>
        <Field name="title" title />
        <Group columns={2}>
          <Field name="workspace_path" label={t("recorded.workspace")} />
          <Field name="vcs_ref" label={t("recorded.branch")} showWhen={(row) => Boolean(row.vcs_ref)} />
          <Field name="started_at" label={t("recorded.started")} />
          <Field name="last_activity_at" label={t("recorded.lastActivity")} />
          <Field name="user" />
          <Field name="parent" label={t("recorded.parent")} showWhen={(row) => Boolean(row.parent)} />
        </Group>
        <Group label={t("recorded.usage")} columns={1} collapsible defaultOpen={false}>
          <Field name="usage" label={t("recorded.usage")} widget="json" />
        </Group>
      </Form>
    </ResourceList>
  );
}
