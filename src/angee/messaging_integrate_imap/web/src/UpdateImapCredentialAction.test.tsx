// @vitest-environment happy-dom
import { render } from "@testing-library/react";
import type { ComponentProps } from "react";
import { expect, test, vi } from "vitest";
import type { ConditionalMutationButton, ConditionalMutationButtonContext } from "@angee/integrate";

const props = vi.hoisted(() => vi.fn());
vi.mock("@angee/integrate", async (original) => ({
  ...await original<typeof import("@angee/integrate")>(),
  ConditionalMutationButton: (value: ComponentProps<typeof ConditionalMutationButton>) => { props(value); return null; },
}));
import { UpdateImapCredentialAction, canSignInWithPassword } from "./UpdateImapCredentialAction";

test("IMAP replacement sends passwords through the shared transient action and password widget", () => {
  render(<UpdateImapCredentialAction />);
  expect(props).toHaveBeenCalledWith(expect.objectContaining({
    field: "update_imap_channel_credential", transient: true, when: canSignInWithPassword,
    args: expect.arrayContaining([
      expect.objectContaining({ name: "password", widget: "password", autoComplete: "new-password" }),
    ]),
  }));
});

test("shows only where the server admits the owner's choice of sign-in, on a connected or paused channel", () => {
  const context = (record: Record<string, unknown>) => ({ record }) as unknown as ConditionalMutationButtonContext;

  expect(canSignInWithPassword(context({ can_disconnect: true, can_choose_credential: true }))).toBe(true);
  // A writer who is not the owner: the server refuses `sign_in_with_password`, so the verb is not offered.
  expect(canSignInWithPassword(context({ can_disconnect: true, can_choose_credential: false }))).toBe(false);
  expect(canSignInWithPassword(context({ can_disconnect: false, can_choose_credential: true }))).toBe(false);
});
