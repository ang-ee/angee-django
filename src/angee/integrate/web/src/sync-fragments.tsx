import { useIntegrateT } from "./i18n";
import type { ActionFieldName } from "@angee/gql/console/actions";
import {
  Action,
  Column,
  Field,
  Group,
  useRecordActionMutation,
} from "@angee/ui";
import type { ReactElement, ReactNode } from "react";

export type IntegrationSyncFieldName =
  | "open_failure_count"
  | "is_syncing"
  | "sync_status"
  | "sync_activity"
  | "sync_observed_count"
  | "sync_record_count"
  | "scheduled_sync_at"
  | "sync_stage"
  | "sync_error"
  | "sync_progress"
  | "last_sync_summary"
  | "last_sync_items"
  | "last_sync_completed_at";

export interface IntegrationSyncFragmentOptions {
  fields?: readonly IntegrationSyncFieldName[];
  labels?: Partial<Record<IntegrationSyncFieldName, ReactNode>>;
}

export interface IntegrationSyncFieldsOptions extends IntegrationSyncFragmentOptions {
  label: ReactNode;
}

const DEFAULT_SYNC_FIELDS: readonly IntegrationSyncFieldName[] = [
  "sync_status",
  "sync_activity",
  "sync_observed_count",
  "sync_record_count",
  "open_failure_count",
  "scheduled_sync_at",
  "sync_stage",
  "sync_error",
  "sync_progress",
  "last_sync_summary",
  "last_sync_items",
  "last_sync_completed_at",
];

const SYNC_FIELD_LABELS: Partial<Record<IntegrationSyncFieldName, string>> = {
  sync_status: "sync.status",
  sync_activity: "sync.activity",
  sync_observed_count: "sync.observedCount",
  sync_record_count: "sync.currentCount",
  open_failure_count: "streams.openFailures",
  scheduled_sync_at: "sync.nextSync",
  sync_stage: "sync.runStage",
  last_sync_items: "sync.lastRunItems",
  last_sync_completed_at: "sync.lastCompleted",
};

/** Declarative integration runtime fields shared by every integration subtype. */
export function IntegrationSyncFields({
  label,
  fields = DEFAULT_SYNC_FIELDS,
  labels,
}: IntegrationSyncFieldsOptions): ReactElement {
  const t = useIntegrateT();
  const diagnostics: readonly IntegrationSyncFieldName[] = fields.filter((name) => name === "sync_progress" || name === "last_sync_summary");
  const primary = fields.filter((name) => !diagnostics.includes(name));
  const field = (name: IntegrationSyncFieldName) => {
    const message = SYNC_FIELD_LABELS[name];
    return <Field key={name} name={name}
      label={labels?.[name] ?? (message ? t(message) : undefined)} widget={syncWidget(name)} readOnly />;
  };
  return <>
    <Group label={label} columns={2}>{primary.map(field)}</Group>
    {diagnostics.length ? <Group label={t("sync.diagnostics")} columns={1} collapsible defaultOpen={false}>
      {diagnostics.map(field)}
    </Group> : null}
  </>;
}

/** Declarative integration runtime columns with the same status presentation. */
export function IntegrationSyncColumns({
  fields = ["sync_status", "open_failure_count", "last_sync_completed_at"],
  labels,
}: IntegrationSyncFragmentOptions = {}): readonly ReactElement[] {
  return fields.map((name) => {
    const message = SYNC_FIELD_LABELS[name];
    return (
      <Column
        key={name}
        field={name}
        header={labels?.[name] ?? (message ? <SyncColumnLabel message={message} /> : undefined)}
        widget={syncWidget(name)}
      />
    );
  });
}

/** One record-scoped sync action backed by the standard action mutation owner. */
export function useIntegrationSyncAction(
  action: ActionFieldName,
  label: ReactNode,
): ReactElement {
  const [sync] = useRecordActionMutation<ActionFieldName>(action);
  return <Action id="sync" label={label} icon="refresh" run={sync} />;
}

function SyncColumnLabel({ message }: { message: string }): ReactElement {
  const t = useIntegrateT();
  return <>{t(message)}</>;
}

function syncWidget(name: IntegrationSyncFieldName): string | undefined {
  if (name === "sync_progress" || name === "last_sync_summary") return "json";
  if (name === "sync_status" || name === "sync_stage") return "statusBadge";
  if (name === "is_syncing") return "booleanBadge";
  return undefined;
}
