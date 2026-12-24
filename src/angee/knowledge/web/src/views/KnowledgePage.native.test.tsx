// @vitest-environment happy-dom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from "@tanstack/react-router";
import type { DocumentType } from "@angee/gql/console";
import { ResourceQuery, type QueryFilter } from "@angee/metadata";
import { testDataResource } from "@angee/metadata/testing";
import { invalidateAuthoredQueries } from "@angee/refine";
import type { RefineTestDataProvider } from "@angee/refine/testing";
import { PrimaryPaneTestHost, ShellPageTestProviders } from "@angee/app/testing";
import { createUiTestProviders } from "@angee/ui/testing";
import { createRouteHref, defaultWidgets, InAppLinkProvider, ModalsHost, ToastProvider } from "@angee/ui";
import { routerNavigator } from "@angee/ui/lib";
import { KnowledgePage } from "./KnowledgePage";
import {
  KnowledgePage as PageDocument, KnowledgePages, KnowledgeSearchPassages, KnowledgeVault, KnowledgeVaults,
  type KnowledgePageDetail,
} from "../data/documents";

type SearchResult = DocumentType<typeof KnowledgeSearchPassages>["search_passages"];

const pageQuery = ResourceQuery.forRows({ fields: {
  id: { scalar: "ID" }, title: { scalar: "String" }, vault: { scalar: "ID" }, parent: { scalar: "ID" },
  is_trashed: { scalar: "Boolean" }, navigation_root: { scalar: "Boolean" }, removed_root: { scalar: "Boolean" },
} });
const vaultQuery = ResourceQuery.forRows({ fields: { id: { scalar: "ID" }, name: { scalar: "String" }, is_trashed: { scalar: "Boolean" } } });
const { Provider, createClient, clearClients } = createUiTestProviders({ resources: [
  testDataResource("knowledge.Page", { query: pageQuery.contract, fields: [
    { name: "title", kind: "scalar", scalar: "String", readable: true, updatable: true,
      creatable: true, requiredOnCreate: true, aggregatable: false },
  ] }),
  testDataResource("knowledge.MarkdownPage"),
  testDataResource("knowledge.Vault", { query: vaultQuery.contract }),
], queryClientConfig: { defaultOptions: { queries: { retry: false, staleTime: Infinity } } } });
const href = createRouteHref([{ name: "knowledge.home", path: "/knowledge" }, { name: "knowledge.page", path: "/knowledge/$id" },
  { name: "knowledge.vault", path: "/knowledge/vaults/$vault" }, { name: "knowledge.settings", path: "/knowledge/settings" }]);
const vaults = [{ id: "vlt_a", name: "Reference", permissions: ["write"], is_trashed: false },
  { id: "vlt_b", name: "Research", permissions: ["write"], is_trashed: false }];
function page(id: string, title: string, vault = "vlt_a"): KnowledgePageDetail {
  return { id, revision: 1, title, vault, kind: "note", icon: "", vault_label: vault === "vlt_a" ? "Reference" : "Research",
    permissions: ["write"], parent: null, copied_from: null, is_trashed: false, has_children: false, ancestors: [], wikilinks: [], backlinks: [],
    markdown: null, updated_at: "2026-10-20", created_by_label: "Author" };
}
const rows = [page("pg_a", "Alpha"), page("pg_b", "Beta"), page("pg_c", "Gamma", "vlt_b")].map((record) => ({ ...record, navigation_root: true }));
rows.push({ ...page("pg_folder", "Projects"), kind: "folder", has_children: true, navigation_root: true });
rows.push({ ...page("pg_leaf", "Nested"), parent: "pg_folder", navigation_root: false });
function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>((release) => { resolve = release; });
  return { promise, resolve };
}
afterEach(() => { cleanup(); clearClients(); });

function fixture(initial = "/knowledge", pending: Record<string, ReturnType<typeof deferred>> = {}, scope?: QueryFilter) {
  let availableVaults = vaults;
  const search = vi.fn(async (_variables: unknown): Promise<SearchResult> => ({ hits: [], failures: [] }));
  const client = createClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const custom = vi.fn<NonNullable<RefineTestDataProvider["custom"]>>(async ({ meta }) => {
    const variables = meta?.gqlVariables ?? {};
    if (meta?.gqlQuery === KnowledgeSearchPassages) return { data: { search_passages: await search(variables) } };
    if (meta?.gqlQuery === PageDocument) {
      await pending[String(variables.id)]?.promise;
      return { data: { pages_by_pk: rows.find((row) => row.id === variables.id) ?? null } };
    }
    if (meta?.gqlQuery === KnowledgeVault) return { data: { vaults_by_pk: availableVaults.find((vault) => vault.id === variables.id) ?? null } };
    if (meta?.gqlQuery === KnowledgeVaults) return { data: { vaults: availableVaults.filter((vault) => vaultQuery.matches(vault, vaultQuery.fromWhere(variables.where))) } };
    if (meta?.gqlQuery === KnowledgePages) {
      const pages = rows.filter((row) => pageQuery.matches(row, pageQuery.fromWhere(variables.where)));
      return { data: { pages, pages_aggregate: { aggregate: { count: pages.length } } } };
    }
    throw new Error("Unexpected query");
  });
  const root = createRootRoute({ component: () => <ShellPageTestProviders runtime={{
    routeHref: href, widgets: defaultWidgets,
    defaultResourceFilter: scope ? { resource: "knowledge.Page", filter: scope } : undefined,
  }}>
    <Outlet /><PrimaryPaneTestHost />
  </ShellPageTestProviders> });
  const home = createRoute({ getParentRoute: () => root, path: "/knowledge", component: KnowledgePage });
  const detail = createRoute({ getParentRoute: () => home, path: "$id" });
  // As the app's route tree stamps it: the vault child shows a vault, not a page's record.
  const vault = createRoute({ getParentRoute: () => home, path: "vaults/$vault", staticData: { recordRoute: false } });
  const router = createRouter({ routeTree: root.addChildren([home.addChildren([detail, vault])]),
    history: createMemoryHistory({ initialEntries: [initial] }),
  });
  render(<Provider queryClient={client} dataProvider={{ custom, getList: async () => ({ data: [], total: 0 }) }}>
    <ToastProvider><ModalsHost><InAppLinkProvider navigate={routerNavigator(router)}>
      <RouterProvider router={router} />
    </InAppLinkProvider></ModalsHost></ToastProvider>
  </Provider>);
  return { router, client, custom, search, setVaults: async (next: typeof vaults) => {
    availableVaults = next;
    await act(async () => { await client.invalidateQueries(); });
  } };
}

test("native navigation keeps the same-root tree and search while the next record is pending", async () => {
  const beta = deferred();
  const f = fixture("/knowledge/pg_a", { pg_b: beta });
  await screen.findByDisplayValue("Alpha");
  const picker = screen.getByRole("combobox", { name: "Vault: Reference" });
  await screen.findByRole("tree");
  const input = screen.getByRole("combobox", { name: "Filter records" });
  fireEvent.input(input, { target: { value: "Beta" }, inputType: "insertText" });
  fireEvent.click(await screen.findByRole("option", { name: "Search Page title for: Beta" }));
  const betaRow = await screen.findByText("Beta");
  const tree = screen.getByRole("tree");
  fireEvent.click(betaRow);
  await waitFor(() => expect(f.router.state.location.pathname).toBe("/knowledge/pg_b"));
  expect(screen.queryByDisplayValue("Alpha")).toBeNull();
  expect(screen.getByRole("tree")).toBe(tree);
  expect(screen.getByRole("combobox", { name: "Filter records" })).toBe(input);
  expect(screen.getByRole("combobox", { name: "Vault: Reference" })).toBe(picker);
  expect(screen.queryByRole("textbox", { name: "Page title" })).toBeNull();
  await act(async () => beta.resolve());
  await screen.findByDisplayValue("Beta");
  expect(screen.getByRole("tree")).toBe(tree);
  expect(screen.getByRole("combobox", { name: "Filter records" })).toBe(input);
  await act(async () => f.router.history.back());
  await screen.findByDisplayValue("Alpha");
  expect(screen.getByRole("tree")).toBe(tree);
  await act(async () => f.router.history.forward());
  await screen.findByDisplayValue("Beta");
  expect(screen.getByRole("tree")).toBe(tree);
});

test("native cross-root reads win earlier picker choices and late abandoned reads cannot move the current scope", async () => {
  const beta = deferred();
  const gamma = deferred();
  const f = fixture("/knowledge", { pg_b: beta, pg_c: gamma });
  const picker = await screen.findByRole("combobox", { name: "Vault: Reference" });
  fireEvent.click(picker);
  fireEvent.click(await screen.findByRole("option", { name: "Reference" }));
  const input = screen.getByRole("combobox", { name: "Filter records" });
  await act(async () => f.router.navigate({ to: "/knowledge/pg_b" }));
  await waitFor(() => expect(f.custom).toHaveBeenCalledWith(expect.objectContaining({ meta: expect.objectContaining({ gqlQuery: PageDocument, gqlVariables: { id: "pg_b" } }) })));
  await act(async () => f.router.navigate({ to: "/knowledge/pg_c" }));
  expect(screen.getByRole("combobox", { name: "Vault: Reference" })).toBe(picker);
  await act(async () => gamma.resolve());
  await screen.findByDisplayValue("Gamma");
  const researchPicker = await screen.findByRole("combobox", { name: "Vault: Research" });
  expect(screen.getByRole("combobox", { name: "Filter records" })).not.toBe(input);
  const researchTree = await screen.findByRole("tree");
  await act(async () => beta.resolve());
  expect(screen.getByRole("combobox", { name: "Vault: Research" })).toBe(researchPicker);
  expect(screen.getByRole("tree")).toBe(researchTree);
  expect(screen.queryByDisplayValue("Beta")).toBeNull();
  await act(async () => f.router.history.back());
  await screen.findByDisplayValue("Beta");
  await screen.findByRole("combobox", { name: "Vault: Reference" });
  await act(async () => f.router.history.forward());
  await screen.findByDisplayValue("Gamma");
  await screen.findByRole("combobox", { name: "Vault: Research" });
});

test("a pending direct link never initializes a different vault from the picker catalogue", async () => {
  const gamma = deferred();
  const f = fixture("/knowledge/pg_c", { pg_c: gamma });
  await waitFor(() => expect(f.custom).toHaveBeenCalledWith(expect.objectContaining({ meta: expect.objectContaining({ gqlQuery: KnowledgeVaults }) })));
  expect(screen.queryByRole("combobox", { name: "Vault: Reference" })).toBeNull();
  expect(f.custom.mock.calls.some(([call]) => call.meta?.gqlQuery === KnowledgePages)).toBe(false);
  await act(async () => gamma.resolve());
  await screen.findByDisplayValue("Gamma");
  await screen.findByRole("combobox", { name: "Vault: Research" });
});


test("an expanded native branch survives a same-root deferred record read", async () => {
  const beta = deferred();
  const f = fixture("/knowledge/pg_a", { pg_b: beta });
  const branch = (await screen.findByText("Projects")).closest<HTMLElement>('[role="treeitem"]')!;
  fireEvent.click(within(branch).getByRole("button", { name: "Expand" }));
  await screen.findByText("Nested");
  const tree = screen.getByRole("tree");
  await act(async () => f.router.navigate({ to: "/knowledge/pg_b" }));
  expect(screen.getByRole("tree")).toBe(tree);
  expect(screen.getByText("Nested")).toBeTruthy();
  expect(branch.getAttribute("aria-expanded")).toBe("true");
  await act(async () => beta.resolve());
  await screen.findByDisplayValue("Beta");
  expect(screen.getByRole("tree")).toBe(tree);
  expect(screen.getByText("Nested")).toBeTruthy();
});


test("declining the native dirty-form blocker retains the vault and edited record", async () => {
  const f = fixture("/knowledge/pg_a");
  const title = await screen.findByDisplayValue("Alpha");
  fireEvent.change(title, { target: { value: "Unsaved Alpha" } });
  await screen.findByRole("button", { name: "Save" });
  const tree = screen.getByRole("tree");
  const picker = screen.getByRole("combobox", { name: "Vault: Reference" });
  fireEvent.click(picker);
  fireEvent.click(await screen.findByRole("option", { name: "Research" }));
  const dialog = await screen.findByRole("alertdialog");
  // The native modal hides the background from accessibility queries. Inspect
  // the captured control while blocked, then query it accessibly after Stay.
  expect(picker.isConnected).toBe(true);
  expect(picker.closest('[aria-hidden="true"]')).not.toBeNull();
  expect(picker.getAttribute("aria-label")).toBe("Vault: Reference");
  expect(f.router.state.location.pathname).toBe("/knowledge/pg_a");
  fireEvent.click(within(dialog).getByRole("button", { name: "Stay" }));
  await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
  expect(f.router.state.location.pathname).toBe("/knowledge/pg_a");
  expect(screen.getByDisplayValue("Unsaved Alpha")).toBe(title);
  expect(screen.getByRole("tree")).toBe(tree);
  expect(screen.getByRole("combobox", { name: "Vault: Reference" })).toBe(picker);
});


test.each(["revoked", "trashed"])("a resolved %s vault clears its retained scope", async (state) => {
  const f = fixture("/knowledge/pg_a");
  await screen.findByRole("combobox", { name: "Vault: Reference" });
  await f.setVaults(state === "revoked" ? vaults.slice(1) : [
    { ...vaults[0]!, is_trashed: true }, vaults[1]!,
  ]);
  await waitFor(() => expect(screen.queryByRole("combobox", { name: "Vault: Reference" })).toBeNull());
  expect(f.router.state.location.pathname).toBe("/knowledge/pg_a");
  expect(screen.queryByText("Projects")).toBeNull();
});

test("all-vault search stays available when the selected vault is revoked", async () => {
  const f = fixture();
  fireEvent.click(await screen.findByRole("button", { name: "Current vault · Reference" }));
  const input = screen.getByRole("searchbox", { name: "Search Knowledge" });
  fireEvent.change(input, { target: { value: "Storage plan" } });

  await f.setVaults(vaults.slice(1));
  expect((await screen.findByRole("button", { name: "Current vault" })).hasAttribute("disabled")).toBe(true);
  expect(screen.getByRole("button", { name: "Across vaults", pressed: true })).toBeTruthy();
  expect(screen.queryByRole("combobox", { name: "Vault: Research" })).toBeNull();
  expect(f.search).not.toHaveBeenCalled();

  f.search.mockResolvedValueOnce({ failures: [], hits: [
    { page: { id: "pg_c", title: "Gamma", vault_label: "Research" }, rank: 1,
      heading_path: [], text: null },
  ] });
  fireEvent.submit(screen.getByRole("search", { name: "Search Knowledge" }));
  const result = await screen.findByRole("list", { name: "Search results" });
  expect(within(result).getByRole("link", { name: /Gamma/ }).getAttribute("href")).toBe("/knowledge/pg_c");
  expect(f.search).toHaveBeenCalledExactlyOnceWith({ query: "Storage plan", vault: null });
});

test("Knowledge keeps ranked search results and the draft when returning from a source", async () => {
  const f = fixture();
  const pending = deferred();
  const refresh = deferred();
  const passage = "Proposed PostgreSQL for Knowledge pages.\n\nUse the same backup policy.";
  const response: SearchResult = { failures: [], hits: [
    { page: { id: "pg_c", title: "Gamma", vault_label: "Research" }, rank: 1,
      heading_path: ["Architecture", "Storage"], text: passage },
    { page: { id: "pg_a", title: "Alpha", vault_label: "Reference" }, rank: 2,
      heading_path: [], text: null },
  ] };
  f.search.mockImplementationOnce(async () => {
    await pending.promise;
    return response;
  }).mockImplementationOnce(async () => {
    await refresh.promise;
    return response;
  });
  const input = await screen.findByRole("searchbox", { name: "Search Knowledge" });
  expect(screen.getByRole("button", { name: "Across vaults", pressed: true })).toBeTruthy();
  fireEvent.change(input, { target: { value: "  What were the plans for knowledge storage?  " } });
  expect(f.search).not.toHaveBeenCalled();
  fireEvent.submit(screen.getByRole("search", { name: "Search Knowledge" }));
  await screen.findByText("Searching Knowledge");
  const variables = { query: "What were the plans for knowledge storage?", vault: null };
  await waitFor(() => expect(f.search).toHaveBeenCalledExactlyOnceWith(variables));

  await act(async () => pending.resolve());
  const result = await screen.findByRole("list", { name: "Search results" });
  const sources = within(result).getAllByRole("link");
  expect(sources.map((link) => link.getAttribute("href"))).toEqual(["/knowledge/pg_c", "/knowledge/pg_a"]);
  expect(sources[0]!.textContent).toContain("Research › Architecture › Storage");
  expect(within(result).getByText(/Proposed PostgreSQL/).textContent).toBe(passage);
  fireEvent.change(input, { target: { value: "Another question" } });
  fireEvent.click(sources[0]!);
  await waitFor(() => expect(f.router.state.location.pathname).toBe("/knowledge/pg_c"));
  await screen.findByDisplayValue("Gamma");
  await act(async () => { void invalidateAuthoredQueries(f.client, ["knowledge.Vault"]); });
  expect(f.search).toHaveBeenCalledOnce();
  expect(screen.queryByRole("search", { name: "Search Knowledge" })).toBeNull();

  await act(async () => f.router.history.back());
  expect((await screen.findByRole<HTMLInputElement>("searchbox", { name: "Search Knowledge" })).value)
    .toBe("Another question");
  await waitFor(() => expect(f.search).toHaveBeenCalledTimes(2));
  expect(f.search).toHaveBeenLastCalledWith(variables);
  const restored = screen.getByRole("list", { name: "Search results" });
  expect(screen.queryByText("Searching Knowledge")).toBeNull();
  fireEvent.click(within(restored).getByRole("link", { name: /Alpha/ }));
  await waitFor(() => expect(f.router.state.location.pathname).toBe("/knowledge/pg_a"));
  await screen.findByDisplayValue("Alpha");
  await act(async () => refresh.resolve());
});

test("current-vault search keeps its scope on return and uses the new vault on submission", async () => {
  const f = fixture();
  f.search.mockResolvedValueOnce({ failures: [], hits: [
    { page: { id: "pg_b", title: "Beta", vault_label: "Reference" }, rank: 1,
      heading_path: [], text: null },
  ] });
  const search = await screen.findByRole("search", { name: "Search Knowledge" });
  fireEvent.click(await screen.findByRole("button", { name: "Current vault · Reference" }));
  fireEvent.change(within(search).getByRole("searchbox"), { target: { value: "Storage plan" } });
  expect(f.search).not.toHaveBeenCalled();
  fireEvent.submit(search);
  const result = await screen.findByRole("list", { name: "Search results" });
  expect(f.search).toHaveBeenCalledExactlyOnceWith({ query: "Storage plan", vault: "vlt_a" });

  fireEvent.click(within(result).getByRole("link", { name: /Beta/ }));
  await screen.findByDisplayValue("Beta");
  await act(async () => f.router.history.back());
  await screen.findByRole("button", { name: "Current vault · Reference", pressed: true });
  await screen.findByRole("list", { name: "Search results" });
  expect(f.search).toHaveBeenCalledOnce();

  fireEvent.click(screen.getByRole("combobox", { name: "Vault: Reference" }));
  fireEvent.click(await screen.findByRole("option", { name: "Research" }));
  await screen.findByRole("button", { name: "Current vault · Research", pressed: true });
  expect(f.router.state.location.pathname).toBe("/knowledge/vaults/vlt_b");
  expect(screen.queryByRole("list", { name: "Search results" })).toBeNull();
  expect(f.search).toHaveBeenCalledOnce();
  fireEvent.submit(screen.getByRole("search", { name: "Search Knowledge" }));
  await screen.findByRole("heading", { name: "No matching pages" });
  expect(f.search).toHaveBeenLastCalledWith({ query: "Storage plan", vault: "vlt_b" });
});

test("search can retry a request failure and shows available results if the vector arm degrades", async () => {
  const f = fixture();
  f.search.mockRejectedValueOnce(new Error("Search request unavailable")).mockResolvedValueOnce({
    hits: [{ page: { id: "pg_a", title: "Alpha", vault_label: "Reference" }, rank: 1, heading_path: [], text: null }],
    failures: Array.from({ length: 2 }, () => ({
      backend: "pgvector", arm: "vector", message: "Query embedding failed.",
    })),
  });
  const input = await screen.findByRole("searchbox", { name: "Search Knowledge" });
  fireEvent.change(input, { target: { value: "Storage plans" } });
  fireEvent.submit(screen.getByRole("search", { name: "Search Knowledge" }));
  const error = await screen.findByRole("alert");
  expect(error.textContent).toContain("Search request unavailable");
  fireEvent.click(within(error).getByRole("button", { name: "Retry" }));
  const result = await screen.findByRole("list", { name: "Search results" });
  expect(within(result).getByRole("link", { name: /Alpha/ })).toBeTruthy();
  const warning = screen.getByText("Some search results may be missing").closest<HTMLElement>('[role="status"]');
  expect(warning).toBeTruthy();
  expect(within(warning!).getAllByText("Query embedding failed.")).toHaveLength(1);
  expect(f.search).toHaveBeenCalledTimes(2);

  fireEvent.click(screen.getByRole("button", { name: "Clear search" }));
  expect(screen.queryByRole("list", { name: "Search results" })).toBeNull();
  expect(screen.queryByText("Some search results may be missing")).toBeNull();
  expect(f.search).toHaveBeenCalledTimes(2);
});

test("the wiki lands on its vault's route and a vault link opens that vault in place", async () => {
  const f = fixture();
  await waitFor(() => expect(f.router.state.location.pathname).toBe("/knowledge/vaults/vlt_a"));
  await screen.findByRole("combobox", { name: "Vault: Reference" });
  const searchbox = screen.getByRole("searchbox", { name: "Search Knowledge" });
  fireEvent.change(searchbox, { target: { value: "Draft question" } });

  await act(async () => f.router.navigate({ to: "/knowledge/vaults/vlt_b" }));
  const picker = await screen.findByRole("combobox", { name: "Vault: Research" });
  const tree = await screen.findByRole("tree");
  await act(async () => f.router.navigate({ to: "/knowledge/pg_c" }));
  await screen.findByDisplayValue("Gamma");
  await act(async () => f.router.history.back());
  // The same wiki page stays mounted across a vault's route and its pages, with its draft and navigator.
  expect((await screen.findByRole<HTMLInputElement>("searchbox", { name: "Search Knowledge" })).value).toBe("Draft question");
  expect(screen.getByRole("combobox", { name: "Vault: Research" })).toBe(picker);
  expect(screen.getByRole("tree")).toBe(tree);
});

test("a filtered mount keeps the page-selection placeholder", async () => {
  const f = fixture("/knowledge", {}, { title: { exact: "Alpha" } });
  await screen.findByRole("heading", { name: "Select a page" });
  expect(screen.queryByRole("search", { name: "Search Knowledge" })).toBeNull();
  expect(f.search).not.toHaveBeenCalled();
  expect(f.router.state.location.pathname).toBe("/knowledge");
});
