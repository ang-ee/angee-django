// @vitest-environment happy-dom

import { ModelMetadataProvider, schemaFieldMetadataFromDataResources } from "@angee/metadata";
import { testDataResource } from "@angee/metadata/testing";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import type { DashboardDefinition, DashboardLoadState, DashboardRegistry, DashboardStoreBinding, DashboardWidgetData, DashboardWidgetKind, WidgetSpec } from "./headless";
import { BUILTIN_DASHBOARD_WIDGET_KINDS } from "./kinds";
import { DashboardSurface, visibleDashboardSnapshot } from "./surface";
import { Page } from "../page/Page";
import { AppRuntimeProvider } from "../runtime/runtime";
import { createRouteHref } from "../runtime/route-href";
import type { ReactElement } from "react";

const state = vi.hoisted(() => ({
  allowed: [false], loading: false, error: null as Error | null,
  reads: vi.fn(), refetch: vi.fn(), save: vi.fn<DashboardStoreBinding["save"]>(),
  count: null as number | null,
}));
let registry: DashboardRegistry;
let loadState: DashboardLoadState;

vi.mock("../runtime/runtime", async (importOriginal) => ({
  ...await importOriginal<typeof import("../runtime/runtime")>(),
  useDashboardRegistry: () => registry,
}));
vi.mock("../views/form/use-unsaved-changes-navigation-guard", () => ({
  useUnsavedChangesNavigationGuard: () => {},
}));
vi.mock("./data", () => ({
  useDashboardWidgetData: (spec: WidgetSpec): DashboardWidgetData => {
    state.reads(spec.id);
    return {
      value: 0, count: state.count, rows: [], series: [], queryFields: {}, identity: { field: "id" },
      fetching: false, error: null, live: false, updatedAt: null, refetch: state.refetch,
    };
  },
}));

const widget: WidgetSpec = {
  schemaVersion: 1, kindVersion: 1, id: "private", title: "Incoming requests", kind: "table",
  data: { shape: "rows", source: { resource: "projects.Task" } },
  visibility: { resource: "projects.Task", key: "queue__slug", value: "incoming" },
  options: {}, x: 0, y: 0, w: 6, h: 3, isArchived: false,
};
const definition: DashboardDefinition = {
  key: "overview", title: "Overview", revision: "1",
  widgets: [widget, { ...widget, id: "public", title: "Shared work", x: 6, visibility: undefined }],
};
const unused = async (): Promise<never> => { throw new Error("Unused dashboard write"); };

const conversationKind: DashboardWidgetKind = {
  id: "example.conversation", contributionId: "example.conversation", label: "Conversation",
  version: 1, shape: "none", defaultSize: { w: 6, h: 4 }, minSize: { w: 2, h: 2 },
  pickerSection: "Collaboration",
  Component: ({ presentation }) => <div data-presentation={presentation}>Conversation body</div>,
};
const pageDefinition: DashboardDefinition = {
  key: "overview",
  title: "Overview",
  revision: "1",
  editable: false,
  presentation: "page",
  widgets: [{
    ...widget,
    id: "conversation",
    title: "Conversation widget",
    kind: conversationKind.id,
    data: { shape: "none" },
  }],
};

beforeEach(() => {
  vi.stubGlobal("ResizeObserver", undefined);
  state.allowed = [false];
  state.loading = false;
  state.error = null;
  state.count = null;
  state.save.mockReset().mockImplementation(unused);
  loadState = { status: "absent", capabilities: { canEdit: false, canReset: false, canTrash: false } };
  registry = {
    definitions: { overview: definition }, resourceDefaults: {},
    widgetKinds: Object.fromEntries([...BUILTIN_DASHBOARD_WIDGET_KINDS, conversationKind].map((kind) => [kind.id, kind])),
    store: {
      useDashboard: vi.fn(() => ({
        state: loadState, reload: unused, save: state.save, reset: unused,
        createPersonal: unused, duplicate: unused,
      })),
      useCatalogue: () => ({ summaries: [], loading: false, error: null, refresh: () => {}, createPersonal: unused }),
      useWidgetVisibility: () => ({ allowed: state.allowed, loading: state.loading, error: state.error }),
    },
  };
});
afterEach(() => { cleanup(); vi.clearAllMocks(); vi.unstubAllGlobals(); });

const renderDashboard = (node: ReactElement) => render(node, {
  wrapper: ({ children }) => <AppRuntimeProvider runtime={{}}>{children}</AppRuntimeProvider>,
});

test("hides a denied widget before mounting its query and compacts the remaining layout", () => {
  renderDashboard(<DashboardSurface target={{ scope: "addon", key: "overview" }} />);
  expect(screen.queryByRole("heading", { name: "Incoming requests" })).toBeNull();
  expect(state.reads).not.toHaveBeenCalledWith("private");
  const article = screen.getByRole("heading", { name: "Shared work" }).closest("article")!;
  expect(article.style.gridColumn).toBe("1 / span 6");
});

test("an authorized empty widget stays visible and actor changes remove it", () => {
  state.allowed = [true];
  const { rerender } = renderDashboard(<DashboardSurface target={{ scope: "addon", key: "overview" }} />);
  expect(screen.getByRole("heading", { name: "Incoming requests" })).toBeTruthy();
  state.allowed = [false];
  rerender(<AppRuntimeProvider runtime={{}}><DashboardSurface target={{ scope: "addon", key: "overview" }} /></AppRuntimeProvider>);
  expect(screen.queryByRole("heading", { name: "Incoming requests" })).toBeNull();
});

test("pending visibility never starts a protected data query", () => {
  state.loading = true;
  renderDashboard(<DashboardSurface target={{ scope: "addon", key: "overview" }} />);
  expect(state.reads).not.toHaveBeenCalled();
});

test("a page dashboard renders the visible widget in the filling page body", () => {
  registry.definitions = { overview: pageDefinition };
  state.loading = true;
  const page = () => <Page><DashboardSurface target={{ scope: "addon", key: "overview" }} /></Page>;
  const { rerender } = renderDashboard(page());
  expect(screen.getByRole("status")).toBeTruthy();
  expect(screen.queryByText("Conversation body")).toBeNull();
  expect(state.reads).not.toHaveBeenCalled();

  state.loading = false;
  rerender(page());
  expect(screen.queryByText("Conversation body")).toBeNull();
  expect(state.reads).not.toHaveBeenCalled();

  state.allowed = [true];
  rerender(page());
  const conversation = screen.getByText("Conversation body");
  expect(conversation.getAttribute("data-presentation")).toBe("page");
  expect(conversation.parentElement!.classList.contains("flex-1")).toBe(true);
  expect(conversation.parentElement!.parentElement!.classList.contains("p-0")).toBe(true);
  expect(conversation.closest("article")).toBeNull();
  expect(screen.queryByRole("heading", { name: "Overview" })).toBeNull();
  expect(screen.queryByRole("heading", { name: "Conversation widget" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
  expect(registry.store?.useDashboard).not.toHaveBeenCalled();
});

test("the picker adds a contributed source-free kind through the normal grid editor", async () => {
  loadState = { status: "absent", capabilities: { canEdit: true, canReset: false, canTrash: false } };
  renderDashboard(<DashboardSurface target={{ scope: "addon", key: "overview" }} />);
  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  fireEvent.click(screen.getByRole("button", { name: "Add widget" }));
  const dialog = await screen.findByRole("dialog", { name: "Add a widget" });
  const section = within(dialog).getByRole("heading", { name: "Collaboration" }).parentElement!;
  fireEvent.click(within(section).getByRole("button", { name: /Conversation/ }));
  const conversation = screen.getByText("Conversation body");
  expect(conversation.getAttribute("data-presentation")).toBe("embedded");
  expect(conversation.closest("article")).toBeTruthy();
});

test("keyboard resize saves the widget kind's minimum dimensions", async () => {
  loadState = { status: "absent", capabilities: { canEdit: true, canReset: false, canTrash: false } };
  state.save.mockImplementationOnce(async ({ snapshot }) => ({
    persistedId: "dashboard-1", revision: 1, snapshot, capabilities: loadState.capabilities,
  }));
  const conversation = {
    ...pageDefinition.widgets[0]!,
    visibility: undefined,
    w: 3,
    h: 3,
  };
  renderDashboard(<DashboardSurface target={{ scope: "addon", key: "overview" }}
    definition={{ ...definition, widgets: [conversation] }} />);
  fireEvent.click(screen.getByRole("button", { name: "Edit" }));
  const cell = screen.getByRole("article", { name: "Conversation widget layout controls" });
  fireEvent.keyDown(cell, { key: "ArrowUp", shiftKey: true });
  expect(cell.style.gridRow).toBe("1 / span 2");
  fireEvent.keyDown(cell, { key: "ArrowUp", shiftKey: true });
  expect(cell.style.gridRow).toBe("1 / span 2");
  fireEvent.keyDown(cell, { key: "ArrowLeft", shiftKey: true });
  fireEvent.keyDown(cell, { key: "ArrowLeft", shiftKey: true });
  expect(cell.style.gridColumn).toBe("1 / span 2");

  fireEvent.click(screen.getByRole("button", { name: "Save layout" }));
  await waitFor(() => expect(screen.queryByRole("button", { name: "Save layout" })).toBeNull());
  expect(state.save.mock.calls[0]?.[0].snapshot.widgets).toMatchObject([
    { id: conversation.id, w: 2, h: 2 },
  ]);
});

test("a page dashboard always uses its code declaration", () => {
  registry.definitions = { overview: pageDefinition };
  const target = { scope: "addon" as const, key: "overview" };
  const ready: Extract<DashboardLoadState, { status: "ready" }> = {
    status: "ready", capabilities: { canEdit: false, canReset: false, canTrash: false },
    persistedId: "1", revision: 1, declarationRevision: pageDefinition.revision, name: "Saved",
    snapshot: { schemaVersion: 1, columns: 12, widgets: definition.widgets.slice() },
  };
  expect(visibleDashboardSnapshot(registry, target, ready).widgets.map(({ id }) => id)).toEqual(["conversation"]);
});

test.each([
  { ...pageDefinition, editable: true },
  { ...pageDefinition, widgets: [] },
  { ...pageDefinition, widgets: definition.widgets },
  { ...pageDefinition, widgets: [{ ...pageDefinition.widgets[0]!, isArchived: true }] },
])("rejects invalid page dashboard declarations", (invalid) => {
  expect(() => renderDashboard(<DashboardSurface target={{ scope: "addon", key: "overview" }} definition={invalid} />))
    .toThrow('Page dashboard "overview" must be locked and declare exactly one unarchived widget.');
});

test("query widgets keep refresh in their menu and never show a status footer", async () => {
  const authored: DashboardDefinition = {
    ...definition,
    widgets: [{
      ...widget, id: "authored", title: "Summary", kind: "authored", visibility: undefined,
      data: { shape: "none", binding: { dashboardKey: "overview", widgetId: "authored" } },
    }, definition.widgets[1]!],
    authored: { authored: () => <p>Authored results</p> },
  };
  renderDashboard(<DashboardSurface target={{ scope: "addon", key: "overview" }} definition={authored} />);
  const authoredCell = screen.getByRole("heading", { name: "Summary" }).closest("article")!;
  expect(within(authoredCell).getByText("Authored results")).toBeTruthy();
  expect(within(authoredCell).queryByRole("button", { name: "Summary options" })).toBeNull();
  const dataCell = screen.getByRole("heading", { name: "Shared work" }).closest("article")!;
  expect(dataCell.querySelector("footer")).toBeNull();
  expect(within(dataCell).queryByText("Live")).toBeNull();
  expect(within(dataCell).queryByRole("button", { name: "Refresh" })).toBeNull();
  fireEvent.click(within(dataCell).getByRole("button", { name: "Shared work options" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "Refresh" }));
  expect(state.refetch).toHaveBeenCalledOnce();
});

test("widget headings compose loaded totals, hints, and audience without statistic captions", () => {
  state.count = 7;
  const reading: DashboardDefinition = { ...definition, widgets: [{
    ...widget, id: "reading", title: "Open requests", visibility: undefined,
    options: { hint: "Filed this week", audience: "Reviewers" },
  }] };
  renderDashboard(<DashboardSurface target={{ scope: "addon", key: "overview" }} definition={reading} />);
  const heading = screen.getByRole("heading", { name: /Open requests/ });
  expect(heading.parentElement?.textContent).toBe("Open requests· 7· Filed this weekReviewers");
  expect(screen.queryByText("Value")).toBeNull();
  cleanup();
  const statistic: DashboardDefinition = { ...reading, widgets: [{
    ...reading.widgets[0]!, id: "statistic", title: "Decisions", kind: "stat",
    data: { shape: "value", source: { resource: "projects.Task", measure: { op: "count" } } },
  }] };
  renderDashboard(<DashboardSurface target={{ scope: "addon", key: "overview" }} definition={statistic} />);
  expect(screen.getByRole("heading", { name: /Decisions/ }).parentElement?.textContent).toContain("· 7");
  expect(screen.queryByText("Value")).toBeNull();
});

test("a full-view action composes the outward link affordance", () => {
  const linked = {
    ...widget,
    id: "linked",
    visibility: undefined,
    options: { fullViewRoute: "tasks.list" },
  };
  render(
    <AppRuntimeProvider runtime={{
      routeHref: createRouteHref([{ name: "tasks.list", path: "/tasks" }]),
    }}>
      <DashboardSurface
        target={{ scope: "addon", key: "overview" }}
        definition={{ ...definition, widgets: [linked] }}
      />
    </AppRuntimeProvider>,
  );

  const link = screen.getByRole("link", { name: "Open Incoming requests in full view" });
  expect(link.getAttribute("href")).toBe("/tasks");
  expect(link.querySelector(".glyph")).toBeTruthy();
});

test("a filtered widget links to its canonical collection without a query link declaration", () => {
  const resource = "projects.Task";
  const filter = { queue: { exact: "incoming" } };
  const linked: WidgetSpec = {
    ...widget,
    visibility: undefined,
    data: { shape: "rows", source: { resource, filter } },
  };
  const metadata = schemaFieldMetadataFromDataResources([testDataResource(resource)]);

  render(
    <ModelMetadataProvider metadata={metadata}>
      <AppRuntimeProvider runtime={{
        routeHref: createRouteHref([{ name: "tasks.list", path: "/tasks" }]),
        routesByResource: { [resource]: { collection: "tasks.list" } },
      }}>
        <DashboardSurface
          target={{ scope: "addon", key: "overview" }}
          definition={{ ...definition, widgets: [linked] }}
        />
      </AppRuntimeProvider>
    </ModelMetadataProvider>,
  );

  const href = screen.getByRole("link", { name: "Open Incoming requests in full view" }).getAttribute("href")!;
  const url = new URL(href, "https://example.test");
  expect(url.pathname).toBe("/tasks");
  expect(JSON.parse(url.searchParams.get("filter")!)).toEqual(filter);
});

test("a hosted full-view link retains its preset and page scope", () => {
  const linked: WidgetSpec = { ...widget, id: "inbox", visibility: undefined, kind: "resourceView",
    data: { shape: "resourceView", preset: "tasks.inbox" }, options: { fullViewRoute: "tasks.list" } };
  const filter = { company: { exact: "company-a" }, assessment: { exact: "risk" } };
  render(<AppRuntimeProvider runtime={{
    routeHref: createRouteHref([{ name: "tasks.list", path: "/tasks" }]),
    resourceViews: { "tasks.inbox": { id: "tasks.inbox", label: "Inbox", resource: "projects.Task" } },
  }}><DashboardSurface target={{ scope: "addon", key: "overview" }}
    definition={{ ...definition, widgets: [linked] }} pageScope={{ resource: "projects.Task", filter }} />
  </AppRuntimeProvider>);
  const href = screen.getByRole("link", { name: "Open Incoming requests in full view" }).getAttribute("href")!;
  const url = new URL(href, "https://example.test");
  expect(url.pathname).toBe("/tasks");
  expect(url.searchParams.get("preset")).toBe("tasks.inbox");
  expect(JSON.parse(url.searchParams.get("filter")!)).toEqual(filter);
});

test("absent dashboards use the server edit answer and declaration can turn editing off", () => {
  renderDashboard(<DashboardSurface target={{ scope: "addon", key: "overview" }} />);
  expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
  cleanup();
  loadState = { status: "absent", capabilities: { canEdit: true, canReset: false, canTrash: false } };
  renderDashboard(<DashboardSurface target={{ scope: "addon", key: "overview" }} />);
  expect(screen.getByRole("button", { name: "Edit" })).toBeTruthy();
  cleanup();
  renderDashboard(<DashboardSurface target={{ scope: "addon", key: "overview" }} definition={{ ...definition, editable: false }} />);
  expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
});

test("a changed declared revision replaces an older stored layout and still honors server capabilities", () => {
  loadState = {
    status: "ready", capabilities: { canEdit: false, canReset: true, canTrash: false },
    snapshot: { schemaVersion: 1, columns: 12, widgets: [{ ...widget, id: "stale", title: "Old widget", visibility: undefined }] },
    persistedId: "1", revision: 3, declarationRevision: "old", name: "Saved", description: "",
  };
  renderDashboard(<DashboardSurface target={{ scope: "addon", key: "overview" }} />);
  expect(screen.queryByRole("heading", { name: "Old widget" })).toBeNull();
  expect(screen.getByRole("heading", { name: "Shared work" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Reset" })).toBeNull();
});

test("the visible layout is the source for duplication when a declaration advances", () => {
  const stale = { schemaVersion: 1 as const, columns: 12, widgets: [{ ...widget, id: "stale" }] };
  const ready: Extract<DashboardLoadState, { status: "ready" }> = {
    status: "ready", capabilities: { canEdit: true, canReset: true, canTrash: false },
    snapshot: stale, persistedId: "1", revision: 3, declarationRevision: "old", name: "Saved",
  };
  const target = { scope: "addon" as const, key: "overview" };
  const visible = visibleDashboardSnapshot(registry, target, ready);
  expect(visible.widgets.map((item) => item.id)).toEqual(["private", "public"]);
  expect(visibleDashboardSnapshot(registry, target, { ...ready, declarationRevision: definition.revision })).toBe(stale);
});

test("a statistic uses its loaded value in the heading and body", () => {
  state.count = 5;
  const stat = { ...widget, id: "stat", kind: "stat", title: "Total", visibility: undefined,
    data: { shape: "value" as const, source: { resource: "projects.Task", measure: { op: "count" as const } } },
  };
  renderDashboard(<DashboardSurface target={{ scope: "addon", key: "overview" }}
    definition={{ ...definition, widgets: [stat] }} />);
  const article = screen.getByRole("heading", { name: "Total" }).closest("article")!;
  expect(within(article).getByRole("heading", { name: "Total" }).parentElement?.textContent).toContain("Total· 5");
  expect(article.querySelector("dd")?.textContent).toBe("0");
  expect(article.querySelector("number-flow-react")).toBeNull();
});

test("an undeclared fallback does not replace a personal saved layout", () => {
  const saved = { schemaVersion: 1 as const, columns: 12, widgets: [{ ...widget, id: "saved", title: "Saved widget", visibility: undefined }] };
  loadState = {
    status: "ready", capabilities: { canEdit: false, canReset: false, canTrash: false },
    snapshot: saved, persistedId: "1", revision: 2, declarationRevision: "", name: "Personal",
  };
  renderDashboard(<DashboardSurface target={{ scope: "personal", id: "1" }} fallbackSnapshot={{
    schemaVersion: 1, columns: 12, widgets: [{ ...widget, id: "fallback", title: "Fallback widget", visibility: undefined }],
  }} />);
  expect(screen.getByRole("heading", { name: "Saved widget" })).toBeTruthy();
  expect(screen.queryByRole("heading", { name: "Fallback widget" })).toBeNull();
});


test("dashboard pages compose the native display header with subtitle and actions", () => {
  renderDashboard(<DashboardSurface target={{ scope: "addon", key: "overview" }}
    headerDensity="comfortable" headingLevel={1} subtitle="Understand what needs attention."
    headerActions={<a href="/new">Add records</a>} />);
  expect(screen.getByRole("heading", { level: 1, name: "Overview" })).toBeTruthy();
  expect(screen.getByText("Understand what needs attention.")).toBeTruthy();
  expect(screen.getByRole("link", { name: "Add records" }).getAttribute("href")).toBe("/new");
});


test("summary and grid share the native page body scroller below the fixed header", () => {
  renderDashboard(<DashboardSurface target={{ scope: "addon", key: "overview" }}
    toolbar={<div data-testid="summary">Summary metrics</div>} />);
  const body = screen.getByTestId("summary").parentElement!;
  expect(body.className).toContain("overflow-auto");
  expect(body.className).toContain("p-0");
  expect(body.contains(screen.getByRole("heading", { name: "Overview" }))).toBe(false);
  const widget = screen.getByRole("heading", { name: "Shared work" }).closest("article")!;
  expect(body.contains(widget)).toBe(true);
  const layout = widget.parentElement!.parentElement!;
  expect(layout.className).toContain("p-4");
  expect(layout.className).not.toContain("overflow-auto");
  expect(layout.className).not.toContain("flex-1");
});
