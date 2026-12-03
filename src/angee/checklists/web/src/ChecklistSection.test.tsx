// @vitest-environment happy-dom

import { cleanup, render, screen } from "@testing-library/react";
import { createUiTestProviders } from "@angee/ui/testing";
import { afterEach, expect, test } from "vitest";

import { ChecklistSection } from "./index";

const { Provider, clearClients } = createUiTestProviders();
afterEach(() => { cleanup(); clearClients(); });

const LOADING = "Loading checks…";

test.each([
  ["unread", undefined, false],
  ["being read", undefined, true],
  ["read again while absent", null, true],
] as const)("a checklist %s says it is loading and not that nothing was checked", (_case, checklist, isFetching) => {
  render(<Provider><ChecklistSection checklist={checklist} isFetching={isFetching} /></Provider>);
  expect(screen.getByText(LOADING)).toBeTruthy();
  expect(screen.queryByText("Nothing has been checked yet.")).toBeNull();
});

test("only a checklist read and absent says that nothing was checked", () => {
  render(<Provider><ChecklistSection checklist={null} /></Provider>);
  expect(screen.queryByText(LOADING)).toBeNull();
  expect(screen.getByText("Nothing has been checked yet.")).toBeTruthy();
});

test("a failed read shows its error, without loading or saying nothing was checked", () => {
  render(<Provider><ChecklistSection checklist={undefined} error="The checks could not be read." /></Provider>);
  expect(screen.getByText("The checks could not be read.")).toBeTruthy();
  expect(screen.queryByText(LOADING)).toBeNull();
  expect(screen.queryByText("Nothing has been checked yet.")).toBeNull();
});

test("the folded count says passed and not applicable checks apart", () => {
  const item = { category: null, blocking: false, detail: "", stale: false, recorded_at: null, evidence: [], waiting: null };
  const checklist = {
    status: "passed", detail: "", complete: true, stale: false, closed: false, recorded_at: null, groups: [],
    items: [
      { ...item, key: "a", label: "A", status: "passed" }, { ...item, key: "b", label: "B", status: "passed" },
      { ...item, key: "c", label: "C", status: "not_applicable" },
    ],
  };
  render(<Provider><ChecklistSection checklist={checklist} /></Provider>);
  expect(screen.getByText("2 checks passed · 1 not applicable")).toBeTruthy();
  expect(screen.queryByText("3 checks passed")).toBeNull();
});
