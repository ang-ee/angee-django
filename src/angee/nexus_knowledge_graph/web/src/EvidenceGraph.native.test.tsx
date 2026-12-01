// @vitest-environment happy-dom
import { useState } from "react";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeAll, expect, test, vi } from "vitest";
import { ChatterTabsTestHost, ShellPageTestProviders, expectValidBaseAddon } from "@angee/app/testing";
import type { NexusGraphEvidenceSearchQuery } from "@angee/gql/console/graphql";
import { ModelMetadataProvider } from "@angee/metadata";
import { testDataResource } from "@angee/metadata/testing";
import type { GraphViewProps } from "@angee/ui";
import { createRouteHref } from "@angee/ui/runtime";

import { EvidenceGraph } from "./EvidenceGraph";
import addon from "./index";

const state = vi.hoisted(() => ({
  read: vi.fn(),
  refetch: vi.fn(),
  selectFirstEdge: undefined as (() => void) | undefined,
}));

vi.mock("@angee/refine", async (original) => ({
  ...await original<typeof import("@angee/refine")>(),
  useAuthoredQuery: state.read,
}));

vi.mock("@angee/ui", async (original) => {
  const ui = await original<typeof import("@angee/ui")>();
  return {
    ...ui,
    GraphView: (props: GraphViewProps) => {
      // Happy DOM does not measure edges. Keep the graph native and drive its
      // selection contract for the inspector assertion.
      state.selectFirstEdge = () => props.onEdgeSelect?.(props.edges[0] ?? null);
      return <ui.GraphView {...props} />;
    },
  };
});

const citation = { model: "knowledge.page", id: "page-42", title: "Decisions Log" };
const evidence = {
  graph_search: {
    hits: [
      { id: "passage-7", rank: 1, kind: "page", citation, text: "The approved migration is staged.",
        field: "body", heading_path: ["Rollout"] },
      { id: "passage-8", rank: 2, kind: "message", citation: {
        model: "messaging.Message", id: "message-13", title: "Launch recap",
      }, text: "The launch window is open.", field: "body", heading_path: [] },
    ],
    nodes: [
      { id: "source-node-17", kind: "page", label: citation.title, citation },
      { id: "entity-node-3", kind: "concept", label: "Migration", citation: null },
    ],
    edges: [
      { id: "edge-1", source: "source-node-17", target: "entity-node-3", predicate: "mentions", citations: [citation] },
    ],
    truncated: true,
    failures: [{ arm: "vector" }],
  },
} satisfies NexusGraphEvidenceSearchQuery;

beforeAll(() => {
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
});
afterEach(() => {
  cleanup();
  state.selectFirstEdge = undefined;
  vi.clearAllMocks();
});

const metadata = { types: {}, labels: {}, resources: [testDataResource("knowledge.Page")] };
const runtime = {
  routeHref: createRouteHref([{ name: "knowledge.page", path: "/knowledge/$id" }]),
  routesByResource: {
    "knowledge.Page": { collection: "knowledge.home", record: { name: "knowledge.page", param: "id" } },
  },
};

function EvidenceTestView() {
  return (
    <ModelMetadataProvider metadata={metadata}>
      <ShellPageTestProviders runtime={runtime}>
        <EvidenceGraph />
        <ChatterTabsTestHost />
      </ShellPageTestProviders>
    </ModelMetadataProvider>
  );
}

function search(query = " migration ") {
  fireEvent.change(screen.getByRole("searchbox", { name: "Search evidence" }), { target: { value: query } });
  fireEvent.click(screen.getByRole("button", { name: "Search" }));
}

test("Evidence contributes through the Nexus addon contract", () => {
  expectValidBaseAddon(addon);
});

test("search preserves rank, provider status, and the source record carried by selected evidence", async () => {
  state.read.mockReturnValue({ data: evidence });
  render(<EvidenceTestView />);
  expect(state.read).toHaveBeenLastCalledWith(expect.anything(), { query: "" }, expect.objectContaining({ enabled: false }));
  search();
  expect(state.read).toHaveBeenLastCalledWith(expect.anything(), { query: "migration" }, expect.objectContaining({ enabled: true }));

  const rows = within(await screen.findByRole("list", { name: "Ranked evidence" })).getAllByRole("button");
  expect(rows).toHaveLength(2);
  expect(rows[0]?.textContent).toContain("Decisions Log");
  expect(rows[0]?.textContent).toContain("Knowledge page · The approved migration");
  expect(rows[0]?.textContent).toContain("Rank 1");
  expect(rows[1]?.textContent).toContain("Launch recap");
  expect(rows[1]?.textContent).toContain("Message · The launch window");
  expect(rows[1]?.textContent).toContain("Rank 2");
  expect(screen.getByText("Some search providers failed")).toBeTruthy();
  expect(screen.getByText("Showing a bounded evidence graph")).toBeTruthy();

  fireEvent.click(rows[0]!);
  const inspector = within(await screen.findByTestId("tab-nexus-knowledge-graph.evidence-inspector"));
  expect(await inspector.findByText("body › Rollout")).toBeTruthy();
  expect(await inspector.findByText("The approved migration is staged.")).toBeTruthy();
  expect(inspector.getByRole("link", { name: "Decisions Log" }).getAttribute("href")).toBe("/knowledge/page-42");

  fireEvent.click(await screen.findByTestId("rf__node-source-node-17"));
  expect(await inspector.findByRole("link", { name: "Decisions Log" })).toBeTruthy();
  expect(inspector.queryByText("body › Rollout")).toBeNull();
  fireEvent.click(await screen.findByTestId("rf__node-entity-node-3"));
  const sources = await inspector.findByRole("list", { name: "Sources for connected edges" });
  expect(within(sources).getByRole("link", { name: "Decisions Log" }).getAttribute("href")).toBe("/knowledge/page-42");
});

test("the selected edge names its directed endpoints and retains its supporting citation", async () => {
  state.read.mockReturnValue({ data: evidence });
  render(<EvidenceTestView />);
  search();
  await screen.findByTestId("rf__node-source-node-17");
  expect(state.selectFirstEdge).toBeTypeOf("function");
  act(() => state.selectFirstEdge?.());

  const inspector = within(await screen.findByTestId("tab-nexus-knowledge-graph.evidence-inspector"));
  const statement = await inspector.findByText(/→ mentions →/);
  expect(statement.textContent).toBe("Decisions Log → mentions → Migration concept");
  expect(within(statement).getByRole("link", { name: "Decisions Log" }).getAttribute("href")).toBe("/knowledge/page-42");
  const support = inspector.getByRole("list", { name: "Supporting sources" });
  expect(within(support).getByRole("link", { name: "Decisions Log" }).getAttribute("href")).toBe("/knowledge/page-42");
});

test("the selected edge distinguishes entity endpoints with the same label", async () => {
  const sameLabelEvidence: NexusGraphEvidenceSearchQuery = {
    graph_search: {
      ...evidence.graph_search,
      nodes: [
        { id: "atlas-person", kind: "person", label: "Atlas", citation: null },
        { id: "atlas-organization", kind: "organization", label: "Atlas", citation: null },
      ],
      edges: [
        { id: "founding", source: "atlas-person", target: "atlas-organization", predicate: "founded", citations: [citation] },
      ],
    },
  };
  state.read.mockReturnValue({ data: sameLabelEvidence });
  render(<EvidenceTestView />);
  search();
  expect(await screen.findByLabelText("Atlas (person)")).toBeTruthy();
  expect(screen.getByLabelText("Atlas (organization)")).toBeTruthy();
  act(() => state.selectFirstEdge?.());

  const inspector = within(await screen.findByTestId("tab-nexus-knowledge-graph.evidence-inspector"));
  const statement = await inspector.findByText(/→ founded →/);
  expect(statement.textContent).toBe("Atlas person → founded → Atlas organization");
});

test("loading, a failed read, and a completed search without evidence have distinct states", async () => {
  state.read.mockReturnValue({ isFetching: true });
  const view = render(<EvidenceTestView />);
  search();
  expect((await screen.findByText("Searching evidence")).closest('[role="status"]')).toBeTruthy();

  state.read.mockReturnValue({ error: new Error("Search service unavailable"), refetch: state.refetch });
  view.rerender(<EvidenceTestView />);
  expect((await screen.findByRole("alert")).textContent).toContain("Search service unavailable");
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(state.refetch).toHaveBeenCalled();

  state.read.mockReturnValue({ data: { graph_search: { hits: [], nodes: [], edges: [], truncated: false, failures: [] } } });
  view.rerender(<EvidenceTestView />);
  expect(await screen.findByText("No evidence found")).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
});

test("resubmitting the same trimmed search refreshes empty degraded results", async () => {
  const empty: NexusGraphEvidenceSearchQuery = {
    graph_search: { hits: [], nodes: [], edges: [], truncated: false, failures: [{ arm: "vector" }] },
  };
  const recovered: NexusGraphEvidenceSearchQuery = {
    graph_search: { ...evidence.graph_search, truncated: false, failures: [] },
  };
  state.read.mockImplementation(function useEvidenceRead() {
    const [data, setData] = useState(empty);
    return {
      data,
      refetch: () => {
        state.refetch();
        setData(recovered);
      },
    };
  });
  render(<EvidenceTestView />);
  search("migration");
  expect(await screen.findByText("No evidence found")).toBeTruthy();
  expect(screen.getByText("Some search providers failed")).toBeTruthy();
  expect(state.refetch).not.toHaveBeenCalled();

  search("  migration  ");
  expect(state.refetch).toHaveBeenCalledTimes(1);
  expect(await screen.findByRole("list", { name: "Ranked evidence" })).toBeTruthy();
  expect(screen.queryByText("No evidence found")).toBeNull();
  expect(screen.queryByText("Some search providers failed")).toBeNull();
});
