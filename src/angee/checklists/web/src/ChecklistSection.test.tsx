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
