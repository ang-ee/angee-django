// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { PrimaryPaneTestHost, ShellPageTestProviders } from "@angee/app/testing";
import { createRouteHref } from "@angee/ui";

import { FakeAcpAgent } from "../acp-test-agent";
import { createAcpTestProviders, type AcpProviderOptions } from "../acp-test-providers";
import agents from "../index";
import { AgentHomePage } from "./AgentHomePage";

const transport = vi.hoisted(() => ({ open: vi.fn() }));
vi.mock("../acp-transport", async (original) => ({
  ...await original<typeof import("../acp-transport")>(), openAcpTransport: transport.open,
}));
const disposals: Array<() => void> = [];
afterEach(() => { cleanup(); disposals.splice(0).forEach((dispose) => dispose()); transport.open.mockClear(); });

const ready = { agent_id: "agt-1", agent_name: "Angee", can_chat: true, can_configure: false, runs_in_process: true, session_id: null };
function mount(homeAgent: AcpProviderOptions["homeAgent"] = ready) {
  const agent = new FakeAcpAgent(2);
  const renderPrompt = vi.fn();
  const providers = createAcpTestProviders(agent, 2, { homeAgent, renderPrompt });
  disposals.push(() => agent.close(), providers.clearClients);
  transport.open.mockImplementation(agent.open);
  render(<providers.Provider><ShellPageTestProviders runtime={{
    routeHref: createRouteHref(agents.routes ?? []),
    auth: { user: { id: "person-1", name: "Sam" }, status: "authenticated", hasRole: () => false },
  }}><AgentHomePage /><PrimaryPaneTestHost /></ShellPageTestProviders></providers.Provider>);
  return { agent, renderPrompt };
}

test("home greets the person and uses the native chat and history without view context", async () => {
  const { agent, renderPrompt } = mount();
  await screen.findByRole("heading", { name: "What do you want to do, Sam?" });
  const input = await screen.findByPlaceholderText("Message Angee…");
  expect(agent.sessions.size).toBe(0);
  expect(screen.queryByRole("button", { name: "Current view" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Attach current view" })).toBeNull();
  fireEvent.change(input, { target: { value: "Help me plan my afternoon." } });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(agent.sessions.size).toBe(1));
  await waitFor(() => expect(screen.queryByRole("heading", { name: "What do you want to do, Sam?" })).toBeNull());
  expect(renderPrompt).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "New session" }));
  await screen.findByRole("heading", { name: "What do you want to do, Sam?" });
  expect(agent.sessions.size).toBe(2);
});

test("an unconfigured assistant offers its own setup record only to an editor", async () => {
  mount({ ...ready, can_chat: false, can_configure: true });
  const setup = await screen.findByRole("link", { name: "Set up Angee" });
  expect(setup.getAttribute("href")).toBe("/agents/agt-1");
  expect(screen.queryByRole("textbox")).toBeNull();
});

test("an unavailable assistant does not substitute another agent or expose setup", async () => {
  mount(null);
  await screen.findByText(/Ask your administrator to set up Angee/);
  expect(screen.queryByRole("link", { name: "Set up Angee" })).toBeNull();
  expect(screen.queryByRole("textbox")).toBeNull();
  expect(transport.open).not.toHaveBeenCalled();
});
