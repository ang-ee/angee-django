// @vitest-environment happy-dom

import { useState } from "react";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterContextProvider, RouterProvider } from "@tanstack/react-router";
import { ResourceQuery } from "@angee/metadata";
import { testDataResource } from "@angee/metadata/testing";
import type { RefineTestDataProvider } from "@angee/refine/testing";
import { AppRuntimeProvider, Button, ModalsHost, ToastProvider, defaultWidgets, createRouteHref, useRouteParam, type WidgetDefinition } from "@angee/ui";
import { InAppLinkProvider, routerNavigator } from "@angee/ui/lib";
import { containersFromChildren } from "@angee/ui/runtime";
import { createUiTestProviders } from "@angee/ui/testing";
import { afterEach, expect, test, vi } from "vitest";

import { markdownPreviewWidget } from "@angee/ui/widgets/markdown";

import { KnowledgePageView, type KnowledgePageContentProps } from "./KnowledgePageView";
import { KnowledgePages, KnowledgeUpdatePageBody, PAGE_MODEL, type KnowledgePageDetail } from "./data/documents";

const resource = testDataResource(PAGE_MODEL, {
  resourceType: "knowledge/page",
  query: ResourceQuery.forRows({ fields: { id: { scalar: "ID" }, title: { scalar: "String" }, vault: { scalar: "ID" },
    parent: { scalar: "ID" }, is_trashed: { scalar: "Boolean" }, navigation_root: { scalar: "Boolean" } } }).contract,
  fields: [
    { name: "title", kind: "scalar", scalar: "String", readable: true, updatable: true,
      creatable: true, requiredOnCreate: true, aggregatable: false },
    { name: "is_trashed", kind: "scalar", scalar: "Boolean", readable: true, updatable: false,
      creatable: false, requiredOnCreate: false, aggregatable: false, trashable: true },
    { name: "permissions", kind: "list", scalar: "String", readable: true, updatable: false,
      creatable: false, requiredOnCreate: false, aggregatable: false },
  ],
});
const { Provider, createClient, clearClients } = createUiTestProviders({ resources: [resource], apiUrl: "test://knowledge-page" });
afterEach(() => { cleanup(); clearClients(); vi.restoreAllMocks(); });

// Keep the real form, RHF, query cache and mutation hooks. Only the widget's text
// control is simplified; CodeMirror has its own interaction coverage.
const markdownWidget: WidgetDefinition<string> = {
  edit: ({ value, onChange, onCommit }) => <textarea aria-label="Page body" value={value ?? ""}
    onChange={(event) => onChange?.(event.currentTarget.value)} onBlur={onCommit} />,
  read: ({ value }) => <p>{value}</p>,
};

function detail(overrides: Partial<KnowledgePageDetail> = {}): KnowledgePageDetail {
  return { id: "pg_guide", revision: 1, title: "Guide", kind: "note", permissions: ["write"], icon: "", vault: "vlt_reference",
    parent: null, copied_from: null, vault_label: "Reference", has_children: false, is_trashed: false, ancestors: [], wikilinks: [], updated_at: "2026-01-01T12:00:00Z", created_by_label: "Author", backlinks: [],
    markdown: { body: "Published instructions", body_hash: "original-hash", word_count: 2 }, ...overrides };
}

async function fixture(
  initial = detail(), editor = markdownWidget, content?: React.ComponentType<KnowledgePageContentProps>,
) {
  const containers = content ? containersFromChildren([{ address: "knowledge#page-content", models: true }], {
    "knowledge.Page#page-content": { "test.page-content": { content } },
  }) : undefined;
  let record = initial;
  let failure: Error | null = null;
  let readFailure: Error | null = null;
  let release: (() => void) | undefined;
  let pending: Promise<void> | undefined;
  let readPending: Promise<void> | undefined;
  let releaseRead: (() => void) | undefined;
  const client = createClient({ defaultOptions: { queries: { retry: false } } });
  const writes = vi.fn<(variables: Record<string, unknown>) => void>();
  const reads = vi.fn();
  const custom: NonNullable<RefineTestDataProvider["custom"]> = async ({ meta }) => {
    if (meta?.gqlQuery === KnowledgePages) return { data: { pages: [], pages_aggregate: { aggregate: { count: 0 } } } };
    if (meta?.gqlMutation !== KnowledgeUpdatePageBody) {
      reads();
      const snapshot = record;
      if (readPending) await readPending;
      if (readFailure) throw readFailure;
      return { data: { pages_by_pk: snapshot } };
    }
    const variables: Record<string, unknown> = meta.gqlVariables ?? {};
    writes(variables);
    if (pending) await pending;
    if (failure) throw failure;
    if (variables.expected_hash !== record.markdown?.body_hash) {
      return { data: { update_page_body: { ok: false, error_code: "STALE_BODY", error: "Body hash is stale", markdown: null } } };
    }
    if (variables.expected_revision !== record.revision) {
      return { data: { update_page_body: { ok: false, error_code: "STALE_REVISION", error: "Page revision is stale", markdown: null } } };
    }
    record = { ...record, revision: (record.revision ?? 0) + 1, title: String(variables.title ?? record.title), markdown: {
      body: String(variables.body), body_hash: `hash-${writes.mock.calls.length}`, word_count: 2,
    } };
    return { data: { update_page_body: { ok: true, error: null, error_code: null, markdown: { ...record.markdown, title: record.title, revision: record.revision } } } };
  };
  const update = vi.fn<NonNullable<RefineTestDataProvider["update"]>>(async ({ variables }) => {
    record = { ...record, ...(variables as Partial<KnowledgePageDetail>) };
    return { data: record };
  });
  const router = createRouter({ routeTree: createRootRoute(), history: createMemoryHistory({ initialEntries: ["/"] }) });
  const renderPage = (pageId = record.id) => <Provider dataProvider={{ custom, update }} queryClient={client}>
    <RouterContextProvider router={router}><ModalsHost><ToastProvider><AppRuntimeProvider runtime={{ routeHref: createRouteHref([{ name: "knowledge.page", path: "/knowledge/$id" }]), containers, widgets: {
      ...defaultWidgets, "markdown.editor": editor,
    } }}><KnowledgePageView pageId={pageId} />
    </AppRuntimeProvider></ToastProvider></ModalsHost></RouterContextProvider>
  </Provider>;
  const view = render(renderPage());
  await screen.findByDisplayValue(initial.title ?? "");
  return {
    writes, reads, update, client,
    get record() { return record; },
    remote: async (next: KnowledgePageDetail) => {
      record = next;
      await act(async () => { await client.invalidateQueries(); });
    },
    deferReads: () => { readPending = new Promise<void>((resolve) => { releaseRead = resolve; }); },
    resolveReads: async () => { await act(async () => { releaseRead?.(); await readPending; }); readPending = undefined; },
    fail: (error: Error | null) => { failure = error; },
    failReads: (error: Error | null) => { readFailure = error; },
    defer: () => { pending = new Promise<void>((resolve) => { release = resolve; }); },
    resolve: async () => { await act(async () => { release?.(); await pending; }); pending = undefined; },
    navigate: (next: KnowledgePageDetail) => { record = next; view.rerender(renderPage(next.id)); },
  };
}

function edit(label: string, value: string) {
  fireEvent.change(screen.getByRole("textbox", { name: label }), { target: { value } });
}

async function save() {
  fireEvent.click(await screen.findByRole("button", { name: "Save" }));
}

test.each([false, true])("Knowledge's form supplies exactly one trash verb for is_trashed=%s", async (is_trashed) => {
  await fixture(detail({ is_trashed, permissions: ["write", "delete"] }));
  fireEvent.click(await screen.findByRole("button", { name: "Actions" }));
  const label = is_trashed ? "Restore" : "Move to trash";
  await screen.findByRole("menuitem", { name: label });
  expect(screen.getAllByRole("menuitem", { name: label })).toHaveLength(1);
  expect(screen.queryByRole("menuitem", { name: is_trashed ? "Move to trash" : "Restore" })).toBeNull();
});

test("Knowledge's form offers no trash verb without projected delete permission", async () => {
  await fixture(detail({ permissions: ["write"] }));
  expect(screen.queryByRole("button", { name: "Actions" })).toBeNull();
});

test("an accepted copy links its readable source in the byline", async () => {
  await fixture(detail({ copied_from: { id: "pg_source", title: "Source page" } }));

  const source = await screen.findByRole("link", { name: "Source page" });
  expect(source.getAttribute("href")).toBe("/knowledge/pg_source");
  // getByText throws when the text is absent.
  screen.getByText(/created by Author/);
  screen.getByText(/copied from/);
});

test("native form saves title and body together and advances the hash for the next save", async () => {
  const f = await fixture();
  edit("Page title", "Draft title");
  edit("Page body", "Draft body");
  fireEvent.blur(screen.getByRole("textbox", { name: "Page body" }));
  expect(f.writes).not.toHaveBeenCalled();
  expect(screen.getAllByRole("button", { name: "Save" })).toHaveLength(1);
  await save();
  await waitFor(() => expect(screen.queryByRole("button", { name: "Save" })).toBeNull());
  expect(f.writes).toHaveBeenLastCalledWith({ page: "pg_guide", title: "Draft title", body: "Draft body", expected_hash: "original-hash", expected_revision: 1 });
  expect(f.update).not.toHaveBeenCalled();
  expect(f.reads).toHaveBeenCalledTimes(2);
  edit("Page body", "Second body");
  await save();
  await waitFor(() => expect(f.record.markdown?.body).toBe("Second body"));
  expect(f.writes).toHaveBeenLastCalledWith(expect.objectContaining({ expected_hash: "hash-1", expected_revision: 2 }));
});

test("asynchronously composed content precedes the same Markdown editor and preserves its pending edit", async () => {
  function ReadOnlyContent({ render }: KnowledgePageContentProps) {
    const [available, setAvailable] = useState(false);
    return render({ beforeBody: available ? <p>Imported properties</p> :
      <Button type="button" onClick={() => setAvailable(true)}>Load properties</Button> });
  }
  const f = await fixture(detail(), markdownWidget, ReadOnlyContent);
  const editor = screen.getByRole("textbox", { name: "Page body" });
  edit("Page body", "Updated page body");
  fireEvent.click(screen.getByRole("button", { name: "Load properties" }));
  const details = await screen.findByText("Imported properties");
  expect(screen.getByRole("textbox", { name: "Page body" })).toBe(editor);
  expect(details.compareDocumentPosition(editor) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  await save();
  await waitFor(() => expect(f.writes).toHaveBeenCalledWith(expect.objectContaining({ body: "Updated page body" })));
});

test("Discard restores the native form baseline without a write", async () => {
  const f = await fixture();
  edit("Page title", "Discard title");
  edit("Page body", "Discard body");
  fireEvent.click(await screen.findByRole("button", { name: "Discard" }));
  await screen.findByDisplayValue("Published instructions");
  expect(screen.getByDisplayValue("Guide")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  expect(f.writes).not.toHaveBeenCalled();
});

test("a stale body keeps the draft and uses the native reload-saved recovery", async () => {
  const f = await fixture();
  edit("Page body", "My draft");
  await f.remote(detail({ markdown: { body: "Remote body", body_hash: "remote-hash", word_count: 2 } }));
  await save();
  await screen.findByText("Body hash is stale");
  expect(screen.getByDisplayValue("My draft")).toBeTruthy();
  expect(f.writes).toHaveBeenLastCalledWith(expect.objectContaining({ expected_hash: "original-hash" }));
  fireEvent.click(screen.getByRole("button", { name: "Reload saved record" }));
  await screen.findByDisplayValue("Remote body");
  edit("Page body", "Resolved body");
  await save();
  await waitFor(() => expect(f.record.markdown?.body).toBe("Resolved body"));
});

test("transport failure preserves both fields for a normal Save retry", async () => {
  const f = await fixture();
  f.fail(new Error("Offline"));
  edit("Page title", "Retry title");
  edit("Page body", "Retry body");
  await save();
  await screen.findByText("Offline");
  expect(screen.getByDisplayValue("Retry title")).toBeTruthy();
  expect(screen.getByDisplayValue("Retry body")).toBeTruthy();
  f.fail(null);
  await save();
  await waitFor(() => expect(f.record.title).toBe("Retry title"));
});

test("a body-only save preserves a concurrent title change", async () => {
  const f = await fixture();
  edit("Page body", "My body");
  await f.remote(detail({ title: "Renamed remotely" }));
  await save();
  await waitFor(() => expect(f.record.markdown?.body).toBe("My body"));
  expect(f.record.title).toBe("Renamed remotely");
  expect(f.writes).toHaveBeenLastCalledWith({ page: "pg_guide", body: "My body", expected_hash: "original-hash", expected_revision: 1 });
});

test("typing during a pending save remains dirty against the accepted hash", async () => {
  const f = await fixture();
  f.defer();
  edit("Page body", "First body");
  await save();
  await waitFor(() => expect(f.writes).toHaveBeenCalledTimes(1));
  edit("Page body", "Later body");
  await f.resolve();
  await waitFor(() => expect(f.record.markdown?.body).toBe("First body"));
  expect(screen.getByDisplayValue("Later body")).toBeTruthy();
  await save();
  await waitFor(() => expect(f.record.markdown?.body).toBe("Later body"));
  expect(f.writes).toHaveBeenLastCalledWith(expect.objectContaining({ expected_hash: "hash-1", expected_revision: 2 }));
});

test("revoked write permission makes the native form read-only", async () => {
  const f = await fixture();
  await f.remote(detail({ permissions: [] }));
  await screen.findByRole("heading", { name: "Guide" });
  expect(screen.queryByRole("textbox")).toBeNull();
  expect(screen.getByText("Published instructions")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
});

test("folders use generated CRUD and the existing empty child-page surface", async () => {
  const f = await fixture(detail({ kind: "folder", markdown: null }));
  expect(await screen.findByText("No pages here yet")).toBeTruthy();
  expect(screen.queryByRole("textbox", { name: "Page body" })).toBeNull();
  edit("Page title", "Renamed folder");
  await save();
  await waitFor(() => expect(f.update).toHaveBeenCalledTimes(1));
  expect(f.writes).not.toHaveBeenCalled();
  expect(f.record.title).toBe("Renamed folder");
});

test("changing page identity mounts a fresh native form", async () => {
  const f = await fixture();
  edit("Page body", "Previous page draft");
  f.navigate(detail({ id: "pg_other", title: "Other page" }));
  await screen.findByDisplayValue("Other page");
  expect(screen.getByDisplayValue("Published instructions")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
});

test("the accepted response acknowledges Save while derived refresh is held", async () => {
  const f = await fixture();
  f.deferReads();
  edit("Page title", "Accepted title");
  edit("Page body", "Accepted body");
  await save();
  await waitFor(() => expect(screen.queryByRole("button", { name: "Save" })).toBeNull());
  expect(f.client.isFetching()).toBeGreaterThan(0);
  expect(screen.getByDisplayValue("Accepted title")).toBeTruthy();
  expect(screen.getByDisplayValue("Accepted body")).toBeTruthy();
  edit("Page body", "Next accepted body");
  await save();
  await waitFor(() => expect(screen.queryByRole("button", { name: "Save" })).toBeNull());
  expect(f.writes).toHaveBeenLastCalledWith(expect.objectContaining({ expected_hash: "hash-1", expected_revision: 2 }));
  await f.resolveReads();
  await waitFor(() => expect(f.client.isFetching()).toBe(0));
  expect(screen.getByDisplayValue("Next accepted body")).toBeTruthy();
});

test("a read started before acceptance cannot replay the old body after Save", async () => {
  const f = await fixture();
  f.deferReads();
  act(() => { void f.client.invalidateQueries(); });
  await waitFor(() => expect(f.client.isFetching()).toBeGreaterThan(0));
  edit("Page body", "Accepted after old read");
  await save();
  await waitFor(() => expect(screen.queryByRole("button", { name: "Save" })).toBeNull());
  await f.resolveReads();
  await waitFor(() => expect(f.client.isFetching()).toBe(0));
  expect(screen.getByDisplayValue("Accepted after old read")).toBeTruthy();
});


test("a failed background refresh retains the accepted page and editor draft through retry", async () => {
  const f = await fixture();
  edit("Page title", "Accepted title");
  edit("Page body", "Accepted body");
  f.failReads(new Error("Page refresh is offline"));
  await save();
  await screen.findByRole("alert");
  await waitFor(() => expect(screen.queryByRole("button", { name: "Save" })).toBeNull());
  expect(screen.getByDisplayValue("Accepted title")).toBeTruthy();
  expect(screen.getByDisplayValue("Accepted body")).toBeTruthy();
  expect(screen.getByText("Page refresh is offline")).toBeTruthy();
  const editor = screen.getByRole("textbox", { name: "Page body" });
  edit("Page body", "Draft after accepted save");
  const reads = f.reads.mock.calls.length;
  f.failReads(null);
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(f.reads.mock.calls.length).toBeGreaterThan(reads));
  await waitFor(() => expect(f.client.isFetching()).toBe(0));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getByRole("textbox", { name: "Page body" })).toBe(editor);
  expect(screen.getByDisplayValue("Draft after accepted save")).toBeTruthy();
  expect(screen.getByDisplayValue("Accepted title")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Save" })).toBeTruthy();
  expect(f.writes).toHaveBeenCalledOnce();
});


test("wikilinks with headings resolve the page title from the canonical link index", async () => {
  await fixture(detail({ markdown: { body: "[[Guide#Heading]]", body_hash: "hash", word_count: 1 },
    wikilinks: [{ title: "Guide", page: "pg_target" }],
  }), markdownPreviewWidget);
  const link = await screen.findByRole("link", { name: "Guide#Heading" });
  expect(link.getAttribute("href")).toBe("/knowledge/pg_target#Heading");
});

test("imported wikilinks distinguish the title hash from the URL fragment", async () => {
  await fixture(detail({ markdown: { body: "[Read it](<wikilink:Guide%23One#Chapter%202>)", body_hash: "hash", word_count: 2 },
    wikilinks: [{ title: "Guide#One", page: "pg_target" }],
  }), markdownPreviewWidget);
  const link = await screen.findByRole("link", { name: "Read it" });
  expect(link.getAttribute("href")).toBe("/knowledge/pg_target#Chapter%202");
});

test("a cross-page heading link scrolls after the destination read finishes", async () => {
  const scroll = vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(() => {});
  const source = detail({
    id: "pg_source", title: "Source",
    markdown: { body: "[Read setup](<wikilink:Guide#Caf%C3%A9%20Setup>)", body_hash: "source", word_count: 2 },
    wikilinks: [{ title: "Guide", page: "pg_guide" }],
  });
  const destination = detail({
    markdown: { body: "## Café *Setup*", body_hash: "target", word_count: 2 },
  });
  let revealDestination!: () => void;
  const delayed = new Promise<void>((resolve) => { revealDestination = resolve; });
  const custom: NonNullable<RefineTestDataProvider["custom"]> = async ({ meta }) => {
    if (meta?.gqlVariables?.id === source.id) return { data: { pages_by_pk: source } };
    await delayed;
    return { data: { pages_by_pk: destination } };
  };
  const { router } = renderRoutedKnowledge("/knowledge/pg_source", custom);

  fireEvent.click(await screen.findByRole("link", { name: "Read setup" }));
  await waitFor(() => expect(router.state.location.pathname).toBe("/knowledge/pg_guide"));
  expect(screen.queryByRole("heading", { name: "Café Setup" })).toBeNull();
  revealDestination();
  const heading = await screen.findByRole("heading", { name: "Café Setup" });
  expect(heading.id.endsWith(":café-setup")).toBe(true);
  expect(scroll.mock.contexts).toContain(heading);
});

test("a copied local heading href resolves after reopening the Knowledge document", async () => {
  const scroll = vi.spyOn(Element.prototype, "scrollIntoView").mockImplementation(() => {});
  const page = detail({
    markdown: { body: "[Jump to setup](#setup)\n\n## Setup", body_hash: "local", word_count: 4 },
  });
  const pathname = `/knowledge/${page.id}`;
  const read: NonNullable<RefineTestDataProvider["custom"]> = async () => ({ data: { pages_by_pk: page } });
  const first = renderRoutedKnowledge(pathname, read);
  const copiedHref = (await screen.findByRole("link", { name: "Jump to setup" })).getAttribute("href")!;
  const firstHeading = screen.getByRole("heading", { name: "Setup" });
  expect(decodeURIComponent(copiedHref)).toBe(`#${firstHeading.id}`);

  first.unmount();
  scroll.mockClear();
  renderRoutedKnowledge(pathname + copiedHref, read);
  const reopenedHeading = await screen.findByRole("heading", { name: "Setup" });
  expect(reopenedHeading).not.toBe(firstHeading);
  expect(reopenedHeading.id).toBe(firstHeading.id);
  expect(scroll.mock.contexts).toContain(reopenedHeading);
});

function renderRoutedKnowledge(initialHref: string, custom: NonNullable<RefineTestDataProvider["custom"]>) {
  const path = "/knowledge/$id";
  const root = createRootRoute();
  const page = createRoute({
    getParentRoute: () => root, path,
    component: () => <KnowledgePageView pageId={useRouteParam("id") ?? ""} />,
  });
  const router = createRouter({
    routeTree: root.addChildren([page]),
    history: createMemoryHistory({ initialEntries: [initialHref] }),
  });
  const view = render(<Provider dataProvider={{ custom }}>
    <ModalsHost><ToastProvider><AppRuntimeProvider runtime={{
      routeHref: createRouteHref([{ name: "knowledge.page", path }]),
      widgets: { ...defaultWidgets, "markdown.editor": markdownPreviewWidget },
    }}>
      <InAppLinkProvider navigate={routerNavigator(router)}><RouterProvider router={router} /></InAppLinkProvider>
    </AppRuntimeProvider></ToastProvider></ModalsHost>
  </Provider>);
  return { ...view, router };
}
