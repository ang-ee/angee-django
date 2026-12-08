// @vitest-environment happy-dom
import { cleanup, render, screen } from "@testing-library/react";
import { testDataResource } from "@angee/metadata/testing";
import { RouterProvider, createMemoryHistory, createRootRoute, createRouter } from "@tanstack/react-router";
import type { ReactNode } from "react";
import { afterEach, expect, test } from "vitest";

import { AppRuntimeProvider, createRouteHref } from "../../runtime";
import { createUiTestProviders } from "../../testing";
import { defaultWidgets, type WidgetRenderProps } from "../../widgets";
import { FieldValue } from "./FieldValue";

const field = <T extends object>(name: string, facts: T) => ({
  name, readable: true, filterable: false, sortable: false, aggregatable: false, groupable: false,
  creatable: true, updatable: true, requiredOnCreate: false, ...facts,
});
const document = testDataResource("review.Document", { fields: [
  field("state", { kind: "enum" as const, values: [{ value: "IN_REVIEW", description: "In review" }] }),
  field("due", { kind: "scalar" as const, scalar: "Date" }),
  field("settled", { kind: "scalar" as const, scalar: "Boolean" }),
  field("owner", { kind: "relation" as const, scalar: "ID", relationModelLabel: "notes.Note", relationObject: true }),
  field("total", { kind: "scalar" as const, scalar: "Decimal", widget: "amount" }),
  field("title", { kind: "scalar" as const, scalar: "String" }),
] });
const { Provider, clearClients } = createUiTestProviders({
  apiUrl: "test://field-value", resources: [document, testDataResource("notes.Note")],
});
afterEach(() => { cleanup(); clearClients(); });

/** A widget a field names: it reads the value beside the one it shows. */
function AmountRead({ value, row }: WidgetRenderProps): ReactNode {
  return <span>{String(value)} {String((row as { currency?: string } | undefined)?.currency ?? "")}</span>;
}

const runtime = {
  widgets: { ...defaultWidgets, amount: { read: AmountRead } },
  routeHref: createRouteHref([{ name: "notes", path: "/notes" }, { name: "notes.record", path: "/notes/$id" }]),
  routesByResource: { "notes.Note": { collection: "notes", record: { name: "notes.record", param: "id" } } },
};

function show(ui: ReactNode): void {
  const root = createRootRoute({ component: () => <Provider><AppRuntimeProvider runtime={runtime}>{ui}</AppRuntimeProvider></Provider> });
  render(<RouterProvider router={createRouter({ routeTree: root, history: createMemoryHistory({ initialEntries: ["/"] }) })} />);
}

test("a field's value reads as its record's form reads it", async () => {
  show(<ul>
    <li><FieldValue model="review.Document" field="state" value="IN_REVIEW" /></li>
    <li><FieldValue model="review.Document" field="due" value="2026-03-05" /></li>
    <li><FieldValue model="review.Document" field="settled" value /></li>
    <li><FieldValue model="review.Document" field="owner" value="note-1" label="Review notes" /></li>
    <li><FieldValue model="review.Document" field="total" value="12.50" row={{ total: "12.50", currency: "EUR" }} /></li>
    <li><FieldValue model="review.Document" field="title" value="" emptyLabel="Nothing" /></li>
  </ul>);
  // A choice by its label, never its stored token.
  expect(await screen.findByText("In review")).toBeTruthy();
  expect(screen.queryByText("IN_REVIEW")).toBeNull();
  // A date in the reader's words, never as stored.
  expect(await screen.findByText(/2026/)).toBeTruthy();
  expect(screen.queryByText("2026-03-05")).toBeNull();
  // A flag as a word.
  expect(screen.getByText("Yes")).toBeTruthy();
  // A related record by its name, as a link to it.
  expect(screen.getByRole("link", { name: "Review notes" }).getAttribute("href")).toBe("/notes/note-1");
  // The field's own widget, with the values beside it.
  expect(await screen.findByText("12.50 EUR")).toBeTruthy();
  expect(screen.getByText("Nothing")).toBeTruthy();
});

test("a value that belongs to no field reads plainly, by the widget or related model its caller names", async () => {
  show(<ul>
    <li><FieldValue value={7} /></li>
    <li><FieldValue value={["first", "second"]} /></li>
    <li><FieldValue value={{ net: 5, note: "" }} /></li>
    <li><FieldValue value={false} /></li>
    <li><FieldValue value={null} /></li>
    <li><FieldValue value="12.50" widget="amount" row={{ currency: "USD" }} /></li>
    <li><FieldValue value="note-2" relationModel="notes.Note" label="Second note" /></li>
  </ul>);
  expect(await screen.findByText("7")).toBeTruthy();
  expect(screen.getByText("first")).toBeTruthy();
  expect(screen.getByText("second")).toBeTruthy();
  expect(screen.getByText("Net")).toBeTruthy();
  expect(screen.queryByText("Note")).toBeNull();
  expect(screen.getByText("No")).toBeTruthy();
  expect(screen.getByText("—")).toBeTruthy();
  expect(await screen.findByText("12.50 USD")).toBeTruthy();
  expect(screen.getByRole("link", { name: "Second note" }).getAttribute("href")).toBe("/notes/note-2");
});
