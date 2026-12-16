// @vitest-environment happy-dom
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { createMemoryHistory, createRootRoute, createRoute, createRouter, RouterProvider } from "@tanstack/react-router";
import { composeAddons } from "@angee/app";
import { PrimaryPaneTestHost, ShellPageTestProviders } from "@angee/app/testing";
import { authoredQueryKey, type DataProvider } from "@angee/refine";
import { createRouteHref, DashboardSurface, Page, type DashboardWidgetRenderProps } from "@angee/ui";

import { FakeAcpAgent } from "../acp-test-agent";
import { createAcpTestProviders, type AcpProviderOptions } from "../acp-test-providers";
import { HomeAgent } from "../documents";
import agents from "../index";

const transport = vi.hoisted(() => ({ open: vi.fn() }));
vi.mock("../acp-transport", async (original) => ({
  ...await original<typeof import("../acp-transport")>(), openAcpTransport: transport.open,
}));
const disposals: Array<() => void> = [];
afterEach(() => { cleanup(); disposals.splice(0).forEach((dispose) => dispose()); transport.open.mockClear(); });

const dashboards = composeAddons([agents], { canonicalModelLabel: (label) => label }).dashboards;
const home = dashboards.definitions["agents.home"]!;

const ready = { agent_id: "agt-1", agent_name: "Angee", can_chat: true, can_configure: false, can_configure_tools: false };

function mount({
  homeAgent = ready,
  presentation = "page",
  homeError,
  grids,
}: {
  grids?: string[][];
  homeAgent?: AcpProviderOptions["homeAgent"];
  presentation?: DashboardWidgetRenderProps["presentation"];
  homeError?: Error;
} = {}) {
  const agent = new FakeAcpAgent(2);
  const renderPrompt = vi.fn();
  const sessionBootstrap = grids ? { session_id: agent.create() } : undefined;
  const providers = createAcpTestProviders(agent, 2, { homeAgent, renderPrompt, sessionBootstrap });
  disposals.push(() => agent.close(), providers.clearClients);
  transport.open.mockImplementation(agent.open);

  let readError = homeError;
  const dataProvider = {
    async custom(request: Parameters<NonNullable<DataProvider["custom"]>>[0]) {
      if (request.meta?.gqlQuery === HomeAgent && readError) throw readError;
      return providers.dataProvider.custom(request);
    },
  };
  const root = createRootRoute();
  const route = createRoute({
    getParentRoute: () => root,
    path: "/dashboards/addon/$key",
    validateSearch: (search: Record<string, unknown>) => search,
    component: () => <><Page>
      {presentation === "page"
        ? <DashboardSurface target={{ scope: "addon", key: home.key }} />
        : (grids ?? [["personal-widget"]]).map((ids, index) => (
          <DashboardSurface key={index} target={{ scope: "personal", id: `grid-${index}` }} fallbackSnapshot={{
            schemaVersion: 1, columns: 12, widgets: ids.map((id, pos) => ({ ...home.widgets[0]!, id, x: pos * 6 })),
          }} />
        ))}
    </Page><PrimaryPaneTestHost /></>,
  });
  const router = createRouter({
    routeTree: root.addChildren([route]),
    history: createMemoryHistory({ initialEntries: ["/dashboards/addon/agents.home?keep=scope"] }),
  });
  const tree = (key: number) => <providers.Provider dataProvider={dataProvider}><ShellPageTestProviders runtime={{
    dashboards,
    routeHref: createRouteHref(agents.routes ?? []),
    auth: { user: { id: "person-1", name: "Sam" }, status: "authenticated", hasRole: () => false },
  }}><RouterProvider key={key} router={router} /></ShellPageTestProviders></providers.Provider>;
  const page = render(tree(0));

  const failRefetch = async () => {
    readError = new Error("Network failure");
    const client = providers.clients[0]!;
    const queryKey = authoredQueryKey(HomeAgent, {});
    await act(async () => { await client.refetchQueries({ queryKey }); });
    expect(client.getQueryState(queryKey)?.error).toBe(readError);
  };
  return { agent, renderPrompt, router, failRefetch, remount: () => page.rerender(tree(1)) };
}

test("the page widget greets the person and routes native chat and history", async () => {
  const { agent, renderPrompt, router } = mount();
  await screen.findByRole("heading", { name: "What do you want to do, Sam?" });
  const input = await screen.findByPlaceholderText("Message Angee…");
  expect(agent.sessions.size).toBe(0);
  expect(screen.queryByRole("button", { name: "Current view" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Attach current view" })).toBeNull();
  fireEvent.change(input, { target: { value: "Help me plan my afternoon." } });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(router.state.location.search).toEqual({ keep: "scope", session: "s-1" }));
  expect(agent.sessions.size).toBe(1);
  expect(renderPrompt).not.toHaveBeenCalled();
  fireEvent.click(await screen.findByRole("button", { name: "New session" }));
  await screen.findByRole("heading", { name: "What do you want to do, Sam?" });
  await waitFor(() => expect(router.state.location.search.session).toBe("s-2"));
  expect(agent.sessions.size).toBe(2);
});

test("the embedded widget chats without publishing a route or shell pane", async () => {
  const { agent, router } = mount({ presentation: "embedded" });
  const input = await screen.findByPlaceholderText("Message Angee…");
  fireEvent.change(input, { target: { value: "Help me plan my afternoon." } });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(agent.promptCalls).toBe(1));
  expect(router.state.location.search).toEqual({ keep: "scope" });
  expect(screen.getByTestId("shell-primary").childElementCount).toBe(0);
});

test.each([
  { grids: [["a", "b"]] },
  { grids: [["a"], ["a"]] },
])("dashboard composers retain separate retries across remounts ($grids)", async ({ grids }) => {
  const { agent, remount } = mount({ presentation: "embedded", grids });
  const inputs = () => screen.getAllByRole<HTMLTextAreaElement>("textbox");
  const ready = async () => waitFor(() => {
    expect(inputs()).toHaveLength(2);
    expect(inputs().every((input) => !input.disabled)).toBe(true);
  });
  const submit = async (index: number, value: string) => {
    const before = agent.promptCalls;
    fireEvent.change(inputs()[index]!, { target: { value } });
    fireEvent.click(screen.getAllByRole("button", { name: "Send" })[index]!);
    await waitFor(() => expect(agent.promptCalls).toBe(before + 1));
  };
  await ready();
  agent.dropNextPromptResponse = true;
  await submit(0, "First");
  await waitFor(() => expect(inputs()[0]?.value).toBe("First"));
  await submit(1, "Second");
  remount();
  await ready();
  await submit(0, "First");
  const [first, second, retry] = agent.prompts.map((p) => p._meta?.angee);
  expect(first).toEqual({ idempotencyKey: expect.any(String) });
  expect(second).not.toEqual(first);
  expect(retry).toEqual(first);
  expect(agent.prompts.map((p) => p.sessionId)).toEqual(["s-1", "s-1", "s-1"]);
  expect(agent.sessions.get("s-1")?.messageIds).toEqual(["m-1", "m-2"]);
});

test("an unconfigured assistant offers its own setup record only to an editor", async () => {
  mount({ homeAgent: { ...ready, can_chat: false, can_configure: true } });
  const setup = await screen.findByRole("link", { name: "Set up Angee" });
  expect(setup.getAttribute("href")).toBe("/agents/agt-1");
  expect(screen.queryByRole("textbox")).toBeNull();
});

test.each([true, false])("a running assistant uses the tools configuration permission (%s)", async (canConfigureTools) => {
  mount({ homeAgent: { ...ready, can_configure: true, can_configure_tools: canConfigureTools } });
  fireEvent.click(await screen.findByRole("button", { name: "Conversation options" }));
  await screen.findByRole("menuitem", { name: "Session settings" });

  if (canConfigureTools) {
    const configure = screen.getByRole("menuitem", { name: "Configure Angee" });
    expect(configure.getAttribute("href")).toBe("/agents/agt-1?recordTab=tools");
  } else {
    expect(screen.queryByRole("menuitem", { name: "Configure Angee" })).toBeNull();
  }
});

test("an unavailable assistant shows the greeting and links to templates", async () => {
  mount({ homeAgent: null });
  await screen.findByRole("heading", { name: "What do you want to do, Sam?" });
  expect(screen.getByRole("link", { name: "Browse agent templates" }).getAttribute("href")).toBe("/agents/templates");
  expect(screen.queryByRole("link", { name: "Set up Angee" })).toBeNull();
  expect(screen.queryByRole("textbox")).toBeNull();
  expect(transport.open).not.toHaveBeenCalled();
});

test("an initial home agent read failure displays an error", async () => {
  mount({ homeError: new Error("Network failure") });
  expect((await screen.findByRole("alert")).textContent).toContain("Could not load your assistant.");
  expect(screen.queryByRole("textbox")).toBeNull();
  expect(transport.open).not.toHaveBeenCalled();
});

test("a failed background home agent read preserves the live draft", async () => {
  const { failRefetch } = mount();
  const input = await screen.findByPlaceholderText<HTMLTextAreaElement>("Message Angee…");
  fireEvent.change(input, { target: { value: "Keep this draft." } });
  await failRefetch();
  expect(screen.getByPlaceholderText("Message Angee…")).toBe(input);
  expect(input.value).toBe("Keep this draft.");
});
