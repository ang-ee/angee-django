// @vitest-environment happy-dom
import { searchFixture } from "../views/resource/search/search-fixture.test-support";

import { fireEvent, render, screen, within } from "@testing-library/react";
import { RouterContextProvider, createMemoryHistory, createRootRoute, createRouter } from "@tanstack/react-router";
import { ModelMetadataProvider, schemaFieldMetadataFromDataResources } from "@angee/metadata";
import { testDataResource, testQueryField } from "@angee/metadata/testing";
import { describe, expect, test, vi } from "vitest";
import * as v from "valibot";
import { useEffect, type ReactElement } from "react";

import { DashboardSnapshotSchema, parseDashboardSnapshot, type DashboardWidgetData, type HostedResourceViewProps, type WidgetSpec } from "./headless";
import { BUILTIN_DASHBOARD_WIDGET_KINDS } from "./kinds";
import { AppRuntimeProvider } from "../runtime/runtime";
import { createRouteHref } from "../runtime/route-href";
import { useResourceView } from "../views/resource/resource-view-context";
import { listChromeState } from "../views/resource/resource-view-types";
import { ResourceToolbar } from "../toolbars/ResourceToolbar";
import { GanttLane } from "../views/gantt/gantt-lane";

const TableWidget = BUILTIN_DASHBOARD_WIDGET_KINDS.find(({ id }) => id === "table")!.Component;
const ResourceViewWidget = BUILTIN_DASHBOARD_WIDGET_KINDS.find(({ id }) => id === "resourceView")!.Component;
const nestedFields = {
  "step_run.run.id": testQueryField("step_run.run.id"),
  "step_run.run.workflow.name": testQueryField("step_run.run.workflow.name"),
  "step_run.step.name": testQueryField("step_run.step.name"),
  "step_run.status": testQueryField("step_run.status", {
    kind: "enum", values: [{ value: "pending", description: "Pending review" }],
  }),
};
const spec: WidgetSpec = {
  schemaVersion: 1,
  id: "review-rows",
  kind: "table",
  kindVersion: 1,
  title: "Reviews",
  data: {
    shape: "rows",
    source: {
      resource: "workflows.Decision",
      fields: Object.keys(nestedFields),
    },
  },
  options: {},
  x: 0,
  y: 0,
  w: 6,
  h: 4,
  isArchived: false,
};
const data: DashboardWidgetData = {
  value: null,
  series: [],
  rows: [],
  queryFields: nestedFields,
  identity: { field: "public_key" },
  fetching: false,
  error: null,
  live: false,
  updatedAt: null,
  refetch: () => {},
};

const renderWidget = (node: ReactElement) => render(node, {
  wrapper: ({ children }) => <AppRuntimeProvider runtime={{}}>{children}</AppRuntimeProvider>,
});

describe("dashboard table columns", () => {
  test("uses the route's field vocabulary ahead of an old column label", () => {
    const metadata = schemaFieldMetadataFromDataResources([testDataResource("workflows.Decision", {
      fields: [{ name: "title", label: "Request", kind: "scalar", scalar: "String", readable: true,
        aggregatable: false, creatable: false, updatable: false, requiredOnCreate: false }],
    })]);
    render(<ModelMetadataProvider metadata={metadata}><AppRuntimeProvider runtime={{}}>
      <TableWidget spec={{ ...spec, data: { shape: "rows", source: { resource: "workflows.Decision", fields: ["title"] } },
        options: { columns: [{ path: "title", label: "Old label" }] } }}
        data={{ ...data, queryFields: { title: testQueryField("title") }, rows: [{ public_key: "one", title: "A" }] }} />
    </AppRuntimeProvider></ModelMetadataProvider>);
    expect(screen.getByRole("columnheader").textContent).toBe("Request");
  });
  test("keeps the table footprint while its first actor-scoped read is pending", () => {
    renderWidget(<TableWidget spec={spec} data={{ ...data, fetching: true }} />);
    const status = screen.getByRole("status");
    expect(status.textContent).toContain("Loading");
    expect(status.querySelectorAll("[aria-hidden='true']").length).toBeGreaterThan(2);
  });
  test("an explicit record route makes the first cell a native record link", () => {
    const router = createRouter({ routeTree: createRootRoute(), history: createMemoryHistory({ initialEntries: ["/"] }) });
    render(<RouterContextProvider router={router}><AppRuntimeProvider runtime={{ routeHref: createRouteHref([{ name: "review.record", path: "/review/$id" }]) }}>
      <TableWidget spec={{ ...spec, options: { recordRoute: "review.record" } }} data={{ ...data, rows: [{ public_key: "review-1", step_run: { step: { name: "Review" } } }] }} />
    </AppRuntimeProvider></RouterContextProvider>);
    expect(screen.getByRole("link").getAttribute("href")).toBe("/review/review-1");
  });
  test("renders declared nested paths in order, with labels and nullable relations", () => {
    renderWidget(<TableWidget
      spec={{
        ...spec,
        options: {
          columns: [
            { path: "step_run.run.id", label: "Run" },
            { path: "step_run.run.workflow.name", label: "Workflow" },
            { path: "step_run.step.name" },
            { path: "step_run.status", label: "Status" },
          ],
        },
      }}
      data={{
        ...data,
        rows: [
          {
            public_key: "decision-1",
            unselected: "Not a column",
            step_run: {
              status: "pending",
              status_label: "Ignored companion guess",
              step: { name: "Confirm details" },
              run: { id: "run-1", workflow: { name: "Document intake" } },
            },
          },
          { public_key: "decision-2", step_run: null },
        ],
      }}
    />);

    expect(screen.getAllByRole("columnheader").map((cell) => cell.textContent))
      .toEqual(["Run", "Workflow", "Step Run Step Name", "Status"]);
    const rows = screen.getAllByRole("row");
    expect(within(rows[1]!).getAllByRole("cell").map((cell) => cell.textContent))
      .toEqual(["run-1", "Document intake", "Confirm details", "Pending review"]);
    expect(within(rows[2]!).getAllByRole("cell").map((cell) => cell.textContent))
      .toEqual(["—", "—", "—", "—"]);
  });

  test("defaults to selected logical fields in declaration order, excluding native identity", () => {
    const queryFields = {
      public_key: testQueryField("public_key", { scalar: "ID" }),
      title: testQueryField("title"),
      status: testQueryField("wire_status", { kind: "enum", values: [{ value: "PENDING", description: "Needs review" }] }),
    };
    renderWidget(<TableWidget
      spec={{ ...spec, data: { shape: "rows", source: { resource: "workflows.Decision", fields: ["public_key", "status", "title"] } } }}
      data={{ ...data, queryFields, rows: [{ public_key: "decision-1", title: "Review", wire_status: "PENDING", extra: "Not selected" }] }}
    />);

    expect(screen.getAllByRole("columnheader").map((cell) => cell.textContent)).toEqual(["Status", "Title"]);
    expect(screen.getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["Needs review", "Review"]);
  });

  test("uses declared row projections and relation labels without normalizing wire values", () => {
    const queryFields = {
      count: testQueryField("message_count", { scalar: "Int" }),
      channel: testQueryField("channel.public_key", {
        kind: "relation",
        scalar: "ID",
        relation: { model: "messaging.Channel", identityPath: "channel.public_key", labelPath: "channel.display_name" },
      }),
      "channel.display_name": testQueryField("channel.display_name"),
      status: testQueryField("wire_status", {
        kind: "enum",
        values: [{ value: "PENDING", description: "Awaiting review" }],
        filter: {
          field: "status", scalar: "Enum", values: [], operators: ["exact"],
          valueMap: [{ from: "PENDING", to: "pending" }],
        },
      }),
    };
    renderWidget(<TableWidget
      spec={{
        ...spec,
        data: { shape: "rows", source: { resource: "messaging.Message", fields: Object.keys(queryFields) } },
        options: { columns: [{ path: "count" }, { path: "channel" }, { path: "status" }] },
      }}
      data={{
        ...data,
        queryFields,
        rows: [
          { id: "message-1", message_count: 0, channel: { public_key: "chan_1", display_name: "Inbox" }, wire_status: "PENDING" },
          { id: "message-2", message_count: 7, channel: { public_key: "chan_2", id: "wrong-id", display_name: null }, wire_status: "PENDING" },
          { id: "message-3", message_count: null, channel: null, wire_status: null },
        ],
      }}
    />);

    expect(screen.getAllByRole("columnheader").map((cell) => cell.textContent)).toEqual(["Count", "Channel", "Status"]);
    const rows = screen.getAllByRole("row");
    expect(within(rows[1]!).getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["0", "Inbox", "Awaiting review"]);
    expect(within(rows[2]!).getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["7", "chan_2", "Awaiting review"]);
    expect(within(rows[3]!).getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["—", "—", "—"]);
  });

  test.each([
    { columns: [], path: [] },
    { columns: [{ path: "" }], path: [0, "path"] },
    { columns: [{ path: "title", label: null }], path: [0, "label"] },
    { columns: [{ path: "title", label: "" }], path: [0, "label"] },
    { columns: [{ path: "title", extra: true }], path: [0, "extra"] },
    { columns: [{ path: "title" }, { path: "title" }], path: [1, "path"] },
    { columns: [{ path: "not_selected" }], path: [0, "path"] },
  ])("preserves the exact nested issue path for invalid columns: %j", ({ columns, path }) => {
    const result = v.safeParse(DashboardSnapshotSchema, {
      schemaVersion: 1,
      columns: 12,
      widgets: [{ ...spec, options: { columns } }],
    });
    expect(result.success).toBe(false);
    expect(result.issues?.[0].path?.map(({ key }) => key)).toEqual(["widgets", 0, "options", "columns", ...path]);
  });

  test.each([
    { shape: "value", source: { resource: "workflows.Decision" } },
    { shape: "series", source: { resource: "workflows.Decision" } },
    { shape: "none", binding: { dashboardKey: "review", widgetId: "action" } },
  ])("rejects declared columns on non-row widgets: %j", (widgetData) => {
    expect(() => parseDashboardSnapshot({
      schemaVersion: 1,
      columns: 12,
      widgets: [{ ...spec, data: widgetData, options: { columns: null } }],
    })).toThrow("options.columns is only valid for row widgets");
  });

  test("renders malformed columns as a widget error without throwing", () => {
    renderWidget(<TableWidget spec={{ ...spec, options: { columns: false } }} data={data} />);
    expect(screen.getByRole("alert")).toBeTruthy();
    expect(screen.queryByRole("table")).toBeNull();
  });

  test("keeps record row elements when rows reorder and declares accessible table headers", () => {
    const widget = { ...spec, data: { shape: "rows" as const, source: { resource: "workflows.Decision", fields: ["title"] } } };
    const queryFields = { title: testQueryField("title") };
    const first = { public_key: "decision-1", title: "First" };
    const second = { public_key: "decision-2", title: "Second" };
    const { rerender } = renderWidget(<>
      <h3 id="reviews-title">Pending reviews</h3>
      <TableWidget spec={widget} data={{ ...data, queryFields, rows: [first, second] }} titleId="reviews-title" />
    </>);
    const firstRow = screen.getByText("First").closest("tr");
    expect(screen.getByRole("table", { name: "Pending reviews" }).getAttribute("aria-labelledby")).toBe("reviews-title");
    expect(screen.getByRole("columnheader").getAttribute("scope")).toBe("col");

    rerender(<>
      <h3 id="reviews-title">Pending reviews</h3>
      <TableWidget spec={widget} data={{ ...data, queryFields, rows: [second, first] }} titleId="reviews-title" />
    </>);
    expect(screen.getByText("First").closest("tr")).toBe(firstRow);
    expect(screen.getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["Second", "First"]);
  });

  test("preserves archived widget options without applying active row column validation", () => {
    const snapshot = parseDashboardSnapshot({
      schemaVersion: 1,
      columns: 12,
      widgets: [{ ...spec, isArchived: true, options: { columns: false } }],
    });
    expect(snapshot.widgets[0]!.options.columns).toBe(false);
  });
});

test("a standalone widget kind does not need a binding, while an authored panel requires one", () => {
  const sourceFree: WidgetSpec = { ...spec, kind: "example.independent", data: { shape: "none" } };
  const snapshot = { schemaVersion: 1, columns: 12, widgets: [sourceFree] };
  expect(parseDashboardSnapshot(snapshot).widgets[0]?.data).toEqual({ shape: "none" });
  expect(() => parseDashboardSnapshot({ ...snapshot, widgets: [{ ...sourceFree, kind: "authored" }] }))
    .toThrow("Authored widgets require a binding and no data source.");
  expect(() => parseDashboardSnapshot({ ...snapshot, widgets: [{ ...spec, kind: "authored" }] }))
    .toThrow("Authored widgets require a binding and no data source.");
});

test("hosts a shipped list preset with reduced chrome and reports the server total", async () => {
  const onCountChange = vi.fn();
  const rowVerb = vi.fn();
  const observed = vi.fn();
  const search = searchFixture({ catalog: { filters: [{ id: "open", label: "Open", filter: { status: "open" } }] } });
  function DeclaredView(props: HostedResourceViewProps) {
    const view = useResourceView();
    observed({ ...props, preset: view.state.preset, queryError: view.state.queryError, baseFilter: view.baseFilter });
    useEffect(() => {
      props.onListStateChange({ rows: [], total: 17, page: 1, pageSize: 20,
        pageCount: 1, hasNext: false, hasPrev: false, fetching: false });
    }, [props.onListStateChange]);
    // The standard list resolves the hosted chrome through its presentation's defaults.
    const chrome = listChromeState(props.presentation, props.chrome, { total: 17, page: 1, pageSize: 20, queryDirty: false });
    return <><div>Standard list</div><button type="button" onClick={rowVerb}>Open record</button><ResourceToolbar
      pager={{ total: 17, page: 1, pageSize: 20 }} view="list" availableViews={["list", "board"]}
      search={search}
      onViewChange={() => {}} chrome={chrome}
    /></>;
  }
  const hosted: WidgetSpec = { ...spec, kind: "resourceView", data: { shape: "resourceView", preset: "desk.open" },
    options: { fullViewRoute: "desk.records" } };
  expect(parseDashboardSnapshot({ schemaVersion: 1, columns: 12, widgets: [hosted] }).widgets[0]?.data)
    .toEqual({ shape: "resourceView", preset: "desk.open" });
  render(<AppRuntimeProvider runtime={{ resourceViews: {
    "desk.open": { id: "desk.open", preset: "desk.open", label: "Open records", resource: "notes.Note",
      fixedFilter: { status: { exact: "open" } }, view: "list" },
  } }}>
    <ResourceViewWidget spec={hosted}
      data={data} hostedView={DeclaredView} onCountChange={onCountChange} />
  </AppRuntimeProvider>);
  expect(screen.getByText("Standard list")).toBeTruthy();
  screen.getByRole("button", { name: "Open record" }).click();
  expect(rowVerb).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole("button", { name: "Search options" }));
  const input = await screen.findByRole("combobox", { name: "Filter records" });
  fireEvent.input(input, { target: { value: "document" }, inputType: "insertText" });
  fireEvent.click(await screen.findByRole("option", { name: "Search Title for: document" }));
  expect(search.setText).toHaveBeenCalledExactlyOnceWith("document", "title");
  expect(screen.queryByLabelText("Previous page")).toBeNull();
  expect(screen.queryByLabelText("Board view")).toBeNull();
  expect(observed.mock.lastCall?.[0]).toMatchObject({ presentation: "embedded", scope: "inherit",
    chrome: { heading: false, search: true, pager: false },
    preset: "desk.open", baseFilter: { status: { exact: "open" } } });
  expect(observed.mock.lastCall?.[0].queryError).toBeFalsy();
  expect(onCountChange).toHaveBeenCalledWith(17);
});

test("a hosted Gantt keeps the declaration's lane details", () => {
  const hosted: WidgetSpec = { ...spec, kind: "resourceView",
    data: { shape: "resourceView", preset: "desk.schedule" },
    options: { fullViewRoute: "desk.schedule" } };
  function DeclaredView(props: HostedResourceViewProps) {
    return <div data-presentation={props.presentation}>
      <GanttLane details={{ title: "Review rollout", secondary: "Planning", people: [{ id: "one", name: "Ari" }] }} />
    </div>;
  }
  render(<AppRuntimeProvider runtime={{ resourceViews: {
    "desk.schedule": { id: "desk.schedule", preset: "desk.schedule", label: "Schedule",
      resource: "notes.Note", view: "gantt" },
  } }}><ResourceViewWidget spec={hosted} data={data} hostedView={DeclaredView} /></AppRuntimeProvider>);
  expect(screen.getByText("Review rollout").closest("[data-presentation]")?.getAttribute("data-presentation")).toBe("embedded");
  expect(screen.getByText("Planning")).toBeTruthy();
  expect(screen.getByText("Ari")).toBeTruthy();
});
