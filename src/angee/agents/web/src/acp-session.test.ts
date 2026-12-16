import { describe, expect, it } from "vitest";
import type { UpdateSessionNotification } from "@agentclientprotocol/sdk/experimental/v2";
import type { SessionNotification } from "@agentclientprotocol/sdk";

import { emptySession, foldIntoSession, type AcpSession } from "./acp-session";
import type { AcpNotification } from "./acp-client";

function note(update: SessionNotification["update"]): AcpNotification {
  return { protocolVersion: 1, params: { sessionId: "s1", update } };
}

describe("foldIntoSession", () => {
  it("populates availableCommands from an available_commands_update", () => {
    const next = foldIntoSession(
      emptySession,
      note({
        sessionUpdate: "available_commands_update",
        availableCommands: [{ name: "summarize", description: "Summarize the note" }],
      }),
    );
    expect(next.availableCommands).toEqual([{ name: "summarize", description: "Summarize the note" }]);
  });

  it("replaces (not appends) the command list on a second update", () => {
    let session: AcpSession = foldIntoSession(
      emptySession,
      note({
        sessionUpdate: "available_commands_update",
        availableCommands: [{ name: "summarize", description: "Summarize the note" }],
      }),
    );
    session = foldIntoSession(
      session,
      note({
        sessionUpdate: "available_commands_update",
        availableCommands: [{ name: "translate", description: "Translate the note" }],
      }),
    );
    expect(session.availableCommands).toEqual([{ name: "translate", description: "Translate the note" }]);
  });

  it("returns the same reference for an unrelated update", () => {
    const session = foldIntoSession(
      emptySession,
      note({
        sessionUpdate: "available_commands_update",
        availableCommands: [{ name: "summarize", description: "Summarize" }],
      }),
    );
    const next = foldIntoSession(
      session,
      note({ sessionUpdate: "agent_message_chunk", content: { type: "text", text: "hi" } }),
    );
    expect(next).toBe(session);
  });

  it("replaces the configuration from both protocol versions with acknowledged tool values", () => {
    const tool = { name: "Read journal", type: "boolean", category: "_angee_tools", currentValue: true } as const;
    const initial = foldIntoSession(emptySession, note({
      sessionUpdate: "config_option_update",
      configOptions: [{ ...tool, id: "tool:mtl_read" }],
    }));
    const updated = foldIntoSession(initial, {
      protocolVersion: 2,
      params: {
        sessionId: "s1",
        update: {
          sessionUpdate: "config_option_update",
          configOptions: [{ ...tool, configId: "tool:mtl_read", currentValue: false }],
        },
      },
    });
    expect(initial.configOptions).toEqual([{ ...tool, id: "tool:mtl_read" }]);
    expect(updated.configOptions).toEqual([{ ...tool, id: "tool:mtl_read", currentValue: false }]);
  });

  const update = (session: AcpSession, update: UpdateSessionNotification["update"]) =>
    foldIntoSession(session, { protocolVersion: 2, params: { sessionId: "s1", update } });

  it("reads stopping from each running update and clears it on idle", () => {
    const running = { sessionUpdate: "state_update", state: "running" } as const;
    const stopping = update(emptySession, { ...running, _meta: { angee: { turnId: "t1", stopping: true } } });
    expect(stopping).toMatchObject({ foregroundTurnId: "t1", stopping: true });
    expect(update(stopping, { ...running, _meta: { angee: { turnId: "t2", stopping: "true" } } }).stopping).toBe(false);
    expect(update(stopping, running).stopping).toBe(false);
    expect(update(stopping, { sessionUpdate: "state_update", state: "idle" }).stopping).toBe(false);
  });

  it("only running supplies a foreground turn and idle or an unnamed running update clears it", () => {
    const running = update(emptySession, { sessionUpdate: "state_update", state: "running", _meta: { angee: { turnId: "t1" } } });
    expect(running.foregroundTurnId).toBe("t1");
    const queued = update(running, { sessionUpdate: "user_message", messageId: "m2", content: [{ type: "text", text: "Next" }] });
    expect(queued).toBe(running);
    const permission = update(queued, { sessionUpdate: "state_update", state: "requires_action" });
    expect(permission.foregroundTurnId).toBe("t1");
    expect(update(permission, { sessionUpdate: "state_update", state: "idle" }).foregroundTurnId).toBeUndefined();
    expect(update(running, { sessionUpdate: "state_update", state: "running" }).foregroundTurnId).toBeUndefined();
    expect(update(running, { sessionUpdate: "state_update", state: "running", _meta: { angee: { turnId: 7 } } }).foregroundTurnId).toBeUndefined();
  });

  it("starts with an empty command list", () => {
    expect(emptySession.availableCommands).toEqual([]);
  });
});
