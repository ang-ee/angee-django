// @vitest-environment happy-dom

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const sdk = vi.hoisted(() => ({
  chrome: { recordId: "rec_1", record: { source_file: { id: "fil_1" } } as Record<string, unknown> | null },
  search: {} as Record<string, unknown>,
  setActiveTab: vi.fn(),
  setCollapsed: vi.fn(),
}));

vi.mock("@angee/ui", async (original) => ({
  ...(await original<typeof import("@angee/ui")>()),
  useRecordChromeContext: () => sdk.chrome,
  useChatter: () => ({ setActiveTab: sdk.setActiveTab, setCollapsed: sdk.setCollapsed }),
  useRouteSearch: () => sdk.search,
  useResourceRecordHrefLookup: () => (model: string, id: string) => model === "storage.File" ? `/storage/${id}` : undefined,
  // The band portals into its pane's toolbar row; here its content stands where it is declared.
  PaneToolbar: ({ actions }: { actions?: ReactNode }) => <div>{actions}</div>,
}));
vi.mock("./views/FilePreview", async (original) => ({
  ...(await original<typeof import("./views/FilePreview")>()),
  FileRecordPreview: ({ id, page }: { id: string; page?: number | null }) => <span>Preview of {id} on page {String(page)}</span>,
}));

import { FILE_BESIDE_TAB, FileBesideControl, fileBesideTab } from "./FileBeside";

beforeEach(() => {
  sdk.chrome = { recordId: "rec_1", record: { source_file: { id: "fil_1" } } };
  sdk.search = {};
  sdk.setActiveTab.mockReset();
  sdk.setCollapsed.mockReset();
});
afterEach(cleanup);

const view = { pathname: "/records/rec_1", params: { id: "rec_1" }, view: { kind: "record" as const, type: "example/record", sqid: "rec_1" } };

test("the drill-in shows the named file on the page the address names for it, and takes references to files", () => {
  expect(fileBesideTab.content).toMatchObject({ strip: false, fill: true, target: { model: "storage.File", references: true } });
  sdk.search = { previewPage: "fil_1:2" };
  render(<>{fileBesideTab.content.render?.(view, { target: "fil_1" })}</>);
  expect(screen.getByText("Preview of fil_1 on page 2")).toBeTruthy();
  expect(screen.getByRole("link", { name: "Open file page" }).getAttribute("href")).toBe("/storage/fil_1");
});

test("a page named for another file is not this file's page, and no target is no pane", () => {
  sdk.search = { previewPage: "fil_other:2" };
  render(<>{fileBesideTab.content.render?.(view, { target: "fil_1" })}</>);
  expect(screen.getByText("Preview of fil_1 on page null")).toBeTruthy();
  expect(fileBesideTab.content.render?.(view, undefined)).toBeNull();
});

test("on a first visit the control opens the record's file as the form's own default", () => {
  render(<FileBesideControl field="source_file" />);
  expect(sdk.setActiveTab).toHaveBeenCalledExactlyOnceWith(FILE_BESIDE_TAB, { target: "fil_1", replace: true });
  expect(sdk.setCollapsed).toHaveBeenCalledWith(false);
});

test("it opens once for a record, and again for the next record", () => {
  const { rerender } = render(<FileBesideControl field="source_file" />);
  // The address now names the drill-in the control opened; the same record asks nothing more.
  sdk.search = { chatterTab: FILE_BESIDE_TAB, chatterTarget: "fil_1" };
  rerender(<FileBesideControl field="source_file" />);
  // The person picks another side-panel tab, and the control is told nothing about it.
  sdk.search = { chatterTab: "timeline" };
  rerender(<FileBesideControl field="source_file" />);
  expect(sdk.setActiveTab).toHaveBeenCalledOnce();
  // Another record starts without the aside's keys.
  sdk.chrome = { recordId: "rec_2", record: { source_file: "fil_2" } };
  sdk.search = {};
  rerender(<FileBesideControl field="source_file" />);
  expect(sdk.setActiveTab).toHaveBeenLastCalledWith(FILE_BESIDE_TAB, { target: "fil_2", replace: true });
});

test("a side-panel tab the address already names wins, and the control still opens the file when pressed", () => {
  sdk.search = { chatterTab: "workflows.run", chatterTarget: "run_1" };
  render(<FileBesideControl field="source_file" label="Document" />);
  expect(sdk.setActiveTab).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Document" }));
  expect(sdk.setActiveTab).toHaveBeenCalledExactlyOnceWith(FILE_BESIDE_TAB, { target: "fil_1", replace: false });
  expect(sdk.setCollapsed).toHaveBeenCalledWith(false);
});

test("a record without the file has no control and opens nothing", () => {
  sdk.chrome = { recordId: "rec_1", record: { source_file: null } };
  const { container } = render(<FileBesideControl field="source_file" />);
  expect(container.innerHTML).toBe("");
  expect(sdk.setActiveTab).not.toHaveBeenCalled();
});
