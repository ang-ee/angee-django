import type { ReactElement } from "react";
import { Field, Form, Group, registerForm, useImplConfigFields, type RegisteredFormProps } from "@angee/ui";
import { IntegrationSyncFields, useIntegrationSyncAction } from "@angee/integrate";

import { useNotionT } from "./i18n";

export const NOTION_CONNECTION_MODEL = "knowledge_integrate_notion.NotionConnection";

/** Compose credentials, lifecycle actions and synchronization from their shared owners. */
function NotionConnectionForm({ resource: _resource, ...props }: RegisteredFormProps): ReactElement {
  const t = useNotionT();
  const implConfig = useImplConfigFields(NOTION_CONNECTION_MODEL, "backend_class");
  const sync = useIntegrationSyncAction("sync_notion_connection", t("action.sync"));
  return (
    <Form {...props} resource={NOTION_CONNECTION_MODEL}>
      <Field name="display_name" title />
      <Field name="owner" />
      <Field name="backend_class" />
      <Field name="credential" />
      <Field name="vault" readOnly />
      <Field name="rewrite_page_links" />
      <Field name="lifecycle" widget="statusbar" status readOnly />
      <Field name="runtime_status" widget="statusBadge" readOnly />
      <Field name="last_error" readOnly />
      {IntegrationSyncFields({ label: t("group.sync") })}
      <Group label={t("group.mappings")} columns={1} collapsible defaultOpen={false}>
        <Field name="config" widget="json" showWhen={(values) => !implConfig.hasSchema(values.backend_class)} />
        {implConfig.fields.map((field) => <Field key={field.name} {...field} />)}
      </Group>
      {sync}
    </Form>
  );
}

export const notionConnectionForm = registerForm(NOTION_CONNECTION_MODEL, NotionConnectionForm);
