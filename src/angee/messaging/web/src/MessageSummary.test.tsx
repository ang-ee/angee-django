// @vitest-environment happy-dom
import { cleanup, render, screen } from "@testing-library/react";
import { createUiTestProviders } from "@angee/ui/testing";
import { afterEach, expect, test, vi } from "vitest";
import { MessagePaneRow, MessageSummary, type MessageSummaryData } from "./MessageSummary";

const { Provider, clearClients } = createUiTestProviders();
afterEach(() => { cleanup(); clearClients(); });

const stub: MessageSummaryData = {
  preview: null, title: null, created_at: null, sent_at: null, starred: null,
  sender: null, channel: null, platform: null, thread: null,
};

test("an unreadable message row shows the locked unavailable presentation without navigation or caller actions", () => {
  const open = vi.fn();
  render(<MessagePaneRow message={stub} href="/messages/hidden" onOpen={open} onOpenConversation={open}
    verb={<button onClick={open}>Read</button>} detail="Private account" sub="Private preview" />, { wrapper: Provider });
  expect(screen.getByText("Message body is unavailable.")).toBeTruthy();
  expect(screen.queryAllByRole("button")).toEqual([]);
  expect(screen.queryAllByRole("link")).toEqual([]);
  expect(screen.queryByText(/Private/)).toBeNull();
  expect(open).not.toHaveBeenCalled();
});

test("an unreadable list summary uses the same unavailable presentation", () => {
  render(<MessageSummary message={stub} />, { wrapper: Provider });
  expect(screen.getByText("Message body is unavailable.")).toBeTruthy();
  expect(screen.queryByText("Unknown sender")).toBeNull();
});

test("a readable message with an empty preview keeps its navigation", () => {
  render(<MessagePaneRow message={{ ...stub, preview: "", created_at: "2026-10-01T10:00:00Z", title: "Empty message" }}
    href="/messages/empty" />, { wrapper: Provider });
  expect(screen.getByRole("link", { name: /Empty message/ }).getAttribute("href")).toBe("/messages/empty");
  expect(screen.queryByText("Message body is unavailable.")).toBeNull();
});
