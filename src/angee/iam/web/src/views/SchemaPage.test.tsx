// @vitest-environment happy-dom

import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, test, vi } from "vitest";
import {
  ChatterTabsTestHost,
  PrimaryPaneTestHost,
  ShellPageTestProviders,
} from "@angee/app/testing";

import type { IAMResourceSchema } from "../documents";
import { SchemaPage, buildSchemaGraph } from "./SchemaPage";

/** Echo a translation key with its variables, so graph text is asserted without the catalogue. */
const translate = (key: string, vars?: Record<string, unknown>): string =>
  `${key}${vars ? JSON.stringify(vars) : ""}`;

function edgeBetween(graph: ReturnType<typeof buildSchemaGraph>, source: string, target: string) {
  return graph.edges.find((item) => item.source === source && item.target === target);
}

// One mocked `rebac_schema` payload routed through `useAuthoredQuery`. Sorted by
// the page to `iam/user` first, so that resource is the default selection.
const SCHEMA = {
  rebac_schema: [
    {
      resource_type: "notes/note",
      relations: [
        { name: "owner", allowed_subject_types: ["auth/user"] },
      ],
      permissions: [{ name: "edit", conditions: [{ name: "owner" }] }],
    },
    {
      resource_type: "iam/user",
      relations: [{ name: "self", allowed_subject_types: ["auth/user"] }],
      permissions: [{ name: "view", conditions: [{ name: "self" }] }],
    },
  ],
};

const sdkMocks = vi.hoisted(() => ({
  schema: {
    data: undefined as unknown,
    isFetching: false,
    error: null as Error | null,
    refetch: vi.fn(),
  },
}));

vi.mock("@angee/refine", async (importOriginal) => {
  const { IamRebacSchema } = await import("../documents");
  return {
    ...(await importOriginal<typeof import("@angee/refine")>()),
    useAuthoredQuery: (document: unknown) =>
      document === IamRebacSchema
        ? sdkMocks.schema
        : { data: undefined, isFetching: false, error: null, refetch: vi.fn() },
  };
});

vi.mock("@tanstack/react-router", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@tanstack/react-router")>()),
  useNavigate: () => vi.fn(),
  useSearch: () => ({}),
}));

describe("IAM schema page", () => {
  beforeAll(() => {
    Object.defineProperty(globalThis, "ResizeObserver", {
      configurable: true,
      value: class ResizeObserver {
        observe(): void {}
        unobserve(): void {}
        disconnect(): void {}
      },
    });
  });

  afterEach(() => {
    cleanup();
    sdkMocks.schema.data = undefined;
    sdkMocks.schema.isFetching = false;
    sdkMocks.schema.error = null;
    sdkMocks.schema.refetch.mockReset();
  });

  test("publishes the resource-type navigator into the shell primary pane", () => {
    sdkMocks.schema.data = SCHEMA;
    renderPage();

    // The navigator is published into the shell primary pane, not the page's
    // own DOM. The graph canvas (the page's content) stays on the page.
    const primary = screen.getByTestId("shell-primary");
    const tree = within(primary).getByRole("tree");
    expect(within(tree).getByRole("treeitem", { name: /Note/ })).toBeTruthy();
    expect(within(tree).getByRole("treeitem", { name: /User/ })).toBeTruthy();
    // The graph canvas (content) renders on the page itself.
    expect(screen.getByText("Permission graph")).toBeTruthy();
    expect(document.querySelector(".react-flow__handle-bottom")).toBeTruthy();
    expect(document.querySelector(".react-flow__handle-right")).toBeNull();
  });

  test("lays out only the selected resource type's relations and permissions", () => {
    sdkMocks.schema.data = SCHEMA;
    renderPage();

    // Schema edges never cross resource types, so the default selection
    // (`iam/user`) is the whole graph; `notes/note` stays in the navigator.
    // The relation `self` is the edge to the type it points at, not a node.
    const graph = document.querySelector<HTMLElement>(".react-flow")!;
    expect(within(graph).getByText("auth/user")).toBeTruthy();
    expect(within(graph).getByText("via self")).toBeTruthy();
    expect(within(graph).getByText("View")).toBeTruthy();
    expect(within(graph).queryByText("Self")).toBeNull();
    expect(within(graph).queryByText("Edit")).toBeNull();
    expect(screen.getByText("3 nodes")).toBeTruthy();
  });

  test("draws a relation as the edge from the type to the type it points at", () => {
    const graph = buildSchemaGraph({
      resource_type: "purchase/order_line",
      relations: [
        { name: "parent", allowed_subject_types: ["purchase/order"] },
        { name: "viewer", allowed_subject_types: ["auth/group#member", "auth/user"] },
        { name: "editor", allowed_subject_types: ["auth/group#member", "auth/user"] },
        { name: "flag", allowed_subject_types: [] },
      ],
      permissions: [
        { name: "read", conditions: [{ name: "parent->read" }, { name: "viewer" }, { name: "flag" }, { name: "write" }] },
        { name: "write", conditions: [{ name: "parent->write" }, { name: "editor" }] },
      ],
    } satisfies IAMResourceSchema, translate);
    const line = "resource:purchase/order_line";
    const order = "target:purchase/order_line:purchase/order";
    const user = "target:purchase/order_line:auth/user";
    const group = "target:purchase/order_line:auth/group#member";
    const flag = "relation:purchase/order_line:flag";
    const read = "permission:purchase/order_line:read";
    const node = (id: string) => graph.nodes.find((item) => item.id === id);

    // Order Line —parent→ Order, and Order feeds read and write through parent->….
    expect(node(order)).toMatchObject({ kind: "target", title: "Order", code: "purchase/order" });
    expect(edgeBetween(graph, line, order)).toMatchObject({ kind: "relation", label: "parent" });
    expect(edgeBetween(graph, order, read)?.label).toBe("parent->read");
    expect(edgeBetween(graph, order, "permission:purchase/order_line:write")?.label).toBe("parent->write");
    // Relations to the same types share their nodes; their names merge on one edge.
    expect(node(group)?.title).toBe("Group · member");
    expect(edgeBetween(graph, line, user)?.label).toBe("viewer, editor");
    expect(edgeBetween(graph, line, group)?.label).toBe("viewer, editor");
    expect(edgeBetween(graph, user, read)?.label).toBe("viewer");
    // A relation without a declared subject keeps a relation node of its own.
    expect(node(flag)).toMatchObject({ title: "Flag", kindLabel: "schema.relationKind" });
    expect(edgeBetween(graph, line, flag)?.label).toBe("flag");
    expect(edgeBetween(graph, flag, read)?.label).toBe("flag");
    // A condition naming a permission (`write` in read) draws no edge.
    expect(graph.edges.filter((item) => item.target === read).map((item) => item.label).sort())
      .toEqual(["flag", "parent->read", "viewer", "viewer"]);
  });

  test("draws per-type parent relations as one Parent link, and a single one as its type", () => {
    const thread = buildSchemaGraph({
      resource_type: "messaging/thread",
      relations: [
        { name: "parent__accounting_entry", allowed_subject_types: ["accounting/entry"] },
        { name: "parent__knowledge_page", allowed_subject_types: ["knowledge/page"] },
        { name: "viewer", allowed_subject_types: ["auth/user:*"] },
      ],
      permissions: [
        { name: "read", conditions: [{ name: "parent__accounting_entry->read" }, { name: "parent__knowledge_page->read" }, { name: "viewer" }] },
      ],
    } satisfies IAMResourceSchema, translate);
    const parent = "target:messaging/thread:parent__*";
    expect(thread.nodes.filter((item) => item.kind === "target").map((item) => item.id)).toEqual([
      parent,
      "target:messaging/thread:auth/user:*",
    ]);
    expect(thread.nodes.find((item) => item.id === parent)).toMatchObject({
      title: "schema.parentTitle",
      code: 'schema.parentTypes{"count":2}',
      detail: "Entry, Page",
    });
    expect(edgeBetween(thread, "resource:messaging/thread", parent)?.label).toBe("parent");
    expect(edgeBetween(thread, parent, "permission:messaging/thread:read")?.label).toBe("parent->read");
    // The wildcard subject reads as "any".
    expect(thread.nodes.find((item) => item.code === "auth/user:*")?.title).toBe('schema.anySubject{"label":"User"}');

    const file = buildSchemaGraph({
      resource_type: "storage/file",
      relations: [{ name: "parent__storage_folder", allowed_subject_types: ["storage/folder"] }],
      permissions: [{ name: "read", conditions: [{ name: "parent__storage_folder->read" }] }],
    } satisfies IAMResourceSchema, translate);
    const folder = "target:storage/file:storage/folder";
    expect(file.nodes.find((item) => item.id === folder)?.title).toBe("Folder");
    expect(edgeBetween(file, folder, "permission:storage/file:read")?.label).toBe("parent__storage_folder->read");
  });

  test("publishes an additive inspector chatter tab for the selected resource", () => {
    sdkMocks.schema.data = SCHEMA;
    renderPage();

    // The inspector is an additive secondary tab; the page publishes only it,
    // leaving the shell's default agent/comments/activity tabs in place.
    const inspector = screen.getByTestId("tab-inspector");
    expect(within(inspector).getAllByText("Inspector")).toHaveLength(1);
    // The default selection (`iam/user`, first after the alpha sort) drives the
    // inspector body.
    expect(within(inspector).getByText("User")).toBeTruthy();
    expect(within(inspector).getByText("Relations")).toBeTruthy();
    expect(within(inspector).getByText("Permissions")).toBeTruthy();
  });

  test("publishes nothing while the first load is in flight", () => {
    sdkMocks.schema.isFetching = true;
    renderPage();

    // The pending explorer is a skeleton: its label is announced once, never shown as copy.
    expect(screen.getByRole("status").textContent).toBe("Loading schema…");
    // No explorer/inspector is published, so the shell falls back to its own
    // primary/secondary content.
    expect(screen.getByTestId("shell-primary").childNodes).toHaveLength(0);
    expect(screen.queryByTestId("tab-inspector")).toBeNull();
  });
});

function renderPage(): ReturnType<typeof render> {
  return render(
    <ShellPageTestProviders>
      <SchemaPage />
      <PrimaryPaneTestHost />
      <ChatterTabsTestHost />
    </ShellPageTestProviders>
  );
}
