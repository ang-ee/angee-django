import { rowPublicId, useResourceInvalidates, type Row } from "@angee/metadata";
import { type DocumentType } from "@angee/gql/console";
import { useAuthoredMutation } from "@angee/refine";
import { Button, Glyph, errorMessage, useRecordChromeContext, useToast } from "@angee/ui";
import { useRouterState } from "@tanstack/react-router";
import * as React from "react";

import { ConnectIntegration } from "../documents";
import { useIntegrateT } from "../i18n";
import { INTEGRATION_CONNECTION_FIELDS, INTEGRATION_MODEL } from "../IntegrationLifecycleActions";
import { connectCallbackRedirectUri } from "./redirects";
import { useOAuthAuthorization, type OAuthAuthorizationStart } from "./use-oauth-authorization";

export type OAuthConnectPayload = NonNullable<
  DocumentType<typeof ConnectIntegration>["connect_integration"]
>;

/** What a connect start answers: the authorization facts, a refusal, or an integration attached without one. */
export type ConnectStartPayload = OAuthAuthorizationStart & { error?: string | null; attached?: boolean | null };

type RedirectInput = { redirectUri: string; next: string };
type StartResult = Promise<ConnectStartPayload | null | undefined>;
type ConnectLabels = {
  next: string;
  label?: string;
  connectedTitle?: string;
  startErrorTitle?: string;
  onConnected?: () => void;
  disabled?: boolean;
};

/** Existing callers own selection; record callers opt into server-projected readiness. */
export type ConnectOAuthButtonProps = ConnectLabels & (
  | { row: Row; start: (input: RedirectInput & { id: string }) => StartResult }
  | { row?: undefined; start: (input: RedirectInput) => StartResult }
);

/** The record's Connect verb over the shared browser-authorization ceremony. */
export function ConnectOAuthButton(props: ConnectOAuthButtonProps): React.ReactElement | null {
  const t = useIntegrateT();
  const toast = useToast();
  const { authorize, completing } = useOAuthAuthorization();
  const [starting, setStarting] = React.useState(false);
  const label = props.label ?? t(props.row?.is_reconnect_required === true ? "connect.reconnect" : "connect.action");
  const successTitle = props.connectedTitle ?? t("connect.connected");
  const failureTitle = props.startErrorTitle ?? t("connect.startError");

  if (props.row && (!rowPublicId(props.row) || props.row.can_connect !== true)) return null;

  async function connect(): Promise<void> {
    setStarting(true);
    try {
      const redirect = { redirectUri: connectCallbackRedirectUri(), next: props.next };
      const result = props.row
        ? await props.start({ ...redirect, id: rowPublicId(props.row)! })
        : await props.start(redirect);
      if (result?.error) throw new Error(result.error);
      const connected = result?.attached ? true : await authorize(result ?? {}, label);
      if (connected) {
        props.onConnected?.();
        toast.success({ title: successTitle });
      }
    } catch (error) {
      toast.danger({ title: label, description: errorMessage(error, failureTitle) });
    } finally {
      setStarting(false);
    }
  }

  return <Button type="button" size="sm" variant="primary"
    disabled={props.disabled} loading={starting || completing} onClick={() => { void connect(); }}>
    <Glyph name="link" />{label}
  </Button>;
}

/**
 * Where a redirect-back provider returns once an account connected: the page the
 * user started the connect from, a record's or a list's. The one "return here"
 * of integrate's connect verbs, record Connect and connect-with-account alike.
 */
export function useConnectReturnHref(): string {
  return useRouterState({ select: (state) => state.location.href });
}

/** The record Connect verb's container child id at the Integration parent's `#actions`. */
export const INTEGRATION_CONNECT_ACTION_ID = "integrate.connection.connect";

/** Public facts used by record-based connect and lifecycle actions. */
export const CONNECT_RECORD_FIELDS = [...INTEGRATION_CONNECTION_FIELDS, "can_connect"] as const;

/**
 * The saved integration record's OAuth Connect verb, read "Reconnect" once its
 * grant needs new consent. integrate contributes it at the MTI parent's
 * `#actions`, so every subtype's record page offers it; the server's
 * `can_connect` decides whether it shows, and the consent re-attaches the same
 * record when it names the account the record is bound to.
 */
export function ConnectIntegrationAction(): React.ReactElement | null {
  const context = useRecordChromeContext();
  const here = useConnectReturnHref();
  const models = React.useMemo(() => [context.resource, INTEGRATION_MODEL], [context.resource]);
  const invalidates = useResourceInvalidates(models);
  const [connect] = useAuthoredMutation(ConnectIntegration, { invalidateModels: models, invalidates });
  if (!context.record || context.formReadOnly) return null;
  return <ConnectOAuthButton row={context.record} disabled={context.actionsBlocked} next={here}
    start={async ({ id, redirectUri, next }) =>
      (await connect({ resource: context.resource, id, redirectUri, next }))?.connect_integration}
  />;
}

export { parseManualCode } from "./use-oauth-authorization";
