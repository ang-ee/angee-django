import { containerChildren } from "@angee/app/testing";
import { CHANNEL_MODEL } from "@angee/messaging";
import { expectChannelVerbsScoped, expectValidChannelBridgeAddon } from "@angee/messaging/testing";
import { describe, expect, test } from "vitest";

import messagingIntegrateImap from "./index";

describe("messaging_integrate_imap addon manifest", () => {
  test("satisfies the channel-bridge invariants and scopes its verbs to IMAP rows", () => {
    expect(() => expectValidChannelBridgeAddon(messagingIntegrateImap)).not.toThrow();
    expect(() => expectChannelVerbsScoped(messagingIntegrateImap, "imap")).not.toThrow();
  });

  test("declares the typed-server and the account connects as two toolbar children", () => {
    expect(containerChildren(messagingIntegrateImap, "messaging.channels#toolbar").map(([id]) => id)).toEqual([
      "messaging-integrate-imap.connect",
      "messaging-integrate-imap.connect-account",
    ]);
  });

  test("waits for the server's admission before either sign-in verb renders", () => {
    const verbs = containerChildren(messagingIntegrateImap, `${CHANNEL_MODEL}#actions-menu`);
    expect(verbs.find(([id]) => id === "messaging-integrate-imap.account")?.[1]).toMatchObject({
      impl: "imap",
      requiredFields: ["can_choose_credential"],
    });
    expect(verbs.find(([id]) => id === "messaging-integrate-imap.credential")?.[1]).toMatchObject({
      impl: "imap",
      requiredFields: ["can_disconnect", "can_choose_credential"],
    });
  });
});
