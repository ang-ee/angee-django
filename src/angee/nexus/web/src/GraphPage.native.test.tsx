// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeAll, expect, test, vi } from "vitest";
import { ChatterTabsTestHost, ShellPageTestProviders } from "@angee/app/testing";
import { containersFromChildren, useChatter } from "@angee/ui";
import { NexusGraphParties } from "./documents";
import { GraphPage } from "./GraphPage";
import { NetworkPane } from "./NetworkPane";
import { GRAPH_MODES } from "./graph-modes";

// The real hooks return stable references; the published inspector depends on them.
const state = vi.hoisted(() => ({
  navigate: vi.fn(),
  search: {} as Record<string, string>,
  roots: true,
  query: vi.fn(),
  routeHref: Object.assign(() => undefined, { maybe: () => undefined }),
  recordHref: (model: string, id: string) => model === "parties.Relationship" ? `/relationship/${id}` : undefined,
  error: null as Error | null,
}));
const graph = { party_graph: { nodes: [
  { id: "root", kind: "root", title: "Alpha", meta: { model: "parties.Party", record_id: "root" } },
  { id: "other", kind: "party", title: "Beta", meta: { model: "parties.Party", record_id: "other" } },
  { id: "target-synthetic", kind: "relationship_target", title: "Free-text target", meta: { model: "parties.Relationship", record_id: "record-42" } },
], edges: [{ id: "link", source: "root", target: "other", kind: "tie", label: "Known" }], truncated: false } };
vi.mock("@angee/refine", async (original) => ({
  ...await original<typeof import("@angee/refine")>(),
  useAuthoredQuery: (document: unknown) => {
    state.query(document);
    return {
      data: document === NexusGraphParties
        ? { parties: state.roots ? [{ id: "root", display_name: "Alpha" }] : [], circles: [] }
        : graph,
      isFetching: false,
      error: state.error,
    };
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
beforeAll(() => {
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
});
afterEach(() => {
  cleanup();
  state.error = null;
  state.roots = true;
  state.search = {};
  state.query.mockClear();
});

function ActiveTab() {
  const { activeTab } = useChatter();
  return <output data-testid="active-tab">{activeTab}</output>;
}

test("the relationship explorer keeps its declared horizontal graph and inspects the native selection in the chatter", async () => {
  render(<ShellPageTestProviders><GraphPage /><ChatterTabsTestHost /><ActiveTab /></ShellPageTestProviders>);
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
  render(<ShellPageTestProviders><GraphPage /><ChatterTabsTestHost /></ShellPageTestProviders>);
  fireEvent.click(await screen.findByTestId("rf__node-target-synthetic"));
  const inspector = await screen.findByTestId("tab-graph-inspector");
  expect((await within(inspector).findByRole("button", { name: "Open record" })).getAttribute("href"))
    .toBe("/relationship/record-42");
});

test("a contributed mode can be reached without any relationship root and mounts independently", async () => {
  const containers = containersFromChildren([{ address: GRAPH_MODES }], {
    [GRAPH_MODES]: {
      "test.evidence": { content: { label: "Evidence", component: () => <p>Independent mode</p> } },
    },
  });
  state.roots = false;
  const view = render(<ShellPageTestProviders runtime={{ containers }}><GraphPage /></ShellPageTestProviders>);
  expect(await screen.findByText("No graph roots")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Evidence" }));
  expect(state.navigate).toHaveBeenCalled();
  state.query.mockClear();
  state.search = { lens: "test.evidence" };
  view.rerender(<ShellPageTestProviders runtime={{ containers }}><GraphPage /></ShellPageTestProviders>);
  expect(await screen.findByText("Independent mode")).toBeTruthy();
  expect(state.query).not.toHaveBeenCalled();
});
