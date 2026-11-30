import * as React from "react";
import { Action, Column, ResourceList, Field, Form, Group, List, useEnumOptions, useImplPrefill, useRecordAction, useRecordActionMutation, useRouteHref, type RecordActionRunner } from "@angee/ui";
import type { ActionFieldName } from "@angee/gql/console/actions";

import { useIntegrateT } from "../../i18n";
import { useConnectAccountStart } from "../ConnectAccountButton";
import { connectCallbackRedirectUri } from "../redirects";
import { useOAuthAuthorization } from "../use-oauth-authorization";

const MODEL = "integrate.OAuthClient";

const providerList = (
  <List resource={MODEL}>
    <Column field="slug" />
    <Column field="display_name" />
    <Column field="environment" />
    <Column field="is_enabled" />
    <Column field="configuration_state" />
  </List>
);

// The registration owner's readiness rule (`OAuthClient.configuration_state`)
// admits discovery-backed endpoints, which the connect flow resolves at startup.
// It is no form field, so the form reads it (`returning`) for this predicate.
function canConnectAccount(record: Record<string, unknown>): boolean {
  return record.configuration_state === "ready";
}
const CONNECT_READS = ["configuration_state"];

function fieldString(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

/** OAuth connect providers (full CRUD plus discovery and account connect). */
export function ProvidersPage(): React.ReactElement {
  const t = useIntegrateT();
  const routeHref = useRouteHref();
  const connectAccountStart = useConnectAccountStart();
  const { authorize } = useOAuthAuthorization();
  // Fill and persist transport endpoints from the client's discovery URL.
  const [discover] = useRecordActionMutation<ActionFieldName>(
    "discover_oauth_endpoints",
    { defaultMessage: t("providers.discover.done") },
  );

  const connectById = React.useCallback<RecordActionRunner>(
    async (id, ctx) => {
      if (typeof window === "undefined") return;
      const payload = await connectAccountStart({
        id,
        redirectUri: connectCallbackRedirectUri(),
        next: routeHref("integrate.accounts"),
      });
      if (!payload?.authorize_url) {
        throw new Error(payload?.error ?? t("providers.connect.startError"));
      }
      // Redirect-back providers take the browser away; manual ones finish in the shared prompt.
      if (payload.mode !== "manual") {
        await authorize(payload, t("providers.action.connect"));
        return t("providers.connect.redirecting");
      }
      if (!(await authorize(payload, t("providers.action.connect")))) return;
      ctx.refresh();
      return t("providers.connect.connected");
    },
    [authorize, connectAccountStart, routeHref, t],
  );
  const connect = useRecordAction(connectById, { refresh: false });

  // Provider type is an ImplClassField (Google / Generic OIDC / Generic OAuth);
  // picking one seeds the client's defaults (endpoints/scopes/icon) on create via
  // the server-side ImplDefaultsMixin. useEnumOptions lower-cases the write value.
  const providerTypeOptions = useEnumOptions(MODEL, "provider_type");
  const providerTypePrefill = useImplPrefill(MODEL, "provider_type");

  return (
    <ResourceList resource={MODEL} placement="inline" routed>
      {providerList}
      <Form resource={MODEL} returning={CONNECT_READS}>
        <Field name="display_name" title />
        <Group label={t("providers.group.client")} columns={2}>
          <Field
            name="provider_type"
            widget="select"
            options={providerTypeOptions}
            prefill={providerTypePrefill}
            createOnly
          />
          {/* Slug widget: derives live from the display name (the `title` field)
              while creating, until edited. Editable on its own afterwards. */}
          <Field name="slug" widget="slug" />
          <Field name="icon" />
          <Field name="environment" />
          <Field name="client_id" />
          <Field name="client_secret" />
          {/* Why a stored client ID or secret cannot work (`OAuthClient.client_credential_problem`); it never quotes them. */}
          <Field name="client_credential_problem" label={t("providers.clientCredentialProblem")} readOnly widget="textarea"
            showWhen={(record) => typeof record.client_credential_problem === "string"} />
        </Group>
        <Group label={t("providers.group.endpoints")} columns={2}>
          <Field name="discovery_url" />
          <Field name="issuer" />
          <Field name="jwks_uri" />
          <Field name="authorize_endpoint" />
          <Field name="token_endpoint" />
          <Field name="revoke_endpoint" />
          <Field name="userinfo_endpoint" />
          <Field name="token_request_format" />
          <Field name="token_endpoint_auth_method" />
          <Field name="manual_redirect_uri" />
        </Group>
        <Group label={t("providers.group.behavior")} columns={2}>
          <Field name="is_enabled" />
          <Field name="supports_refresh" />
          <Field name="refresh_rotates" />
          <Field name="supports_pkce" />
          <Field name="max_refresh_age_seconds" />
        </Group>
        <Group label={t("providers.group.scopes")} columns={2}>
          <Field name="default_scopes" widget="tagInput" />
          <Field name="scopes_catalogue" widget="tagInput" />
        </Group>
        <Group label={t("providers.group.claims")} columns={2}>
          <Field name="external_id_claim" />
          <Field name="email_claim" />
          <Field name="display_name_claim" />
          <Field name="avatar_url_claim" />
          <Field name="token_identity_keys" widget="tagInput" />
        </Group>
        <Group label={t("providers.group.oauthMetadata")} columns={2}>
          <Field name="authorize_params" />
          <Field name="token_params" />
        </Group>
        <Action
          id="discover"
          placement="menu"
          label={t("providers.action.discover")}
          run={discover}
          visibleWhen={(record) => fieldString(record.discovery_url) !== ""}
        />
        <Action
          id="connect"
          primary
          label={t("providers.action.connect")}
          run={connect}
          visibleWhen={canConnectAccount}
        />
      </Form>
    </ResourceList>
  );
}
