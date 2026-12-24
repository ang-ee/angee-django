// @vitest-environment happy-dom
import { cleanup, render, screen } from "@testing-library/react";
import { AppRuntimeProvider, createRouteHref } from "@angee/ui";
import { createUiTestProviders } from "@angee/ui/testing";
import { testDataResource, testQueryField, testResourceQuery } from "@angee/metadata/testing";
import { afterEach, expect, test, vi } from "vitest";

import { ToolResultLinks } from "./ToolResultLinks";

const resource = testDataResource("notes.Note", {
  recordRepresentation: "title",
  query: testResourceQuery({ fields: { id: testQueryField("id"), title: testQueryField("title") } }),
});
const { Provider, clearClients } = createUiTestProviders({
  apiUrl: "test://tool-result-links", resources: [resource],
  queryClientConfig: { defaultOptions: { queries: { retry: false, staleTime: Infinity } } },
});
afterEach(() => { cleanup(); clearClients(); });

const runtime = {
  routeHref: createRouteHref([{ name: "notes", path: "/notes" }, { name: "notes.record", path: "/notes/$id" }]),
  routesByResource: { "notes.Note": { collection: "notes", record: { name: "notes.record", param: "id" } } },
};

test("names unlabelled record references through one read of the viewer's own and keeps published labels", async () => {
  const getOne = vi.fn();
  const getList = vi.fn(async () => ({
    data: [{ id: "nte_1", title: "First note" }, { id: "nte_2", title: "Second note" }], total: 2,
  }));
  render(<Provider dataProvider={{ getList, getOne }}><AppRuntimeProvider runtime={runtime}>
    <ToolResultLinks sources={{ references: [
      { model: "notes.Note", id: "nte_2", label: "" },
      { model: "notes.Note", id: "nte_3", label: "Published label" },
      { model: "notes.Note", id: "nte_1", label: "  " },
      { model: "notes.Note", id: "nte_4", label: 4 },
    ] }} />
  </AppRuntimeProvider></Provider>);

  expect((await screen.findByRole("link", { name: "First note" })).getAttribute("href")).toBe("/notes/nte_1");
  expect(screen.getByRole("link", { name: "Second note" }).getAttribute("href")).toBe("/notes/nte_2");
  expect(screen.getByRole("link", { name: "Published label" }).getAttribute("href")).toBe("/notes/nte_3");
  expect(screen.getAllByRole("link").map((link) => link.textContent)).toEqual(["Second note", "Published label", "First note"]);
  // A reference whose label is no string is malformed and dropped; only the empty labels are read, once,
  // through the viewer's own data provider.
  expect(getList).toHaveBeenCalledOnce();
  expect(getList).toHaveBeenCalledWith(expect.objectContaining({
    resource: "notes", filters: [{ field: "id", operator: "in", value: ["nte_1", "nte_2"] }],
  }));
  expect(getOne).not.toHaveBeenCalled();
});
