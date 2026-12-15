import { describe, expect, it } from "vitest";
import type { SessionNotification } from "@agentclientprotocol/sdk";
import type { AcpNotification } from "./acp-client";

import { ACP_SOURCES_META_KEY, convertMessage, foldIntoLog, type ChatMessage, type ChatPart } from "./acp-log";

function note(update: SessionNotification["update"]): AcpNotification {
  return { protocolVersion: 1, params: { sessionId: "s1", update } };
}

function toolParts(message: ChatMessage | undefined): Extract<ChatPart, { kind: "tool" }>[] {
  return (message?.parts ?? []).filter(
    (part): part is Extract<ChatPart, { kind: "tool" }> => part.kind === "tool",
  );
}

describe("foldIntoLog", () => {
  it("exports unknown results without treating them as retryable failures", () => {
    const opened = foldIntoLog([], note({ sessionUpdate: "tool_call", toolCallId: "w", title: "Write", status: "pending" }));
    const log = foldIntoLog(opened, note({ sessionUpdate: "tool_call_update", toolCallId: "w", status: "failed",
      _meta: { "angee/outcome": "unknown" } }));
    expect(toolParts(log[0])[0]).toMatchObject({ outcome: "unknown" });
    expect(convertMessage(log[0]!).content).toMatchObject([{ args: { outcome: "unknown" }, isError: false }]);
  });

  it("derives a stable assistant id from the persisted turn user id", () => {
    const initial: ChatMessage[] = [
      { id: "user-atn_1", role: "user", parts: [{ kind: "text", text: "Hello" }] },
    ];
    const first = foldIntoLog(
      initial,
      note({ sessionUpdate: "agent_message_chunk", content: { type: "text", text: "Answer" } }),
    );
    const refolded = foldIntoLog(
      [{ id: "user-atn_1", role: "user", parts: [{ kind: "text", text: "Hello" }] }],
      note({ sessionUpdate: "agent_message_chunk", content: { type: "text", text: "Answer" } }),
    );

    expect(first[1]?.id).toBe("assistant-atn_1");
    expect(refolded[1]?.id).toBe(first[1]?.id);
  });

  it("coalesces a run of agent_message_chunk text into one part", () => {
    let log: ChatMessage[] = [];
    log = foldIntoLog(log, note({ sessionUpdate: "agent_message_chunk", content: { type: "text", text: "Hello" } }));
    log = foldIntoLog(log, note({ sessionUpdate: "agent_message_chunk", content: { type: "text", text: " world" } }));
    expect(log).toHaveLength(1);
    expect(log[0]?.parts).toEqual([{ kind: "text", text: "Hello world" }]);
  });

  // Regression: Claude Code re-emits `tool_call` for the same id as the input streams in.
  // Appending (rather than upserting) produced two parts with the same toolCallId, which
  // crashed assistant-ui with "Duplicate key toolCallId-… in tapResources".
  it("upserts a tool_call re-sent with the same id into a single part", () => {
    let log: ChatMessage[] = [];
    log = foldIntoLog(log, note({ sessionUpdate: "tool_call", toolCallId: "t1", title: "read_note", status: "pending", rawInput: {}, content: [] }));
    log = foldIntoLog(log, note({ sessionUpdate: "tool_call", toolCallId: "t1", title: "read_note", status: "pending", rawInput: { id: "n1" }, content: [] }));
    const tools = toolParts(log[0]);
    expect(tools).toHaveLength(1);
    expect(tools[0]).toMatchObject({ id: "t1", title: "read_note", input: { id: "n1" } });
  });

  it("preserves authorized thoughts and tool details in native transcript parts", () => {
    let log: ChatMessage[] = [];
    const sources = { references: [{ model: "notes.Note", id: "n1", label: "Published note" }], queries: [] };
    log = foldIntoLog(log, note({ sessionUpdate: "agent_thought_chunk", content: { type: "text", text: "Read " } }));
    log = foldIntoLog(log, note({ sessionUpdate: "agent_thought_chunk", content: { type: "text", text: "the note first" } }));
    log = foldIntoLog(log, note({ sessionUpdate: "tool_call", toolCallId: "t1", title: "read_note", status: "pending", rawInput: { id: "n1" } }));
    log = foldIntoLog(log, note({ sessionUpdate: "tool_call_update", toolCallId: "t1", status: "completed", rawOutput: "Tool result", _meta: { [ACP_SOURCES_META_KEY]: sources } }));
    log = foldIntoLog(log, note({ sessionUpdate: "agent_message_chunk", content: { type: "text", text: "Answer" } }));
    expect(convertMessage(log[0]!).content).toMatchObject([
      { type: "reasoning", text: "Read the note first" },
      { type: "tool-call", toolName: "read_note", args: { status: "completed", input: { id: "n1" }, sources }, result: "Tool result" },
      { type: "text", text: "Answer" },
    ]);
  });

  it("ignores a tool_call_update for an unknown id and returns the log unchanged", () => {
    const log: ChatMessage[] = [];
    const next = foldIntoLog(log, note({ sessionUpdate: "tool_call_update", toolCallId: "ghost", status: "completed" }));
    expect(next).toBe(log);
  });

  // Latent session state (slash commands, plan, mode) is NOT a transcript part: the transcript
  // reducer drops it and `foldIntoSession` (acp-session.ts) owns it. Returning the same log ref
  // proves the ownership split and avoids a needless re-render.
  it("drops available_commands_update — it is session state, not a transcript part", () => {
    const log: ChatMessage[] = [];
    const next = foldIntoLog(
      log,
      note({ sessionUpdate: "available_commands_update", availableCommands: [{ name: "summarize", description: "Summarize" }] }),
    );
    expect(next).toBe(log);
  });
});
