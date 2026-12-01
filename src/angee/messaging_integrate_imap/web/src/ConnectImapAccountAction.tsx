import {
  ConnectWithAccountAction,
  useConnectWithAccountQuery,
  type ConnectWithAccountVariables,
} from "@angee/integrate";
import { CHANNEL_MODEL, useMessagingT } from "@angee/messaging";
import { useAuthoredMutation, type AuthoredMutateOptions } from "@angee/refine";
import { useRecordChromeContext } from "@angee/ui";
import * as React from "react";

import { ConnectImapAccount, ImapAccountProviders, UpdateImapChannelAccount } from "./documents";

/**
 * The models an account's listed refusal reads besides the user's credentials: "Already connected" counts the
 * other channels, so a create or a switch reloads the list.
 */
const ACCOUNT_FACT_MODELS = [CHANNEL_MODEL] as const;

/**
 * Create a mailbox channel read with one of the person's OAuth accounts: one
 * Channels-toolbar verb per provider whose server reads mail over IMAP
 * (`imap_account_providers`, Google's among them). The provider supplies the
 * server and the scope, so nothing is typed; the account choice and "Connect
 * another account" (the provider's account chooser, asking for its mail scope,
 * then back to this page) are integrate's.
 */
export function ConnectImapAccountAction(): React.ReactElement {
  const t = useMessagingT();
  const providers = useConnectWithAccountQuery(ImapAccountProviders, undefined, { models: ACCOUNT_FACT_MODELS });
  const [connect] = useAuthoredMutation(ConnectImapAccount, { invalidateModels: [CHANNEL_MODEL] });

  return (
    <>
      {(providers.data?.imap_account_providers ?? []).map((provider) => {
        const values = { provider: provider.label };
        return (
          <ConnectWithAccountAction
            key={provider.vendor}
            facts={provider}
            onConnected={providers.onConnected}
            label={t("channel.imap.account.button", values)}
            title={t("channel.imap.account.title", values)}
            description={t("channel.imap.account.description", values)}
            errorFallback={t("channel.imap.account.error")}
            connect={connect}
          />
        );
      })}
    </>
  );
}

/**
 * Sign this IMAP channel in with one of its owner's OAuth accounts instead,
 * which switches a channel signed in with a password; "Update credential" goes
 * back. Shown only where the server admits the owner's choice of what the
 * channel signs in with (`can_choose_credential`), so nothing is read before it is.
 * Its accounts are this channel's (`imap_account_providers(id:)`): each one the
 * channel cannot take is listed with why (the account it stays bound to, one
 * another channel reads), never refused only once chosen.
 */
export function SwitchImapAccountAction(): React.ReactElement | null {
  const { recordId, record } = useRecordChromeContext();
  if (record?.can_choose_credential !== true) return null;
  return <SwitchImapAccountVerbs channelId={recordId} />;
}

function SwitchImapAccountVerbs({ channelId }: { channelId: string }): React.ReactElement {
  const t = useMessagingT();
  const providers = useConnectWithAccountQuery(ImapAccountProviders, { id: channelId }, { models: ACCOUNT_FACT_MODELS });
  const [update] = useAuthoredMutation(UpdateImapChannelAccount, { invalidateModels: [CHANNEL_MODEL] });
  const signIn = React.useCallback(
    (variables: ConnectWithAccountVariables, options: AuthoredMutateOptions) =>
      update({ ...variables, id: channelId }, options),
    [update, channelId],
  );
  return (
    <>
      {(providers.data?.imap_account_providers ?? []).map((provider) => {
        const values = { provider: provider.label };
        return (
          <ConnectWithAccountAction
            key={provider.vendor}
            facts={provider}
            onConnected={providers.onConnected}
            label={t("channel.imap.account.switchButton", values)}
            glyph="auth"
            title={t("channel.imap.account.switchTitle", values)}
            description={t("channel.imap.account.switchDescription", values)}
            errorFallback={t("channel.imap.account.error")}
            connect={signIn}
            successMessage={(result) => result?.update_imap_channel_account?.message ?? undefined}
          />
        );
      })}
    </>
  );
}
