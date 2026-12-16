// @vitest-environment happy-dom

import { ExportedMessageRepository, SimpleImageAttachmentAdapter } from "@assistant-ui/react";
import { AuthoredEnvelopeError } from "@angee/refine";
import { act, cleanup, render, renderHook, waitFor } from "@testing-library/react";
import { useLayoutEffect } from "react";
import { afterEach, describe, expect, test, vi } from "vitest";

import * as acp from "./acp-client";
import { FakeAcpAgent } from "./acp-test-agent";
import { createAcpTestProviders, type AcpProviderOptions } from "./acp-test-providers";
import { useAcpRuntime, type AcpRuntimeOptions } from "./useAcpRuntime";

const transport = vi.hoisted(() => ({ open: vi.fn() }));
vi.mock("./acp-transport", async (original) => ({
  ...await original<typeof import("./acp-transport")>(), openAcpTransport: transport.open,
}));

const fixtures: Array<{ close: () => void }> = [];
afterEach(() => { cleanup(); fixtures.splice(0).forEach((fixture) => fixture.close()); vi.restoreAllMocks(); vi.useRealTimers(); });
const view = { kind: "dashboard", type: "agents/agent" } as const;

async function mount(agent: FakeAcpAgent, sessionId?: string | null, protocolVersion: number = agent.version, options: Partial<AcpRuntimeOptions> = {}, providerOptions: AcpProviderOptions = {}) {
  const providers = createAcpTestProviders(agent, protocolVersion, providerOptions);
  fixtures.push(agent, { close: providers.clearClients });
  transport.open.mockImplementation(agent.open);
  const hook = renderHook(() => useAcpRuntime({ draftSurface: "dock", agentId: "agt-1", view, knownSessionId: sessionId, ...options }), { wrapper: providers.Provider });
  await waitFor(() => expect(hook.result.current.status).toBe(protocolVersion === 1 || protocolVersion === 2 ? "ready" : "error"), { timeout: 5000 });
  return hook;
}

function text(hook: Awaited<ReturnType<typeof mount>>): string {
  return hook.result.current.runtime.thread.getState().messages.flatMap((message) => message.content.map((part) => part.type === "text" ? part.text : "")).join("|");
}

async function send(hook: Pick<Awaited<ReturnType<typeof mount>>, "result">, agent: FakeAcpAgent, message = "Hello") {
  const before = agent.promptCalls;
  act(() => hook.result.current.runtime.thread.append(message));
  await waitFor(() => expect(agent.promptCalls).toBe(before + 1));
}

test("an authoritative fresh session does not implicitly replay listed history", async () => {
  const agent = new FakeAcpAgent(2);
  await agent.history("Earlier request", "Earlier reply");
  const hook = await mount(agent, null);
  expect(agent.listCalls).toBe(0);
  expect(agent.restored).toEqual([]);
  expect(hook.result.current.sessions.currentId).toBeNull();

  await send(hook, agent, "Current request");
  expect(agent.prompts[0]?.sessionId).toBe("s-2");
});

describe("ACP v2 runtime", () => {
  test("prompt acceptance keeps Stop active until streamed work becomes idle", async () => {
    const agent = new FakeAcpAgent(2);
    const hook = await mount(agent);
    await send(hook, agent);
    await waitFor(() => expect(hook.result.current.runtime.thread.getState().isRunning).toBe(true));
    expect(agent.initialized).toEqual([2]);
    await act(async () => { await agent.chunk("s-1", "First "); await agent.chunk("s-1", "reply"); });
    await waitFor(() => expect(text(hook)).toContain("First reply"));
    await act(async () => { await agent.finish("s-1"); });
    await waitFor(() => expect(hook.result.current.runtime.thread.getState().isRunning).toBe(false));
    await send(hook, agent, "Another message");
  });

  test.each([true, false])("reconciles the optimistic message by messageId (echo before response: %s)", async (echoBeforeResponse) => {
    const agent = new FakeAcpAgent(2); agent.echoBeforeResponse = echoBeforeResponse;
    const hook = await mount(agent);
    await send(hook, agent);
    await waitFor(() => {
      const users = hook.result.current.runtime.thread.getState().messages.filter((message) => message.role === "user");
      expect(users).toHaveLength(1);
      expect(users[0]?.id).toBe("m-1");
      expect(users[0]?.content).toEqual([{ type: "text", text: "Hello" }]);
    });
  });

  test("Stop waits for idle and settles the transcript as cancelled", async () => {
    const agent = new FakeAcpAgent(2);
    const hook = await mount(agent);
    await send(hook, agent);
    await act(async () => { await agent.chunk("s-1", "Partial"); });
    await waitFor(() => expect(hook.result.current.canCancel).toBe(true));
    act(() => hook.result.current.runtime.thread.cancelRun());
    await waitFor(() => expect(hook.result.current.runtime.thread.getState().isRunning).toBe(false));
    await waitFor(() => expect(hook.result.current.runtime.thread.getState().messages.at(-1)?.status).toEqual({ type: "incomplete", reason: "cancelled" }));
  });

  test.each(["mid-turn", "completed", "failed"] as const)("reconnect %s resumes the same session with replay from start", async (when) => {
    const agent = new FakeAcpAgent(2);
    const hook = await mount(agent);
    await send(hook, agent);
    await act(async () => { await agent.chunk("s-1", "Before"); });
    act(() => agent.opened[0]?.close());
    if (when !== "mid-turn") await act(async () => { await agent.finish("s-1", when === "failed" ? "_angee/failed" : "end_turn"); });
    if (when !== "mid-turn") act(() => hook.result.current.reconnect());
    await waitFor(() => expect(agent.restored).toHaveLength(1), { timeout: 3000 });
    await waitFor(() => expect(hook.result.current.status).toBe("ready"));
    expect(agent.sessions.size).toBe(1);
    expect(agent.restored[0]).toEqual({ method: "session/resume", sessionId: "s-1", cwd: "/workspace", replayFrom: { type: "start" } });
    expect(text(hook).match(/Before/g)).toHaveLength(1);
    if (when === "mid-turn") {
      expect(hook.result.current.runtime.thread.getState().isRunning).toBe(true);
      await act(async () => { await agent.chunk("s-1", " after"); await agent.finish("s-1"); });
      await waitFor(() => expect(text(hook)).toContain("Before after"));
    }
    await waitFor(() => expect(hook.result.current.runtime.thread.getState().isRunning).toBe(false));
    if (when === "failed") {
      expect(text(hook).match(/Stored readable error/g)).toHaveLength(1);
      expect(text(hook)).not.toContain("The agent could not complete this turn.");
    }
    await send(hook, agent, "Try again");
  });

  test("mounting another tab resumes the known session, follows live work, and can Stop", async () => {
    const agent = new FakeAcpAgent(2);
    const first = await mount(agent);
    await send(first, agent);
    await act(async () => { await agent.chunk("s-1", "Shared"); });
    const second = await mount(agent, "s-1");
    expect(second.result.current.runtime.thread.getState().isRunning).toBe(true);
    expect(text(second)).toContain("Shared");
    await waitFor(() => expect(second.result.current.canCancel).toBe(true));
    act(() => second.result.current.runtime.thread.cancelRun());
    await waitFor(() => expect(first.result.current.runtime.thread.getState().isRunning).toBe(false));
    await waitFor(() => expect(second.result.current.runtime.thread.getState().isRunning).toBe(false));
    expect(text(first)).toBe(text(second));
  });

  test("an unanswered permission closes when another surface returns the session to running", async () => {
    const agent = new FakeAcpAgent(2);
    const hook = await mount(agent);
    await send(hook, agent);
    void agent.ask("s-1");
    await waitFor(() => expect(hook.result.current.permissions).toHaveLength(1));
    expect(hook.result.current.runtime.thread.getState().isRunning).toBe(true);
    await act(async () => { await agent.state("s-1", "running"); });
    await waitFor(() => expect(hook.result.current.permissions).toHaveLength(0));
    await waitFor(() => expect(agent.permissions).toEqual([{ outcome: { outcome: "cancelled" } }]));
  });

  test("rejects an unsupported endpoint protocol with translated copy", async () => {
    const agent = new FakeAcpAgent(2);
    const hook = await mount(agent, undefined, 7);
    expect(hook.result.current.error).toBe("This agent uses an unsupported chat protocol.");
    expect(agent.initialized).toHaveLength(0);
  });
});

describe("ACP v1 runtime", () => {
  test("Stop cancels its prompt-bound turn", async () => {
    const agent = new FakeAcpAgent(1);
    const hook = await mount(agent);
    await send(hook, agent);
    await act(async () => { await agent.chunk("s-1", "Partial"); });
    act(() => hook.result.current.runtime.thread.cancelRun());
    await waitFor(() => expect(hook.result.current.runtime.thread.getState().isRunning).toBe(false));
    await waitFor(() => expect(hook.result.current.runtime.thread.getState().messages.at(-1)?.status).toEqual({ type: "incomplete", reason: "cancelled" }));
  });

  test("keeps the prompt-bound lifecycle and streams the existing transcript", async () => {
    const agent = new FakeAcpAgent(1);
    const hook = await mount(agent);
    await send(hook, agent);
    await act(async () => { await agent.chunk("s-1", "Container reply"); });
    await waitFor(() => expect(text(hook)).toContain("Container reply"));
    expect(hook.result.current.runtime.thread.getState().isRunning).toBe(true);
    await act(async () => { await agent.finish("s-1"); });
    await waitFor(() => expect(hook.result.current.runtime.thread.getState().isRunning).toBe(false));
    expect(agent.initialized).toEqual([1]);
  });

  test.each(["load", "resume"] as const)("reconnect uses advertised session/%s on the same session", async (method) => {
    const agent = new FakeAcpAgent(1, { list: true, load: method === "load", resume: method === "resume" });
    const hook = await mount(agent);
    await send(hook, agent);
    await act(async () => { await agent.chunk("s-1", "Retained"); await agent.finish("s-1"); });
    act(() => hook.result.current.reconnect());
    await waitFor(() => expect(hook.result.current.status).toBe("ready"));
    expect(agent.sessions.size).toBe(1);
    expect(agent.restored[0]).toMatchObject({ method: `session/${method}`, sessionId: "s-1" });
    await waitFor(() => expect(text(hook)).toContain("Retained"));
  });
});


test.each([1, 2] as const)("v%s mounts without creating and creates lazily on first send", async (version) => {
  const agent = new FakeAcpAgent(version);
  const first = await mount(agent);
  expect(agent.sessions.size).toBe(0);
  first.unmount();
  const second = await mount(agent);
  expect(agent.sessions.size).toBe(0);
  await send(second, agent);
  expect(agent.sessions.size).toBe(1);
});

test.each([
  { version: 1, attached: true }, { version: 1, attached: false },
  { version: 2, attached: true }, { version: 2, attached: false },
] as const)("v$version sends view context at the protocol's owning boundary (attached: $attached)", async ({ version, attached }) => {
  const agent = new FakeAcpAgent(version);
  const renderPrompt = vi.fn(async () => "<system_context>Private view</system_context>");
  const currentView = { kind: "record", type: "agents/agent", sqid: "record-1", params: { focus: "details" } } as const;
  const hook = await mount(agent, undefined, version, { view: { ...currentView, displayLabel: "Not part of the envelope" } }, { renderPrompt });
  if (!attached) act(() => hook.result.current.clearRecord());
  await send(hook, agent, "User text");
  await waitFor(() => expect(agent.prompts).toHaveLength(1));
  if (version === 2) {
    expect(agent.created[0]?._meta).toEqual({ angee: { context: currentView } });
    expect(agent.prompts[0]?._meta).toStrictEqual({ angee: { idempotencyKey: expect.any(String), ...(attached ? { context: currentView } : {}) } });
    expect(agent.prompts[0]?.prompt).toEqual([{ type: "text", text: "User text" }]);
    expect(renderPrompt).not.toHaveBeenCalled();
    expect(text(hook)).not.toContain("system_context");
  } else {
    expect(agent.created[0]?._meta).toBeUndefined();
    expect(agent.prompts[0]?._meta).toBeUndefined();
    expect(agent.prompts[0]?.prompt).toEqual([
      ...(attached ? [{ type: "text", text: "<system_context>Private view</system_context>" }] : []),
      { type: "text", text: "User text" },
    ]);
    expect(renderPrompt).toHaveBeenCalledTimes(attached ? 1 : 0);
    await act(async () => { await agent.finish("s-1"); });
  }
});

test.each([1, 2] as const)("v%s auto-attaches changed normalized views, consumes sends, and allows manual toggles", async (version) => {
  const agent = new FakeAcpAgent(version);
  const renderPrompt = vi.fn(async () => "Rendered view");
  const providers = createAcpTestProviders(agent, version, { renderPrompt });
  fixtures.push(agent, { close: providers.clearClients });
  transport.open.mockImplementation(agent.open);
  const initialProps: Pick<AcpRuntimeOptions, "view"> = { view: { ...view, params: { a: 1, b: 2 } } };
  const hook = renderHook(({ view }: Pick<AcpRuntimeOptions, "view">) => useAcpRuntime({ draftSurface: "dock", agentId: "agt-1", view }), {
    wrapper: providers.Provider, initialProps,
  });
  await waitFor(() => expect(hook.result.current.status).toBe("ready"));
  const sendAndFinish = async (message: string, attached: boolean) => {
    await send(hook, agent, message);
    await waitFor(() => expect(hook.result.current.recordAttached).toBe(false));
    const prompt = agent.prompts.at(-1);
    if (version === 2) {
      expect(prompt?._meta).toStrictEqual({ angee: { idempotencyKey: expect.any(String), ...(attached ? { context: initialProps.view } : {}) } });
      expect(prompt?.prompt).toEqual([{ type: "text", text: message }]);
    } else {
      expect(prompt?._meta).toBeUndefined();
      expect(prompt?.prompt).toEqual([
        ...(attached ? [{ type: "text", text: "Rendered view" }] : []), { type: "text", text: message },
      ]);
    }
    await act(async () => { await agent.finish("s-1"); });
    await waitFor(() => expect(hook.result.current.runtime.thread.getState().isRunning).toBe(false));
  };
  expect(hook.result.current.recordAttached).toBe(true);
  await sendAndFinish("First", true);
  // Extra presentation fields and object key order are not a view change.
  hook.rerender({ view: { ...view, displayLabel: "New label", params: { b: 2, a: 1 } } });
  expect(hook.result.current.recordAttached).toBe(false);
  await sendAndFinish("Same view", false);
  act(() => hook.result.current.attachRecord());
  expect(hook.result.current.recordAttached).toBe(true);
  await sendAndFinish("Explicit reattach", true);
  initialProps.view = { kind: "record", type: "agents/agent", sqid: "record-2" };
  hook.rerender(initialProps);
  expect(hook.result.current.recordAttached).toBe(true);
  act(() => hook.result.current.clearRecord());
  expect(hook.result.current.recordAttached).toBe(false);
  await sendAndFinish("Removed changed view", false);
  act(() => hook.result.current.attachRecord());
  await sendAndFinish("Changed view attached", true);
  // Only the most recent context counts, so returning to the old view attaches.
  hook.rerender({ view });
  expect(hook.result.current.recordAttached).toBe(true);
  act(() => hook.result.current.clearRecord());
  hook.rerender(initialProps);
  expect(hook.result.current.recordAttached).toBe(false);
  hook.rerender({ view });
  expect(hook.result.current.recordAttached).toBe(true);
  expect(renderPrompt).toHaveBeenCalledTimes(version === 1 ? 3 : 0);
});

test("v2 queued prompts consume the badge before the native queue advances", async () => {
  const agent = new FakeAcpAgent(2);
  const hook = await mount(agent);
  act(() => {
    hook.result.current.runtime.thread.append("First");
    hook.result.current.runtime.thread.append("Queued same view");
    hook.result.current.runtime.thread.append("Still same view");
  });
  await waitFor(() => expect(agent.prompts).toHaveLength(3));
  expect(agent.prompts.map((prompt) => prompt._meta)).toEqual([
    { angee: { context: view, idempotencyKey: expect.any(String) } },
    { angee: { idempotencyKey: expect.any(String) } },
    { angee: { idempotencyKey: expect.any(String) } },
  ]);
  expect(hook.result.current.recordAttached).toBe(false);
});

test.each([1, 2] as const)("v%s failed delivery preserves manual reattachment of an already sent view", async (version) => {
  const agent = new FakeAcpAgent(version);
  const hook = await mount(agent, undefined, version, {}, { renderPrompt: async () => "Rendered view" });
  await send(hook, agent);
  await act(async () => { await agent.finish("s-1"); });
  await waitFor(() => expect(hook.result.current.recordAttached).toBe(false));
  act(() => hook.result.current.attachRecord());
  agent.failPrompt = true;
  await send(hook, agent, "Retry with context");
  await waitFor(() => expect(hook.result.current.error).toBe("The agent did not respond."));
  expect(hook.result.current.recordAttached).toBe(true);
  expect(hook.result.current.runtime.thread.composer.getState().text).toBe("Retry with context");
});

test.each(["empty render", "slash command"] as const)("v1 consumes an attached badge even with %s, without claiming context was sent", async (carrier) => {
  const agent = new FakeAcpAgent(1);
  const hook = await mount(agent, undefined, 1, {}, { renderPrompt: async () => carrier === "empty render" ? "" : "Rendered view" });
  const message = carrier === "slash command" ? "/help" : "Hello";
  await send(hook, agent, message);
  expect(agent.prompts[0]?.prompt).toEqual([{ type: "text", text: message }]);
  expect(hook.result.current.recordAttached).toBe(false);
  await act(async () => { await agent.finish("s-1"); });
  await send(hook, agent, "Same view");
  expect(agent.prompts[1]?.prompt).toEqual([{ type: "text", text: "Same view" }]);
});

test("v2 queued prompts attach only changed or manually attached views without replacing session context", async () => {
  const agent = new FakeAcpAgent(2);
  const providers = createAcpTestProviders(agent);
  fixtures.push(agent, { close: providers.clearClients });
  transport.open.mockImplementation(agent.open);
  const initialProps: Pick<AcpRuntimeOptions, "view"> = { view };
  const hook = renderHook(({ view }: Pick<AcpRuntimeOptions, "view">) => useAcpRuntime({ draftSurface: "dock", agentId: "agt-1", view }), {
    wrapper: providers.Provider, initialProps,
  });
  await waitFor(() => expect(hook.result.current.status).toBe("ready"));
  await send(hook, agent, "First view");
  await waitFor(() => expect(hook.result.current.sessions.ready).toBe(true));
  expect(hook.result.current.recordAttached).toBe(false);
  await send(hook, agent, "Same view queued");
  await waitFor(() => expect(hook.result.current.sessions.ready).toBe(true));
  expect(agent.prompts[1]?._meta).toStrictEqual({ angee: { idempotencyKey: expect.any(String) } });
  const nextView = { kind: "record", type: "agents/agent", sqid: "record-2", params: { focus: "details" } } as const;
  hook.rerender({ view: nextView });
  await send(hook, agent, "Next view");
  expect(agent.created).toHaveLength(1);
  expect(agent.created[0]?._meta).toEqual({ angee: { context: view } });
  expect(agent.prompts[2]?._meta).toEqual({ angee: { context: nextView, idempotencyKey: expect.any(String) } });
  expect(agent.prompts[2]?.prompt).toEqual([{ type: "text", text: "Next view" }]);
  await waitFor(() => expect(hook.result.current.sessions.ready).toBe(true));
  act(() => hook.result.current.attachRecord());
  await send(hook, agent, "Explicit queued view");
  expect(agent.prompts[3]?._meta).toEqual({ angee: { context: nextView, idempotencyKey: expect.any(String) } });
  await waitFor(() => expect(hook.result.current.sessions.ready).toBe(true));
  hook.rerender({ view });
  act(() => hook.result.current.clearRecord());
  await send(hook, agent, "Removed queued view");
  expect(agent.prompts[4]?._meta).toStrictEqual({ angee: { idempotencyKey: expect.any(String) } });
});

test.each([1, 2] as const)("v%s reload treats replayed views as unsent and New session resets manual removal", async (version) => {
  const agent = new FakeAcpAgent(version);
  const providerOptions = { renderPrompt: async () => "Rendered view" };
  const first = await mount(agent, undefined, version, {}, providerOptions);
  await send(first, agent);
  await act(async () => { await agent.chunk("s-1", "Answer"); await agent.finish("s-1"); });
  await waitFor(() => expect(first.result.current.recordAttached).toBe(false));
  first.unmount();
  const second = await mount(agent, "s-1", version, {}, providerOptions);
  expect(text(second)).toContain("Answer");
  expect(second.result.current.recordAttached).toBe(true);
  act(() => second.result.current.clearRecord());
  await act(async () => { await second.result.current.sessions.create(); });
  await waitFor(() => expect(second.result.current.sessions.currentId).toBe("s-2"));
  expect(second.result.current.recordAttached).toBe(true);
});

test.each([true, false])("native v2 reconnect retains locally sent context through replay (echo before response: %s)", async (echoBeforeResponse) => {
  const agent = new FakeAcpAgent(2); agent.echoBeforeResponse = echoBeforeResponse;
  const hook = await mount(agent, undefined, 2, {}, { sessionBootstrap: { session_id: null } });
  await send(hook, agent);
  await waitFor(() => expect(hook.result.current.recordAttached).toBe(false));
  await act(async () => { await agent.finish("s-1"); });
  act(() => hook.result.current.reconnect());
  await waitFor(() => expect(agent.restored).toHaveLength(1));
  await waitFor(() => expect(hook.result.current.status).toBe("ready"));
  expect(hook.result.current.recordAttached).toBe(false);
  await waitFor(() => expect(hook.result.current.canPost).toBe(true));
  await send(hook, agent, "After reconnect");
  expect(agent.prompts[1]?._meta).toStrictEqual({ angee: { idempotencyKey: expect.any(String) } });
});

test("ACP session identity owns the native assistant-ui thread on creation and selection", async () => {
  const agent = new FakeAcpAgent(2);
  const hook = await mount(agent);
  await send(hook, agent);
  await waitFor(() => expect(hook.result.current.runtime.threads.getState().mainThreadId).toBe("draft-agt-1"));
  expect(hook.result.current.runtime.threads.mainItem.getState().remoteId).toBe("s-1");
  await waitFor(() => expect(hook.result.current.sessions.ready).toBe(true));
  await act(async () => { await hook.result.current.sessions.create(); });
  await waitFor(() => expect(hook.result.current.runtime.threads.getState().mainThreadId).toBe("s-2"));
  expect(hook.result.current.runtime.thread.getState().messages).toHaveLength(0);
  expect(hook.result.current.runtime.thread.getState().isRunning).toBe(false);
  act(() => { hook.result.current.sessions.select("s-1", "/workspace"); });
  await waitFor(() => expect(hook.result.current.status).toBe("ready"));
  expect(hook.result.current.runtime.threads.getState().mainThreadId).toBe("s-1");
  await waitFor(() => expect(text(hook)).toContain("Hello"));
});

test.each([1, 2] as const)("v%s general chat omits view context on the wire", async (version) => {
  const agent = new FakeAcpAgent(version);
  const renderPrompt = vi.fn(async () => "Unexpected context");
  const hook = await mount(agent, undefined, version, { view: undefined }, { renderPrompt });
  expect(hook.result.current.recordAttached).toBe(false);
  await send(hook, agent, "General question");
  expect(agent.created[0]?._meta).toBeUndefined();
  expect(agent.prompts[0]).toMatchObject({ prompt: [{ type: "text", text: "General question" }] });
  expect(agent.prompts[0]?._meta).toStrictEqual(version === 2 ? { angee: { idempotencyKey: expect.any(String) } } : undefined);
  expect(renderPrompt).not.toHaveBeenCalled();
});

test("native bootstrap prefers the latest open session over newer closed history on remount", async () => {
  const agent = new FakeAcpAgent(2);
  const open = await agent.history("Open conversation", "Continue here");
  const closed = await agent.history("Closed conversation", "Historical answer");
  const bootstrap = { session_id: open };
  const first = await mount(agent, undefined, 2, {}, { sessionBootstrap: bootstrap });
  expect(first.result.current.sessions.currentId).toBe(open);
  expect(text(first)).toContain("Continue here");
  expect(agent.listCalls).toBe(0);
  bootstrap.session_id = closed;
  act(() => first.result.current.reconnect());
  await waitFor(() => expect(agent.restored.map(({ sessionId }) => sessionId)).toEqual([open, open]));
  first.unmount();
  bootstrap.session_id = open;
  const second = await mount(agent, undefined, 2, {}, { sessionBootstrap: bootstrap });
  expect(second.result.current.sessions.currentId).toBe(open);
  expect(agent.listCalls).toBe(0);
  second.unmount();
  const explicit = await mount(agent, closed, 2, {}, { sessionBootstrap: bootstrap });
  expect(explicit.result.current.sessions.currentId).toBe(closed);
  expect(text(explicit)).toContain("Historical answer");
});

test("an access change refreshes the saved record and releases private permission prompts while retaining the readable transcript", async () => {
  const agent = new FakeAcpAgent(2);
  const sessionId = await agent.history("Shared question", "Shared answer");
  let permissions = ["manage", "comment"];
  const hook = await mount(agent, sessionId, 2, {}, {
    sessionBootstrap: { session_id: sessionId },
    sessionAccess: () => ({ status: "IDLE", permissions }),
  });
  await waitFor(() => expect(hook.result.current.canInspect).toBe(true));
  const request = agent.ask(sessionId);
  await waitFor(() => expect(hook.result.current.permissions).toHaveLength(1));

  const restores = agent.restored.length;
  permissions = ["manage"];
  await act(async () => {
    await [...agent.peers][0]?.sendV2?.({ sessionId, update: { sessionUpdate: "session_info_update" } });
  });
  await waitFor(() => expect(hook.result.current.canPost).toBe(false));
  expect(hook.result.current.canInspect).toBe(true);
  expect(hook.result.current.permissions).toHaveLength(1);
  expect(text(hook)).toContain("Shared answer");
  expect(agent.restored).toHaveLength(restores);

  permissions = ["comment"];
  await act(async () => { await agent.notifyAccess(sessionId, "changed"); await request; });
  await waitFor(() => expect(hook.result.current.canPost).toBe(true));
  expect(hook.result.current.contextScope).toBeUndefined();
  expect(hook.result.current.canInspect).toBe(false);
  expect(hook.result.current.permissions).toHaveLength(0);
  expect(hook.result.current.sessions.currentId).toBe(sessionId);
  expect(text(hook)).toContain("Shared answer");
});

test.each([
  [1, "notice"], [2, "notice"], [1, "disconnect"], [2, "disconnect"],
] as const)("ACP v%s unloads inspection history before replay after %s", async (version, reason) => {
  const agent = new FakeAcpAgent(version);
  const sessionId = await agent.history("Shared question", "Shared answer");
  const history = agent.sessions.get(sessionId)!;
  const tool = { toolCallId: "t1", title: "Inspect ledger", status: "completed" as const };
  const input = { rawInput: { id: "private-input" }, rawOutput: "Private result" };
  const thought = { type: "text" as const, text: "Private reasoning" };
  history.v1History.splice(1, 0,
    { sessionId, update: { sessionUpdate: "agent_thought_chunk", content: thought } },
    { sessionId, update: { sessionUpdate: "tool_call", ...tool, ...input } },
  );
  history.v2History.splice(2, 0,
    { sessionId, update: { sessionUpdate: "agent_thought_chunk", messageId: "r1", content: thought } },
    { sessionId, update: { sessionUpdate: "tool_call_update", ...tool, ...input } },
  );

  let inspecting = true;
  let releaseReplay!: () => void;
  const replay = new Promise<void>((resolve) => { releaseReplay = resolve; });
  const hook = await mount(agent, sessionId, version, {}, {
    sessionBootstrap: { session_id: sessionId },
    sessionAccess: () => ({ status: "IDLE", permissions: inspecting ? ["manage", "comment"] : ["comment"] }),
    mint: async () => { if (!inspecting) await replay; },
  });
  await waitFor(() => expect(hook.result.current.canInspect).toBe(true));
  const thread = hook.result.current.runtime.thread;
  expect(JSON.stringify(thread.export())).toContain("Private reasoning");
  expect(JSON.stringify(thread.export())).toContain("private-input");
  expect(JSON.stringify(thread.export())).toContain("Private result");

  const inspected = thread.export();
  const hiddenBranch = ExportedMessageRepository.fromBranchableArray([{
    parentId: inspected.messages[0]?.message.id ?? null,
    message: { id: "hidden-inspection", role: "assistant", content: "Private hidden branch" },
  }]);
  act(() => thread.import({ ...inspected, messages: [...inspected.messages, ...hiddenBranch.messages] }));
  expect(JSON.stringify(thread.export())).toContain("Private hidden branch");

  const oldPeer = [...agent.peers][0]!;
  if (reason === "disconnect") {
    await act(async () => oldPeer.disconnect(1006));
    expect(hook.result.current.status).toBe("closed");
    expect(thread.getState().messages).toEqual([]);
    expect(thread.export().messages).toEqual([]);
  }

  inspecting = false;
  history.v1History.splice(1, 2, { sessionId, update: { sessionUpdate: "tool_call", ...tool, title: "Tool" } });
  history.v2History.splice(2, 2, { sessionId, update: { sessionUpdate: "tool_call_update", ...tool, title: "Tool" } });
  await act(async () => {
    const content = { type: "text" as const, text: "Stale inspected frame" };
    await Promise.allSettled([
      reason === "notice" ? agent.notifyAccess(sessionId, "changed") : undefined,
      oldPeer.sendV1?.({ sessionId, update: { sessionUpdate: "agent_thought_chunk", content } }),
      oldPeer.sendV2?.({ sessionId, update: { sessionUpdate: "agent_thought_chunk", messageId: "late", content } }),
    ]);
  });
  expect(hook.result.current.status).toBe(reason === "notice" ? "connecting" : "closed");
  expect(thread.getState().messages).toEqual([]);
  expect(thread.export().messages).toEqual([]);

  if (reason === "disconnect") act(() => hook.result.current.reconnect());
  await waitFor(() => expect(hook.result.current.status).toBe("connecting"));
  expect(thread.getState().messages).toEqual([]);
  expect(thread.export().messages).toEqual([]);
  releaseReplay();
  await waitFor(() => expect(hook.result.current.canPost).toBe(true));
  expect(hook.result.current.sessions.currentId).toBe(sessionId);
  expect(hook.result.current.canInspect).toBe(false);
  expect(text(hook)).toContain("Shared answer");
  const privateActivity = /Inspect ledger|Private|private-input|Stale inspected frame|reasoning/;
  expect(JSON.stringify(thread.getState().messages)).not.toMatch(privateActivity);
  const replayed = JSON.stringify(thread.export());
  expect(replayed).toContain('"toolName":"Tool"');
  expect(replayed).not.toMatch(privateActivity);
  expect(agent.promptCalls).toBe(0);
});

test("an authoritative endpoint refusal purges the selected session on reconnect", async () => {
  const agent = new FakeAcpAgent(2);
  const sessionId = await agent.history("Shared question", "Shared answer");
  let allowed = true;
  const hook = await mount(agent, sessionId, 2, {}, {
    sessionBootstrap: { session_id: sessionId },
    mint: async () => { if (!allowed) throw new AuthoredEnvelopeError("Access was revoked.", "PERMISSION_DENIED"); },
  });
  expect(text(hook)).toContain("Shared answer");
  allowed = false;
  act(() => hook.result.current.reconnect());
  await waitFor(() => expect(hook.result.current.status).toBe("error"));
  expect(hook.result.current.sessions.currentId).toBeNull();
  expect(hook.result.current.sessions.unavailableId).toBe(sessionId);
  expect(text(hook)).toBe("");
});

test("revocation of the previous attachment remints the socket and preserves a local draft", async () => {
  const agent = new FakeAcpAgent(2);
  const previous = await agent.history("Earlier question", "Earlier answer");
  const mint = vi.fn(async () => undefined);
  const hook = await mount(agent, previous, 2, {}, { sessionBootstrap: { session_id: previous }, mint });
  act(() => { expect(hook.result.current.sessions.select(null)).toBe(true); });
  await waitFor(() => expect(hook.result.current.sessions.currentId).toBeNull());
  act(() => hook.result.current.runtime.thread.composer.setText("Keep this draft."));
  expect(agent.opened).toHaveLength(1);

  await act(async () => {
    agent.sessions.delete(previous);
    await agent.notifyAccess(previous, "revoked");
    agent.disconnect(4403, previous);
  });
  await waitFor(() => expect(agent.opened).toHaveLength(2));
  await waitFor(() => expect(hook.result.current.sessions.ready).toBe(true));
  expect(mint).toHaveBeenCalledTimes(2);
  expect(hook.result.current.sessions.currentId).toBeNull();
  expect(hook.result.current.sessions.unavailableId).toBeUndefined();
  expect(hook.result.current.sessions.canCreate).toBe(true);
  const composer = hook.result.current.runtime.thread.composer;
  expect(composer.getState().text).toBe("Keep this draft.");
  act(() => composer.send());
  await waitFor(() => expect(agent.prompts[0]?.prompt).toEqual([{ type: "text", text: "Keep this draft." }]));
});

test("the old attachment's authorization close preserves a concurrently selected session", async () => {
  const agent = new FakeAcpAgent(2);
  const previous = await agent.history("Earlier question", "Earlier answer");
  const selected = await agent.history("Current question", "Current answer");
  const mint = vi.fn(async () => undefined);
  const hook = await mount(agent, previous, 2, {}, { sessionBootstrap: { session_id: previous }, mint });
  await act(async () => {
    expect(hook.result.current.sessions.select(selected)).toBe(true);
    agent.sessions.delete(previous);
    await agent.notifyAccess(previous, "revoked");
    expect(agent.opened).toHaveLength(1);
    agent.disconnect(4403, previous);
  });
  await waitFor(() => expect(text(hook)).toContain("Current answer"));
  expect(mint).toHaveBeenCalledTimes(2);
  expect(agent.opened).toHaveLength(2);
  expect(hook.result.current.sessions.currentId).toBe(selected);
  expect(hook.result.current.sessions.unavailableId).toBeUndefined();
  expect(text(hook)).not.toContain("Earlier answer");
});

test("an empty native bootstrap leaves history unbound and is consumed once", async () => {
  const agent = new FakeAcpAgent(2);
  const closed = await agent.history("Closed conversation", "Historical answer");
  const bootstrap = { session_id: null as string | null };
  const hook = await mount(agent, undefined, 2, {}, { sessionBootstrap: bootstrap });
  expect(hook.result.current.sessions.currentId).toBeNull();
  expect(agent.listCalls).toBe(0);
  bootstrap.session_id = closed;
  act(() => hook.result.current.reconnect());
  await waitFor(() => expect(agent.opened).toHaveLength(2));
  await waitFor(() => expect(hook.result.current.status).toBe("ready"));
  expect(hook.result.current.sessions.currentId).toBeNull();
  expect(agent.restored).toHaveLength(0);
});

test("New serializes repeated creation, Send and Select through model setup", async () => {
  const agent = new FakeAcpAgent(2);
  const old = await agent.history("Old conversation", "Old answer");
  let resolveModel!: () => void;
  const configuring = new Promise<void>((resolve) => { resolveModel = resolve; });
  agent.beforeModelChange = vi.fn(() => configuring);
  const created = vi.fn();
  const hook = await mount(agent, old, 2, { onSessionCreated: created }, { modelHandle: "alternate" });
  act(() => {
    void hook.result.current.sessions.create();
    void hook.result.current.sessions.create();
    expect(hook.result.current.sessions.select("different", "/workspace")).toBe(false);
    hook.result.current.runtime.thread.append("Overlapping send");
  });
  await waitFor(() => expect(agent.beforeModelChange).toHaveBeenCalledOnce());
  expect(hook.result.current.sessions.ready).toBe(false);
  expect(hook.result.current.sessions.currentId).toBe(old);
  expect(text(hook)).toContain("Old answer");
  expect(agent.created).toHaveLength(1);
  expect(agent.promptCalls).toBe(0);
  expect(created).not.toHaveBeenCalled();
  await act(async () => { resolveModel(); await configuring; });
  await waitFor(() => expect(hook.result.current.sessions.currentId).toBe("s-2"));
  expect(created).toHaveBeenCalledExactlyOnceWith("s-2", "new", old);
  expect(hook.result.current.runtime.thread.getState().messages).toHaveLength(0);
});

test("model setup from a disconnected New cannot bind over the replacement connection", async () => {
  const agent = new FakeAcpAgent(2);
  const old = await agent.history("Old conversation", "Old answer");
  let resolveModel!: () => void;
  const configuring = new Promise<void>((resolve) => { resolveModel = resolve; });
  agent.beforeModelChange = vi.fn(() => configuring);
  const created = vi.fn();
  const hook = await mount(agent, old, 2, { onSessionCreated: created }, { modelHandle: "alternate" });
  act(() => { void hook.result.current.sessions.create(); });
  await waitFor(() => expect(agent.beforeModelChange).toHaveBeenCalledOnce());
  act(() => agent.opened[0]?.close());
  await waitFor(() => expect(hook.result.current.status).toBe("closed"));
  act(() => hook.result.current.reconnect());
  await waitFor(() => expect(hook.result.current.status).toBe("ready"));
  await act(async () => { resolveModel(); await configuring; });
  expect(created).not.toHaveBeenCalled();
  expect(hook.result.current.sessions.currentId).toBe(old);
  expect(text(hook)).toContain("Old answer");
});

test.each([
  [1, "history"],
  [1, "new"],
  [2, "history"],
  [2, "new"],
] as const)("v%s discards a delayed attachment send after switching via %s", async (version, switcher) => {
  const agent = new FakeAcpAgent(version);
  agent.imageSupported = true;
  const before = await agent.history("Original", "Original answer");
  const other = await agent.history("Other", "Other answer");
  const hook = await mount(agent, before, version);
  let finishImage!: () => void;
  const converting = new Promise<void>((resolve) => { finishImage = resolve; });
  const convert = vi.spyOn(SimpleImageAttachmentAdapter.prototype, "send").mockImplementation(async (attachment) => {
    await converting;
    return { ...attachment, status: { type: "complete" }, content: [{ type: "image", image: "data:image/png;base64,eA==" }] };
  });
  const originalComposer = hook.result.current.runtime.thread.composer;
  await act(async () => {
    await originalComposer.addAttachment(new File(["x"], "example.png", { type: "image/png" }));
    originalComposer.setText("Original attachment");
  });
  act(() => originalComposer.send());
  await waitFor(() => expect(convert).toHaveBeenCalledOnce());
  act(() => {
    if (switcher === "new") void hook.result.current.sessions.create();
    else hook.result.current.sessions.select(other);
  });
  const selected = switcher === "new" ? "s-3" : other;
  await waitFor(() => {
    expect(hook.result.current.sessions.currentId).toBe(selected);
    expect(hook.result.current.sessions.ready).toBe(true);
  });
  act(() => hook.result.current.runtime.thread.composer.setText("Destination draft"));
  await act(async () => { finishImage(); await converting; });
  expect(agent.promptCalls).toBe(0);
  expect(text(hook)).not.toContain("Original attachment");
  expect(hook.result.current.runtime.thread.composer.getState().text).toBe("Destination draft");
  expect(hook.result.current.runtime.thread.composer.getState().attachments).toHaveLength(0);
  await send(hook, agent, "Fresh message");
  expect(agent.prompts[0]).toMatchObject({ sessionId: selected });
});

test("Chat tab reload mid-turn resumes newest and follows the same turn", async () => {
  const agent = new FakeAcpAgent(2);
  const first = await mount(agent);
  await send(first, agent);
  await act(async () => { await agent.chunk("s-1", "Before reload"); });
  first.unmount();
  const second = await mount(agent);
  expect(second.result.current.sessions.currentId).toBe("s-1");
  expect(agent.sessions.size).toBe(1);
  expect(text(second)).toContain("Before reload");
  expect(second.result.current.runtime.thread.getState().isRunning).toBe(true);
  await act(async () => { await agent.chunk("s-1", " after"); await agent.finish("s-1"); });
  await waitFor(() => expect(text(second)).toContain("Before reload after"));
  expect(second.result.current.runtime.thread.getState().isRunning).toBe(false);
});

test("chatter latest-session updates and rail toggles never reconnect the binding", async () => {
  const agent = new FakeAcpAgent(2);
  const options: Partial<AcpRuntimeOptions> = {};
  const hook = await mount(agent, undefined, 2, options);
  await send(hook, agent);
  await act(async () => { await agent.chunk("s-1", "Retained"); });
  options.knownSessionId = "s-1";
  hook.rerender();
  options.knownSessionId = "latest-other-tab";
  options.showSessions = true;
  hook.rerender();
  await waitFor(() => expect(hook.result.current.sessions.items).toHaveLength(1));
  expect(agent.opened).toHaveLength(1);
  expect(agent.restored).toHaveLength(0);
  expect(text(hook)).toContain("Retained");
});

test.each([true, false])("v2 keeps the running indicator after acceptance before foreground work starts (%s)", async (startWork) => {
  const agent = new FakeAcpAgent(2); agent.startWork = startWork;
  const hook = await mount(agent);
  act(() => hook.result.current.runtime.thread.append("Pending"));
  expect(hook.result.current.runtime.thread.getState().isRunning).toBe(true);
  await waitFor(() => expect(agent.promptCalls).toBe(1));
  await waitFor(() => expect(hook.result.current.runtime.thread.getState().messages.filter((message) => message.role === "user")).toHaveLength(1));
  expect(hook.result.current.runtime.thread.getState().isRunning).toBe(true);
  if (!startWork) {
    expect(agent.sessions.get("s-1")?.state).toBe("idle");
    await act(async () => { await agent.state("s-1", "running"); });
  }
  await act(async () => { await agent.chunk("s-1", "Accepted turn"); await agent.finish("s-1"); });
  await waitFor(() => expect(hook.result.current.runtime.thread.getState().isRunning).toBe(false));
});

test.each(["first-running", "second-running", "completed"] as const)("v2 brackets queued turns across tabs and replay (%s)", async (replayAt) => {
  const agent = new FakeAcpAgent(2);
  const first = await mount(agent);
  await send(first, agent, "First");
  await act(async () => { await agent.update("s-1", { sessionUpdate: "agent_message_chunk", messageId: "opaque-first", content: { type: "text", text: "First answer" } }); });
  const second = await mount(agent, "s-1");
  await send(second, agent, "Second");
  await waitFor(() => expect(first.result.current.runtime.thread.getState().messages.filter((message) => message.role === "user")).toHaveLength(2));
  expect(agent.sessions.get("s-1")?.v2History.filter((note) => note.update.sessionUpdate === "state_update" && note.update.state === "running")).toHaveLength(1);
  const replay = async () => {
    const before = agent.restored.length;
    act(() => first.result.current.reconnect());
    await waitFor(() => expect(agent.restored).toHaveLength(before + 1));
    await waitFor(() => expect(first.result.current.status).toBe("ready"));
    expect(text(first)).toBe(text(second));
  };
  if (replayAt === "first-running") await replay();
  await act(async () => {
    await agent.update("s-1", { sessionUpdate: "agent_thought_chunk", messageId: "opaque-thought", content: { type: "text", text: "First thought after queue" } });
    await agent.update("s-1", { sessionUpdate: "tool_call_update", toolCallId: "opaque-tool", title: "First tool", status: "completed" });
    await agent.update("s-1", { sessionUpdate: "agent_message_chunk", messageId: "opaque-after", content: { type: "text", text: "First after queue" } });
  });
  const firstContent = first.result.current.runtime.thread.getState().messages.find((message) => message.id === "assistant-m-1")?.content;
  expect(firstContent?.map((part) => part.type)).toEqual(["text", "reasoning", "tool-call", "text"]);
  expect(firstContent).toContainEqual({ type: "reasoning", text: "First thought after queue" });
  await act(async () => { await agent.finish("s-1", "_angee/failed"); });
  const state = first.result.current.runtime.thread.getState();
  expect(state.isRunning).toBe(true);
  const failed = state.messages.find((message) => message.id === "assistant-m-1");
  expect(failed?.status).toEqual({ type: "incomplete", reason: "error" });
  expect(failed?.content).toContainEqual({ type: "text", text: "Stored readable error" });
  expect(failed?.content).not.toContainEqual({ type: "text", text: "The agent could not complete this turn. You can send another message." });
  expect(state.messages.find((message) => message.id === "assistant-m-2")?.content).toEqual([]);
  if (replayAt === "second-running") await replay();
  await act(async () => { await agent.chunk("s-1", "Second answer"); await agent.finish("s-1"); });
  await waitFor(() => expect(first.result.current.runtime.thread.getState().isRunning).toBe(false));
  if (replayAt === "completed") await replay();
  expect(text(first)).toBe(text(second));
  expect(first.result.current.runtime.thread.getState().messages.find((message) => message.id === "assistant-m-2")?.status).toEqual({ type: "complete", reason: "stop" });
  const transcript = (hook: typeof first) => hook.result.current.runtime.thread.getState().messages.map(({ id, role, content, status }) => ({ id, role, content, status }));
  expect(transcript(first)).toEqual(transcript(second));
});

test.each(["refusal", "max_tokens", "max_turn_requests"] as const)("v2 renders %s as stopped rather than a normal completion", async (reason) => {
  const agent = new FakeAcpAgent(2);
  const hook = await mount(agent);
  await send(hook, agent);
  await act(async () => { await agent.finish("s-1", reason); });
  await waitFor(() => expect(text(hook)).toContain("The agent stopped before completing this turn. You can send another message."));
  expect(hook.result.current.runtime.thread.getState().messages.at(-1)?.status?.type).toBe("incomplete");
});

test("explicit protocol disagreement fails before opening a socket", async () => {
  const agent = new FakeAcpAgent(1);
  const providers = createAcpTestProviders(agent);
  fixtures.push(agent, { close: providers.clearClients });
  transport.open.mockImplementation(agent.open);
  const hook = renderHook(() => useAcpRuntime({ draftSurface: "dock", agentId: "agt-1", view, protocolVersion: 2 }), { wrapper: providers.Provider });
  await waitFor(() => expect(hook.result.current.status).toBe("error"));
  expect(hook.result.current.error).toBe("This agent uses an unsupported chat protocol.");
  expect(agent.opened).toHaveLength(0);
});

test.each([1, 2] as const)("native v%s settles an accepted failed turn without restoring its prompt", async (version) => {
  const agent = new FakeAcpAgent(version);
  const hook = await mount(agent, undefined, version, {}, { sessionBootstrap: { session_id: null } });
  await send(hook, agent, "Review my records");
  const failure = "The model stopped at its output limit.";
  await act(async () => {
    await agent.chunk("s-1", "A partial answer.");
    await agent.finish("s-1", "_angee/failed", failure);
  });
  const thread = hook.result.current.runtime.thread;
  await waitFor(() => expect(thread.getState().messages.at(-1)?.metadata.custom.acpTurnFailed).toBe(true));
  expect(thread.getState().messages).toMatchObject([
    { role: "user", content: [{ type: "text", text: "Review my records" }], metadata: { custom: { acpDeliveryFailed: false } } },
    { role: "assistant", status: { type: "incomplete", reason: "error" }, content: [
      { type: "text", text: "A partial answer." }, { type: "text", text: failure },
    ] },
  ]);
  expect(thread.getState().isRunning).toBe(false);
  expect(thread.composer.getState().text).toBe("");
  expect(hook.result.current.error).toBeNull();
  expect(agent.promptCalls).toBe(1);
});

test.each([1, 2] as const)("v%s removes or marks a rejected optimistic prompt and restores composer text", async (version) => {
  const agent = new FakeAcpAgent(version); agent.failPrompt = true;
  const hook = await mount(agent);
  await send(hook, agent, "Keep this message");
  await waitFor(() => expect(hook.result.current.error).toBe("The agent did not respond."));
  const echo = hook.result.current.runtime.thread.getState().messages.find((message) => message.role === "user");
  expect(echo?.metadata.custom.acpDeliveryFailed).toBe(true);
  expect(hook.result.current.runtime.thread.composer.getState().text).toBe("Keep this message");
  expect(hook.result.current.runtime.thread.getState().isRunning).toBe(false);
});

test("a v1 context render racing reconnect is retained and visibly reported instead of dropped", async () => {
  const agent = new FakeAcpAgent(1);
  let release: (value: string) => void = () => undefined;
  const context = new Promise<string>((resolve) => { release = resolve; });
  const hook = await mount(agent, undefined, 1, {}, { renderPrompt: () => context });
  act(() => hook.result.current.runtime.thread.append("Retain this"));
  await waitFor(() => expect(agent.sessions.size).toBe(1));
  act(() => agent.opened[0]?.close());
  await act(async () => { release(""); });
  await waitFor(() => expect(hook.result.current.error).toBe("Your message was not sent. Try again when the agent is connected."));
  expect(agent.promptCalls).toBe(0);
  expect(hook.result.current.runtime.thread.composer.getState().text).toBe("Retain this");
});

test("an Inspect change keeps the unsent native v1 composer draft while context is rendering", async () => {
  const agent = new FakeAcpAgent(1);
  const sessionId = await agent.history("Original question", "Original answer");
  let inspecting = true;
  let release!: (value: string) => void;
  const context = new Promise<string>((resolve) => { release = resolve; });
  const renderPrompt = vi.fn(() => context);
  const hook = await mount(agent, sessionId, 1, {}, {
    sessionBootstrap: { session_id: sessionId },
    sessionAccess: () => ({ status: "IDLE", permissions: inspecting ? ["manage", "comment"] : ["comment"] }),
    renderPrompt,
  });
  await waitFor(() => expect(hook.result.current.canPost).toBe(true));
  const composer = hook.result.current.runtime.thread.composer;
  act(() => {
    composer.setText("Retain this draft");
    composer.send();
  });
  await waitFor(() => expect(renderPrompt).toHaveBeenCalledOnce());
  expect(composer.getState().text).toBe("");

  inspecting = false;
  await act(async () => { await agent.notifyAccess(sessionId, "changed"); });
  await waitFor(() => expect(hook.result.current.canPost).toBe(true));
  expect(hook.result.current.canInspect).toBe(false);
  await act(async () => { release(""); });
  expect(agent.promptCalls).toBe(0);
  expect(composer.getState().text).toBe("Retain this draft");
  expect(hook.result.current.error).toBe("Your message was not sent. Try again when the agent is connected.");
  expect(hook.result.current.runtime.thread.getState().messages.find((message) =>
    message.role === "user" && message.metadata.custom.acpDeliveryFailed === true,
  )?.content).toEqual([{ type: "text", text: "Retain this draft" }]);
});

test.each(["load", "resume", "none"] as const)("v1 refresh stays ready and keeps its transcript with %s restoration", async (restoration) => {
  const agent = new FakeAcpAgent(1, { list: true, load: restoration === "load", resume: restoration === "resume" });
  let minted = 0;
  let release: () => void = () => undefined;
  const refreshed = new Promise<void>((resolve) => { release = resolve; });
  const hook = await mount(agent, undefined, 1, {}, {
    mint: async () => { if (++minted === 2) await refreshed; },
    expiresAt: () => minted === 1 ? new Date(Date.now() + 60_150).toISOString() : "",
  });
  await send(hook, agent);
  await act(async () => { await agent.chunk("s-1", "Keep transcript"); await agent.finish("s-1"); });
  await waitFor(() => expect(minted).toBe(2));
  expect(hook.result.current.status).toBe("ready");
  expect(text(hook)).toContain("Keep transcript");
  await act(async () => { release(); });
  await waitFor(() => expect(agent.opened).toHaveLength(2));
  expect(hook.result.current.status).toBe("ready");
  expect(text(hook)).toContain("Keep transcript");
  expect(agent.sessions.size).toBe(1);
});

test("refresh timers never exceed the platform timeout maximum", async () => {
  const timer = vi.spyOn(globalThis, "setTimeout");
  await mount(new FakeAcpAgent(1), undefined, 1, {}, { expiresAt: () => new Date(Date.now() + 3_000_000_000).toISOString() });
  expect(timer.mock.calls.some((call) => call[1] === 2_147_483_647)).toBe(true);
  expect(timer.mock.calls.every((call) => Number(call[1] ?? 0) <= 2_147_483_647)).toBe(true);
});

test("transient endpoint failures retry automatically", async () => {
  const agent = new FakeAcpAgent(2);
  let attempts = 0;
  const hook = await mount(agent, undefined, 2, {}, { mint: async () => { if (++attempts === 1) throw new Error("Temporary mint failure"); } });
  expect(attempts).toBe(2);
  expect(hook.result.current.status).toBe("ready");
  expect(agent.sessions.size).toBe(0);
});


test("transient open failures back off exponentially to a cap and reset after ready", async () => {
  vi.useFakeTimers();
  const agent = new FakeAcpAgent(2);
  const providers = createAcpTestProviders(agent);
  fixtures.push(agent, { close: providers.clearClients });
  let attempts = 0;
  transport.open.mockImplementation((...args: Parameters<typeof agent.open>) => {
    if (++attempts <= 7) throw new Error("Temporary open failure");
    return agent.open(...args);
  });
  const hook = renderHook(() => useAcpRuntime({ draftSurface: "dock", agentId: "agt-1", view }), { wrapper: providers.Provider });
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  expect(attempts).toBe(1);
  for (const delay of [1000, 2000, 4000, 8000, 16000, 30000, 30000]) {
    const before = attempts;
    await act(async () => { await vi.advanceTimersByTimeAsync(delay - 1); });
    expect(attempts).toBe(before);
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(attempts).toBe(before + 1);
  }
  expect(hook.result.current.status).toBe("ready");
  await act(async () => { agent.opened.at(-1)?.close(); await vi.advanceTimersByTimeAsync(0); });
  await act(async () => { await vi.advanceTimersByTimeAsync(999); });
  expect(attempts).toBe(8);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(attempts).toBe(9);
  expect(hook.result.current.status).toBe("ready");
});


test("a message submitted after disconnect stays visible as failed without overwriting a new draft", async () => {
  const agent = new FakeAcpAgent(2);
  const hook = await mount(agent);
  await send(hook, agent, "Accepted");
  await act(async () => { agent.opened[0]?.close(); });
  await waitFor(() => expect(hook.result.current.status).toBe("closed"));
  act(() => {
    hook.result.current.runtime.thread.composer.setText("New draft");
    hook.result.current.runtime.thread.append("Unsent during reconnect");
  });
  await waitFor(() => expect(text(hook)).toContain("Unsent during reconnect"));
  expect(hook.result.current.runtime.thread.getState().messages.find((message) => message.role === "user" && message.content.some((part) => part.type === "text" && part.text === "Unsent during reconnect"))?.metadata.custom.acpDeliveryFailed).toBe(true);
  expect(hook.result.current.runtime.thread.composer.getState().text).toBe("New draft");
  expect(agent.promptCalls).toBe(1);
  act(() => hook.result.current.reconnect());
  await waitFor(() => expect(hook.result.current.status).toBe("ready"));
  expect(text(hook)).toContain("Unsent during reconnect");
  expect(hook.result.current.runtime.thread.composer.getState().text).toBe("New draft");
});


test("v1 resume-only restores the newest live session without claiming replayable history", async () => {
  const agent = new FakeAcpAgent(1, { list: true, load: false, resume: true });
  await agent.history("Previous conversation", "Previous answer");
  const hook = await mount(agent);
  expect(agent.sessions.size).toBe(1);
  expect(agent.restored).toEqual([{ method: "session/resume", sessionId: "s-1", cwd: "/workspace" }]);
  expect(hook.result.current.sessions.available).toBe(true);
  expect(hook.result.current.sessions.currentId).toBe("s-1");
  expect(text(hook)).toBe("");
  await send(hook, agent, "Continue this session");
  await act(async () => { await agent.chunk("s-1", "Local answer"); await agent.finish("s-1"); });
  act(() => hook.result.current.reconnect());
  await waitFor(() => expect(agent.restored).toHaveLength(2));
  await waitFor(() => expect(hook.result.current.status).toBe("ready"));
  expect(text(hook)).toContain("Local answer");
  expect(text(hook)).not.toContain("Previous answer");
});

function promptKeys(agent: FakeAcpAgent) {
  return agent.prompts.map(({ _meta }) => {
    const envelope = _meta?.angee;
    if (!envelope || typeof envelope !== "object" || !("idempotencyKey" in envelope) || typeof envelope.idempotencyKey !== "string") {
      throw new Error("Missing prompt idempotency key");
    }
    return envelope.idempotencyKey;
  });
}

test("v2 attached view and key share the envelope", async () => {
  const agent = new FakeAcpAgent(2);
  const hook = await mount(agent);
  await send(hook, agent);
  expect(agent.prompts[0]?._meta).toStrictEqual({ angee: { context: view, idempotencyKey: expect.any(String) } });
  await send(hook, agent, "Detached");
  expect(agent.prompts[1]?._meta).toStrictEqual({ angee: { idempotencyKey: expect.any(String) } });
  expect(new Set(promptKeys(agent)).size).toBe(2);
});

async function twoSurfaces() {
  const agent = new FakeAcpAgent(2);
  const sessionId = agent.create();
  const providers = createAcpTestProviders(agent, 2, { sessionBootstrap: { session_id: sessionId } });
  fixtures.push(agent, { close: providers.clearClients });
  transport.open.mockImplementation(agent.open);
  const options = { agentId: "agt-1", knownSessionId: sessionId };
  const hook = renderHook((surface: string) => ({
    dock: useAcpRuntime({ ...options, draftSurface: "dock" }),
    routed: useAcpRuntime({ ...options, draftSurface: surface }),
  }), { wrapper: providers.Provider, initialProps: "routed" });
  const dock = { result: { get current() { return hook.result.current.dock; } } };
  const routed = { result: { get current() { return hook.result.current.routed; } } };
  await waitFor(() => expect(dock.result.current.canPost && routed.result.current.canPost).toBe(true));
  return { agent, dock, routed, hook };
}

test("two surfaces under one app runtime keep their own drafts", async () => {
  const { agent, dock, routed } = await twoSurfaces();
  agent.dropNextPromptResponse = true;
  await send(dock, agent, "From dock");
  await waitFor(() => expect(dock.result.current.status).toBe("closed"));
  await send(routed, agent, "From page");
  await waitFor(() => expect(routed.result.current.operationPending).toBe(false));
  expect(routed.result.current.error).toBeNull();
  act(() => dock.result.current.reconnect());
  await waitFor(() => expect(dock.result.current.canPost).toBe(true));
  await send(dock, agent, "From dock");
  await waitFor(() => expect(dock.result.current.operationPending).toBe(false));
  const [first, other, retry] = promptKeys(agent);
  expect(first).not.toBe(other);
  expect(retry).toBe(first);
  expect(agent.sessions.get("s-1")?.messageIds).toEqual(["m-1", "m-2"]);
  for (const surface of [dock, routed]) {
    expect(surface.result.current.runtime.thread.getState().messages.filter((message) => message.role === "user").map((message) => message.id))
      .toEqual(["m-1", "m-2"]);
  }
});

test("two dock surfaces on the same session report a draft owner clash", async () => {
  const { hook } = await twoSurfaces();
  expect(() => hook.rerender("dock")).toThrow('Two mounted surfaces hold the idempotency draft scope "agents/chat/dock/s-1"');
});

async function loseResponse() {
  const agent = new FakeAcpAgent(2);
  const hook = await mount(agent, null, 2, {}, { sessionBootstrap: { session_id: null } });
  agent.dropNextPromptResponse = true;
  await send(hook, agent, "Original");
  await waitFor(() => expect(hook.result.current.status).toBe("closed"));
  expect(hook.result.current.runtime.thread.composer.getState().text).toBe("Original");
  return { agent, hook };
}

test("resend after a lost response replays", async () => {
  const { agent, hook } = await loseResponse();
  act(() => hook.result.current.reconnect());
  await waitFor(() => expect(hook.result.current.canPost).toBe(true));
  await send(hook, agent, "Original");
  await waitFor(() => expect(hook.result.current.operationPending).toBe(false));
  const [first, retry] = promptKeys(agent);
  expect(retry).toBe(first);
  expect(agent.prompts[1]?._meta).toStrictEqual(agent.prompts[0]?._meta);
  const users = hook.result.current.runtime.thread.getState().messages.filter((message) => message.role === "user");
  expect(users).toMatchObject([{ id: "m-1", metadata: { custom: { acpDeliveryFailed: false } } }]);
  expect(agent.sessions.get("s-1")?.messageIds).toEqual(["m-1"]);
});

test("edited resend gets a conflict, then a new key", async () => {
  const { agent, hook } = await loseResponse();
  act(() => hook.result.current.reconnect());
  await waitFor(() => expect(hook.result.current.canPost).toBe(true));
  const composer = hook.result.current.runtime.thread.composer;
  act(() => composer.setText("Edited"));
  act(() => composer.send());
  await waitFor(() => expect(hook.result.current.error).toBe("Your earlier message was delivered. These changes were not sent. Send again to post a new message."));
  expect(agent.sessions.get("s-1")?.messageIds).toEqual(["m-1"]);
  const users = () => hook.result.current.runtime.thread.getState().messages.filter((m) => m.role === "user").map((m) => m.id);
  expect(users()).toEqual(["m-1"]);
  expect(composer.getState().text).toBe("Edited");
  act(() => composer.send());
  await waitFor(() => expect(agent.promptCalls).toBe(3));
  await waitFor(() => expect(hook.result.current.operationPending).toBe(false));
  expect(hook.result.current.error).toBeNull();
  const [first, retry, fresh] = promptKeys(agent);
  expect(retry).toBe(first);
  expect(fresh).not.toBe(first);
  expect(users()).toEqual(["m-1", "m-2"]);
  expect(agent.sessions.get("s-1")?.messageIds).toEqual(["m-1", "m-2"]);
});

test("settled receipt clears pending", async () => {
  const { agent, hook } = await loseResponse();
  await act(async () => { await agent.chunk("s-1", "Answer"); await agent.finish("s-1"); });
  act(() => hook.result.current.reconnect());
  await waitFor(() => expect(hook.result.current.canPost).toBe(true));
  await send(hook, agent, "Original");
  await waitFor(() => expect(hook.result.current.runtime.thread.getState().isRunning).toBe(false));
  expect(text(hook)).toBe("Original|Answer");
  expect(hook.result.current.runtime.thread.getState().messages.at(-1)?.status?.type).toBe("complete");
  expect(agent.sessions.get("s-1")?.messageIds).toEqual([]);
});

test("Stop waits for a foreground turn and names it", async () => {
  const agent = new FakeAcpAgent(2);
  agent.startWork = false;
  const hook = await mount(agent, agent.create(), 2, {}, { sessionBootstrap: { session_id: "s-1" } });
  await waitFor(() => expect(hook.result.current.canPost).toBe(true));
  await send(hook, agent);
  expect(hook.result.current.runtime.thread.getState().isRunning).toBe(true);
  expect(hook.result.current.canCancel).toBe(false);
  expect(hook.result.current.stopping).toBe(false);
  act(() => hook.result.current.runtime.thread.cancelRun());
  expect(agent.cancels).toEqual([]);
  await act(async () => { await agent.state("s-1", "running"); });
  await waitFor(() => expect(hook.result.current.canCancel).toBe(true));
  await send(hook, agent, "Queued");
  act(() => hook.result.current.runtime.thread.cancelRun());
  await waitFor(() => expect(agent.cancels).toEqual([{ sessionId: "s-1", _meta: { angee: { turnId: "turn-m-1" } } }]));
  expect(agent.sessions.get("s-1")?.messageIds).toEqual(["m-2"]);
});

function showForeground(agent: FakeAcpAgent, sessionId: string, turnId: string) {
  return act(() => agent.update(sessionId, { sessionUpdate: "state_update", state: "running", _meta: { angee: { turnId } } }));
}

test.each(["success", "failure", "foreground change", "reconnect", "new session"] as const)(
  "local Stop waits for cancel and rechecks its target after %s", async (outcome) => {
    let resolve!: () => void;
    let reject!: () => void;
    const sent = new Promise<void>((ok, fail) => { resolve = ok; reject = fail; });
    const cancel = vi.fn(() => sent);
    const connect = acp.connectAcp;
    vi.spyOn(acp, "connectAcp").mockImplementationOnce(async (...args) => ({ ...await connect(...args), cancel }));
    const agent = new FakeAcpAgent(2);
    const hook = await mount(agent, agent.create());
    await send(hook, agent);
    await waitFor(() => expect(hook.result.current.canCancel).toBe(true));
    act(() => hook.result.current.runtime.thread.cancelRun());
    expect(cancel).toHaveBeenCalledWith("s-1", "turn-m-1");
    expect(hook.result.current.stopping).toBe(false);

    if (outcome === "foreground change") {
      await showForeground(agent, "s-1", "next");
    } else if (outcome === "reconnect") {
      act(() => hook.result.current.reconnect());
      await waitFor(() => expect(agent.opened).toHaveLength(2));
      await waitFor(() => expect(hook.result.current.canCancel).toBe(true));
    } else if (outcome === "new session") {
      await act(async () => { await hook.result.current.sessions.create(); });
      expect(hook.result.current.sessions.currentId).toBe("s-2");
      await showForeground(agent, "s-2", "turn-m-1");
    }
    await act(async () => { if (outcome === "failure") reject(); else resolve(); });
    expect(hook.result.current.stopping).toBe(outcome === "success");
  },
);

test.each(["idle", "foreground change", "reset", "teardown"])("local Stop clears on %s", async (event) => {
  const agent = new FakeAcpAgent(2);
  agent.deferCancel = true;
  const hook = await mount(agent, agent.create());
  await send(hook, agent);
  await waitFor(() => expect(hook.result.current.canCancel).toBe(true));
  act(() => hook.result.current.runtime.thread.cancelRun());
  await waitFor(() => expect(hook.result.current.stopping).toBe(true));
  if (event === "teardown") {
    act(() => agent.disconnect(1006));
    await waitFor(() => expect(hook.result.current.status).toBe("closed"));
  } else {
    if (event === "reset") await act(async () => { await hook.result.current.sessions.create(); });
    else if (event === "idle") await act(() => agent.state("s-1", "idle", "cancelled"));
    else await showForeground(agent, "s-1", "next");
    expect(hook.result.current.stopping).toBe(false);
    // Re-expose the original id to check that the local request was actually cleared.
    await showForeground(agent, event === "reset" ? "s-2" : "s-1", "turn-m-1");
  }
  expect(hook.result.current.stopping).toBe(false);
});

test("v1 Stop keeps running until the prompt resolves", async () => {
  const agent = new FakeAcpAgent(1);
  agent.deferCancel = true;
  const hook = await mount(agent);
  await send(hook, agent);
  await act(async () => { await agent.chunk("s-1", "Partial"); });
  act(() => hook.result.current.runtime.thread.cancelRun());
  await waitFor(() => expect(agent.cancels).toEqual([{ sessionId: "s-1" }]));
  expect(hook.result.current.stopping).toBe(true);
  expect(hook.result.current.runtime.thread.getState().isRunning).toBe(true);
  await act(async () => { await agent.finish("s-1", "cancelled"); });
  await waitFor(() => expect(hook.result.current.runtime.thread.getState().isRunning).toBe(false));
  expect(hook.result.current.stopping).toBe(false);
  expect(hook.result.current.runtime.thread.getState().messages.at(-1)?.status).toEqual({ type: "incomplete", reason: "cancelled" });
});

test("Stop rejects a committed foreground action while the next turn awaits React commit", async () => {
  const agent = new FakeAcpAgent(2);
  const hook = await mount(agent, agent.create());
  await send(hook, agent, "A");
  await waitFor(() => expect(hook.result.current.canCancel).toBe(true));
  await send(hook, agent, "B");
  await waitFor(() => expect(hook.result.current.operationPending).toBe(false));
  const thread = hook.result.current.runtime.thread;
  await act(async () => {
    await agent.finish("s-1");
    // Let both SDK notifications arrive inside this single uncommitted React batch.
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(thread.getState().messages.find((m) => m.id === "assistant-m-1")?.status?.type).toBe("running");
    thread.cancelRun();
  });
  expect(agent.cancels).toEqual([]);
  expect(agent.sessions.get("s-1")?.messageIds).toEqual(["m-2"]);
  act(() => thread.cancelRun());
  await waitFor(() => expect(agent.cancels).toEqual([{ sessionId: "s-1", _meta: { angee: { turnId: "turn-m-2" } } }]));
});

test.each([
  { route: "same view", edit: false },
  { route: "same view", edit: true },
  { route: "late view", edit: false },
  { route: "failed retry without view", edit: false },
  { route: "away and back", edit: false },
  { route: "away and back", edit: true },
])("remount preserves an uncertain attachment decision ($route, edit $edit)", async ({ route, edit }) => {
  const agent = new FakeAcpAgent(2);
  const sessionId = agent.create();
  const providers = createAcpTestProviders(agent, 2, { sessionBootstrap: { session_id: sessionId } });
  fixtures.push(agent, { close: providers.clearClients });
  transport.open.mockImplementation(agent.open);
  let current!: ReturnType<typeof useAcpRuntime>;
  const result = { get current() { return current; } };
  function Chat({ view }: Pick<AcpRuntimeOptions, "view">) {
    const chat = useAcpRuntime({ agentId: "agt-1", knownSessionId: sessionId, draftSurface: "routed", view });
    useLayoutEffect(() => { current = chat; });
    return null;
  }
  const page = render(<Chat view={view} />, { wrapper: providers.Provider });
  await waitFor(() => expect(result.current.canPost).toBe(true));
  await send({ result }, agent, "Consume");
  await waitFor(() => expect(result.current.recordAttached).toBe(false));
  await act(async () => { await agent.finish(sessionId); });
  agent.dropNextPromptResponse = true;
  await send({ result }, agent, "Detached");
  await waitFor(() => expect(result.current.status).toBe("closed"));
  const failedRetry = route === "failed retry without view";
  page.rerender(<Chat key="remounted" view={route === "late view" || failedRetry ? undefined : view} />);
  await waitFor(() => expect(result.current.canPost).toBe(true));
  if (failedRetry) {
    agent.failPrompt = true;
    await send({ result }, agent, "Detached");
    await waitFor(() => expect(result.current.error).toBe("The agent did not respond."));
    agent.failPrompt = false;
  }
  if (route === "away and back") {
    page.rerender(<Chat key="remounted" view={{ kind: "record", type: view.type, sqid: "record-2" }} />);
    expect(result.current.recordAttached).toBe(true);
  }
  if (route !== "same view") page.rerender(<Chat key="remounted" view={{ ...view, displayLabel: "Restored" }} />);
  expect.soft(result.current.recordAttached).toBe(false);
  if (edit) {
    act(() => result.current.attachRecord());
    expect(result.current.recordAttached).toBe(true);
  }
  await send({ result }, agent, "Detached");
  await waitFor(() => expect(result.current.operationPending).toBe(false));
  const [, first] = promptKeys(agent);
  expect(agent.prompts[1]?._meta).toStrictEqual({ angee: { idempotencyKey: first } });
  expect(agent.prompts.at(-1)?._meta).toStrictEqual({ angee: { idempotencyKey: first, ...(edit ? { context: view } : {}) } });
  if (edit) expect(result.current.error).toContain("Your earlier message was delivered");
  else expect(result.current.error).toBeNull();
  expect(agent.sessions.get(sessionId)?.messageIds).toEqual(["m-2"]);
  if (failedRetry) {
    expect(agent.prompts[2]?._meta).toStrictEqual(agent.prompts[1]?._meta);
    await send({ result }, agent, "Next");
    await waitFor(() => expect(result.current.operationPending).toBe(false));
    const keys = promptKeys(agent).slice(1);
    expect(keys).toEqual([first, first, first, expect.any(String)]);
    expect(keys[3]).not.toBe(first);
    expect(agent.sessions.get(sessionId)?.messageIds).toEqual(["m-2", "m-3"]);
  }
});
