// @vitest-environment happy-dom
import { cleanup, render } from "@testing-library/react";
import type { ComponentProps } from "react";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import type { ConnectWithAccountAction } from "@angee/integrate";

type ActionProps = ComponentProps<typeof ConnectWithAccountAction>;

const mocks = vi.hoisted(() => ({
  actions: [] as ActionProps[],
  record: null as { recordId: string } | null,
  mutate: vi.fn(async () => ({ connect_imap_account: { id: "int_mail" } })),
  onConnected: vi.fn(),
  providers: [] as Array<Record<string, unknown>>,
}));

// Transport fixtures only: the generated documents of a host may lag this worktree.
vi.mock("./documents", () => ({
  ImapAccountProviders: { kind: "Document", definitions: [] },
  ConnectImapAccount: { kind: "Document", definitions: [] },
}));

vi.mock("@angee/integrate", async (original) => ({
  ...await original<typeof import("@angee/integrate")>(),
  ConnectWithAccountAction: (props: ActionProps) => { mocks.actions.push(props); return null; },
  useConnectWithAccountQuery: () => ({
    data: { imap_account_providers: mocks.providers },
    onConnected: mocks.onConnected,
  }),
}));

vi.mock("@angee/refine", async (original) => ({
  ...await original<typeof import("@angee/refine")>(),
  useAuthoredMutation: () => [mocks.mutate, { fetching: false }],
}));

vi.mock("@angee/ui", async (importOriginal) => {
  const { createUiTestModule } = await import("@angee/ui/testing");
  return createUiTestModule(importOriginal, { useRecordChromeContextMaybe: () => mocks.record });
});

vi.mock("@angee/messaging", () => ({
  CHANNEL_MODEL: "messaging.Channel",
  useMessagingT: () => (key: string, values?: Record<string, unknown>) =>
    values?.provider ? `${key}:${String(values.provider)}` : key,
}));

import { ConnectImapAccountAction } from "./ConnectImapAccountAction";

const google = {
  vendor: "google",
  label: "Google",
  oauth_client: "clt_google",
  oauth_scopes: ["https://mail.google.com/"],
  accounts: [
    { id: "crd_ada", display_name: "ada@gmail.com", blocked_reason: null },
    { id: "crd_grace", display_name: "grace@gmail.com", blocked_reason: null },
  ],
};

describe("ConnectImapAccountAction", () => {
  beforeEach(() => {
    mocks.actions = [];
    mocks.record = null;
    mocks.providers = [google];
    mocks.mutate.mockClear();
  });
  afterEach(cleanup);

  test("offers one connect verb per provider, with its accounts and its mail scope", () => {
    render(<ConnectImapAccountAction />);

    expect(mocks.actions).toHaveLength(1);
    expect(mocks.actions[0]).toMatchObject({
      facts: google,
      returnRoute: "messaging.channels",
      onConnected: mocks.onConnected,
      label: "channel.imap.account.button:Google",
      title: "channel.imap.account.title:Google",
    });
  });

  test("on the Channels toolbar the chosen account creates a channel", async () => {
    render(<ConnectImapAccountAction />);

    await mocks.actions[0]!.connect({ credentialId: "crd_grace" }, {});

    expect(mocks.mutate).toHaveBeenCalledWith({ credentialId: "crd_grace", id: null }, {});
  });

  test("on an IMAP channel the chosen account repoints that channel", async () => {
    mocks.record = { recordId: "int_mail" };
    render(<ConnectImapAccountAction />);

    expect(mocks.actions[0]).toMatchObject({ title: "channel.imap.account.switchTitle:Google" });
    await mocks.actions[0]!.connect({ credentialId: "crd_ada" }, {});

    expect(mocks.mutate).toHaveBeenCalledWith({ credentialId: "crd_ada", id: "int_mail" }, {});
  });

  test("renders nothing while no provider reads mail over IMAP", () => {
    mocks.providers = [];
    const { container } = render(<ConnectImapAccountAction />);

    expect(mocks.actions).toHaveLength(0);
    expect(container.innerHTML).toBe("");
  });
});
