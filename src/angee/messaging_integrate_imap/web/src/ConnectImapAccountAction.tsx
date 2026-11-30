import {
  ConnectWithAccountAction,
  useConnectWithAccountQuery,
  type ConnectWithAccountVariables,
} from "@angee/integrate";
import { CHANNEL_MODEL, useMessagingT } from "@angee/messaging";
import { useAuthoredMutation, type AuthoredMutateOptions } from "@angee/refine";
import { useRecordChromeContextMaybe } from "@angee/ui";
import * as React from "react";

import { ConnectImapAccount, ImapAccountProviders } from "./documents";

/**
 * Read a mailbox with one of the person's OAuth accounts: one connect verb per
 * provider whose server reads mail over IMAP (`imap_account_providers`, Google's
 * among them). On the Channels toolbar it creates a channel; on an IMAP channel
 * it points that channel at the chosen account, which also switches a channel
 * signed in with a password. The provider supplies the server and the scope, so
 * nothing is typed; the account choice and "Connect another account" (the
 * provider's account chooser, asking for its mail scope) are integrate's.
 */
export function ConnectImapAccountAction(): React.ReactElement {
  const t = useMessagingT();
  const channelId = useRecordChromeContextMaybe()?.recordId ?? null;
  const providers = useConnectWithAccountQuery(ImapAccountProviders);
  const [connect] = useAuthoredMutation(ConnectImapAccount, { invalidateModels: [CHANNEL_MODEL] });
  const connectMailbox = React.useCallback(
    (variables: ConnectWithAccountVariables, options: AuthoredMutateOptions) =>
      connect({ ...variables, id: channelId }, options),
    [connect, channelId],
  );
  const inPlace = channelId !== null;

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
            title={t(inPlace ? "channel.imap.account.switchTitle" : "channel.imap.account.title", values)}
            description={t(inPlace ? "channel.imap.account.switchDescription" : "channel.imap.account.description", values)}
            errorFallback={t("channel.imap.account.error")}
            connect={connectMailbox}
          />
        );
      })}
    </>
  );
}
