// @vitest-environment happy-dom

import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, test, vi } from "vitest";
import { RouterContextProvider, createRootRoute, createRouter, createMemoryHistory } from "@tanstack/react-router";
import { createRouteHref } from "@angee/ui/runtime";
import {
  PrimaryPaneTestHost,
  ShellPageTestProviders,
} from "@angee/app/testing";

import type { AgentRosterItem } from "../documents";
import type { AgentChatProps } from "./AgentChat";
import agents from "../index";

const routerMocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  params: {} as Record<string, string>,
  routeHref: vi.fn(),
  search: {} as Record<string, unknown>,
}));

const sdkMocks = vi.hoisted(() => ({ useAuthoredQuery: vi.fn() }));

vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  return {
    ...actual,
    useNavigate: () => routerMocks.navigate,
    useParams: () => routerMocks.params,
  };
});

vi.mock("@angee/refine", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@angee/refine")>()),
  useAuthoredQuery: sdkMocks.useAuthoredQuery,
}));

// `@angee/ui` carries the real rail/empty/skeleton primitives; only the route owners are overridden.
vi.mock("@angee/ui", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@angee/ui")>();
  return {
    ...actual,
    useRouteHref: () => routerMocks.routeHref,
    useRouteRecordId: () => routerMocks.params.id,
    useRouteSearch: () => routerMocks.search,
  };
});

// Stub the chat surface so the test never pulls in the assistant-ui runtime — it only
// needs to prove which agent each kept-alive instance is bound to.
vi.mock("./AgentChat", () => ({
  AgentChat: ({ agentId, renderSessionNavigation }: AgentChatProps) => (
    <>
      {renderSessionNavigation?.({ currentId: null, native: false, available: false, ready: false, canCreate: false, items: [], loading: false, error: null, hasMore: false, fetching: false, loadMore: vi.fn(), select: vi.fn(() => false), create: vi.fn(), refresh: vi.fn() })}
      <div data-testid="agent-chat" data-agent-id={agentId} />
    </>
  ), }));

import { AgentSessionsPage } from "./AgentSessionsPage";

// A fresh element each call: React bails out of re-rendering a referentially-identical
// element, so `rerender` must get a NEW tree to pick up the changed router params.
const router = createRouter({ routeTree: createRootRoute(), history: createMemoryHistory({ initialEntries: ["/"] }) });

function harness() {
  return (
    <RouterContextProvider router={router}><ShellPageTestProviders>
      <AgentSessionsPage />
      <PrimaryPaneTestHost />
    </ShellPageTestProviders></RouterContextProvider>
  );
}

function renderPage() {
  return render(harness());
}

function agent(
  id: string,
  name: string,
  overrides: Partial<AgentRosterItem> = {},
): AgentRosterItem {
  return {
    agent_id: id,
    agent_name: name,
    owner_name: null,
    status: "running",
    model_handle: "claude-opus",
    ...overrides,
  };
}

function queryResult(data: unknown, fetching = false) {
  return { data, isFetching: fetching, error: null, refetch: vi.fn() };
}

beforeEach(() => {
  routerMocks.params = {};
  routerMocks.search = {};
  routerMocks.navigate.mockReset();
  routerMocks.routeHref.mockReset();
  const routeHref = createRouteHref(agents.routes ?? []);
  routerMocks.routeHref.mockImplementation(routeHref);
  Object.assign(routerMocks.routeHref, { maybe: routeHref.maybe });
  sdkMocks.useAuthoredQuery.mockReset();
});

describe("AgentSessionsPage", () => {
  test("agent links clear the selected session and preserve unrelated search", () => {
    routerMocks.search = { keep: "scope", session: "s1", sessionCwd: "/work/one" };
    sdkMocks.useAuthoredQuery.mockReturnValue(queryResult({ chat_agents: [agent("a1", "Scout")] }));
    routerMocks.params = { id: "a1" };
    renderPage();
    expect(screen.getByRole("link", { current: "page" }).getAttribute("href")).toBe("/agents/sessions/a1?keep=scope");
  });
  test("loading renders skeleton rail rows and no chat", () => {
    sdkMocks.useAuthoredQuery.mockReturnValue(queryResult(undefined, true));

    renderPage();

    expect(screen.getByRole("navigation", { name: "Available agents" })).toBeTruthy();
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
    expect(screen.queryByTestId("agent-chat")).toBeNull();
  });

  test("an empty roster links to available agent templates", () => {
    sdkMocks.useAuthoredQuery.mockReturnValue(queryResult({ chat_agents: [] }));

    renderPage();

    expect(screen.getByText("No agent yet")).toBeTruthy();
    const cta = screen.getByRole("link", { name: "Browse agent templates" });
    expect(cta.getAttribute("href")).toBe("/agents/templates");
    expect(screen.queryByTestId("agent-chat")).toBeNull();
  });

  test("the roster labels each agent and offers available templates", () => {
    sdkMocks.useAuthoredQuery.mockReturnValue(
      queryResult({
        chat_agents: [
          agent("a1", "Scout", { model_handle: "claude-opus" }),
          agent("a2", "Ranger", { model_handle: "claude-haiku" }),
        ],
      }, true),
    );
    routerMocks.params = { id: "a2" };

    renderPage();

    expect(screen.getByText("Scout")).toBeTruthy();
    expect(screen.getByText("claude-haiku")).toBeTruthy();
    // Every runtime-status dot carries a text alternative (never color-only).
    expect(screen.getAllByRole("img", { name: "Running" })).toHaveLength(2);
    // The active row is the URL's :id (aria-current=page), not aria-selected.
    expect(screen.getByRole("link", { current: "page" }).getAttribute("href")).toBe(
      "/agents/sessions/a2",
    );
    expect(screen.getByRole("link", { name: "Browse agent templates" }).getAttribute("href")).toBe(
      "/agents/templates",
    );
  });

  test("no :id with only one agent opens it", () => {
    sdkMocks.useAuthoredQuery.mockReturnValue(
      queryResult({ chat_agents: [agent("a1", "Scout")] }),
    );

    renderPage();

    expect(routerMocks.navigate).toHaveBeenCalledWith({
      to: "/agents/sessions/a1",
      replace: true, search: expect.any(Function),
    });
    expect(routerMocks.routeHref).toHaveBeenCalledWith("agents.session", {
      id: "a1",
    });
  });

  test("the index waits for a choice between same-named agents", () => {
    sdkMocks.useAuthoredQuery.mockReturnValue(queryResult({
      chat_agents: [
        agent("a1", "Accountant", { owner_name: "Jamie Rivera" }),
        agent("a2", "Accountant", { owner_name: "Robin Park" }),
      ],
    }));

    renderPage();

    expect(routerMocks.navigate).not.toHaveBeenCalled();
    expect(screen.queryByTestId("agent-chat")).toBeNull();
    expect(screen.getByRole("link", { name: /Accountant · Robin Park/ }).getAttribute("href")).toBe("/agents/sessions/a2");
    fireEvent.click(screen.getByRole("combobox", { name: "Choose an agent" }));
    const option = screen.getByRole("option", { name: /Accountant · Robin Park/ });
    fireEvent.pointerDown(option);
    fireEvent.pointerUp(option);
    fireEvent.click(option);
    expect(routerMocks.navigate).toHaveBeenCalledExactlyOnceWith({
      to: "/agents/sessions/a2", search: expect.any(Function),
    });
  });

  test("a stopped or invalid :id clears to the chooser when multiple agents are available", () => {
    sdkMocks.useAuthoredQuery.mockReturnValue(
      queryResult({ chat_agents: [agent("a1", "Scout"), agent("a2", "Ranger")] }),
    );
    routerMocks.params = { id: "gone" };

    renderPage();

    expect(routerMocks.navigate).toHaveBeenCalledWith({
      to: "/agents/sessions",
      replace: true, search: expect.any(Function),
    });
    // An absent id never mounts a chat that would error on mintEndpoint.
    expect(screen.queryByTestId("agent-chat")).toBeNull();
    expect(screen.getByRole("combobox", { name: "Choose an agent" })).toBeTruthy();
  });

  test.each([undefined, "a2"])("a cached singleton waits for refreshed access before choosing route %s", (id) => {
    routerMocks.params = id ? { id } : {};
    const first = agent("a1", "Scout");
    sdkMocks.useAuthoredQuery.mockReturnValue(queryResult({ chat_agents: [first] }, true));
    const view = renderPage();
    expect(routerMocks.navigate).not.toHaveBeenCalled();
    expect(screen.queryByTestId("agent-chat")).toBeNull();

    sdkMocks.useAuthoredQuery.mockReturnValue(queryResult({ chat_agents: [first, agent("a2", "Ranger")] }));
    view.rerender(harness());
    expect(routerMocks.navigate).not.toHaveBeenCalled();
    if (id) expect(screen.getByTestId("agent-chat").getAttribute("data-agent-id")).toBe(id);
    else expect(screen.getByRole("combobox", { name: "Choose an agent" })).toBeTruthy();
  });

  test("switching :id keeps both agents' chats mounted (keep-alive), hiding the inactive one", () => {
    sdkMocks.useAuthoredQuery.mockReturnValue(
      queryResult({ chat_agents: [agent("a1", "Scout"), agent("a2", "Ranger")] }),
    );
    routerMocks.params = { id: "a1" };

    const view = renderPage();
    expect(screen.getByTestId("agent-chat").getAttribute("data-agent-id")).toBe("a1");

    routerMocks.params = { id: "a2" };
    view.rerender(harness());

    const chats = screen.getAllByTestId("agent-chat");
    expect(chats.map((c) => c.getAttribute("data-agent-id")).sort()).toEqual(["a1", "a2"]);
    const a1 = chats.find((c) => c.getAttribute("data-agent-id") === "a1");
    const a2 = chats.find((c) => c.getAttribute("data-agent-id") === "a2");
    // The previous agent stays mounted but hidden (its transcript + socket preserved);
    // the selected one is shown.
    expect(a1?.parentElement?.hasAttribute("hidden")).toBe(true);
    expect(a2?.parentElement?.hasAttribute("hidden")).toBe(false);
    expect(screen.getAllByRole("navigation", { name: "Available agents" })).toHaveLength(1);
    expect(screen.getAllByRole("navigation", { name: "Sessions" })).toHaveLength(1);
  });
});
