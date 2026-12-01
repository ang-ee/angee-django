// @vitest-environment happy-dom

import { ResourceQuery } from "@angee/metadata";
import { testDataResource } from "@angee/metadata/testing";
import { OperationDocumentsProvider } from "@angee/refine";
import type { CustomParams, GetListParams } from "@refinedev/core";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { ToastProvider } from "../../feedback";
import { createUiTestProviders } from "../../testing";
import { ListView } from "./ListView";
import { ResourceViewProvider } from "./resource-view-context";
import type { ResourceViewInitialState } from "./resource-view-model";

const query = ResourceQuery.forRows({ fields: {
  id: { scalar: "ID" }, title: { scalar: "String" }, state: { scalar: "String" },
  checks: { scalar: "String" }, check_note: { scalar: "String" },
  rank: { scalar: "Int" }, revision: { scalar: "Int" },
} }).contract;
query.fields.checks!.filter = null;
query.fields.checks!.sort = null;
query.axes.state!.server = { input: "STATE", key: "state" };
query.axes.state!.drill = { kind: "value", field: "state", valueKey: "state", nullMode: "isNull", valueMap: [] };
const resource = testDataResource("notes.Note", {
  roots: { list: "notes", aggregate: "notes_aggregate", groups: "notes_groups" },
  typeNames: { filter: "NoteBoolExp", order: "NoteOrderBy" },
  query,
  fields: Object.entries(query.fields).map(([name, field]) => ({
    name, kind: "scalar", scalar: field.scalar, readable: true,
    aggregatable: false, creatable: false, updatable: false, requiredOnCreate: false,
  })),
});
const columns = [
  { field: "title", header: "Title", hideable: false },
  { field: "state", header: "State" },
  { id: "assessment", field: "checks", header: "Checks", hiddenByDefault: true, selectionPaths: ["checks"], subline: "check_note" },
  { field: "rank", header: "Rank", hiddenByDefault: true },
  { field: "revision", header: "Revision", hiddenByDefault: true },
];
const rows = [
  { id: "note-1", title: "Note A", state: "ready", checks: "Checks A", check_note: "Details A", rank: 3, revision: 1 },
  { id: "note-2", title: "Note B", state: "waiting", checks: "Checks B", check_note: "Details B", rank: 2, revision: 2 },
  { id: "note-3", title: "Note C", state: "ready", checks: "Checks C", check_note: "Details C", rank: 1, revision: 3 },
];
const { Provider, clearClients } = createUiTestProviders({
  apiUrl: "test://list-column-selection", router: true,
  queryClientConfig: { defaultOptions: { queries: { retry: false, staleTime: Infinity } } },
});
afterEach(() => { cleanup(); clearClients(); });

function mountList(initialState?: ResourceViewInitialState, rowModel?: "client") {
  const getList = vi.fn(async ({ meta }: GetListParams) => {
    const fields = meta?.fields ?? [];
    return {
      data: rows.map((row) => Object.fromEntries(Object.entries(row).filter(([field]) => fields.includes(field)))),
      total: rows.length,
    };
  });
  const custom = vi.fn(async ({ meta }: CustomParams) => ({ data: {
    notes_groups: [{ key: { state: "ready" }, aggregate: { count: 1 },
      ...(meta?.gqlVariables?.with_rows ? { rows: [{ id: "note-1", title: "Note A", state: "ready", revision: 1 }] } : {}),
    }], totalCount: 1,
  } }));
  render(<Provider resources={[rowModel ? { ...resource, rowModel } : resource]} dataProvider={{ getList, custom }}>
    <OperationDocumentsProvider documents={{ console: { groups: { [resource.modelLabel]: "query Groups { notes_groups { key } totalCount }" } } }}>
      <ToastProvider><ResourceViewProvider resource={resource.modelLabel} scope="local" initialState={initialState}>
        <ListView resource={resource.modelLabel} scope="inherit" columns={columns} fields={["revision"]} />
      </ResourceViewProvider></ToastProvider>
    </OperationDocumentsProvider>
  </Provider>);
  return { getList, custom, selectedFields: () => getList.mock.calls.at(-1)?.[0].meta?.fields };
}

test("the server reads a hidden column and its subline only after the chooser makes it visible", async () => {
  const { getList, selectedFields } = mountList();
  await screen.findByText("Note A");
  expect(selectedFields()).toEqual(["id", "title", "state", "revision"]);
  expect(screen.queryByRole("columnheader", { name: /^Checks/ })).toBeNull();

  fireEvent.click(screen.getByRole("button", { name: "Visible fields" }));
  const checks = await screen.findByRole("menuitemcheckbox", { name: "Checks" });
  expect(checks.getAttribute("aria-checked")).toBe("false");
  fireEvent.click(checks);

  expect(await screen.findByText("Checks A")).toBeTruthy();
  expect(screen.getByText("Details A")).toBeTruthy();
  expect(getList).toHaveBeenCalledTimes(2);
  expect(selectedFields()).toEqual(["id", "title", "state", "checks", "check_note", "revision"]);
});

test("saved visibility controls projection by column ID and cannot hide a required column", async () => {
  const { selectedFields } = mountList({ columnVisibility: { assessment: true, title: false, state: false } });

  expect(await screen.findByText("Note A")).toBeTruthy();
  expect(screen.getByText("Checks A")).toBeTruthy();
  expect(screen.queryByRole("columnheader", { name: /^State/ })).toBeNull();
  expect(selectedFields()).toEqual(["id", "title", "checks", "check_note", "revision"]);
});

test("a grouped server table keeps the hidden axis but omits unrelated hidden columns", async () => {
  const { custom, getList } = mountList({ group: { field: "state" }, columnVisibility: { state: false } });

  expect(await screen.findByText("Note A")).toBeTruthy();
  expect(screen.queryByRole("columnheader", { name: /^State/ })).toBeNull();
  expect(getList).not.toHaveBeenCalled();
  const carried = custom.mock.calls.find(([{ meta }]) => meta?.gqlVariables?.with_rows);
  const document = JSON.stringify(carried?.[0].meta?.gqlQuery);
  for (const field of ["id", "title", "revision", "state"]) expect(document).toContain(`"value":"${field}"`);
  for (const field of ["checks", "check_note", "rank"]) expect(document).not.toContain(`"value":"${field}"`);
});

test("a client list filters, sorts, and reveals display-only values from the same whole-set read", async () => {
  const { getList, selectedFields } = mountList({
    columnVisibility: { state: false },
    filter: { state: { exact: "ready" } }, sort: { field: "rank", dir: "asc" },
  }, "client");

  await screen.findByText("Note C");
  expect(screen.getAllByText(/^Note [ABC]$/).map((cell) => cell.textContent)).toEqual(["Note C", "Note A"]);
  expect(screen.queryByRole("columnheader", { name: /^State/ })).toBeNull();
  expect(screen.queryByRole("columnheader", { name: /^Rank/ })).toBeNull();
  expect(screen.queryByRole("columnheader", { name: /^Checks/ })).toBeNull();
  expect(ResourceQuery.from(resource).clientSelection()).not.toContain("checks");
  expect(selectedFields()).toEqual(expect.arrayContaining(["state", "rank", "checks"]));

  fireEvent.click(screen.getByRole("button", { name: "Visible fields" }));
  fireEvent.click(await screen.findByRole("menuitemcheckbox", { name: "Checks" }));

  expect(await screen.findByText("Checks C")).toBeTruthy();
  expect(screen.getByText("Details C")).toBeTruthy();
  expect(getList).toHaveBeenCalledTimes(1);
});
