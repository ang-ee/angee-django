// @vitest-environment happy-dom

import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { AppRuntimeProvider, type RuntimeViewAs } from "@angee/ui";
import { afterEach, describe, expect, test, vi } from "vitest";
import { FakeAcpAgent } from "../acp-test-agent";
import { createAcpTestProviders, type AcpProviderOptions } from "../acp-test-providers";

import type { AgentRosterItem } from "../documents";
import { AgentChat } from "./AgentChat";

const transport = vi.hoisted(() => ({ open: vi.fn() }));
vi.mock("../acp-transport", async (original) => ({
  ...await original<typeof import("../acp-transport")>(), openAcpTransport: transport.open,
}));
const disposals: Array<() => void> = [];
afterEach(() => { cleanup(); disposals.splice(0).forEach((dispose) => dispose()); });

function native(agent = new FakeAcpAgent(1), options: AcpProviderOptions = {}) {
  const providers = createAcpTestProviders(agent, agent.version, options);
  disposals.push(() => agent.close(), providers.clearClients);
  transport.open.mockImplementation(agent.open);
  return providers.Provider;
}

const props = {
  agentId: "agt_1",
  sessionId: "ase_1",
  view: { kind: "record", type: "notes/note", sqid: "nte_1" },
} as const;

describe("agent chat composition", () => {
  test("Settings opened from conversation options returns focus there on Escape", async () => {
    const Provider = native();
    render(<Provider><AppRuntimeProvider runtime={{}}><AgentChat {...props} sessionId={undefined} /></AppRuntimeProvider></Provider>);
    const options = await screen.findByRole("button", { name: "Conversation options" });
    fireEvent.click(options);
    fireEvent.click(await screen.findByRole("menuitem", { name: "Session settings" }));
    const dialog = await screen.findByRole("dialog", { name: "Session settings" });
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());
    await waitFor(() => expect(dialog.contains(document.activeElement)).toBe(true));
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() => expect(document.activeElement).toBe(options));
  });

  test("general chat settings omit the view and context inspector", async () => {
    const renderPrompt = vi.fn(async () => "Unexpected context");
    const Provider = native(undefined, { renderPrompt });
    render(<Provider><AgentChat agentId="agt-1" /></Provider>);
    await screen.findByPlaceholderText("Message the agent…");
    expect(screen.queryByText("Current view")).toBeNull();
    expect(screen.queryByRole("button", { name: "Attach current view" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Conversation options" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Session settings" }));
    const dialog = await screen.findByRole("dialog", { name: "Session settings" });
    expect(dialog.textContent).toContain("MCP servers");
    expect(dialog.textContent).not.toContain("System context");
    expect(dialog.textContent).toContain("Model");
    expect(dialog.textContent).not.toContain("View");
    expect(renderPrompt).not.toHaveBeenCalled();
  });

  test("Stop becomes available when the first prompt has a session to cancel", async () => {
    const agent = new FakeAcpAgent(2);
    agent.startWork = false;
    let completeModel!: () => void;
    const configuring = new Promise<void>((resolve) => { completeModel = resolve; });
    agent.beforeModelChange = vi.fn(() => configuring);
    const Provider = native(agent, { modelHandle: "alternate" });
    render(<Provider><AgentChat agentId="agt-1" /></Provider>);
    const input = await screen.findByPlaceholderText("Message the agent…");
    fireEvent.change(input, { target: { value: "Start working" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await waitFor(() => expect(agent.beforeModelChange).toHaveBeenCalledOnce());
    const stop = screen.getByRole<HTMLButtonElement>("button", { name: "Stop" });
    expect(stop.disabled).toBe(true);
    expect(agent.promptCalls).toBe(0);

    await act(async () => { completeModel(); await configuring; });
    await waitFor(() => expect(agent.promptCalls).toBe(1));
    await waitFor(() => expect(stop.disabled).toBe(false));
    fireEvent.click(stop);
    await waitFor(() => expect(agent.sessions.get("s-1")?.stopReason).toBe("cancelled"));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Stop" })).toBeNull());
  });

  test("pending and active View As pause ACP and returning restores the real conversation", async () => {
    const agent = new FakeAcpAgent(2);
    const saved = await agent.history("Real conversation", "Real answer");
    const mint = vi.fn(async () => undefined);
    const Provider = native(agent, { mint, sessionBootstrap: { session_id: saved } });
    const person = { id: "real", name: "Real person" };
    const chat = (pending: boolean, viewAs: RuntimeViewAs["viewAs"]) => (
      <Provider>
        <AppRuntimeProvider runtime={{ auth: {
          user: person, status: "authenticated", hasRole: () => false,
          viewAs: { pending, viewAs, currentUser: person, realUser: person, viewablePeople: [], enter: vi.fn(), exit: vi.fn() },
        } }}>
          <AgentChat agentId="agt-1" />
        </AppRuntimeProvider>
      </Provider>
    );
    const mounted = render(chat(true, null));
    await act(async () => undefined);
    expect(screen.getByRole<HTMLTextAreaElement>("textbox").disabled).toBe(true);
    expect(mint).not.toHaveBeenCalled();
    expect(agent.opened).toHaveLength(0);

    mounted.rerender(chat(false, null));
    await screen.findByText("Real answer");
    const input = await screen.findByPlaceholderText("Message the agent…");
    fireEvent.change(input, { target: { value: "Keep my draft" } });
    expect(mint).toHaveBeenCalledOnce();

    mounted.rerender(chat(true, null));
    expect(screen.getByRole<HTMLTextAreaElement>("textbox").disabled).toBe(true);
    await waitFor(() => expect(agent.peers.size).toBe(0));
    mounted.rerender(chat(false, { userId: "preview" }));
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "Send" }).disabled).toBe(true);
    mounted.rerender(chat(true, { userId: "preview" }));
    expect(mint).toHaveBeenCalledOnce();

    mounted.rerender(chat(false, null));
    const ready = await screen.findByPlaceholderText<HTMLTextAreaElement>("Message the agent…");
    expect(ready).toBe(input);
    expect(ready.value).toBe("Keep my draft");
    expect(agent.restored.map(({ sessionId }) => sessionId)).toEqual([saved, saved]);
    expect(mint).toHaveBeenCalledTimes(2);
  });

  test("an explicit protocol the agent does not speak fails clearly", async () => {
    const Provider = native();
    render(<Provider><AppRuntimeProvider runtime={{}}><AgentChat {...props} protocolVersion={2} /></AppRuntimeProvider></Provider>);
    expect(await screen.findByText("This agent uses an unsupported chat protocol.")).toBeTruthy();
  });
  test("the chooser in the bar switches the ACP chat to another agent", async () => {
    const Provider = native();
    const agents: AgentRosterItem[] = ["external", "opencode"].map((id) => ({
      id, name: id, runtime_status: "RUNNING" as const, is_template: false, updated_at: "2026-09-21", model: null,
    }));
    function Switcher() {
      const [selected, select] = useState("external");
      return <AgentChat {...props} sessionId={undefined} agentId={selected} agents={agents} onSelectAgent={select} />;
    }
    render(
      <Provider><AppRuntimeProvider runtime={{}}>
        <Switcher />
      </AppRuntimeProvider></Provider>,
    );
    fireEvent.click(await screen.findByRole("combobox", { name: "Switch agent" }));
    const option = screen.getByRole("option", { name: /opencode/ });
    fireEvent.pointerDown(option);
    fireEvent.pointerUp(option);
    fireEvent.click(option);
    expect((await screen.findByRole("combobox", { name: "Switch agent" })).textContent).toContain("opencode");
    expect(await screen.findByRole("textbox")).toBeTruthy();
  });
});
