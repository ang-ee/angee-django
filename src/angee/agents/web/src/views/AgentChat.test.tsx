// @vitest-environment happy-dom

import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useState } from "react";
import { AppRuntimeProvider, createRouteHref } from "@angee/ui";
import { testDataResource, testQueryField, testResourceQuery } from "@angee/metadata/testing";
import { afterEach, describe, expect, test, vi } from "vitest";
import { FakeAcpAgent } from "../acp-test-agent";
import { createAcpTestProviders, type AcpProviderOptions } from "../acp-test-providers";

import type { AgentRosterItem } from "../documents";
import { AgentChat } from "./AgentChat";
import { AgentChatterPane } from "./AgentChatterPane";

const transport = vi.hoisted(() => ({ open: vi.fn() }));
vi.mock("../acp-transport", async (original) => ({
  ...await original<typeof import("../acp-transport")>(), openAcpTransport: transport.open,
}));
const disposals: Array<() => void> = [];
afterEach(() => { cleanup(); disposals.splice(0).forEach((dispose) => dispose()); });

function native(version: 1 | 2 = 1, options: AcpProviderOptions = {}) {
  const agent = new FakeAcpAgent(version);
  const providers = createAcpTestProviders(agent, version, options);
  disposals.push(() => agent.close(), providers.clearClients);
  transport.open.mockImplementation(agent.open);
  return { Provider: providers.Provider, agent };
}

const props = {
  agentId: "agt_1",
  sessionId: "ase_1",
  view: { kind: "record", type: "notes/note", sqid: "nte_1" },
} as const;

describe("agent chat composition", () => {
  test("Settings opened from conversation options returns focus there on Escape", async () => {
    const { Provider } = native();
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

  test("an explicit protocol the agent does not speak fails clearly", async () => {
    const { Provider } = native();
    render(<Provider><AppRuntimeProvider runtime={{}}><AgentChat {...props} protocolVersion={2} /></AppRuntimeProvider></Provider>);
    expect(await screen.findByText("This agent uses an unsupported chat protocol.")).toBeTruthy();
  });
  test("the chooser in the bar switches the ACP chat to another agent", async () => {
    const { Provider } = native();
    const agents: AgentRosterItem[] = ["external", "opencode"].map((id) => ({
      agent_id: id, agent_name: id, status: "running", model_handle: "", runs_in_process: false, session_id: null,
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

test("New conversation starts an independent ACP session and keeps the earlier history", async () => {
  const { Provider, agent } = native(2);
  const earlierId = await agent.history("Earlier question", "Earlier answer");
  const onSessionChange = vi.fn();
  const chat = (sessionId: string) => <Provider>
    <AgentChat agentId="agt-1" view={props.view} sessionId={sessionId} prepareSessionChange={() => onSessionChange} />
  </Provider>;
  const mounted = render(chat(earlierId));
  await screen.findByText("Earlier answer");

  fireEvent.change(screen.getByPlaceholderText("Message the agent…"), { target: { value: "Follow-up" } });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  await screen.findByRole("button", { name: "Stop" });
  await waitFor(() => expect(agent.sessions.get(earlierId)?.state).toBe("running"));
  fireEvent.click(screen.getByRole("button", { name: "Conversation options" }));
  const action = await screen.findByRole<HTMLButtonElement>("menuitem", { name: "New conversation" });
  const actionDisabled = () => action.disabled || action.getAttribute("aria-disabled") === "true";
  expect(actionDisabled()).toBe(true);

  await act(async () => { await agent.finish(earlierId); });
  await waitFor(() => expect(actionDisabled()).toBe(false));
  fireEvent.click(action);

  await waitFor(() => expect(onSessionChange).toHaveBeenCalledExactlyOnceWith("s-2"));
  expect(screen.queryByText("Earlier answer")).toBeNull();
  fireEvent.change(screen.getByPlaceholderText("Message the agent…"), { target: { value: "New question" } });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
  await waitFor(() => expect(agent.prompts.at(-1)?.sessionId).toBe("s-2"));

  mounted.unmount();
  render(chat(earlierId));
  await screen.findByText("Earlier answer");
  expect(screen.queryByText("New question")).toBeNull();
});

test("keyboard agent selection focuses the visible drawer trigger", async () => {
  const roster: AgentRosterItem[] = [
    { agent_id: "agt-1", agent_name: "Scout", status: "running", model_handle: "", runs_in_process: true, session_id: null },
    { agent_id: "agt-2", agent_name: "Archivist", status: "running", model_handle: "", runs_in_process: true, session_id: null },
  ];
  const { Provider } = native(2, { agents: roster, preferredAgentId: "agt-1" });
  render(<Provider><AgentChatterPane view={props.view} /></Provider>);
  const original = await screen.findByRole("combobox", { name: "Switch agent" });
  original.focus();
  fireEvent.keyDown(original, { key: "ArrowDown" });
  const scout = await screen.findByRole("option", { name: /Scout/ });
  const archivist = screen.getByRole("option", { name: /Archivist/ });
  await waitFor(() => expect(document.activeElement).toBe(scout));
  fireEvent.keyDown(scout, { key: "ArrowDown" });
  await waitFor(() => expect(document.activeElement).toBe(archivist));
  fireEvent.keyDown(archivist, { key: "Enter" });

  await waitFor(() => {
    const selected = screen.getByRole("combobox", { name: "Switch agent" });
    expect(selected.textContent).toContain("Archivist");
    expect(document.activeElement).toBe(selected);
    expect(original.closest("[hidden]")).not.toBeNull();
  });
});

test("renders tool sources and safe Markdown navigation in live and restored chat", async () => {
  const resource = testDataResource("notes.Note", {
    query: testResourceQuery({ fields: { topic: testQueryField("topic") } }),
  });
  const { Provider, agent } = native(2, { resources: [resource] });
  const runtime = {
    routeHref: createRouteHref([
      { name: "notes.list", path: "/notes" },
      { name: "notes.inbox", path: "/notes/inbox" },
      { name: "notes.record", path: "/notes/$id" },
      { name: "notes.redirect", path: "/notes/redirect" },
      { name: "profile", path: "/profile" },
    ]),
    routesByResource: {
      "notes.Note": {
        collection: "notes.list",
        queryCollections: ["notes.list", "notes.inbox"],
        record: { name: "notes.record", param: "id" },
      },
    },
  };
  const chat = () => <Provider><AppRuntimeProvider runtime={runtime}>
    <AgentChat agentId="agt-1" view={props.view} />
  </AppRuntimeProvider></Provider>;
  const first = render(chat());
  const input = await screen.findByPlaceholderText("Message the agent…");
  fireEvent.change(input, { target: { value: "Find the review notes" } });
  const send = screen.getByRole<HTMLButtonElement>("button", { name: "Send" });
  await waitFor(() => expect(send.disabled).toBe(false));
  fireEvent.click(send);
  await waitFor(() => expect(agent.sessions.get("s-1")?.state).toBe("running"));

  const filter = { topic: { exact: "Summer review" } };
  await act(async () => {
    await agent.update("s-1", {
      sessionUpdate: "tool_call_update",
      toolCallId: "note-search",
      title: "Find notes",
      status: "completed",
      rawOutput: {
        references: [
          { model: "notes.Note", id: "nte_1", label: "Summer review note", pointer: "summary", href: "/wrong" },
          { model: "notes.Note", id: "..", label: "Malformed identity" },
          { model: "notes.Note", id: "new", label: "Create form sentinel" },
          { model: "notes.Note", id: "\uD800", label: "Malformed Unicode identity" },
        ],
        queries: [
          { resource: "notes.Note", label: "All matching notes", filter },
          { resource: "notes.Note", route: "notes.inbox", label: "Matching inbox notes", filter, href: "/wrong" },
          { resource: "notes.Note", route: "profile", label: "Unrelated route", filter },
          { resource: "notes.Note", route: "unknown", label: "Unknown route", filter },
          { resource: "notes.Note", route: "notes.record", label: "Record route", filter },
          { resource: "notes.Note", route: "notes.redirect", label: "Redirect without filter support", filter },
          { resource: "notes.Missing", route: "notes.inbox", label: "Unknown resource", filter },
          { resource: "notes.Note", label: "Empty filter", filter: {} },
          { resource: "notes.Note", label: "Empty Boolean filter", filter: { AND: [] } },
          { resource: "notes.Note", label: "Empty alternative", filter: { OR: [filter, {}] } },
          { resource: "notes.Note", label: "Partly invalid filter", filter: { ...filter, forbidden: { exact: "x" } } },
        ],
      },
    });
    await agent.update("s-1", {
      sessionUpdate: "tool_call_update",
      toolCallId: "failed-search",
      title: "Unavailable notes",
      status: "failed",
      rawOutput: { references: [{ model: "notes.Note", id: "nte_2", label: "Failed result" }] },
    });
    await agent.chunk("s-1",
      "[**Placeholder source**](#) [Empty destination]() " +
      "[Unsafe destination](javascript:void%280%29) [External document](https://example.test/notes)");
    await agent.finish("s-1");
  });

  async function expectSources(): Promise<void> {
    const placeholder = await screen.findByText("Placeholder source");
    expect(placeholder.parentElement?.textContent).toBe("Placeholder source");
    expect(placeholder.closest("a, button")).toBeNull();
    expect(screen.getByText("Empty destination").closest("a, button")).toBeNull();
    expect(screen.getByText("Unsafe destination [blocked]").closest("a, button")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "External document" }));
    await screen.findByText("Open external link?");
    expect(screen.getByText("https://example.test/notes")).toBeTruthy();
    fireEvent.keyDown(document, { key: "Escape" });
    await waitFor(() => expect(screen.queryByText("Open external link?")).toBeNull());

    const reference = await screen.findByRole("link", { name: "Summer review note" });
    expect(reference.getAttribute("href")).toBe("/notes/nte_1");
    expect(reference.closest("details")).toBeNull();
    const matches = [
      { label: "All matching notes", path: "/notes" },
      { label: "Matching inbox notes", path: "/notes/inbox" },
    ];
    for (const { label, path } of matches) {
      const link = screen.getByRole<HTMLAnchorElement>("link", { name: label });
      const url = new URL(link.href);
      expect(url.pathname).toBe(path);
      expect(JSON.parse(url.searchParams.get("filter")!)).toEqual({ AND: [filter] });
      expect(link.closest("details")).toBeNull();
    }
    expect(screen.getAllByRole("link")).toHaveLength(3);
  }

  await expectSources();
  first.unmount();
  render(chat());
  await expectSources();
  expect(agent.created).toHaveLength(1);
});
