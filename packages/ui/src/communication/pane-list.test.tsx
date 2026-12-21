// @vitest-environment happy-dom
// @vitest-environment-options {"settings":{"navigation":{"disableMainFrameNavigation":true,"disableChildPageNavigation":true}}}
import { fireEvent, render, screen, within } from "@testing-library/react";
import type { MouseEvent } from "react";
import { expect, test, vi } from "vitest";

import { InAppLinkProvider } from "../lib/in-app-link";
import { PaneLabel, PaneLabelAction, PaneRow, PaneRows, PaneRowsSkeleton } from "./pane-list";

test.each([false, true])("href rows compose native navigation and preload, with a leading control: %s", (leading) => {
  vi.useFakeTimers();
  try {
    const navigate = vi.fn();
    const preload = vi.fn();
    render(<InAppLinkProvider navigate={navigate} preload={{ preload, delay: 50 }}>
      <PaneRow title="Record" href="/records/7" leading={leading ? <input type="checkbox" aria-label="Select" /> : undefined} />
    </InAppLinkProvider>);
    const link = screen.getByRole("link", { name: "Record" });
    for (const modifier of [{ metaKey: true }, { ctrlKey: true }, { button: 1 }]) {
      expect(fireEvent.click(link, modifier)).toBe(true);
    }
    expect(navigate).not.toHaveBeenCalled();
    fireEvent.mouseEnter(link);
    vi.advanceTimersByTime(50);
    expect(preload).toHaveBeenCalledExactlyOnceWith("/records/7");
    expect(fireEvent.click(link)).toBe(false);
    expect(navigate).toHaveBeenCalledExactlyOnceWith("/records/7");
  } finally { vi.useRealTimers(); }
});

test("a row's own click runs before its link is followed, and may keep the page", () => {
  const navigate = vi.fn();
  const beside = vi.fn((event: MouseEvent<HTMLElement>) => event.preventDefault());
  render(<InAppLinkProvider navigate={navigate}><PaneRow title="File" href="/files/7" onClick={beside} /></InAppLinkProvider>);
  const link = screen.getByRole("link", { name: "File" });
  // The link still names the record's page for a copied link or a new tab.
  expect(link.getAttribute("href")).toBe("/files/7");
  expect(fireEvent.click(link)).toBe(false);
  expect(beside).toHaveBeenCalledOnce();
  expect(navigate).not.toHaveBeenCalled();
});

test("rows without a destination or action remain readable and non-interactive", () => {
  const open = vi.fn();
  render(<><PaneRow title="Unavailable route" /><PaneRow title="Inspect" onOpen={open} /></>);
  expect(screen.getByText("Unavailable route").closest("button, a")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Inspect" }));
  expect(open).toHaveBeenCalledOnce();
});

test("an empty reason is no reason: the row stays available", () => {
  const open = vi.fn();
  render(<PaneRow title="Ada" onOpen={open} disabledReason="" />);
  const row = screen.getByRole("button", { name: "Ada" });
  expect(row.hasAttribute("aria-disabled")).toBe(false);
  fireEvent.click(row);
  expect(open).toHaveBeenCalledOnce();
});

test("an unavailable row is listed with its whole reason, reachable by keyboard, and does nothing", () => {
  const open = vi.fn(), navigate = vi.fn();
  const reason = "Already connected as the calendar source of another workspace";
  render(<InAppLinkProvider navigate={navigate}>
    <PaneRow title="Ada" verb="Use" onOpen={open} disabledReason={reason} />
    <PaneRow title="Record" href="/records/7" disabled />
  </InAppLinkProvider>);

  // The reason describes the control rather than joining its name, and wraps instead of truncating.
  const refused = screen.getByRole("button", { name: "Ada", description: reason });
  expect(refused.getAttribute("aria-disabled")).toBe("true");
  expect(refused.hasAttribute("disabled")).toBe(false);
  expect(screen.getByText(reason).className).not.toContain("truncate");
  refused.focus();
  expect(document.activeElement).toBe(refused);
  fireEvent.click(refused);
  expect(open).not.toHaveBeenCalled();
  // No verb tooltip and no hover fill on a row nothing happens on.
  expect(refused.getAttribute("title")).toBeNull();
  expect(refused.parentElement?.className).not.toContain("hover:");

  // A disabled destination is not a link.
  expect(screen.queryByRole("link", { name: "Record" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Record" }));
  expect(navigate).not.toHaveBeenCalled();
});

test("primary hints do not displace row text and secondary controls stay independent", () => {
  const open = vi.fn(), related = vi.fn();
  render(<><PaneRow title="Sender" detail={0} verb="Results" onOpen={open} />
    <PaneRow title="File" onOpen={open} verb={<button onClick={related}>3 uses</button>} /></>);
  expect(screen.queryByText("Results")).toBeNull();
  expect(screen.getByRole("button", { name: "Sender · 0" }).title).toBe("Results");
  fireEvent.click(screen.getByRole("button", { name: "3 uses" }));
  expect(related).toHaveBeenCalledOnce();
  expect(open).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "3 uses" }).parentElement?.className).not.toContain("opacity-0");
});

test("a named row is a group holding its control and verb; unnamed rows add no role", () => {
  const open = vi.fn(), details = vi.fn();
  render(<>
    <PaneRow aria-label="Conversation: Ada" title="Ada" onOpen={open} verb={<button onClick={details}>Details</button>} />
    <PaneRow title="Grace" onOpen={open} />
    <PaneRow aria-label="" title="Linus" onOpen={open} />
  </>);
  const row = screen.getByRole("group", { name: "Conversation: Ada" });
  // The row's control keeps the name its content gives it.
  fireEvent.click(within(row).getByRole("button", { name: "Ada" }));
  expect(open).toHaveBeenCalledOnce();
  fireEvent.click(within(row).getByRole("button", { name: "Details" }));
  expect(details).toHaveBeenCalledOnce();
  // Without a name, or with an empty one, a row stays a plain row.
  expect(screen.getAllByRole("group")).toHaveLength(1);
  expect(screen.getByRole("button", { name: "Linus" }).parentElement?.hasAttribute("aria-label")).toBe(false);
});

test("a named label is found as its list item; its text and verb are unchanged", () => {
  render(<PaneRows>
    <PaneLabel aria-label="Files group" count={2} action={<PaneLabelAction icon="upload">Upload</PaneLabelAction>}>Files</PaneLabel>
    <PaneLabel aria-label="">Today</PaneLabel>
    <PaneLabel>Yesterday</PaneLabel>
  </PaneRows>);
  const files = screen.getByRole("listitem", { name: "Files group" });
  expect(files.textContent).toContain("Files");
  within(files).getByRole("button", { name: "Upload" });
  for (const text of ["Today", "Yesterday"]) {
    expect(screen.getByText(text).closest("li")?.hasAttribute("aria-label")).toBe(false);
  }
});

test("outbound rows preserve native new-tab navigation", () => {
  const navigate = vi.fn();
  render(<InAppLinkProvider navigate={navigate}>
    <PaneRow title="Provider" href="https://example.test/source" target="_blank" rel="noopener" />
  </InAppLinkProvider>);
  const link = screen.getByRole("link");
  expect(link.getAttribute("target")).toBe("_blank");
  expect(fireEvent.click(link)).toBe(true);
  expect(navigate).not.toHaveBeenCalled();
});

test("pending pane rows keep the row geometry under one status and render no visible copy", () => {
  render(<PaneRowsSkeleton loadingLabel="Loading results" rowCount={3} />);
  const status = screen.getByRole("status");
  expect(status.textContent).toBe("Loading results");
  const rows = [...status.children].filter((child) => child.getAttribute("aria-hidden") === "true");
  expect(rows).toHaveLength(3);
  // Each row keeps the pane row's box: a leading glyph, then the title and second lines.
  for (const row of rows) {
    expect(row.className).toContain("px-2 py-2");
    expect(row.querySelectorAll(".rounded-full")).toHaveLength(3);
  }
  expect(screen.queryAllByText(/\S/, { ignore: ".sr-only, script, style" })).toEqual([]);
});
