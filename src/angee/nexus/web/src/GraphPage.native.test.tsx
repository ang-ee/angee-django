// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, expect, test, vi } from "vitest";
import { ChatterTabsTestHost, ShellPageTestProviders } from "@angee/app/testing";
import { testDataResource, testQueryField, testResourceQuery } from "@angee/metadata/testing";
import { useChatter } from "@angee/ui";
import { createUiTestProviders } from "@angee/ui/testing";

import { NexusGraphDefaultRoot, NexusPartyGraph } from "./documents";
import { GraphPage } from "./GraphPage";
import { NetworkPane } from "./NetworkPane";

// The real hooks return stable references; the published inspector depends on them.
const state = vi.hoisted(() => ({
  navigate: vi.fn(),
  search: {} as Record<string, string>,
  query: vi.fn(),
  routeHref: Object.assign(() => undefined, {
    maybe: (route: string, params: { left: string; right: string }) =>
      route === "parties.merge" ? `/merge/${params.left}/${params.right}` : undefined,
  }),
  recordHref: (model: string, id: string) => {
    if (model === "parties.Relationship") return `/relationship/${id}`;
    if (model === "parties.Party") return `/party/${id}`;
    return undefined;
  },
  error: null as Error | null,
}));
const graph = { party_graph: { nodes: [
  { id: "root", kind: "root", title: "Alpha", meta: { model: "parties.Party", record_id: "root" } },
  { id: "other", kind: "party", title: "Beta", meta: { model: "parties.Party", record_id: "other" } },
  { id: "invalid", kind: "party", title: "Malformed identity", meta: { model: "parties.Party", record_id: {} } },
  { id: "target-synthetic", kind: "relationship_target", title: "Free-text target", meta: { model: "parties.Relationship", record_id: "record-42" } },
], edges: [{ id: "link", source: "root", target: "other", kind: "tie", label: "Known" }], truncated: false } };
const distantId = "outside-initial-page";
const defaultRoots = { parties: [{ id: "root" }], circles: [] };
const distantPartyGraph = { party_graph: {
  nodes: [{ id: distantId, kind: "root", title: "Distant party", meta: { model: "parties.Party", record_id: distantId } }],
  edges: [], truncated: false,
} };
const distantCircleGraph = { party_graph: {
  nodes: [{ id: distantId, kind: "circle", title: "Distant circle", meta: { model: "parties.Circle", record_id: distantId } }],
  edges: [], truncated: false,
} };
vi.mock("@angee/refine", async (original) => ({
  ...await original<typeof import("@angee/refine")>(),
  useAuthoredQuery: (document: unknown, variables: { rootId?: string; circleId?: string }, options: { enabled?: boolean }) => {
    state.query(document, variables, options);
    const data = document === NexusGraphDefaultRoot ? defaultRoots
      : document === NexusPartyGraph && variables.rootId === distantId ? distantPartyGraph
      : document === NexusPartyGraph && variables.circleId === distantId ? distantCircleGraph
      : graph;
    return { data: options?.enabled === false || state.error ? undefined : data, isFetching: false, error: state.error };
  },
}));
vi.mock("@tanstack/react-router", async (original) => ({
  ...await original<typeof import("@tanstack/react-router")>(), useNavigate: () => state.navigate,
}));
vi.mock("@angee/ui", async (original) => ({
  ...await original<typeof import("@angee/ui")>(),
  useRouteSearch: () => state.search, useRouteHref: () => state.routeHref,
  useResourceRecordHrefLookup: () => state.recordHref,
}));
const party = testDataResource("parties.Party", {
  roots: { list: "parties", detail: "parties_by_pk" }, recordRepresentation: "display_name",
  query: testResourceQuery({ fields: { display_name: testQueryField("display_name", {
    filter: { field: "display_name", scalar: "String", values: [], operators: ["contains", "iContains"] },
  }) } }),
});
const circle = testDataResource("parties.Circle", { recordRepresentation: "name" });
const { Provider, clearClients } = createUiTestProviders({ resources: [party, circle] });
const getOne = vi.fn(async () => ({ data: null }));
const getList = vi.fn(async () => ({ data: [{ id: "far-party", display_name: "Distant match" }], total: 1 }));

function renderGraph() {
  return render(<Provider dataProvider={{ getList, getOne }}>
    <ShellPageTestProviders><GraphPage /><ChatterTabsTestHost /><ActiveTab /></ShellPageTestProviders>
  </Provider>);
}

beforeAll(() => {
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
});
afterEach(() => {
  cleanup();
  clearClients();
  getList.mockClear();
  state.navigate.mockClear();
  state.error = null;
  state.search = {};
  state.query.mockClear();
});

function ActiveTab() {
  const { activeTab } = useChatter();
  return <output data-testid="active-tab">{activeTab}</output>;
}

test("the relationship explorer keeps its declared horizontal graph and inspects the native selection in the chatter", async () => {
  renderGraph();
  const alpha = await screen.findByTestId("rf__node-root");
  expect(alpha.querySelector(".react-flow__handle-right")).toBeTruthy();
  expect(screen.getByTestId("rf__node-other").querySelector(".react-flow__handle-left")).toBeTruthy();
  const inspector = await screen.findByTestId("tab-graph-inspector");
  expect(within(inspector).queryByText("Alpha")).toBeNull();
  fireEvent.click(alpha);
  expect(await within(inspector).findByText("Alpha")).toBeTruthy();
  fireEvent.click(within(inspector).getByRole("button", { name: "Open timeline" }));
  expect(screen.getByTestId("active-tab").textContent).toBe("timeline.rail");
});

test("the record network pane uses the shared graph with its existing horizontal layout", async () => {
  render(<ShellPageTestProviders><NetworkPane partyId="root" /></ShellPageTestProviders>);
  const alpha = await screen.findByTestId("rf__node-root");
  expect(alpha.querySelector(".react-flow__handle-right")).toBeTruthy();
  expect(screen.getByTestId("rf__node-other").querySelector(".react-flow__handle-left")).toBeTruthy();
});

test("the network pane surfaces read errors", async () => {
  state.error = new Error("Network unavailable");
  render(<ShellPageTestProviders><NetworkPane partyId="root" /></ShellPageTestProviders>);
  expect((await screen.findByRole("alert")).textContent).toContain("Network unavailable");
  expect(screen.queryByText("No actor-visible network neighbours yet.")).toBeNull();
});

test("the inspector resolves a synthetic node through its explicit record pointer", async () => {
  renderGraph();
  fireEvent.click(await screen.findByTestId("rf__node-target-synthetic"));
  const inspector = await screen.findByTestId("tab-graph-inspector");
  expect((await within(inspector).findByRole("link", { name: "Open record" })).getAttribute("href"))
    .toBe("/relationship/record-42");
});

test.each([
  ["party", { rootId: distantId, circleId: null }, "Choose a party: Distant party"],
  ["circle", { circleId: distantId, rootId: null }, "Choose a circle: Distant circle"],
])("a %s URL root is read exactly, independently of the default", async (kind, expected, pickerName) => {
  state.search = { root: `${kind}:${distantId}` };
  renderGraph();
  expect(await screen.findByTestId(`rf__node-${distantId}`)).toBeTruthy();
  expect(screen.getByRole("combobox", { name: pickerName })).toBeTruthy();
  expect(state.query).toHaveBeenCalledWith(NexusPartyGraph, expect.objectContaining(expected), expect.objectContaining({ enabled: true }));
  expect(state.query).toHaveBeenCalledWith(NexusGraphDefaultRoot, {}, expect.objectContaining({ enabled: false }));
  expect(screen.queryByTestId("rf__node-root")).toBeNull();
});

test("an inaccessible URL root shows the graph read error", async () => {
  state.search = { root: "party:unreadable" };
  state.error = new Error("Party unavailable");
  renderGraph();
  expect((await screen.findByRole("alert")).textContent).toContain("Party unavailable");
  expect(screen.queryByTestId("rf__node-root")).toBeNull();
});

test("the Party root picker sends search to the native relation query", async () => {
  renderGraph();
  fireEvent.click(screen.getByRole("combobox", { name: "Choose a party: Alpha" }));
  fireEvent.change(await screen.findByPlaceholderText("Search…"), { target: { value: "Distant" } });
  await waitFor(() => expect(getList).toHaveBeenCalledWith(expect.objectContaining({
    resource: "parties",
    filters: [{ operator: "or", value: [{ field: "display_name", operator: "contains", value: "Distant" }] }],
  })));
  fireEvent.click(await screen.findByText("Distant match"));
  expect(state.navigate).toHaveBeenCalledWith(expect.objectContaining({
    search: expect.any(Function),
  }));
  expect(state.navigate.mock.lastCall?.[0].search({ lens: "identity" })).toEqual({ lens: "identity", root: "party:far-party" });
});

test("invalid graph record pointers cannot create inspector actions", async () => {
  renderGraph();
  fireEvent.click(await screen.findByTestId("rf__node-invalid"));
  const inspector = await screen.findByTestId("tab-graph-inspector");
  expect(await within(inspector).findByText("Malformed identity")).toBeTruthy();
  expect(within(inspector).queryByRole("link", { name: "Open record" })).toBeNull();
  expect(within(inspector).queryByRole("button", { name: "Open timeline" })).toBeNull();
});
