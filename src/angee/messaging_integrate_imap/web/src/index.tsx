import { defineChannelPollBridgeAddon } from "@angee/messaging";

import { ConnectImapAccountAction, SwitchImapAccountAction } from "./ConnectImapAccountAction";
import { ConnectImapChannelAction } from "./ConnectImapChannelAction";
import { enMessagingImapMessages } from "./i18n";
import { ImportImapSampleAction } from "./ImportImapSampleAction";
import { PrepareImapNewMailAction } from "./PrepareImapNewMailAction";
import { UPDATE_IMAP_CREDENTIAL_FIELDS, UpdateImapCredentialAction } from "./UpdateImapCredentialAction";

const messagingIntegrateImap = defineChannelPollBridgeAddon({
  id: "messaging-integrate-imap",
  key: "imap",
  sequence: 10,
  connectAction: <ConnectImapChannelAction />,
  connectActions: [{ id: "messaging-integrate-imap.connect-account", sequence: 11, content: <ConnectImapAccountAction /> }],
  i18n: { messaging: enMessagingImapMessages },
  recordActions: [
    {
      id: "messaging-integrate-imap.account",
      sequence: 15,
      requiredFields: ["can_choose_credential"],
      content: <SwitchImapAccountAction />,
    },
    {
      id: "messaging-integrate-imap.credential",
      sequence: 20,
      requiredFields: UPDATE_IMAP_CREDENTIAL_FIELDS,
      content: <UpdateImapCredentialAction />,
    },
    { id: "messaging-integrate-imap.new-mail", sequence: 30, content: <PrepareImapNewMailAction /> },
    { id: "messaging-integrate-imap.sample", sequence: 40, content: <ImportImapSampleAction /> },
  ],
});

export default messagingIntegrateImap;
