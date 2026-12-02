// @vitest-environment happy-dom

import { fireEvent, render, screen, within } from "@testing-library/react";
import * as React from "react";
import { beforeEach, describe, expect, test, vi } from "vitest";
import { createRouteHref } from "@angee/ui/runtime";

import { AgentRoster, ResolveSessionForView, type AgentRosterItem } from "../documents";
import type { AgentChatProps } from "./AgentChat";
import agents from "../index";

const sdkMocks = vi.hoisted(() => ({
  calls: [] as Array<{
    operation: string;
    options: unknown;
    variables: unknown;
  }>,
  rosterData: { chat_agents: [] as unknown[] },
  rosterFetching: false,
  sessionData: undefined as unknown,
  sessionFetching: false,
  useAuthoredQuery: vi.fn(),
  routeHref: vi.fn(),
}));

vi.mock("@tanstack/react-router", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@tanstack/react-router")>();
  const ReactModule = await import("react");
  return {
    ...actual,
    Link: ReactModule.forwardRef<
      HTMLAnchorElement,
      { to?: unknown; children?: React.ReactNode }
    >(function Link({ to, children, ...rest }, ref) {
      return ReactModule.createElement(
        "a",
        { ref, href: typeof to === "string" ? to : String(to ?? ""), ...rest },
        children,
      );
    }),
  };
});

vi.mock("@angee/ui", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@angee/ui")>();
  return {
    ...actual,
    useRouteHref: () => sdkMocks.routeHref,
  };
});

vi.mock("@angee/refine", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@angee/refine")>()),
  useAuthoredQuery: sdkMocks.useAuthoredQuery,
}));

vi.mock("./AgentChat", () => ({
  AgentChat: ({ agentId, agents, modelHandle, onSelectAgent, view }: AgentChatProps) => (
    <section
      aria-label={agentId}
      data-model-handle={modelHandle}
      data-view={JSON.stringify(view)}
    >
      <input aria-label="Draft" />
      {agents?.map((agent) => <button key={agent.agent_id} onClick={() => onSelectAgent?.(agent.agent_id)}>{agent.agent_name}</button>)}
    </section>
  ),
}));

import { AgentChatterPane } from "./AgentChatterPane";

function agent(id: string, name: string, overrides: Partial<AgentRosterItem> = {}): AgentRosterItem {
  return {
    agent_id: id,
    agent_name: name,
    owner_name: null,
    status: "running",
    model_handle: "test-model",
    ...overrides,
  };
}

beforeEach(() => {
  sdkMocks.calls = [];
  sdkMocks.rosterData = { chat_agents: [] };
  sdkMocks.rosterFetching = false;
  sdkMocks.sessionData = undefined;
  sdkMocks.sessionFetching = false;
  sdkMocks.useAuthoredQuery.mockReset();
  sdkMocks.routeHref.mockReset();
  const routeHref = createRouteHref(agents.routes ?? []);
  sdkMocks.routeHref.mockImplementation(routeHref);
  Object.assign(sdkMocks.routeHref, { maybe: routeHref.maybe });
  sdkMocks.useAuthoredQuery.mockImplementation(
    (document: unknown, variables: unknown, options: unknown) => {
      const operation = document === AgentRoster ? "AgentRoster" : document === ResolveSessionForView ? "ResolveSessionForView" : "";
      sdkMocks.calls.push({ operation, variables, options });
      if (operation === "AgentRoster") {
        return {
          data: sdkMocks.rosterData,
          isFetching: sdkMocks.rosterFetching,
          error: null,
          refetch: vi.fn(),
        };
      }
      if (operation === "ResolveSessionForView") {
        return {
          data: sdkMocks.sessionData,
          isFetching: sdkMocks.sessionFetching,
          error: null,
          refetch: vi.fn(),
        };
      }
      throw new Error(`Unexpected authored query: ${operation}`);
    },
  );
});

describe("AgentChatterPane", () => {
  const record = { kind: "record", type: "notes/note", sqid: "nte_1" } as const;

  test("leaves setup when a callable agent arrives without a default", async () => {
    sdkMocks.sessionData = { resolve_session_for_view: null };
    const view = render(<AgentChatterPane view={record} />);

    expect(screen.getByText("No agent yet")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Browse agent templates" }).getAttribute("href")).toBe("/agents/templates");

    sdkMocks.rosterData = {
      chat_agents: [agent("agt_shared", "Shared Agent")],
    };
    view.rerender(<AgentChatterPane view={record} />);

    const chat = await screen.findByRole("region", { name: "agt_shared" });
    expect(chat.getAttribute("data-model-handle")).toBe("test-model");
    expect(chat.getAttribute("data-view")).toBe(JSON.stringify(record));
    expect(screen.queryByText("No agent yet")).toBeNull();

    sdkMocks.rosterFetching = true;
    view.rerender(<AgentChatterPane view={record} />);
    expect(screen.getByRole("region", { name: "agt_shared" })).toBe(chat);
  });

  test("honors a callable default and retains each opened agent's draft when switching", async () => {
    sdkMocks.rosterData = {
      chat_agents: [agent("agt_shared", "Shared Agent"), agent("agt_default", "Default Agent")],
    };
    sdkMocks.sessionData = { resolve_session_for_view: { agent_id: "agt_default" } };
    render(<AgentChatterPane view={record} />);

    const initial = await screen.findByRole("region", { name: "agt_default" });
    fireEvent.change(within(initial).getByRole("textbox", { name: "Draft" }), { target: { value: "Default draft" } });
    fireEvent.click(within(initial).getByRole("button", { name: "Shared Agent" }));

    const shared = await screen.findByRole("region", { name: "agt_shared" });
    expect(screen.queryByRole("region", { name: "agt_default" })).toBeNull();
    fireEvent.click(within(shared).getByRole("button", { name: "Default Agent" }));

    const restored = screen.getByRole("region", { name: "agt_default" });
    expect(restored).toBe(initial);
    expect(within(restored).getByRole<HTMLInputElement>("textbox", { name: "Draft" }).value).toBe("Default draft");
  });

  test("asks which same-named agent to open and keeps the selection when the roster changes", async () => {
    const first = agent("agt_first", "Accountant", { owner_name: "Jamie Rivera" });
    const second = agent("agt_second", "Accountant", { owner_name: "Robin Park" });
    sdkMocks.rosterData = { chat_agents: [first] };
    sdkMocks.rosterFetching = true;
    sdkMocks.sessionData = { resolve_session_for_view: null };
    const view = render(<AgentChatterPane view={record} />);

    expect(screen.queryByRole("region")).toBeNull();
    expect(screen.queryByRole("combobox")).toBeNull();
    sdkMocks.rosterData = { chat_agents: [first, second] };
    sdkMocks.rosterFetching = false;
    view.rerender(<AgentChatterPane view={record} />);
    expect(screen.queryByRole("region")).toBeNull();
    fireEvent.click(screen.getByRole("combobox", { name: "Choose an agent" }));
    expect(screen.getByRole("option", { name: /Accountant · Jamie Rivera/ })).toBeTruthy();
    const option = screen.getByRole("option", { name: /Accountant · Robin Park/ });
    fireEvent.pointerDown(option);
    fireEvent.pointerUp(option);
    fireEvent.click(option);
    const selected = await screen.findByRole("region", { name: "agt_second" });

    sdkMocks.rosterData = { chat_agents: [second, first] };
    sdkMocks.sessionData = { resolve_session_for_view: { agent_id: first.agent_id } };
    view.rerender(<AgentChatterPane view={record} />);
    expect(screen.getByRole("region", { name: "agt_second" })).toBe(selected);
    expect(screen.queryByRole("region", { name: "agt_first" })).toBeNull();
  });

  test("falls back to a callable agent after the preferred agent leaves the roster", async () => {
    sdkMocks.rosterData = { chat_agents: [agent("agt_shared", "Shared Agent"), agent("agt_default", "Default Agent")] };
    sdkMocks.sessionData = { resolve_session_for_view: { agent_id: "agt_default" } };
    const view = render(<AgentChatterPane view={record} />);
    expect(await screen.findByRole("region", { name: "agt_default" })).toBeTruthy();

    sdkMocks.rosterData = { chat_agents: [agent("agt_shared", "Shared Agent")] };
    view.rerender(<AgentChatterPane view={record} />);
    expect(await screen.findByRole("region", { name: "agt_shared" })).toBeTruthy();
    expect(screen.queryByLabelText("agt_default")).toBeNull();
  });

  test("uses a contributed chatter view directly", async () => {
    sdkMocks.rosterData = { chat_agents: [agent("agt_shared", "Shared Agent")] };
    sdkMocks.sessionData = { resolve_session_for_view: null };

    const view = {
      kind: "record",
      type: "storage/file",
      sqid: "fil_1",
      params: { id: "fil_1" },
    } as const;
    render(<AgentChatterPane view={view} />);

    const chat = await screen.findByRole("region", { name: "agt_shared" });
    expect(chat.getAttribute("data-view")).toBe(JSON.stringify(view));
    expect(sdkMocks.calls).toContainEqual(
      {
        operation: "ResolveSessionForView",
        variables: { view: { kind: "dashboard", type: "storage/file" } },
        options: expect.objectContaining({ models: ["agents.Agent", "agents.InferenceModel", "agents.InferenceProvider"] }),
      },
    );
  });
});
