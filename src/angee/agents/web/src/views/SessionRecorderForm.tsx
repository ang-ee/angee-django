import * as React from "react";
import { IntegrationSyncFields, useIntegrationSyncAction } from "@angee/integrate";
import { Action, Field, Form, Group, registerForm, useEnumOptions, useImplPrefill, useRecordActionMutation, type RegisteredFormProps } from "@angee/ui";
import type { ActionFieldName } from "@angee/gql/console/actions";

import { SESSION_RECORDER_MODEL } from "../documents";
import { useAgentsT } from "../i18n";

/** Point a recorder at the storage drive whose files it reads. */
function SessionRecorderForm({ resource: _resource, ...props }: RegisteredFormProps): React.ReactElement {
  const t = useAgentsT();
  const backendOptions = useEnumOptions(SESSION_RECORDER_MODEL, "backend_class");
  const prefill = useImplPrefill(SESSION_RECORDER_MODEL, "backend_class");
  const sync = useIntegrationSyncAction("import_recorded_sessions", t("recorder.import"));
  const [reimport] = useRecordActionMutation<ActionFieldName>("reimport_recorded_sessions");
  return (
    <Form {...props} resource={SESSION_RECORDER_MODEL}>
      <Field name="display_name" title />
      <Group label={t("recorder.source")} columns={2}>
        <Field name="owner" />
        <Field name="backend_class" widget="select" options={backendOptions} prefill={prefill} prefillPreserveDirty createOnly />
        <Field name="vendor" />
        <Field name="drive" description={t("recorder.driveHint")} />
        <Field name="lifecycle" widget="statusbar" status />
        <Field name="runtime_status" widget="statusBadge" readOnly />
        <Field name="last_error" readOnly showWhen={(row) => Boolean(row.last_error)} />
      </Group>
      {IntegrationSyncFields({ label: t("recorder.sync") })}
      {sync}
      <Action id="reimport" label={t("recorder.reimport")} icon="refresh" run={reimport} />
    </Form>
  );
}

export const sessionRecorderForm = registerForm(SESSION_RECORDER_MODEL, SessionRecorderForm);
