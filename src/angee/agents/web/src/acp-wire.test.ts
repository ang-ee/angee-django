import { jsonObjectFromUnknown } from "@angee/ui";
import { expect, test } from "vitest";
import { ContentBlock, SessionUpdate, type PromptRequest, type UpdateSessionNotification } from "@agentclientprotocol/sdk/experimental/v2";

import { foldIntoLog, reconcileUserMessage, settleLog, type ChatMessage, type ChatPart } from "./acp-log";
import { emptySession, foldIntoSession, sessionAccessChange } from "./acp-session";

type Frame = { socket: string } & (
  | { connect: true }
  | { close: number }
  | { local: "optimistic"; message: string; request: number }
  | { dir: "out"; message:
      | { method: "session/prompt"; id: number; params: PromptRequest }
      | { method: "session/resume"; id: number; params: { replayFrom?: object } }
      | { method: "initialize" | "session/new" | "session/cancel"; id?: number; params: unknown } }
  | { dir: "in"; message: { method: "session/update"; params: UpdateSessionNotification }
      | { id: number; result?: { messageId?: string; _meta?: { angee?: { settled?: string } } }; error?: { data: { code: string } } } }
);

function replay(frames: Frame[]) {
  let session = emptySession;
  let log: ChatMessage[] = [];
  const requests = new Map<number, string>();
  const foreground: (string | undefined)[] = [];
  for (const frame of frames) {
    if ("connect" in frame) continue;
    if ("close" in frame) {
      expect(frame.close).toBe(1011);
      log = [];
      session = emptySession;
      requests.clear();
    } else if ("local" in frame) {
      requests.set(frame.request, frame.message);
    } else if (frame.dir === "out") {
      const { method, id, params } = frame.message;
      if (method === "session/resume" && params.replayFrom) {
        log = [];
        session = emptySession;
      }
      if (method !== "session/prompt") continue;
      const local = requests.get(id);
      if (!local) throw new Error(`Missing optimistic marker for request ${id}`);
      const key = jsonObjectFromUnknown(params._meta?.angee)?.idempotencyKey;
      log.push({ role: "user", id: local, optimistic: true,
        draftKey: typeof key === "string" ? key : undefined,
        parts: params.prompt.flatMap((block) => ContentBlock.isText(block) ? [{ kind: "text", text: block.text }] : []),
      });
    } else if ("method" in frame.message) {
      if (frame.message.method !== "session/update") continue;
      const { params } = frame.message;
      if (sessionAccessChange(params) === "revoked") {
        log = [];
        session = emptySession;
        continue;
      }
      const note = { protocolVersion: 2 as const, params };
      session = foldIntoSession(session, note);
      log = foldIntoLog(log, note, "Failed", "Stopped");
      if (SessionUpdate.isStateUpdate(params.update)) {
        foreground.push(session.foregroundTurnId);
        const active = log.filter((entry) => entry.status?.type === "running");
        expect(active.map((entry) => entry.turnId)).toEqual(session.foregroundTurnId ? [`${session.foregroundTurnId}:user`] : []);
      }
    } else {
      const { id, result, error } = frame.message;
      const optimistic = requests.get(id);
      if (!optimistic) continue;
      requests.delete(id);
      if (error) {
        expect(error.data.code).toBe("CREATION_KEY_CONFLICT");
        log = reconcileUserMessage(log, optimistic, null);
        continue;
      }
      if (!result?.messageId) throw new Error(`Missing response for prompt ${id}`);
      log = reconcileUserMessage(log, optimistic, result.messageId);
      const settled = result._meta?.angee?.settled;
      if (settled) log = settleLog(log, settled, "Failed", "Stopped", result.messageId);
    }
  }
  expect(requests.size).toBe(0);
  return { log, foreground };
}

const complete = { type: "complete", reason: "stop" } as const;
const cancelled = { type: "incomplete", reason: "cancelled" } as const;
const failed = { type: "incomplete", reason: "error" } as const;
const running = { type: "running" } as const;

function turn(n: number, question: string, answer: string | ChatPart[], status: ChatMessage["status"] = complete) {
  const id = `T${n}:user`;
  const parts = typeof answer === "string" ? [{ kind: "text", text: answer, messageId: `T${n}:agent:0` }] : answer;
  return [
    { role: "user", id, parts: [{ kind: "text", text: question }] },
    { role: "assistant", turnId: id, parts, status },
  ];
}

const reply = (n: number): ChatPart => ({ kind: "text", text: "Reply", messageId: `T${n}:agent:1` });
const answer: ChatPart = { kind: "text", text: "Public answer", messageId: "T1:agent:4" };
const queued = turn(2, "Two", [reply(2)]);
const history = Array.from({ length: 101 }, (_, i) => i + 1);
const recovered = turn(1, "Once", "Recovered");
const scenarios = {
  "unknown-result": turn(1, "Do it", [
    { kind: "tool", id: "T1:tool:0", title: "write", status: "failed", outcome: "unknown", input: {},
      output: "The turn ended before this call reported its result; it may have taken effect." },
    { kind: "text", text: "Reply", messageId: "T1:agent:3" },
    { kind: "text", messageId: "T1:notice",
      text: "Some tool calls may have taken effect without a confirmed result; check them before repeating this request." },
  ]),
  "two-sockets": [...turn(1, "One", [reply(1)]), ...queued],
  "missed-before-next": [...turn(1, "A", "Answer A"), ...turn(2, "B", "Answer B")],
  "direct-retry": turn(1, "Once", "Answer"),
  "retry-behind-open": [...turn(1, "Current", "Live"), ...turn(2, "Old", "History")],
  "stop-running": turn(1, "Still queued", [], cancelled),
  "stop-pending": turn(1, "Pending", [], cancelled),
  "cancel-queued": [...turn(1, "Active", []), ...turn(2, "Cancel queued", [], cancelled)],
  failure: [...turn(1, "One", [{ kind: "text", text: "Agent runtime failed.", messageId: "T1:error" }], failed), ...queued],
  projections: turn(1, "Lookup", [{ kind: "tool", id: "T1:tool:1", title: "Tool", status: "completed" }, answer]),
  "retry-open": turn(1, "Once", "Reply"),
  "retry-settled": turn(1, "Once", "Reply"),
  resume: turn(1, "Parts", [
    { kind: "tool", id: "T1:tool:2", title: "Tool", status: "completed" },
    { kind: "text", text: "Reply", messageId: "T1:agent:9" },
  ]),
  batches: history.flatMap((i) => turn(i, `Question ${i}`, `Answer ${i}`)),
  reattach: turn(1, "Once", [{ kind: "tool", id: "T1:tool:0", title: "Tool", status: "pending" }], running),
  "observer-reset": recovered,
  "prompt-reset": recovered,
  "resume-reset": recovered,
  "idle-missed": [...turn(1, "First", "Earlier"), ...turn(2, "Next", "Later")],
  "deleted-echo": [...turn(2, "X", "Answer X"), ...turn(3, "Y", "Answer Y")],
};

test.each(Object.entries(scenarios))("replays %s through the v2 reducers", async (name, expected) => {
  const { default: frames }: { default: Frame[] } = await import(`./__fixtures__/acp-wire/${name}.json`);
  const sockets = new Set(frames.map((frame) => frame.socket));
  expect(sockets.has("A")).toBe(true);
  const logs = new Map<string, ChatMessage[]>();
  for (const socket of sockets) {
    const events = frames.filter((frame) => frame.socket === socket);
    const { log, foreground } = replay(events);
    logs.set(socket, log);
    if (events.some((frame) => "close" in frame)) {
      expect(log).toEqual([]);
      expect(foreground).toEqual(name === "deleted-echo" ? ["T1"] : []);
      continue;
    }
    const transcript = name === "projections" && socket === "B" ? turn(1, "Lookup", [
      { kind: "reasoning", messageId: "T1:agent:0", text: "Private thought" },
      { kind: "tool", id: "T1:tool:1", title: "lookup", status: "completed", input: { query: "one" }, output: "Private output" },
      answer,
    ]) : expected;
    expect(log.map(({ role, id, turnId, parts, status }) =>
      role === "user" ? { role, id, parts } : { role, turnId, parts, status })).toEqual(transcript);
    const sequence = transcript.flatMap((entry) => entry.turnId ? [entry.turnId.split(":")[0], undefined] : []);
    if (name === "reattach") expect(foreground).toEqual([undefined, "T1", "T1"]);
    else {
      if (name === "resume" && socket === "C") sequence.push(...sequence);
      const initialIdle = socket === "A" && ["resume", "missed-before-next", "idle-missed"].includes(name)
        || socket === "B" && ["two-sockets", "failure"].includes(name);
      if (initialIdle) sequence.unshift(undefined);
      expect(foreground).toEqual(sequence);
    }
  }
  if (name === "deleted-echo" || name.endsWith("-reset")) {
    expect(frames).toContainEqual({ socket: "A", close: 1011 });
    expect(logs.get("B")).toBeDefined();
    expect(logs.get("B")).toEqual(logs.get("C"));
  }
});
