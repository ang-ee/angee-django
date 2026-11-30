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

/** The channels list's record route, which a switch returns to after "Connect another account". */
const CHANNEL_RECORD_ROUTE = "messaging.channels.record";

/**
 * Create a mailbox channel read with one of the person's OAuth accounts: one
 * Channels-toolbar verb per provider whose server reads mail over IMAP
 * (`imap_account_providers`, Google's among them). The provider supplies the
 * server and the scope, so nothing is typed; the account choice and "Connect
 * another account" (the provider's account chooser, asking for its mail scope)
 * are integrate's.
 */
export function ConnectImapAccountAction(): React.ReactElement {
  const t = useMessagingT();
  const providers = useConnectWithAccountQuery(ImapAccountProviders);
  const [connect] = useAuthoredMutation(ConnectImapAccount, { invalidateModels: [CHANNEL_MODEL] });

  return (
    <>
      {(providers.data?.imap_account_providers ?? []).map((provider) => {
        const values = { provider: provider.label };
        return (
          <ConnectWithAccountAction
            key={provider.vendor}
            facts={provider}
            returnRoute="messaging.channels"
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
 */
export function SwitchImapAccountAction(): React.ReactElement | null {
  const { recordId, record } = useRecordChromeContext();
  if (record?.can_choose_credential !== true) return null;
  return <SwitchImapAccountVerbs channelId={recordId} />;
}

function SwitchImapAccountVerbs({ channelId }: { channelId: string }): React.ReactElement {
  const t = useMessagingT();
  const providers = useConnectWithAccountQuery(ImapAccountProviders);
  const [update] = useAuthoredMutation(UpdateImapChannelAccount, { invalidateModels: [CHANNEL_MODEL] });
  const signIn = React.useCallback(
    (variables: ConnectWithAccountVariables, options: AuthoredMutateOptions) =>
      update({ ...variables, id: channelId }, options),
    [update, channelId],
  );
  const returnParams = React.useMemo(() => ({ id: channelId }), [channelId]);

  return (
    <>
      {(providers.data?.imap_account_providers ?? []).map((provider) => {
        const values = { provider: provider.label };
        return (
          <ConnectWithAccountAction
            key={provider.vendor}
            facts={provider}
            returnRoute={CHANNEL_RECORD_ROUTE}
            returnParams={returnParams}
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
