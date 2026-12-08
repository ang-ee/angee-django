import { describe, expect, it } from "vitest";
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

  it("starts with an empty command list", () => {
    expect(emptySession.availableCommands).toEqual([]);
  });
});
