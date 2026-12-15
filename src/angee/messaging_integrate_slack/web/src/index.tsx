import { defineChannelPollBridgeAddon } from "@angee/messaging";

import { ConnectSlackChannelAction } from "./ConnectSlackChannelAction";
import { enMessagingSlackMessages } from "./i18n";
import { SET_SLACK_APP_TOKEN_FIELDS, SetSlackAppTokenAction } from "./SetSlackAppTokenAction";

const messagingIntegrateSlack = defineChannelPollBridgeAddon({
  id: "messaging-integrate-slack",
  key: "slack",
  sequence: 24,
  connectAction: <ConnectSlackChannelAction />,
  i18n: { messaging: enMessagingSlackMessages },
  recordActions: [
    {
      id: "messaging-integrate-slack.app-token",
      sequence: 25,
      requiredFields: SET_SLACK_APP_TOKEN_FIELDS,
      content: <SetSlackAppTokenAction />,
    },
  ],
});

export default messagingIntegrateSlack;
