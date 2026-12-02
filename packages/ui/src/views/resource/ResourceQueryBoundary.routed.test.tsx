// @vitest-environment happy-dom

import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { GetListParams } from "@refinedev/core";
import { RouterProvider, createMemoryHistory, createRootRoute, createRoute, createRouter } from "@tanstack/react-router";
import { ResourceQuery } from "@angee/metadata";
import { testDataResource } from "@angee/metadata/testing";
import { afterEach, expect, test, vi } from "vitest";
import { createUiTestProviders } from "../../testing";
import { ToastProvider } from "../../feedback";
import { AppRuntimeProvider, createRouteHref } from "../../runtime";
import { NavLink } from "../../ui/nav-link";
import { useResourceViewHref } from "./resource-view-href";
import { ListView } from "./ListView";
import { ResourceViewProvider, useResourceView, type ResourceViewContextValue } from "./resource-view-context";
import { resourceViewFavoritesFromUnknown } from "./model/favorites";

const resource = testDataResource("notes.Note", {
  roots: { aggregate: "notes_aggregate" },
  typeNames: { filter: "NoteBoolExp", order: "NoteOrderBy" },
  query: ResourceQuery.forRows({ fields: { id: { scalar: "ID" }, title: { scalar: "String" }, summary: { scalar: "String" } } }).contract,
  fields: ["id", "title", "summary"].map((name) => ({ name, kind: "scalar", scalar: "String", readable: true,
    aggregatable: false, creatable: false, updatable: false, requiredOnCreate: false })),
});
const { Provider, clearClients } = createUiTestProviders({
  apiUrl: "test://query",
  queryClientConfig: { defaultOptions: { queries: { retry: false, staleTime: Infinity } } },
});
afterEach(() => { cleanup(); clearClients(); });

function fixture({ rowModel = "server", showQueryLink = false }: {
  rowModel?: "server" | "client";
  showQueryLink?: boolean;
} = {}) {
  const activeResource = { ...resource, rowModel,
    ...(showQueryLink ? { recordSearchFields: ["title", "summary"] } : {}),
  };
  const getList = vi.fn(async (_params: GetListParams) => ({ data: [{ id: "1", title: "Kept note" }], total: 1 }));
  const dataProvider = { getList };
  let view!: ResourceViewContextValue;
  function Records() {
    view = useResourceView();
    return <>
      {showQueryLink ? <TitleQueryLink /> : null}
      <ListView resource={resource.modelLabel} columns={[{ field: "title", header: "Title" }]} />
    </>;
  }
  function TitleQueryLink() {
    const href = useResourceViewHref(resource.modelLabel, { queryFilter: { title: { iContains: "Kept" } } });
    return href ? <NavLink href={href}>Search the title</NavLink> : null;
  }
  const root = createRootRoute();
  const route = createRoute({ getParentRoute: () => root, path: "/", component: () =>
    <ResourceViewProvider resource={resource.modelLabel}><Records /></ResourceViewProvider> });
  const router = createRouter({ routeTree: root.addChildren([route]), history: createMemoryHistory({ initialEntries: ["/"] }) });
  render(<Provider resources={[activeResource]} dataProvider={dataProvider}>
    <ToastProvider>
      <AppRuntimeProvider runtime={{
        routeHref: createRouteHref([{ name: "notes.list", path: "/" }]),
        routesByResource: { [resource.modelLabel]: { collection: "notes.list", queryCollections: ["notes.list"] } },
      }}>
        <RouterProvider router={router} />
      </AppRuntimeProvider>
    </ToastProvider>
  </Provider>);
  return { get view() { return view; }, getList, router };
}

test("a routed invalid saved operator blocks reads until the user resets the query", async () => {
  const f = fixture();
  expect(await screen.findByText("Kept note")).toBeTruthy();
  const requests = f.getList.mock.calls.length;
  const favorite = resourceViewFavoritesFromUnknown([{ id: "old", label: "Old search", filter: { title: { sqid: "legacy" } } }])[0]!;
  act(() => f.view.applyFavorite(favorite));
  expect(await screen.findByText(/sqid/)).toBeTruthy();
  expect(screen.queryByText("Kept note")).toBeNull();
  expect(f.getList).toHaveBeenCalledTimes(requests);
  expect(f.router.state.location.search).toEqual({});

  fireEvent.click(screen.getByRole("button", { name: "Reset filters, sorting and grouping" }));
  expect(await screen.findByText("Kept note")).toBeTruthy();
  expect(f.view.state.queryError).toBeFalsy();
  expect(f.view.state.filter).toEqual({});
});

test("two immediate route updates retain both the first filter and the following sort", async () => {
  const f = fixture();
  expect(await screen.findByText("Kept note")).toBeTruthy();
  act(() => {
    f.view.setFilter({ title: { iContains: "Kept" } });
    f.view.setSorting([{ id: "title", desc: true }]);
  });
  await waitFor(() => expect(f.view.state.sorting).toEqual([{ id: "title", desc: true }]));
  expect(f.view.state.filter).toEqual({ title: { iContains: "Kept" } });
  await waitFor(() => expect(f.getList.mock.calls.at(-1)?.[0].meta?.gqlVariables).toMatchObject({
    where: { title: { _ilike: "%Kept%" } }, order_by: [{ title: "desc" }],
  }));
});

test("following a routed query link preserves its field comparison beside semantic text search", async () => {
  const f = fixture({ showQueryLink: true });
  const link = await screen.findByRole("link", { name: "Search the title" });
  const href = link.getAttribute("href")!;
  await act(async () => { await f.router.navigate({ href }); });
  await waitFor(() => expect(f.getList.mock.calls.at(-1)?.[0].meta?.gqlVariables?.where)
    .toEqual({ _and: [{ title: { _ilike: "%Kept%" } }] }));
});

test.each(["list", "board"] as const)("a client-only axis in a server %s gives a repairable query error before group reads", async (view) => {
  const f = fixture();
  expect(await screen.findByText("Kept note")).toBeTruthy();
  act(() => f.view.setView(view));
  await waitFor(() => expect(f.view.state.view).toBe(view));
  const requests = f.getList.mock.calls.length;
  act(() => f.view.setGroupStack([{ field: "title" }]));
  expect(await screen.findByText(/does not support server grouping/)).toBeTruthy();
  expect(screen.queryByText("Kept note")).toBeNull();
  expect(f.getList).toHaveBeenCalledTimes(requests);
  fireEvent.click(screen.getByRole("button", { name: "Reset filters, sorting and grouping" }));
  expect(await screen.findByText("Kept note")).toBeTruthy();
});

test.each(["server", "client"] as const)("list and board group choices follow the resource's %s grouping capability", async (rowModel) => {
  const f = fixture({ rowModel });
  expect(await screen.findByText("Kept note")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Search options" }));
  expect(Boolean(screen.queryByRole("button", { name: "Title" }))).toBe(rowModel === "client");

  act(() => f.view.setView("board"));
  await waitFor(() => expect(f.view.state.view).toBe("board"));
  const trigger = await screen.findByRole("button", { name: "Search options" });
  if (trigger.getAttribute("aria-expanded") !== "true") fireEvent.click(trigger);
  expect(Boolean(screen.queryByRole("button", { name: "Title" }))).toBe(rowModel === "client");
});
