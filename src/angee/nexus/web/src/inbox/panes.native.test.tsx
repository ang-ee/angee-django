// @vitest-environment happy-dom
import { ShellPageTestProviders } from "@angee/app/testing";
import { parseFlatSearch, stringifyFlatSearch } from "@angee/app";
import { PaneToolbarHost, ResourceViewProvider, ToastProvider, useResourceView, type ResourceViewContextValue } from "@angee/ui";
import { createUiTestProviders } from "@angee/ui/testing";
import type { RefineTestDataProvider } from "@angee/refine/testing";
import { createMemoryHistory, createRootRoute, createRouter, RouterProvider } from "@tanstack/react-router";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { InboxNavigatorPane } from "./Navigator";
import { InboxResultsPane } from "./Results";
import { InboxRelatedPane } from "./Related";
import { InboxAccounts, InboxConnections, InboxNavigator, InboxNavigatorGroups, InboxRelatedTarget, InboxResultGroups, InboxResults, InboxSelection } from "./documents";
import type { InboxResultPageRow } from "./documents";
import { COLLECTION_INITIAL, RESULTS_INITIAL, useInboxNavigation } from "./state";

// Messaging's New message is its own suite's: here it stands in as the header control that reports a
// written message's id, so the inbox's wiring of it is what this suite proves.
vi.mock("@angee/messaging", async (original) => ({
  ...await original<typeof import("@angee/messaging")>(),
  NewMessageAction: ({ onSent }: { onSent?: (id: string) => void }) => (
    <button type="button" onClick={() => onSent?.("msg-written")}>New message</button>
  ),
}));

// The model metadata a test serves, as resource metadata would; every other model reads as it does.
const served = vi.hoisted(() => ({ models: {} as Record<string, unknown> }));
vi.mock("@angee/metadata", async (original) => {
  const actual = await original<typeof import("@angee/metadata")>();
  function useModelMetadata(label: string) {
    const metadata = actual.useModelMetadata(label);
    return (served.models[label] ?? metadata) as never;
  }
  return { ...actual, useModelMetadata };
});

const { Provider, clearClients } = createUiTestProviders({ apiUrl: "test://nexus-panes", providerNames: [],
  queryClientConfig: { defaultOptions: { queries: { retry: false, staleTime: Infinity } } } });
afterEach(() => { cleanup(); clearClients(); served.models = {}; });

const message = {
  id: "msg-one", title: "A message", preview: "A preview", platform: "email", direction: "INBOUND",
  sent_at: "2026-10-01T12:00:00Z", created_at: "2026-10-01T12:00:00Z", channel: null,
  sender: { display_name: "Ada", value: "ada@example.com", party: null }, thread: { id: "thread-one", title: { text: "A conversation" } },
};

/** `pending` documents never resolve, so a pane stays in its loading shape; `pinned` is a target of that kind with those rows. */
function fixture(
  pane: "navigator" | "results" | "related", initialSearch = "", status = false, pending: readonly unknown[] = [],
  pinned?: { kind: string; rows: readonly unknown[] },
  fileFields: Partial<NonNullable<InboxResultPageRow["file"]>> = {},
) {
  const rowMessage = status ? { ...message, platform: "WHATSAPP", channel: { display_name: "Alexis" },
    thread: { ...message.thread, modality: "STATUS" } } : message;
  let view: ResourceViewContextValue;
  const dataProvider = { custom: vi.fn(async ({ meta }) => {
    const variables = meta?.gqlVariables ?? {};
    const document = meta?.gqlQuery;
    if (pending.includes(document)) return new Promise<never>(() => undefined);
    if (document === InboxAccounts) return { data: { inbox_accounts: [], inbox_platforms: ["email"], inbox_relation_kinds: [] } };
    if (document === InboxSelection) return { data: { inbox_selection: { id: "party:ada", label: "Ada" } } };
    const navigatorRow = {
      id: variables.parent ? "circle:child" : "party:ada", label: variables.parent ? "Child circle" : "Ada", count: 60,
      latest: rowMessage.sent_at, first: rowMessage.sent_at, preview: "A preview", handle: null, party: null,
      thread: variables.options?.lens === "groups" ? rowMessage.thread : null,
      circle: variables.options?.lens === "circles" ? { id: variables.parent ? "child" : "root", name: "Circle" } : null,
      parent_id: variables.parent ? "party:ada" : null, has_children: !variables.parent,
    };
    const content = variables.options?.lens === "attachments" || variables.options?.lens === "text";
    // A leaf read pages one group; the groups read carries each group's page 1.
    const resultPage = variables.leaf_size ? 1 : variables.page;
    const resultRow = {
      id: content ? "file:attachment" : "result-one", latest: rowMessage.sent_at, count: 2, part_count: content ? 2 : 0,
      message_id: rowMessage.id,
      part: content ? { id: "part-one", name: "Report.pdf", role: "BODY" } : null,
      file: content ? { id: "attachment", filename: "Report.pdf", url: "/report.pdf", mime_type: { mime_type: "application/pdf" }, size_bytes: "20", ...fileFields } : null,
      fragment: null,
    };
    const resultMessages = [{ ...rowMessage, title: `Message page ${resultPage}` }];
    if (document === InboxNavigator) return { data: { inbox_navigator: { count: 60, message_count: 60, rows: [navigatorRow] } } };
    if (document === InboxNavigatorGroups || document === InboxResultGroups) {
      const results = document === InboxResultGroups;
      return { data: { [results ? "inbox_result_groups" : "inbox_navigator_groups"]: {
        count: 30, record_count: 60, message_count: 60,
        rows: [{ value: "thread:thread-one", label: status ? "Status updates" : `Conversation ${variables.page}`, modality: status ? "status" : "direct", count: 60, message_count: 60,
          rows: results ? [resultRow] : [navigatorRow] }],
        ...(results ? { messages: resultMessages } : {}),
      } } };
    }
    if (document === InboxResults) return { data: { inbox_results: { count: 60, message_count: 60, rows: [resultRow], messages: resultMessages } } };
    if (document === InboxRelatedTarget) return { data: { inbox_related_target: pinned ? {
      id: `${pinned.kind}:pinned`, kind: pinned.kind, label: "Pinned", count: pinned.rows.length,
      unit: pinned.kind, source: null, part: null, file: null, fragment: null,
    } : {
      id: "file:one", kind: "file", label: "Pinned file", count: 60, unit: "messages", source: null, part: null, file: null,
      fragment: null,
    } } };
    if (document === InboxConnections) return { data: { inbox_connections: pinned ? {
      count: pinned.rows.length, message_count: pinned.rows.length, rows: pinned.rows, messages: [],
    } : {
      count: 60, message_count: 60,
      rows: [{ id: "connection-one", message_id: rowMessage.id, part: null, handle: null, src_id: null, dst_id: null }],
      messages: [rowMessage],
    } } };
    throw new Error("Unexpected inbox operation");
  }) } satisfies RefineTestDataProvider;
  function Pane() {
    view = useResourceView();
    const navigation = useInboxNavigation();
    return pane === "navigator" ? <InboxNavigatorPane coverage={{}} onCoverage={vi.fn()} timezone="UTC" navigation={navigation} />
      : pane === "results" ? <InboxResultsPane timezone="UTC" navigation={navigation} />
        : <PaneToolbarHost><InboxRelatedPane navigation={navigation} /></PaneToolbarHost>;
  }
  const namespace = { navigator: "s", results: "c", related: "r" }[pane];
  const root = createRootRoute({ component: () => <ResourceViewProvider namespace={namespace}
    initialState={pane === "results" ? RESULTS_INITIAL : COLLECTION_INITIAL}><Pane /></ResourceViewProvider> });
  const router = createRouter({ routeTree: root, parseSearch: parseFlatSearch, stringifySearch: stringifyFlatSearch,
    history: createMemoryHistory({ initialEntries: [`/${initialSearch}`] }) });
  render(<Provider dataProvider={dataProvider}><ShellPageTestProviders><ToastProvider><RouterProvider router={router} /></ToastProvider></ShellPageTestProviders></Provider>);
  return { router, custom: dataProvider.custom, get view() { return view!; } };
}

test("navigator pane controls keep finder state in s and preserve the results scope", async () => {
  const f = fixture("navigator", "?message=retained&c.page=3");
  await screen.findByRole("button", { name: /Ada/ });
  expect(screen.queryByRole("table")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "More" }));
  const order = await screen.findByRole("menuitemradio", { name: "Name, ascending" });
  expect(order.getAttribute("aria-checked")).toBe("false");
  fireEvent.click(order);
  await waitFor(() => expect(f.view.state.sorting).toEqual([{ id: "label", desc: false }]));
  expect(f.router.state.location.search).toMatchObject({ message: "retained", "c.page": "3" });
  expect(f.router.state.location.search).toHaveProperty("s.sort");
  fireEvent.click(screen.getByRole("button", { name: "Search options" }));
  fireEvent.input(await screen.findByRole("combobox", { name: "Filter records" }), { target: { value: "Ada" }, inputType: "insertText" });
  fireEvent.click(await screen.findByRole("option", { name: /Search .* for: Ada/ }));
  await waitFor(() => expect(f.view.state.filter).toEqual({ text: { iContains: "Ada" } }));
  expect(f.router.state.location.search).toHaveProperty("s.filter");
  expect(screen.getByRole("combobox", { name: "Filter records" })).toBeTruthy();
});

test("result pane labels expand native groups and page members independently", async () => {
  const f = fixture("results");
  await screen.findByRole("button", { name: "Collapse Conversation 1" });
  const row = await screen.findByRole("button", { name: /Message page 1/ });
  expect(screen.getAllByRole("button", { name: /Message page 1/ })).toHaveLength(1);
  expect(screen.queryByRole("button", { name: /A conversation/ })).toBeNull();
  expect(row.closest("ul")).toBeTruthy();
  expect(screen.queryByRole("table")).toBeNull();
  fireEvent.click(row);
  await waitFor(() => expect(f.router.state.location.search).toMatchObject({ thread: "thread-one", at: "message:msg-one" }));
  expect(f.router.state.location.search).not.toHaveProperty("message");
  fireEvent.click(screen.getByRole("button", { name: "Message details" }));
  await waitFor(() => expect(f.router.state.location.search).toHaveProperty("message", "msg-one"));
  const pager = screen.getByRole("navigation", { name: /Conversation 1/ });
  // Page 1 came with the groups read; only a later page reads the group's rows.
  expect(f.custom.mock.calls.some(([request]) => request.meta?.gqlQuery === InboxResults)).toBe(false);
  expect(f.custom.mock.calls.some(([request]) => request.meta?.gqlQuery === InboxResultGroups
    && request.meta.gqlVariables?.leaf_size === 3)).toBe(true);
  fireEvent.click(within(pager).getByRole("button", { name: /Next/ }));
  await screen.findByRole("button", { name: /Message page 2/ });
  expect(f.custom.mock.calls.some(([request]) => request.meta?.gqlQuery === InboxResults
    && request.meta.gqlVariables?.page === 2 && request.meta.gqlVariables?.size === 3)).toBe(true);
  expect(f.view.state.pagination.pageIndex).toBe(0);
  fireEvent.click(screen.getByRole("button", { name: "Collapse Conversation 1" }));
  await waitFor(() => expect(screen.queryByRole("button", { name: /Message page 2/ })).toBeNull());
  fireEvent.click(screen.getByRole("button", { name: "Conversation 1" }));
  await waitFor(() => expect(f.router.state.location.search).toHaveProperty("thread", "thread-one"));
});

test("related pointers open their message while its pager stays in r", async () => {
  const f = fixture("related", "?related=file:one&sender=party:ada&c.page=3");
  const row = await screen.findByRole("button", { name: /A message/ });
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  await waitFor(() => expect(f.view.state.pagination.pageIndex).toBe(1));
  expect(f.router.state.location.search).toMatchObject({ "r.page": "2", "c.page": "3", sender: "party:ada" });
  fireEvent.click(row);
  await waitFor(() => expect(f.router.state.location.search).toHaveProperty("message", "msg-one"));
  expect(f.router.state.location.search).toHaveProperty("related", "file:one");
});

test("circle labels leave focus and activation to the tree", async () => {
  const f = fixture("navigator", "?finder=circles");
  const tree = await screen.findByRole("treeitem", { name: /Ada/ });
  expect(within(tree).queryByRole("button", { name: /Ada/ })).toBeNull();
  tree.focus();
  fireEvent.keyDown(tree, { key: "Enter" });
  await waitFor(() => expect(f.router.state.location.search).toHaveProperty("circle", "root"));
});

test.each(["senders", "recipients", "handles"])("%s selects a message scope without clearing either finder or Related", async (finder) => {
  const f = fixture("navigator", `?finder=${finder}&c.page=3&related=file:pinned&r.page=4&s.page=2`);
  fireEvent.click(await screen.findByRole("button", { name: /Ada/ }));
  await waitFor(() => expect(f.router.state.location.search).toMatchObject({ sender: "party:ada", related: "file:pinned", "r.page": "4", "s.page": "2" }));
  expect(f.router.state.location.search).not.toHaveProperty("c.page");
  expect(f.custom.mock.calls.some(([request]) => request.meta?.gqlQuery === InboxNavigator && request.meta.gqlVariables?.options?.lens === finder)).toBe(true);
});

test("group navigator opens the full conversation while retaining the selected results", async () => {
  const f = fixture("navigator", "?finder=groups&sender=party:retained&lens=attachments&c.page=3");
  fireEvent.click(await screen.findByRole("button", { name: /Ada/ }));
  await waitFor(() => expect(f.router.state.location.search).toMatchObject({ thread: "thread-one", sender: "party:retained", lens: "attachments", "c.page": "3" }));
  fireEvent.click(screen.getByRole("button", { name: "All conversations" }));
  await waitFor(() => expect(f.router.state.location.search).not.toHaveProperty("sender"));
  expect(f.router.state.location.search).not.toHaveProperty("thread");
  expect(f.router.state.location.search).toHaveProperty("lens", "attachments");
});

test("result lenses retain filters, selection and pinned content while resetting their own grouping and page", async () => {
  const filter = { text: { iContains: "renewal" }, platform: { exact: "email" } };
  const f = fixture("results", `?sender=party:ada&c.page=3&related=file:pinned&r.page=4&c.filter=${encodeURIComponent(JSON.stringify(filter))}`);
  await screen.findByRole("button", { name: /Message page 1/ });
  for (const [label, lens, field] of [["Timeline", "timeline", "by_day"], ["Attachments", "attachments", undefined], ["Shared text", "text", undefined], ["Conversations", "conversations", "by_conversation"]] as const) {
    fireEvent.click(screen.getByRole("combobox", { name: "Show results as" }));
    const option = await screen.findByRole("option", { name: label });
    fireEvent.pointerDown(option, { pointerType: "mouse", button: 0 });
    fireEvent.click(option);
    await waitFor(() => expect(f.router.state.location.search).toMatchObject({ lens, sender: "party:ada", related: "file:pinned", "r.page": "4" }));
    expect(f.view.state.pagination.pageIndex).toBe(0);
    expect(f.view.state.groupStack).toEqual(field ? [{ field }] : []);
    expect(f.view.state.filter).toEqual(filter);
    // A grouped lens reads its first pages through the groups document; a flat lens through rows.
    await waitFor(() => expect(f.custom.mock.calls.some(([request]) => (field ? InboxResultGroups : InboxResults) === request.meta?.gqlQuery
      && request.meta.gqlVariables?.options?.lens === lens && request.meta.gqlVariables?.sender === "party:ada"
      && request.meta.gqlVariables?.search?.text === "renewal")).toBe(true));
  }
});

test("an attachment previews, reads its source and pins its uses through separate actions", async () => {
  const f = fixture("results", "?lens=attachments&c.group=&sender=party:ada&r.page=4");
  fireEvent.click(await screen.findByRole("button", { name: /Report.pdf/ }));
  expect(await screen.findByRole("dialog", { name: "Report.pdf" })).toBeTruthy();
  expect(f.router.state.location.search).not.toHaveProperty("message");
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  fireEvent.click(screen.getByRole("button", { name: "Read source message" }));
  await waitFor(() => expect(f.router.state.location.search).toMatchObject({ message: "msg-one", part: "part-one", sender: "party:ada" }));
  fireEvent.click(screen.getByRole("button", { name: "2 matching uses" }));
  await waitFor(() => expect(f.router.state.location.search).toMatchObject({ related: "file:attachment", relatedFrom: "msg-one", message: "msg-one", lens: "attachments" }));
  expect(f.router.state.location.search).not.toHaveProperty("r.page");
});

test("an unreadable attachment keeps the source-message action and offers no preview or matching uses", async () => {
  const f = fixture("results", "?lens=attachments&c.group=", false, [], undefined, {
    filename: null, content_hash: null, url: null, mime_type: null, size_bytes: null,
  });
  const row = await screen.findByRole("button", { name: /Report.pdf.*File unavailable/ });
  expect(screen.queryByRole("button", { name: "2 matching uses" })).toBeNull();
  fireEvent.click(row);
  await waitFor(() => expect(f.router.state.location.search).toMatchObject({ message: "msg-one", part: "part-one" }));
  expect(screen.queryByRole("dialog")).toBeNull();
});

const handle = (id: string, name: string, value: string) => ({
  id, display_name: name, value, platform: "EMAIL", party_link_confirmed: false, avatar: null, party: null, merged_into: null,
});
const connection = { provenance: "", confidence: null, message_id: null, part: null, src_id: null, dst_id: null };
const enumOf = (...labels: string[]) => ({ values: labels.map((label) => ({ value: label.toUpperCase(), description: label })) });
/** The visible text of each pinned row the pane lists. */
const pinnedRows = () => screen.getAllByRole("listitem")
  .map((row) => row.textContent?.replace(/\s+/g, " ").trim() ?? "")
  .filter((text) => /^(Ada|Bob|Unavailable identity)\b/.test(text));

test("the Participants pane labels its sender From and each recipient by its role, readable or not", async () => {
  served.models = { "messaging.Recipient": { fields: { role: enumOf("To", "Cc", "Bcc") } } };
  fixture("related", "?related=participants:msg-one&relatedFrom=msg-one", false, [], { kind: "participants", rows: [
    { ...connection, id: "sender:msg-one", label: "Ada", role: "sender", handle: handle("h-ada", "Ada", "ada@example.com") },
    { ...connection, id: "rcp_bob", label: "Bob", role: "to", handle: handle("h-bob", "Bob", "bob@example.com") },
    { ...connection, id: "rcp_ada", label: "Ada", role: "cc", handle: handle("h-ada", "Ada", "ada@example.com") },
    { ...connection, id: "rcp_hidden", label: "Unavailable identity", role: "bcc", handle: null },
  ] });
  await waitFor(() => expect(pinnedRows()).toEqual([
    "Ada · Fromada@example.com", "Bob · Tobob@example.com", "Ada · Ccada@example.com", "Unavailable identity · Bcc",
  ]));
});

test("a Handles row carries no role and is labelled by its handle's platform", async () => {
  served.models = { "messaging.Message": { fields: { platform: enumOf("Email") } } };
  fixture("related", "?related=handles:party-ada", false, [], { kind: "handles", rows: [
    { ...connection, id: "hnd_bob", label: "Bob", role: "", handle: handle("h-bob", "Bob", "bob@example.com") },
  ] });
  await waitFor(() => expect(pinnedRows()).toEqual(["Bob · Emailbob@example.com"]));
});

test("a row with neither a role nor a readable handle shows its label alone", async () => {
  fixture("related", "?related=participants:msg-one", false, [], { kind: "participants", rows: [
    { ...connection, id: "rcp_hidden", label: "Unavailable identity", role: "", handle: null },
  ] });
  await waitFor(() => expect(pinnedRows()).toEqual(["Unavailable identity"]));
});

test("closing Related clears only its target and native collection state", async () => {
  const f = fixture("related", "?related=file:one&relatedFrom=msg-one&r.page=3&sender=party:ada&message=msg-one&c.page=4&s.page=2");
  fireEvent.click(await screen.findByRole("button", { name: "Close links" }));
  await waitFor(() => expect(f.router.state.location.search).not.toHaveProperty("related"));
  expect(f.router.state.location.search).not.toHaveProperty("relatedFrom");
  expect(f.router.state.location.search).not.toHaveProperty("r.page");
  expect(f.router.state.location.search).toMatchObject({ sender: "party:ada", message: "msg-one", "c.page": "4", "s.page": "2" });
});


test("status rows name their author and account and open an update instead of the shared feed", async () => {
  const filter = encodeURIComponent(JSON.stringify({ kind: { exact: "updates" }, account: { exact: "acc_one" } }));
  const f = fixture("results", `?sender=party:ada&c.filter=${filter}`, true);
  await screen.findByRole("button", { name: "Collapse Status updates" });
  const row = await screen.findByRole("button", { name: /Ada.*status update.*Alexis/ });
  expect(screen.getByRole("combobox", { name: "Show results as" }).textContent).toContain("By source");
  fireEvent.click(row);
  await waitFor(() => expect(f.router.state.location.search).toHaveProperty("message", "msg-one"));
  expect(f.router.state.location.search).not.toHaveProperty("thread");
  fireEvent.click(screen.getByTitle("View status updates"));
  await waitFor(() => expect(f.router.state.location.search).toMatchObject({ lens: "timeline", sender: "party:ada" }));
  expect(f.view.state.filter).toMatchObject({ account: { exact: "acc_one" }, kind: { exact: "updates" } });
  expect(f.router.state.location.search).not.toHaveProperty("message");
});

/** The skeleton rows a pending status draws; loading copy lives only in its screen-reader label. */
const skeletonRows = (status: HTMLElement) => [...status.children].filter((child) => child.getAttribute("aria-hidden") === "true");

test("a pending selection and results read load as a title skeleton and pane-row skeletons, never loading copy", async () => {
  fixture("results", "?sender=party:ada", false, [InboxSelection, InboxResults, InboxResultGroups]);
  await waitFor(() => expect(screen.getAllByRole("status").some((status) =>
    status.textContent === "Loading…" && skeletonRows(status).length > 0)).toBe(true));
  expect(screen.getAllByRole("status").some((status) => status.textContent === "Loading inbox…")).toBe(true);
  expect(screen.queryAllByText(/Loading/, { ignore: ".sr-only, script, style" })).toEqual([]);
});

test("a pending Links target keeps its label slot as a skeleton while its uses list", async () => {
  fixture("related", "?related=file:one&sender=party:ada", false, [InboxRelatedTarget]);
  await screen.findByRole("button", { name: /A message/ });
  expect(screen.getAllByRole("status").some((status) => status.textContent === "Loading inbox…")).toBe(true);
  expect(screen.queryByText("Pinned file")).toBeNull();
  expect(screen.queryAllByText(/Loading/, { ignore: ".sr-only, script, style" })).toEqual([]);
});

test("the results header offers New message beside clearing the selection, and a written message opens in the reader", async () => {
  const f = fixture("results", "?sender=party:ada");
  const header = (await screen.findByRole("button", { name: "Clear selection" })).parentElement!;
  expect(within(header).getByRole("button", { name: "New message" })).toBeTruthy();
  fireEvent.click(within(header).getByRole("button", { name: "New message" }));
  await waitFor(() => expect(f.router.state.location.search).toMatchObject({ message: "msg-written", sender: "party:ada" }));
});
