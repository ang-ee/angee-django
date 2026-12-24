// @vitest-environment happy-dom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider, type RouteComponent } from "@tanstack/react-router";
import { AppRuntimeProvider, createRouteHref } from "@angee/ui";
import { afterEach, expect, test, vi } from "vitest";

import { AGENT_SESSION_MODEL } from "../documents";
import agents from "../index";
import { AgentSessionRecordRedirect } from "./AgentSessionRecordRedirect";

const result = vi.hoisted(() => ({ available: true, fetching: false, agentId: "agt-1" as string | null }));
vi.mock("@angee/refine", async (original) => ({
  ...await original<typeof import("@angee/refine")>(),
  useAuthoredQuery: () => ({
    data: { agent_sessions_by_pk: result.available ? { id: "ase-1", agent_id: result.agentId } : null },
    isFetching: result.fetching,
    error: null,
  }),
}));
afterEach(() => {
  cleanup();
  result.available = true;
  result.fetching = false;
  result.agentId = "agt-1";
});

const routes = agents.routes ?? [];
const routeHref = createRouteHref(routes);

function mount() {
  const root = createRootRoute();
  const route = (name: string, component: RouteComponent) => createRoute({
    getParentRoute: () => root,
    path: routes.find((declaration) => declaration.name === name)!.path,
    component,
    validateSearch: (search: Record<string, unknown>) => search,
  });
  const collection = routes.find((declaration) => declaration.resource === AGENT_SESSION_MODEL)!;
  const record = routes.find((declaration) => declaration.parent === collection.name)!;
  const router = createRouter({
    routeTree: root.addChildren([
      createRoute({ getParentRoute: () => root, path: "/start", component: () => <div>Start</div> }),
      route(collection.name, AgentSessionRecordRedirect),
      route(record.name, AgentSessionRecordRedirect),
      route("agents.sessions", () => <div>Sessions</div>),
      route("agents.session", () => <div>Conversation</div>),
      route("agents.recorded-session", () => <div>Recording</div>),
    ]),
    history: createMemoryHistory({ initialEntries: ["/start"] }),
  });
  render(<AppRuntimeProvider runtime={{ routeHref }}><RouterProvider router={router} /></AppRuntimeProvider>);
  return router;
}

test("a recorded session opens in its read-only page", async () => {
  result.agentId = null;
  const router = mount();
  await router.navigate({ href: routeHref("agents.session-records.record", { id: "ase-1" }) });
  await screen.findByText("Recording");
  expect(router.state.location.pathname).toBe("/agents/recorded-sessions/ase-1");
  expect(router.state.location.search).toEqual({});
});

test("a session record opens the host agent and selects the cited conversation", async () => {
  const router = mount();
  const trail = [{ label: "Angee", href: "/start" }];
  await router.navigate({
    href: routeHref("agents.session-records.record", { id: "ase-1" }, { keep: "scope" }),
    state: { breadcrumbTrail: trail },
  });

  await screen.findByText("Conversation");
  expect(router.state.location.pathname).toBe(routeHref("agents.session", { id: "agt-1" }));
  expect(router.state.location.search).toEqual({ keep: "scope", session: "ase-1" });
  expect(router.state.location.state.breadcrumbTrail).toEqual(trail);
  router.history.back();
  await waitFor(() => expect(router.state.location.pathname).toBe("/start"));
});

test("a session record without a readable row stays unavailable", async () => {
  result.available = false;
  const router = mount();
  const href = routeHref("agents.session-records.record", { id: "ase-1" });
  await router.navigate({ href });

  await screen.findByText("This session is unavailable.");
  expect(router.state.location.pathname).toBe(href);
});

test("cached session data waits for the in-flight read before redirecting", async () => {
  result.fetching = true;
  const router = mount();
  const href = routeHref("agents.session-records.record", { id: "ase-1" });
  await router.navigate({ href });

  await screen.findByText("Opening conversation…");
  expect(router.state.location.pathname).toBe(href);
});

test("the session record collection opens Sessions", async () => {
  const router = mount();
  await router.navigate({ href: routeHref("agents.session-records") });

  await screen.findByText("Sessions");
  expect(router.state.location.pathname).toBe(routeHref("agents.sessions"));
});
