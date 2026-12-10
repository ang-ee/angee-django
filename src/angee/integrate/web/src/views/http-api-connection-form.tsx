import type { ReactElement } from "react";
import { Field, Form, registerForm, type RegisteredFormProps } from "@angee/ui";

export const HTTP_API_CONNECTION_MODEL = "integrate.HttpApiConnection";

/** An HTTP API connection: its credential, base URL, allowed hosts and where a static token's key goes. */
function HttpApiConnectionForm({ resource: _resource, ...props }: RegisteredFormProps): ReactElement {
  return (
    <Form {...props} resource={HTTP_API_CONNECTION_MODEL}>
      <Field name="display_name" title />
      <Field name="owner" />
      <Field name="credential" />
      <Field name="base_url" />
      <Field name="allowed_hosts" widget="tagInput" />
      <Field name="api_key_header" />
      <Field name="api_key_query" />
      <Field name="lifecycle" widget="statusbar" status readOnly />
    </Form>
  );
}

/** Registered eagerly from the addon index; the lazily routed page composes it. */
export const httpApiConnectionForm = registerForm(HTTP_API_CONNECTION_MODEL, HttpApiConnectionForm);
