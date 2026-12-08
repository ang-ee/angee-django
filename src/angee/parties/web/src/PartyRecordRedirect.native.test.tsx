// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { RouterProvider, createMemoryHistory, createRootRoute, createRoute, createRouter, type RouteComponent } from "@tanstack/react-router";
import { ResourceQuery, type DataResourceFieldMetadata } from "@angee/metadata";
import type { RefineTestDataProvider } from "@angee/refine/testing";
import { testDataResource } from "@angee/metadata/testing";
import { AppRuntimeProvider, ToastProvider, createRouteHref, defaultWidgets, useRouteParam } from "@angee/ui";
import { createUiTestProviders } from "@angee/ui/testing";
import { afterEach, expect, test, vi } from "vitest";

const query = vi.hoisted(() => ({ kind: "PERSON" as string | null, survivor: "party-1", none: false }));
vi.mock("@angee/refine", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@angee/refine")>()),
  useAuthoredQuery: () => ({ data: {
    party_record: query.none ? null : { id: query.survivor, concrete_kind: query.kind },
    party_statements_by_pk: { id: "handle-1", subject: { id: "party-1" } },
  }, isFetching: false, error: null }),
}));

import parties from "./index";
import { PartyRecordRedirect, renderPartyUnavailable } from "./PartyRecordRedirect";
import { PartyStatementRedirect } from "./PartyStatementRedirect";

const scalar = (name: string): DataResourceFieldMetadata => ({
  name, kind: "scalar", scalar: "String", readable: true, aggregatable: false,
  creatable: false, updatable: name === "notes", requiredOnCreate: false,
});
const list = (name: string): DataResourceFieldMetadata => ({ ...scalar(name), kind: "list" });
const party = testDataResource("parties.Party", {
  roots: { list: "parties", detail: "parties_by_pk", create: null },
  recordRepresentation: "display_name",
  fields: [scalar("id"), scalar("display_name"), scalar("notes"), list("redacted_fields"), list("permissions")],
});
const handle = testDataResource("parties.Handle", {
  roots: { list: "handles", detail: "handles_by_pk", create: null },
  fields: [scalar("id"), scalar("value"), scalar("platform")],
});
const statement = testDataResource("parties.PartyStatement", {
  roots: { list: "party_statements", detail: "party_statements_by_pk", aggregate: "party_statements_aggregate", create: null },
  typeNames: { filter: "PartyStatementBoolExp", order: "PartyStatementOrderBy" },
  query: ResourceQuery.forRows({ fields: { id: { scalar: "ID" }, subject: { scalar: "ID" } } }).contract,
  fields: [
    scalar("id"), scalar("subject"), scalar("confidence"), scalar("source_kind"), scalar("evidence_truncated"),
    scalar("is_confirmed"), scalar("is_dismissed"),
    { ...scalar("handle"), kind: "relation", relationModelLabel: "parties.Handle", relationObject: true },
  ],
});
const { Provider, clearClients } = createUiTestProviders({ resources: [party, handle, statement] });
const getOne = vi.fn<NonNullable<RefineTestDataProvider["getOne"]>>(async ({ id }) => ({ data: {
  id, display_name: `Bare party ${id}`, notes: "Bare party notes", redacted_fields: [], permissions: ["read"],
} }));
type StatementCondition = { subject?: { _eq?: string }; id?: { _eq?: string } };
const statementConditions = [{ id: { _eq: "handle-1" } }, { subject: { _eq: "party-1" } }];
const getList = vi.fn<NonNullable<RefineTestDataProvider["getList"]>>(async ({ meta }) => {
  const conditions: StatementCondition[] = meta?.gqlVariables?.where?._and ?? [];
  if (!conditions.some((term) => term.subject?._eq === "party-1") || !conditions.some((term) => term.id?._eq === "handle-1")) {
    return { data: [], total: 0 };
  }
  return {
    data: [{
      id: "handle-1", handle: { value: "retained@example.test", platform: "EMAIL" },
      confidence: 1, source_kind: "MANUAL", is_confirmed: true, is_dismissed: false,
    }],
    total: 1,
  };
});

afterEach(() => {
  cleanup();
  clearClients();
  getList.mockClear();
  Object.assign(query, { kind: "PERSON", survivor: "party-1", none: false });
});

const routeHref = createRouteHref(parties.routes ?? []);
// The id a concrete page reads no record for: its form's miss renders the parties fallback.
const MISSED = "party-gone";

function concretePage(label: string): RouteComponent {
  return function ConcretePage() {
    const id = useRouteParam("id") ?? "";
    return id === MISSED ? <>{renderPartyUnavailable(id, <p>Record unavailable</p>)}</> : <div>{`${label} ${id}`}</div>;
  };
}

const trail = [{ label: "Messages", href: "/messages" }, { label: "Retained message", href: "/messages/msg-1" }];

function renderRedirects() {
  const root = createRootRoute();
  const route = (name: string, component: RouteComponent) => createRoute({
    getParentRoute: () => root,
    path: parties.routes!.find((declaration) => declaration.name === name)!.path,
    component,
    validateSearch: (search: Record<string, unknown>) => search,
  });
  const router = createRouter({
    routeTree: root.addChildren([
      createRoute({ getParentRoute: () => root, path: "/start", component: () => <div>Start</div> }),
      route("parties.records.record", PartyRecordRedirect),
      route("parties.statements.record", PartyStatementRedirect),
      route("parties.people.record", concretePage("Person")),
      route("parties.organizations.record", concretePage("Organization")),
    ]),
    history: createMemoryHistory({ initialEntries: ["/start"] }),
  });
  render(<Provider dataProvider={{ getOne, getList }}>
    <ToastProvider>
      <AppRuntimeProvider runtime={{ routeHref, widgets: defaultWidgets }}>
        <RouterProvider router={router} />
      </AppRuntimeProvider>
    </ToastProvider>
  </Provider>);
  return router;
}

test.each([
  ["PERSON", "parties.people.record"],
  ["ORGANIZATION", "parties.organizations.record"],
])("a %s record redirect preserves breadcrumb history and search", async (kind, destination) => {
  query.kind = kind;
  const router = renderRedirects();
  await router.navigate({
    href: routeHref("parties.records.record", { id: "party-1" }, { recordTab: "identity" }),
    state: { breadcrumbTrail: trail },
  });
  await waitFor(() => expect(router.state.location.pathname).toBe(routeHref(destination, { id: "party-1" })));
  expect(router.state.location.state.breadcrumbTrail).toEqual(trail);
  expect(router.state.location.search).toEqual({ recordTab: "identity" });
  router.history.back();
  await waitFor(() => expect(router.state.location.pathname).toBe("/start"));
});

test("a merged-away party's record redirects to its survivor", async () => {
  query.kind = "PERSON";
  query.survivor = "party-2";
  try {
    const router = renderRedirects();
    await router.navigate({ href: routeHref("parties.records.record", { id: "party-1" }) });
    await waitFor(() => expect(router.state.location.pathname).toBe(routeHref("parties.people.record", { id: "party-2" })));
  } finally {
    query.survivor = "party-1";
  }
});

test("the handle-to-party redirect chain keeps the trail and identity selection", async () => {
  query.kind = "PERSON";
  const router = renderRedirects();
  await router.navigate({
    href: routeHref("parties.statements.record", { id: "handle-1" }, { view: "all" }),
    state: { breadcrumbTrail: trail },
  });
  await waitFor(() => expect(router.state.location.pathname).toBe(routeHref("parties.people.record", { id: "party-1" })));
  expect(router.state.location.state.breadcrumbTrail).toEqual(trail);
  expect(router.state.location.search).toEqual({ view: "all", recordTab: "identity", partyStatement: "handle-1" });
  router.history.back();
  await waitFor(() => expect(router.state.location.pathname).toBe("/start"));
});

test.each([
  ["PERSON", "parties.people.record", "Person"],
  ["ORGANIZATION", "parties.organizations.record", "Organization"],
])("a %s page that reads no record opens its survivor's page, keeping the app", async (kind, destination, label) => {
  // A reader of both records: party_record answers the merged-away id with its survivor.
  Object.assign(query, { kind, survivor: "party-2", none: false });
  try {
    const router = renderRedirects();
    await router.navigate({ href: routeHref(destination, { id: MISSED }, { app: "contacts" }) });
    await waitFor(() => expect(router.state.location.pathname).toBe(routeHref(destination, { id: "party-2" })));
    expect(router.state.location.search).toEqual({ app: "contacts" });
    expect(await screen.findByText(`${label} party-2`)).toBeTruthy();
  } finally {
    Object.assign(query, { kind: "PERSON", survivor: "party-1", none: false });
  }
});

test.each([
  "a reader of the merged record only",
  "a reader of the survivor only",
  "a stranger",
  "a trashed person who was never merged",
])("%s stays on the page's unavailable state", async () => {
  // party_record answers null to each: no survivor is revealed and nothing is followed.
  query.none = true;
  try {
    const router = renderRedirects();
    await router.navigate({ href: routeHref("parties.people.record", { id: MISSED }) });
    expect(await screen.findByText("Record unavailable")).toBeTruthy();
    expect(router.state.location.pathname).toBe(routeHref("parties.people.record", { id: MISSED }));
  } finally {
    query.none = false;
  }
});

test("a missed id that resolves to itself is not followed back to the page that missed", async () => {
  query.survivor = MISSED;
  try {
    const router = renderRedirects();
    await router.navigate({ href: routeHref("parties.people.record", { id: MISSED }) });
    expect(await screen.findByText("Record unavailable")).toBeTruthy();
    expect(router.state.location.pathname).toBe(routeHref("parties.people.record", { id: MISSED }));
  } finally {
    query.survivor = "party-1";
  }
});

test("a bare Party opens its own record; an unreadable id stays unavailable", async () => {
  query.kind = null;
  const router = renderRedirects();
  const href = routeHref("parties.records.record", { id: "party-1" });
  await router.navigate({ href });
  expect(await screen.findByText("Bare party party-1")).toBeTruthy();
  expect(router.state.location.pathname).toBe(href);

  query.none = true;
  await router.navigate({ href: routeHref("parties.records.record", { id: "unknown" }) });
  expect(await screen.findByText("Party record unavailable")).toBeTruthy();
});

test("a retained statement opens the bare Party's routed Identity tab and focuses its claim", async () => {
  query.kind = null;
  const router = renderRedirects();
  await router.navigate({ href: routeHref("parties.statements.record", { id: "handle-1" }, { view: "all" }) });
  expect(await screen.findByText("retained@example.test")).toBeTruthy();
  expect(getList).toHaveBeenCalledWith(expect.objectContaining({
    resource: "party_statements",
    meta: expect.objectContaining({
      gqlVariables: expect.objectContaining({ where: { _and: expect.arrayContaining(statementConditions) } }),
    }),
  }));
  expect(screen.getByRole("tab", { name: "Identity" }).getAttribute("aria-selected")).toBe("true");
  expect(router.state.location.search).toEqual({ view: "all", recordTab: "identity", partyStatement: "handle-1" });

  fireEvent.click(screen.getByRole("tab", { name: "Notes" }));
  await waitFor(() => expect(router.state.location.search).toEqual({ view: "all", recordTab: "notes", partyStatement: "handle-1" }));
  expect(screen.getByRole("tab", { name: "Notes" }).getAttribute("aria-selected")).toBe("true");
});

test("a merged-away bare Party resolves to its survivor's canonical URL", async () => {
  Object.assign(query, { kind: null, survivor: "party-2" });
  const router = renderRedirects();
  await router.navigate({
    href: routeHref("parties.records.record", { id: "party-1" }, { app: "contacts" }),
    state: { breadcrumbTrail: trail },
  });
  await waitFor(() => expect(router.state.location.pathname).toBe(routeHref("parties.records.record", { id: "party-2" })));
  expect(await screen.findByText("Bare party party-2")).toBeTruthy();
  expect(router.state.location.search).toEqual({ app: "contacts" });
  expect(router.state.location.state.breadcrumbTrail).toEqual(trail);
});
