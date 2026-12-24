import { describe, expect, test } from "vitest";

import { recordedLog, type RecordedTurn } from "./recorded-log";

const text = (sessionUpdate: string, value: string) => ({ sessionUpdate, content: { type: "text", text: value } });
const turn = (kind: string, prompt: string, updates: unknown = []) =>
  ({ id: `${kind}-${prompt}`, kind, prompt, updates }) as RecordedTurn;

describe("recordedLog", () => {
  test("replays each stored turn as a settled exchange", () => {
    const log = recordedLog("ase-1", [
      turn("EXCHANGE", "Read it", [
        { sessionUpdate: "tool_call", toolCallId: "t1", title: "Read", status: "in_progress", rawInput: { path: "x" } },
        { sessionUpdate: "tool_call_update", toolCallId: "t1", status: "completed", rawOutput: "content" },
        text("agent_message_chunk", "Done"),
      ]),
      turn("EXCHANGE", "Again", [{ sessionUpdate: "tool_call", toolCallId: "t2", title: "Read", status: "in_progress" }]),
    ], "Summarized");
    expect(log.map(({ id, role }) => [id, role])).toEqual([
      ["user-0", "user"], ["assistant-0", "assistant"], ["user-2", "user"], ["assistant-2", "assistant"],
    ]);
    expect(log[1]!.parts).toMatchObject([
      { kind: "tool", id: "t1", status: "completed", output: "content" }, { kind: "text", text: "Done" },
    ]);
    expect(log[3]!.status).toEqual({ type: "complete", reason: "stop" });
  });

  test("shows a compaction's summary as background, not as something a person said", () => {
    const log = recordedLog("ase-1", [turn("COMPACTION", "Long summary", [text("agent_message_chunk", "Continuing")])], "Summarized");
    expect(log).toHaveLength(1);
    expect(log[0]).toMatchObject({ role: "assistant", parts: [
      { kind: "text", text: "Summarized" }, { kind: "reasoning", text: "Long summary" }, { kind: "text", text: "Continuing" },
    ] });
  });

  test("keeps prompts without answers and tolerates a missing journal", () => {
    const log = recordedLog("ase-1", [turn("PROMPT", "One", null), turn("PROMPT", "Two")], "Summarized");
    expect(log.every(({ role }) => role === "user")).toBe(true);
  });
});
