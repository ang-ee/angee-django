// @vitest-environment happy-dom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, test, vi } from "vitest";
import { createRootRoute, createRoute, createRouter, createMemoryHistory, Link, RouterProvider } from "@tanstack/react-router";
import { PrimaryPaneTestHost, ShellPageTestProviders } from "@angee/app/testing";
import { createRouteHref } from "@angee/ui/runtime";

import { FakeAcpAgent } from "../acp-test-agent";
import { createAcpTestProviders, type AcpProviderOptions } from "../acp-test-providers";
import agents from "../index";
import { AgentSessionsPage } from "./AgentSessionsPage";
import { RoutedAgentChat } from "./RoutedAgentChat";

const transport = vi.hoisted(() => ({ open: vi.fn() }));
vi.mock("../acp-transport", async (original) => ({
  ...await original<typeof import("../acp-transport")>(), openAcpTransport: transport.open,
}));
vi.mock("@angee/ui", async (original) => ({
  ...await original<typeof import("@angee/ui")>(), useRouteHref: () => href,
}));
const href = createRouteHref(agents.routes ?? []);
const disposals: Array<() => void> = [];
afterEach(() => { cleanup(); disposals.splice(0).forEach((dispose) => dispose()); });

function mount(
  agent: FakeAcpAgent,
  location = "/agents/sessions/agt-1?keep=scope",
  options: AcpProviderOptions = {},
  Page = AgentSessionsPage,
) {
  const providers = createAcpTestProviders(agent, agent.version, options);
  disposals.push(() => agent.close(), providers.clearClients);
  transport.open.mockImplementation(agent.open);
  const root = createRootRoute();
  const route = createRoute({ getParentRoute: () => root, path: "/agents/sessions",
    validateSearch: (search: Record<string, unknown>) => search,
    component: () => <><Page /><PrimaryPaneTestHost /></>,
  });
  const detail = createRoute({ getParentRoute: () => route, path: "$id" });
  const elsewhere = createRoute({ getParentRoute: () => root, path: "/elsewhere", component: () => <p>Other page</p> });
  const router = createRouter({ routeTree: root.addChildren([route.addChildren([detail]), elsewhere]), history: createMemoryHistory({ initialEntries: [location] }) });
  const mounted = render(<providers.Provider><ShellPageTestProviders><RouterProvider router={router} /></ShellPageTestProviders></providers.Provider>);
  return { ...mounted, router, providers };
}

test("choosing a same-named agent with the keyboard focuses its chat heading", async () => {
  const agent = new FakeAcpAgent(2);
  const mint = vi.fn(async () => undefined);
  const { router } = mount(agent, "/agents/sessions?keep=scope", {
    agents: [
      { agent_id: "agt-1", agent_name: "Accountant", owner_name: "Jamie Rivera", status: "running", model_handle: "" },
      { agent_id: "agt-2", agent_name: "Accountant", owner_name: "Robin Park", status: "running", model_handle: "" },
    ],
    mint,
  });
  const chooser = await screen.findByRole("combobox", { name: "Choose an agent" });
  expect(mint).not.toHaveBeenCalled();
  chooser.focus();
  fireEvent.keyDown(chooser, { key: "ArrowDown" });
  const first = await screen.findByRole("option", { name: /Accountant · Jamie Rivera/ });
  const second = screen.getByRole("option", { name: /Accountant · Robin Park/ });
  await waitFor(() => expect(document.activeElement).toBe(first));
  fireEvent.keyDown(first, { key: "ArrowDown" });
  await waitFor(() => expect(document.activeElement).toBe(second));
  fireEvent.keyDown(second, { key: "Enter" });

  const heading = await screen.findByRole("heading", { name: "Accountant · Robin Park" });
  await waitFor(() => expect(document.activeElement).toBe(heading));
  expect(router.state.location.pathname).toBe("/agents/sessions/agt-2");
  expect(router.state.location.search).toEqual({ keep: "scope" });
});

test("Back closes the settings of the agent that becomes hidden", async () => {
  const agent = new FakeAcpAgent(2);
  const first = await agent.history("First conversation", "First answer");
  const second = await agent.history("Second conversation", "Second answer");
  const { router } = mount(agent, `/agents/sessions/agt-1?session=${first}`, {
    agents: [
      { agent_id: "agt-1", agent_name: "First agent", owner_name: null, status: "running", model_handle: "" },
      { agent_id: "agt-2", agent_name: "Second agent", owner_name: null, status: "running", model_handle: "" },
    ],
    sessionBootstrap: { session_id: null },
  });
  await screen.findByText("First answer");
  await act(async () => { await router.navigate({ to: "/agents/sessions/agt-2", search: { session: second } }); });
  await screen.findByText("Second answer");
  fireEvent.click(screen.getByRole("button", { name: "Conversation options" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "Session settings" }));
  await screen.findByRole("dialog", { name: "Session settings" });

  await act(async () => { router.history.back(); });
  await screen.findByRole("heading", { name: "First agent" });
  expect(screen.queryByRole("dialog", { name: "Session settings" })).toBeNull();
  await act(async () => { router.history.forward(); });
  await screen.findByRole("heading", { name: "Second agent" });
  expect(screen.queryByRole("dialog", { name: "Session settings" })).toBeNull();
});

test("a caller labels retained history with the authorized agent roster", async () => {
  const agent = new FakeAcpAgent(2);
  const retained = await agent.history("Prior question", "Retained answer");
  mount(agent, `/agents/sessions/agt-1?session=${retained}`, {
    agents: [{ agent_id: "agt-1", agent_name: "Running Accountant", owner_name: "Robin Park", status: "running", model_handle: "" }],
    sessionBootstrap: { session_id: null },
    sessionAccess: () => ({ status: "CLOSED", permissions: [] }),
  });

  await screen.findByText("Retained answer");
  expect(within(screen.getByRole("toolbar")).getByText("Running Accountant · Robin Park")).toBeTruthy();
  expect(screen.getByRole("link", { name: /Running Accountant · Robin Park/ }).getAttribute("aria-current")).toBe("page");
  expect(await screen.findByText("This conversation is closed.")).toBeTruthy();
  expect(screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Message Running Accountant…" }).disabled).toBe(true);
  expect(screen.getByRole<HTMLButtonElement>("button", { name: "Send" }).disabled).toBe(true);
  expect(agent.restored.map(({ sessionId }) => sessionId)).toEqual([retained]);
});

test.each([false, true])("an unavailable host preserves the cited session with another agent available: %s", async (hasOtherAgent) => {
  const mint = vi.fn(async () => undefined);
  const { router } = mount(new FakeAcpAgent(2), "/agents/sessions/agt-cited?keep=scope&session=ase-cited", {
    agents: hasOtherAgent
      ? [{ agent_id: "agt-1", agent_name: "Other agent", owner_name: null, status: "running", model_handle: "" }]
      : [],
    mint,
  });

  await screen.findByText("This session is unavailable.");
  expect(router.state.location.pathname).toBe("/agents/sessions/agt-cited");
  expect(router.state.location.search).toEqual({ keep: "scope", session: "ase-cited" });
  expect(mint).not.toHaveBeenCalled();
});

describe.each([1, 2] as const)("ACP v%s sessions page", (version) => {
  test("resumes newest without inserting an empty session, paginates, switches by URL and creates", async () => {
    const agent = new FakeAcpAgent(version);
    const first = await agent.history("First conversation", "Earlier answer");
    await agent.history("Second conversation", "Middle answer");
    const newest = await agent.history("Third conversation", "Latest answer");
    const mounted = mount(agent);
    await screen.findByText("Latest answer");
    const rail = screen.getByRole("navigation", { name: "Sessions" });
    expect(agent.sessions.size).toBe(3);
    expect(agent.listCalls).toBe(1);
    await waitFor(() => expect(mounted.router.state.location.search).toEqual({ keep: "scope", session: newest }));
    expect(within(rail).queryByRole("button", { name: /First conversation/ })).toBeNull();
    fireEvent.click(within(rail).getByRole("button", { name: "Load more sessions" }));
    fireEvent.click(await within(rail).findByRole("button", { name: /First conversation/ }));
    await screen.findByText("Earlier answer");
    expect(mounted.router.state.location.search).toEqual({ keep: "scope", session: first });
    expect(agent.restored.at(-1)?.sessionId).toBe(first);
    expect(within(rail).getByRole("button", { name: /First conversation/ }).getAttribute("aria-current")).toBe("page");
    fireEvent.click(screen.getByRole("button", { name: "New session" }));
    await waitFor(() => expect(agent.sessions.size).toBe(4));
    await waitFor(() => expect(mounted.router.state.location.search).toEqual({ keep: "scope", session: "s-4" }));
    await waitFor(() => expect(screen.queryByText("Earlier answer")).toBeNull());
    expect(mounted.router.history.length).toBe(3);
    await act(async () => { mounted.router.history.back(); });
    await screen.findByText("Earlier answer");
    await act(async () => { mounted.router.history.back(); });
    await screen.findByText("Latest answer");
    await act(async () => { mounted.router.history.forward(); });
    await screen.findByText("Earlier answer");
    expect(agent.restored.map(({ sessionId }) => sessionId)).toEqual([newest, first, first, newest, first]);
    expect(mounted.router.state.location.search).toEqual({ keep: "scope", session: first });
    const cached = mounted.providers.clients[0]?.getQueryCache().getAll().find((query) => query.queryKey.includes("acp"));
    expect(cached?.state.data).toMatchObject({ pages: expect.any(Array), pageParams: expect.any(Array) });
  });
});

test.each([
  [1, "deleted-session"],
  [2, "another-actor-session"],
] as const)("v%s clears unavailable session %s and keeps New usable", async (version, unavailable) => {
  const agent = new FakeAcpAgent(version);
  const mint = vi.fn(async () => undefined);
  const mounted = mount(agent, `/agents/sessions/agt-1?keep=scope&session=${unavailable}`, { mint });
  await screen.findByText("This session is unavailable.");
  await waitFor(() => expect(mounted.router.state.location.search).toEqual({ keep: "scope" }));
  expect(agent.restored.map(({ sessionId }) => sessionId)).toEqual([unavailable]);
  expect(mounted.router.history.length).toBe(1);
  const newSession = screen.getByRole<HTMLButtonElement>("button", { name: "New session" });
  expect(newSession.disabled).toBe(false);
  fireEvent.click(newSession);
  await waitFor(() => expect(mounted.router.state.location.search).toEqual({ keep: "scope", session: "s-1" }));
  expect(mounted.router.history.length).toBe(1);
  expect(mint).toHaveBeenCalledOnce();
  expect(agent.opened).toHaveLength(1);
});

test.each(["notification", "transport"] as const)("%s revocation purges the selected conversation and preserves other history", async (source) => {
  const agent = new FakeAcpAgent(2);
  const revoked = await agent.history("Revoked conversation", "Revoked transcript");
  const available = await agent.history("Other conversation", "Other transcript");
  const mounted = mount(agent, `/agents/sessions/agt-1?keep=scope&session=${revoked}`, {
    sessionBootstrap: { session_id: revoked },
  });
  await screen.findByText("Revoked transcript");
  await screen.findByRole("button", { name: /Revoked conversation/ });

  await act(async () => {
    agent.sessions.delete(revoked);
    if (source === "transport") agent.disconnect(4403);
    else await agent.notifyAccess(revoked, "revoked");
  });
  await screen.findByText("This session is unavailable.");
  await waitFor(() => expect(mounted.router.state.location.search).toEqual({ keep: "scope" }));
  expect(screen.queryByText("Revoked transcript")).toBeNull();
  expect(screen.queryByRole("button", { name: /Revoked conversation/ })).toBeNull();
  const other = await screen.findByRole<HTMLButtonElement>("button", { name: /Other conversation/ });
  await waitFor(() => expect(other.disabled).toBe(false));
  fireEvent.click(other);
  await screen.findByText("Other transcript");
  expect(mounted.router.state.location.search).toEqual({ keep: "scope", session: available });
});

test.each(["New", "history"] as const)("first %s selection replaces the empty URL and later New honors Back and Forward during setup", async (selection) => {
  const agent = new FakeAcpAgent(2);
  const closed = selection === "history" ? await agent.history("Closed conversation", "Closed answer") : null;
  const mounted = mount(agent, undefined, { modelHandle: "alternate", sessionBootstrap: { session_id: null } });
  await screen.findByPlaceholderText("Message Scout…");
  const newSession = () => screen.getByRole<HTMLButtonElement>("button", { name: "New session" });
  if (closed) fireEvent.click(await screen.findByRole("button", { name: /Closed conversation/ }));
  else {
    expect(agent.sessions.size).toBe(0);
    fireEvent.click(newSession());
  }
  const first = "s-1";
  await waitFor(() => expect(mounted.router.state.location.search).toEqual({ keep: "scope", session: first }));
  expect(mounted.router.history.length).toBe(1);
  await waitFor(() => expect(newSession().disabled).toBe(false));
  fireEvent.click(newSession());
  const second = "s-2";
  await waitFor(() => expect(mounted.router.state.location.search).toEqual({ keep: "scope", session: second }));
  expect(mounted.router.history.length).toBe(2);

  let resolveModel!: () => void;
  const configuring = new Promise<void>((resolve) => { resolveModel = resolve; });
  agent.beforeNewSession = vi.fn(() => configuring);
  const input = screen.getByRole<HTMLTextAreaElement>("textbox");
  await waitFor(() => expect(newSession().disabled).toBe(false));
  fireEvent.click(newSession());
  await waitFor(() => expect(agent.beforeNewSession).toHaveBeenCalledOnce());
  expect(input.disabled).toBe(true);
  fireEvent.keyDown(input, { key: "Enter" });
  expect(agent.promptCalls).toBe(0);
  await act(async () => { mounted.router.history.back(); });
  await waitFor(() => expect(mounted.router.state.location.search.session).toBe(first));
  await act(async () => { mounted.router.history.forward(); });
  await waitFor(() => expect(mounted.router.state.location.search.session).toBe(second));
  await act(async () => { mounted.router.history.back(); });
  await waitFor(() => expect(mounted.router.state.location.search.session).toBe(first));
  await act(async () => { resolveModel(); await configuring; });
  await waitFor(() => expect(agent.restored.map(({ sessionId }) => sessionId)).toEqual(closed ? [first, first] : [first]));
  await waitFor(() => expect(screen.getByRole<HTMLTextAreaElement>("textbox").disabled).toBe(false));
  expect(mounted.router.state.location.search).toEqual({ keep: "scope", session: first });
  expect(mounted.router.history.length).toBe(2);
});

test("Forward to a recovered empty entry takes priority over a deferred New", async () => {
  const agent = new FakeAcpAgent(2);
  const first = await agent.history("First conversation", "Earlier answer");
  const removed = await agent.history("Removed conversation", "Removed answer");
  const mounted = mount(agent, `/agents/sessions/agt-1?keep=scope&session=${first}`, { modelHandle: "alternate" });
  await screen.findByText("Earlier answer");
  const staleRow = await screen.findByRole("button", { name: /Removed conversation/ });
  agent.sessions.delete(removed);
  fireEvent.click(staleRow);
  await screen.findByText("This session is unavailable.");
  await waitFor(() => expect(mounted.router.state.location.search).toEqual({ keep: "scope" }));
  expect(mounted.router.history.length).toBe(2);
  const emptyEntry = mounted.router.history.location.state.__TSR_key;

  await act(async () => { mounted.router.history.back(); });
  await screen.findByText("Earlier answer");
  let resolveModel!: () => void;
  const configuring = new Promise<void>((resolve) => { resolveModel = resolve; });
  agent.beforeModelChange = vi.fn(() => configuring);
  fireEvent.click(screen.getByRole("button", { name: "New session" }));
  await waitFor(() => expect(agent.beforeModelChange).toHaveBeenCalledOnce());
  await act(async () => { mounted.router.history.forward(); });
  await waitFor(() => expect(mounted.router.state.location.search).toEqual({ keep: "scope" }));
  await act(async () => { resolveModel(); await configuring; });
  const draft = await screen.findByPlaceholderText<HTMLTextAreaElement>("Message Scout…");
  await waitFor(() => expect(draft.disabled).toBe(false));
  expect(screen.queryByText("Earlier answer")).toBeNull();
  expect(mounted.router.history.location.state.__TSR_key).toBe(emptyEntry);
  expect(mounted.router.state.location.search).toEqual({ keep: "scope" });
  expect(mounted.router.history.length).toBe(2);

  fireEvent.change(draft, { target: { value: "Start here" } });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(agent.prompts[0]?.sessionId).toBe("s-4"));
  await waitFor(() => expect(mounted.router.state.location.search).toEqual({ keep: "scope", session: "s-4" }));
  expect(mounted.router.history.length).toBe(2);
});

test("the bare menu destination retains the current session and unsent composer", async () => {
  const agent = new FakeAcpAgent(2);
  const selected = await agent.history("Current conversation", "Current answer");
  function Page() {
    return <>
      <Link to="/agents/sessions/agt-1">Angee</Link>
      <RoutedAgentChat agentId="agt-1" />
    </>;
  }
  const mounted = mount(agent, `/agents/sessions/agt-1?session=${selected}`, {}, Page);
  await screen.findByText("Current answer");
  const input = screen.getByRole<HTMLTextAreaElement>("textbox");
  fireEvent.change(input, { target: { value: "Keep this unsent draft" } });
  fireEvent.click(screen.getByRole("link", { name: "Angee" }));
  await waitFor(() => {
    expect(mounted.router.history.length).toBe(2);
    expect(mounted.router.state.location.search.session).toBe(selected);
  });
  expect(screen.getByText("Current answer")).toBeTruthy();
  expect(screen.getByRole("textbox")).toBe(input);
  expect(input.value).toBe("Keep this unsent draft");
  expect(agent.restored.map(({ sessionId }) => sessionId)).toEqual([selected]);
});

test("Back remounts a recovered draft without restoring the latest open session", async () => {
  const agent = new FakeAcpAgent(2);
  const latest = await agent.history("Still open", "Previous answer");
  const mounted = mount(agent, "/agents/sessions/agt-1?keep=scope&session=missing", {
    sessionBootstrap: { session_id: latest },
  });
  await screen.findByText("This session is unavailable.");
  await waitFor(() => expect(mounted.router.state.location.search).toEqual({ keep: "scope" }));
  await act(async () => { await mounted.router.navigate({ to: "/elsewhere" }); });
  await screen.findByText("Other page");

  await act(async () => { mounted.router.history.back(); });
  await screen.findByPlaceholderText("Message Scout…");
  expect(agent.opened).toHaveLength(2);
  expect(agent.restored.map(({ sessionId }) => sessionId)).toEqual(["missing"]);
  expect(screen.queryByText("Previous answer")).toBeNull();
  expect(mounted.router.state.location.search).toEqual({ keep: "scope" });
  expect(agent.sessions.size).toBe(1);
});

test.each([true, false])("New session switches a thinking turn to an empty usable chat (foreground started: %s)", async (startWork) => {
  const agent = new FakeAcpAgent(2); agent.startWork = startWork;
  const mounted = mount(agent);
  const input = await screen.findByPlaceholderText("Message Scout…");
  fireEvent.change(input, { target: { value: "Start work" } });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  await screen.findByRole("button", { name: "Stop" });
  await screen.findByText("Agent is thinking…");
  expect(screen.getByRole<HTMLTextAreaElement>("textbox").disabled).toBe(false);
  await waitFor(() => expect(screen.getByRole<HTMLButtonElement>("button", { name: "New session" }).disabled).toBe(false));
  fireEvent.click(screen.getByRole("button", { name: "New session" }));
  await waitFor(() => expect(mounted.router.state.location.search.session).toBe("s-2"));
  await waitFor(() => expect(screen.queryByText("Start work")).toBeNull());
  expect(screen.queryByRole("button", { name: "Stop" })).toBeNull();
  const fresh = screen.getByPlaceholderText("Message Scout…");
  fireEvent.change(fresh, { target: { value: "New work" } });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(agent.promptCalls).toBe(2));
  if (!startWork) await act(async () => { await agent.state("s-2", "running"); });
  await act(async () => { await agent.chunk("s-2", "New answer"); await agent.finish("s-2"); });
  await screen.findByText("New answer");
});

test("reload mid-turn restores the URL session and follows its live output", async () => {
  const agent = new FakeAcpAgent(2);
  const first = mount(agent);
  const input = await screen.findByPlaceholderText("Message Scout…");
  fireEvent.change(input, { target: { value: "Continue" } });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(agent.promptCalls).toBe(1));
  await act(async () => { await agent.chunk("s-1", "Before reload"); });
  await screen.findByText("Before reload");
  await waitFor(() => expect(first.router.state.location.search.session).toBe("s-1"));
  expect(first.router.history.length).toBe(1);
  expect(screen.getByPlaceholderText("Message Scout…")).toBe(input);
  const location = first.router.state.location.href;
  first.unmount();
  const second = mount(agent, location);
  await screen.findByText("Before reload");
  expect(screen.getByRole("button", { name: "Stop" })).toBeTruthy();
  expect(agent.sessions.size).toBe(1);
  await act(async () => { await agent.chunk("s-1", " and after"); await agent.finish("s-1"); });
  await screen.findByText("Before reload and after");
  expect(second.router.state.location.search.session).toBe("s-1");
});

test("a repeated cursor ends native pagination", async () => {
  const agent = new FakeAcpAgent(2); agent.repeatCursor = true;
  for (const title of ["First", "Second", "Third", "Fourth", "Fifth"]) await agent.history(title, `${title} answer`);
  mount(agent);
  const more = await screen.findByRole("button", { name: "Load more sessions" });
  fireEvent.click(more);
  await screen.findByRole("button", { name: /Second/ });
  await waitFor(() => expect(screen.queryByRole("button", { name: "Load more sessions" })).toBeNull());
  expect(agent.listCalls).toBe(2);
});

test("offers New session without list capability", async () => {
  const agent = new FakeAcpAgent(1, { list: false, load: true, resume: false });
  await agent.history("Hidden history", "Hidden answer");
  mount(agent);
  const input = await screen.findByPlaceholderText("Message Scout…");
  expect(screen.getByRole("button", { name: "New session" })).toBeTruthy();
  expect(screen.queryByText("Hidden history")).toBeNull();
  expect(agent.listCalls).toBe(0);
  expect(agent.sessions.size).toBe(1);
  fireEvent.change(input, { target: { value: "Live prompt" } });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(agent.promptCalls).toBe(1));
  await screen.findByRole("button", { name: "Live session" });
});

test("resume-only navigation restores a page-two session and its shareable working directory without replay", async () => {
  const agent = new FakeAcpAgent(1, { list: true, load: false, resume: true });
  const cwd = "/projects/earlier work";
  const first = await agent.history("Earlier conversation", "Earlier answer", cwd);
  await agent.history("Middle conversation", "Middle answer");
  const newest = await agent.history("Latest conversation", "Latest answer");
  const mounted = mount(agent);
  await waitFor(() => expect(mounted.router.state.location.search.session).toBe(newest));
  expect(screen.queryByRole("button", { name: /Earlier conversation/ })).toBeNull();
  fireEvent.click(await screen.findByRole("button", { name: "Load more sessions" }));
  fireEvent.click(await screen.findByRole("button", { name: /Earlier conversation/ }));
  await waitFor(() => expect(agent.restored.at(-1)).toEqual({ method: "session/resume", sessionId: first, cwd }));
  await waitFor(() => expect(screen.getByRole("button", { name: /Earlier conversation/ }).getAttribute("aria-current")).toBe("page"));
  expect(screen.queryByText("Earlier answer")).toBeNull();
  expect(mounted.router.state.location.search).toEqual({ keep: "scope", session: first, sessionCwd: cwd });
  const sharedHref = mounted.router.state.location.href;
  await act(async () => { mounted.router.history.back(); });
  await waitFor(() => expect(agent.restored.at(-1)?.sessionId).toBe(newest));
  await act(async () => { mounted.router.history.forward(); });
  await waitFor(() => expect(agent.restored.at(-1)).toEqual({ method: "session/resume", sessionId: first, cwd }));

  mounted.unmount();
  const priorListCalls = agent.listCalls;
  mount(agent, sharedHref);
  await waitFor(() => expect(agent.restored).toHaveLength(5));
  await screen.findByRole("button", { name: /Latest conversation/ });
  expect(agent.listCalls - priorListCalls).toBe(1);
  expect(agent.restored.at(-1)).toEqual({ method: "session/resume", sessionId: first, cwd });
  expect(screen.queryByText("Earlier answer")).toBeNull();
});

test("load more waits for an invalidated session list and uses its refreshed cursor", async () => {
  const agent = new FakeAcpAgent(2);
  await agent.history("First conversation", "First answer");
  await agent.history("Second conversation", "Second answer");
  await agent.history("Third conversation", "Third answer");
  const mounted = mount(agent);
  await screen.findByText("Third answer");
  const more = await screen.findByRole<HTMLButtonElement>("button", { name: "Load more sessions" });
  let release = () => {};
  const deferred = new Promise<void>((resolve) => { release = resolve; });
  agent.beforeList = () => deferred;
  const cache = mounted.providers.clients[0];
  try {
    const list = cache?.getQueryCache().getAll().find((query) => query.queryKey.includes("acp"));
    expect(list).toBeDefined();
    await act(async () => { void cache?.invalidateQueries({ queryKey: list?.queryKey, exact: true }); });
    await waitFor(() => expect(more.disabled).toBe(true));
    await waitFor(() => expect(agent.listCalls).toBe(2));
    fireEvent.click(more);
    expect(agent.listCalls).toBe(2);
    agent.create("Fourth conversation");
  } finally {
    release();
  }
  await screen.findByRole("button", { name: /Fourth conversation/ });
  await waitFor(() => expect(more.disabled).toBe(false));
  fireEvent.click(more);
  await screen.findByRole("button", { name: /First conversation/ });
  expect(agent.listCalls).toBe(3);
});

test("an ACP session update refreshes labels after the requested older page commits", async () => {
  const agent = new FakeAcpAgent(2);
  await agent.history("First conversation", "First answer");
  await agent.history("Second conversation", "Second answer");
  const third = await agent.history("Third conversation", "Third answer");
  mount(agent);
  await screen.findByText("Third answer");
  const more = await screen.findByRole("button", { name: "Load more sessions" });
  let release = () => {};
  const deferred = new Promise<void>((resolve) => { release = resolve; });
  agent.beforeList = () => agent.listCalls === 2 ? deferred : Promise.resolve();
  try {
    fireEvent.click(more);
    await waitFor(() => expect(agent.listCalls).toBe(2));
    const session = agent.sessions.get(third);
    if (!session) throw new Error("Missing third session fixture");
    session.title = "Renamed conversation";
    await act(async () => {
      await agent.update(third, { sessionUpdate: "session_info_update", title: session.title });
    });
    expect(agent.listCalls).toBe(2);
  } finally {
    release();
  }
  await screen.findByRole("button", { name: /First conversation/ });
  await screen.findByRole("button", { name: /Renamed conversation/ });
  expect(agent.listCalls).toBe(4);
});

test("an inactive kept-alive chat keeps its socket but has no route selection or history observer", async () => {
  const agent = new FakeAcpAgent(2);
  const first = await agent.history("First conversation", "Earlier answer");
  const second = await agent.history("Second conversation", "Later answer");
  function Page() {
    return <>
      <RoutedAgentChat agentId="active" />
      <div hidden><RoutedAgentChat agentId="inactive" active={false} /></div>
    </>;
  }
  const mounted = mount(agent, `/agents/sessions/agt-1?session=${first}`, { sessionBootstrap: { session_id: null } }, Page);
  await screen.findByText("Earlier answer");
  await waitFor(() => expect(agent.initialized).toHaveLength(2));
  const input = screen.getByRole("textbox");
  expect(screen.getAllByRole("navigation", { name: "Sessions" })).toHaveLength(1);
  expect(agent.restored.map(({ sessionId }) => sessionId)).toEqual([first]);
  const cache = mounted.providers.clients[0]?.getQueryCache();
  const inactive = cache?.getAll().find((query) => query.queryKey.includes("inactive"));
  expect(inactive?.getObserversCount() ?? 0).toBe(0);
  fireEvent.click(await screen.findByRole("button", { name: /Second conversation/ }));
  await screen.findByText("Later answer");
  expect(agent.restored.map(({ sessionId }) => sessionId)).toEqual([first, second]);
  expect(agent.opened).toHaveLength(3);
  expect(screen.getByRole("textbox")).toBe(input);
});
