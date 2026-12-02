import * as React from "react";
import { rowValueAtPath, type Row } from "@angee/metadata";
import {
  ServiceLogs, ServiceRow, WorkspaceSources, WorkspaceRow, useWorkspaceStatus, type WorkspaceStatusResult, } from "@angee/operator/runtime";
import { ErrorBanner, LoadingPanel, textRoleVariants } from "@angee/ui";

import { useAgentsT } from "../i18n";
import { agentInstanceKind, agentLifecycle, agentRuntime, booleanField, stringField, type AgentInstanceKind } from "./agent-record";

export type AgentProvisioningPane = "service" | "workspace";

/**
 * Service/workspace runtime panel for one agent. The form toolbar owns lifecycle
 * actions; these record tabs report the rendered operator state.
 */
export function AgentProvisioning({
  agent,
  pane,
}: {
  agent: Row | null;
  pane: AgentProvisioningPane;
}): React.ReactElement {
  const t = useAgentsT();
  if (!agent) return <LoadingPanel loadingLabel={t("provisioning.loading")} density="inline" />;
  const workspace = stringField(agent, "workspace");
  const service = stringField(agent, "service");
  const lifecycle = agentLifecycle(agent);
  const active = isLifecycleActive(lifecycle);
  const expectsService = booleanField(agent, "expects_service");
  const missingRenderedInstances =
    agentRuntime(agent) === "RUNNING" && (!workspace || (expectsService && !service));
  const showRuntime = active || Boolean(workspace) || missingRenderedInstances;
  const hasWorkspaceTemplate = Boolean(rowValueAtPath(agent, "workspace_template.path"));
  const conflictKind = agentInstanceKind(agent);
  const conflictName = stringField(agent, "conflict_name");

  // No poll: `agents.Agent` declares `changes(Agent, field="agentChanged")`, so the
  // record auto-invalidates live through the change subscription; workspace state
  // streams over `onWorkspaceStatusChange` and service logs over the `ServiceLogs`
  // socket.

  return (
    <div className="flex flex-col gap-5">
      <ErrorBanner description={stringField(agent, "last_error") || null} />
      {conflictName && conflictKind ? (
        <ConflictingInstance kind={conflictKind} name={conflictName} pane={pane} />
      ) : null}
      {showRuntime ? (
        <AgentOperatorRuntime
          pane={pane}
          service={service}
          lifecycle={lifecycle}
          workspace={workspace}
        />
      ) : conflictName ? null : (
        <div className="flex flex-col items-start gap-2">
          <p className={textRoleVariants({ role: "meta" })}>
            {t("provisioning.intro")}
          </p>
          {!hasWorkspaceTemplate ? (
            <p className={textRoleVariants({ role: "meta" })}>
              {t("provisioning.needsTemplate")}
            </p>
          ) : null}
        </div>
      )}
    </div>
  );
}

/**
 * The conflicting instance the last provision found, shown read-only so it can be
 * inspected before choosing Adopt, Replace or Deprovision. Only read-only operator
 * views compose here: the operator's row components carry destroy buttons that
 * would bypass the agent's own verification.
 */
function ConflictingInstance({
  kind,
  name,
  pane,
}: {
  kind: AgentInstanceKind;
  name: string;
  pane: AgentProvisioningPane;
}): React.ReactElement {
  const t = useAgentsT();
  return (
    <section className="flex flex-col gap-4">
      <p className={textRoleVariants({ role: "description" })}>{t(`provisioning.conflict.${kind}`, { name })}</p>
      {kind === "workspace" && pane === "workspace" ? <ConflictingWorkspace name={name} /> : null}
      {kind === "service" && pane === "service" ? (
        <ServiceLogs name={name} title={t("provisioning.conflictLogs")} />
      ) : null}
    </section>
  );
}

function ConflictingWorkspace({ name }: { name: string }): React.ReactElement {
  const t = useAgentsT();
  const { status, error } = useWorkspaceStatus(name);
  return (
    <>
      <ErrorBanner description={error?.message ?? null} />
      <WorkspaceSources
        emptyContent={t("provisioning.workspaceSourcesEmpty")}
        sources={status?.sources ?? []}
        title={t("provisioning.conflictSources")}
      />
    </>
  );
}

function AgentOperatorRuntime({
  pane,
  service,
  lifecycle,
  workspace,
}: {
  pane: AgentProvisioningPane;
  service: string;
  lifecycle: string;
  workspace: string;
}): React.ReactElement {
  const { status, error } = useWorkspaceStatus(workspace);

  return pane === "service" ? (
    <ServiceRuntimeView
      error={error}
      service={service}
    />
  ) : (
    <WorkspaceRuntimeView
      error={error}
      status={status}
      workspace={workspace}
      lifecycleStatus={lifecycle}
    />
  );
}

function WorkspaceRuntimeView({
  error,
  lifecycleStatus,
  status,
  workspace,
}: {
  error: WorkspaceStatusResult["error"];
  lifecycleStatus: string;
  status: WorkspaceStatusResult["status"];
  workspace: string;
}): React.ReactElement {
  const t = useAgentsT();
  const sources = status?.sources ?? [];
  const workspaceError = status?.error ?? "";

  return (
    <div className="flex flex-col gap-4">
      <ErrorBanner description={error?.message ?? null} />
      {workspace ? (
        <WorkspaceRow
          emptyContent={t("provisioning.activityWaiting")}
          name={workspace}
        />
      ) : (
        <p className={textRoleVariants({ role: "meta" })}>
          {isLifecycleActive(lifecycleStatus)
            ? t("provisioning.activityWaiting")
            : t("provisioning.none")}
        </p>
      )}
      {workspaceError ? <ErrorBanner description={workspaceError} /> : null}
      <WorkspaceSources
        emptyContent={t("provisioning.workspaceSourcesEmpty")}
        sources={sources}
        title={t("provisioning.workspaceSources")}
      />
    </div>
  );
}

function ServiceRuntimeView({
  error,
  service,
}: {
  error: WorkspaceStatusResult["error"];
  service: string;
}): React.ReactElement {
  const t = useAgentsT();

  return (
    <div className="flex flex-col gap-4">
      <ErrorBanner description={error?.message ?? null} />
      {service ? (
        <>
          <ServiceRow
            emptyContent={t("provisioning.activityWaitingService")}
            name={service}
          />
          <ServiceLogs name={service} title={t("provisioning.serviceLogs")} />
        </>
      ) : (
        <p className={textRoleVariants({ role: "meta" })}>
          {t("provisioning.activityWaitingService")}
        </p>
      )}
    </div>
  );
}

function isLifecycleActive(status: string | null | undefined): boolean {
  return ["PROVISIONING", "DEPROVISIONING"].includes((status ?? "").toUpperCase());
}
