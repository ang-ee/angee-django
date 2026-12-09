import type { ReactElement } from "react";
import { Column, Field, Form, List, ResourceList, registerForm, type RegisteredFormProps } from "@angee/ui";

export const HTTP_API_CONNECTION_MODEL = "integrate.HttpApiConnection";

/** A saved credential for one HTTP API, with its base URL and allowed hosts. */
function HttpApiConnectionForm({ resource: _resource, ...props }: RegisteredFormProps): ReactElement {
  return (
    <Form {...props} resource={HTTP_API_CONNECTION_MODEL}>
      <Field name="display_name" title />
      <Field name="owner" />
      <Field name="credential" />
      <Field name="base_url" />
      <Field name="allowed_hosts" widget="tagInput" />
      <Field name="lifecycle" widget="statusbar" status readOnly />
      <Field name="last_error" readOnly />
    </Form>
  );
}

export const httpApiConnectionForm = registerForm(HTTP_API_CONNECTION_MODEL, HttpApiConnectionForm);

/** Use the native resource collection and record form for HTTP API connections. */
export function HttpApiConnectionsPage(): ReactElement {
  return (
    <ResourceList resource={HTTP_API_CONNECTION_MODEL} form={httpApiConnectionForm} placement="inline" routed>
      <List resource={HTTP_API_CONNECTION_MODEL}>
        <Column field="display_name" />
        <Column field="base_url" />
        <Column field="lifecycle" widget="statusBadge" />
      </List>
    </ResourceList>
  );
}
