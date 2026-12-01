// @vitest-environment happy-dom
import { cleanup, render } from "@testing-library/react";
import type { ComponentProps } from "react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import type { ConnectWithAccountAction } from "@angee/integrate";
import type { DocumentData } from "@angee/refine";

import type { ImapAccountProviders } from "./documents";

type ActionProps = ComponentProps<typeof ConnectWithAccountAction>;
type Provider = DocumentData<typeof ImapAccountProviders>["imap_account_providers"][number];

const mocks = vi.hoisted(() => ({
  actions: new Map<string, ActionProps>(),
  record: null as { recordId: string; record: Record<string, unknown> | null } | null,
  create: vi.fn(async () => ({ connect_imap_account: { id: "int_new" } })),
  update: vi.fn(async () => ({ update_imap_channel_account: { ok: true, message: "Signed in with ada." } })),
  queried: vi.fn(),
  onConnected: vi.fn(),
  providers: [] as Provider[],
}));

// Transport fixtures for this package's documents.
vi.mock("./documents", () => ({
  ImapAccountProviders: { kind: "Document", definitions: [], name: "ImapAccountProviders" },
  ConnectImapAccount: { kind: "Document", definitions: [], name: "ConnectImapAccount" },
  UpdateImapChannelAccount: { kind: "Document", definitions: [], name: "UpdateImapChannelAccount" },
}));

vi.mock("@angee/integrate", async (original) => ({
  ...await original<typeof import("@angee/integrate")>(),
  // The last render's props, per provider: the action's own key.
  ConnectWithAccountAction: (props: ActionProps) => {
    const { facts } = props;
    if (!facts || !("vendor" in facts) || typeof facts.vendor !== "string") {
      throw new Error("The action did not receive an IMAP account provider.");
    }
    mocks.actions.set(facts.vendor, props);
    return null;
  },
  useConnectWithAccountQuery: (document: unknown, variables: unknown, options: unknown) => {
    mocks.queried(document, variables, options);
    return { data: { imap_account_providers: mocks.providers }, onConnected: mocks.onConnected };
  },
}));

vi.mock("@angee/refine", async (original) => ({
  ...await original<typeof import("@angee/refine")>(),
  useAuthoredMutation: (document: { name: string }) => [
    document.name === "ConnectImapAccount" ? mocks.create : mocks.update,
    { fetching: false },
  ],
}));

vi.mock("@angee/ui", async (importOriginal) => {
  const { createUiTestModule } = await import("@angee/ui/testing");
  return createUiTestModule(importOriginal, {
    useRecordChromeContext: () => {
      if (mocks.record === null) throw new Error("outside a record");
      return mocks.record;
    },
  });
});

vi.mock("@angee/messaging", () => ({
  CHANNEL_MODEL: "messaging.Channel",
  useMessagingT: () => (key: string, values?: Record<string, unknown>) =>
    values?.provider ? `${key}:${String(values.provider)}` : key,
}));

import { ConnectImapAccountAction, SwitchImapAccountAction } from "./ConnectImapAccountAction";

function provider(vendor: string, label: string): Provider {
  return {
    vendor,
    label,
    oauth_client: `clt_${vendor}`,
    oauth_scopes: [`https://${vendor}.example/mail`],
    accounts: [{ id: `crd_${vendor}`, display_name: `ada@${vendor}.example`, blocked_reason: null }],
  };
}

const google = provider("google", "Google");
const microsoft = provider("microsoft", "Microsoft");

describe("ConnectImapAccountAction", () => {
  beforeEach(() => {
    mocks.actions.clear();
    mocks.record = null;
    mocks.providers = [google, microsoft];
    mocks.create.mockClear();
    mocks.update.mockClear();
    mocks.queried.mockClear();
  });
  afterEach(cleanup);

  test("offers one create verb per provider, each with its own accounts and mail scope", () => {
    render(<ConnectImapAccountAction />);

    // A new channel's accounts, reloaded as channels change: "Already connected" counts them.
    expect(mocks.queried).toHaveBeenCalledWith(
      expect.objectContaining({ name: "ImapAccountProviders" }), undefined, { models: ["messaging.Channel"] },
    );
    expect([...mocks.actions.keys()]).toEqual(["google", "microsoft"]);
    expect(mocks.actions.get("google")).toMatchObject({
      facts: google,
      onConnected: mocks.onConnected,
      label: "channel.imap.account.button:Google",
      title: "channel.imap.account.title:Google",
    });
    expect(mocks.actions.get("microsoft")).toMatchObject({ facts: microsoft, label: "channel.imap.account.button:Microsoft" });
  });

  test("the chosen account creates a channel", async () => {
    render(<ConnectImapAccountAction />);

    await mocks.actions.get("google")!.connect({ credentialId: "crd_google" }, {});

    expect(mocks.create).toHaveBeenCalledExactlyOnceWith({ credentialId: "crd_google" }, {});
    expect(mocks.update).not.toHaveBeenCalled();
  });

  test("renders nothing while no provider reads mail over IMAP", () => {
    mocks.providers = [];
    const { container } = render(<ConnectImapAccountAction />);

    expect(mocks.actions.size).toBe(0);
    expect(container.innerHTML).toBe("");
  });
});

describe("SwitchImapAccountAction", () => {
  beforeEach(() => {
    mocks.actions.clear();
    mocks.providers = [google];
    mocks.create.mockClear();
    mocks.update.mockClear();
    mocks.queried.mockClear();
  });
  afterEach(cleanup);

  test("is hidden, and reads nothing, unless the server admits the person's choice of sign-in", () => {
    for (const admitted of [false, undefined]) {
      mocks.record = { recordId: "int_mail", record: { can_choose_credential: admitted } };
      const { container } = render(<SwitchImapAccountAction />);
      expect(container.innerHTML).toBe("");
      cleanup();
    }

    expect(mocks.queried).not.toHaveBeenCalled();
    expect(mocks.actions.size).toBe(0);
  });

  test("lists this channel's accounts, signs it in with the chosen one, and says so", async () => {
    mocks.record = { recordId: "int_mail", record: { can_choose_credential: true } };
    render(<SwitchImapAccountAction />);

    // The channel's own facts: each account it cannot take carries why.
    expect(mocks.queried).toHaveBeenCalledWith(
      expect.objectContaining({ name: "ImapAccountProviders" }), { id: "int_mail" }, { models: ["messaging.Channel"] },
    );
    const action = mocks.actions.get("google")!;
    expect(action).toMatchObject({
      label: "channel.imap.account.switchButton:Google",
      glyph: "auth",
      title: "channel.imap.account.switchTitle:Google",
    });
    const result = await action.connect({ credentialId: "crd_google" }, {});

    expect(mocks.update).toHaveBeenCalledExactlyOnceWith({ credentialId: "crd_google", id: "int_mail" }, {});
    expect(mocks.create).not.toHaveBeenCalled();
    expect(action.successMessage?.(result)).toBe("Signed in with ada.");
  });
});
