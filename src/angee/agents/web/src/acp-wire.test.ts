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
      | { method: "session/resume"; id: number; params: { sessionId: string; replayFrom?: object } }
      | { method: "initialize" | "session/new" | "session/cancel"; id?: number; params: unknown } }
  | { dir: "in"; message: { method: "session/update"; params: UpdateSessionNotification }
      | { id: number; result?: { messageId?: string; _meta?: { angee?: { settled?: string } } }; error?: { data: { code: string } } } }
);

// A second attachment can keep the socket alive. Follow the conversation the client writes to.
function boundSession(frames: Frame[]) {
  let resumed: string | undefined;
  for (const frame of frames) {
    if (!("dir" in frame) || frame.dir !== "out") continue;
    if (frame.message.method === "session/prompt") return frame.message.params.sessionId;
    if (frame.message.method === "session/resume") resumed ??= frame.message.params.sessionId;
  }
  if (!resumed) throw new Error("No session selected");
  return resumed;
}

function replay(frames: Frame[]) {
  const sessionId = boundSession(frames);
  let session = emptySession;
  let log: ChatMessage[] = [];
  let replaying: { id: number; log: ChatMessage[] } | undefined;
  let afterReplay: ChatMessage[] | undefined;
  let revoked = false;
  const requests = new Map<number, string>();
  const foreground: (string | undefined)[] = [];
  const stopping: boolean[] = [];
  for (const frame of frames) {
    if ("connect" in frame) continue;
    if ("close" in frame) {
      expect(frame.close).toBe(1011);
      // Interrupt unanswered sends before unloading the native transcript.
      const pending = new Set(requests.values());
      log = log.map((entry) => pending.has(entry.id)
        ? { ...entry, optimistic: false, deliveryFailed: true } : entry).filter((entry) => entry.deliveryFailed);
      replaying = undefined;
      session = emptySession;
      requests.clear();
    } else if ("local" in frame) {
      requests.set(frame.request, frame.message);
      log = [...log, { role: "user", id: frame.message, optimistic: true, parts: [] }];
    } else if (frame.dir === "out") {
      const { method, id, params } = frame.message;
      if (method === "session/resume" && params.sessionId === sessionId && params.replayFrom) {
        replaying = { id, log: [] };
        session = emptySession;
      }
      if (method !== "session/prompt") continue;
      const local = requests.get(id);
      if (!local) throw new Error(`Missing optimistic marker for request ${id}`);
      const key = jsonObjectFromUnknown(params._meta?.angee)?.idempotencyKey;
      const parts = params.prompt.flatMap<ChatPart>((block) => ContentBlock.isText(block) ? [{ kind: "text", text: block.text }] : []);
      log = log.map((entry) => entry.id === local
        ? { ...entry, parts, draftKey: typeof key === "string" ? key : undefined } : entry);
    } else if ("method" in frame.message) {
      if (frame.message.method !== "session/update") continue;
      const { params } = frame.message;
      if (params.sessionId !== sessionId) continue;
      if (sessionAccessChange(params) === "revoked") {
        revoked = true;
        replaying = undefined;
        log = [];
        session = emptySession;
        continue;
      }
      const note = { protocolVersion: 2 as const, params };
      session = foldIntoSession(session, note);
      const folded = foldIntoLog(replaying?.log ?? log, note, "Failed", "Stopped");
      if (replaying) replaying.log = folded;
      else log = folded;
      if (SessionUpdate.isStateUpdate(params.update)) {
        foreground.push(session.foregroundTurnId);
        stopping.push(session.stopping);
        const active = folded.filter((entry) => entry.status?.type === "running");
        expect(active.map((entry) => entry.turnId)).toEqual(session.foregroundTurnId ? [`${session.foregroundTurnId}:user`] : []);
      }
    } else {
      const { id, result, error } = frame.message;
      if (replaying?.id === id) {
        expect(error).toBeUndefined();
        log = [...replaying.log, ...log.filter((entry) => entry.deliveryFailed)];
        afterReplay = log;
        replaying = undefined;
        continue;
      }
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
  expect(replaying).toBeUndefined();
  return { log, foreground, stopping, afterReplay, revoked };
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
const cancelledQueue = [...turn(1, "Active", []), ...turn(2, "Cancel queued", [], cancelled)];
const firstQueued = turn(1, "One", [reply(1)]);
const progress = { kind: "tool", id: "T2:tool:0", title: "Private tool", status: "pending" } as const;
const unknown = { kind: "tool", id: "T1:tool:0", status: "failed", outcome: "unknown",
  output: "The turn ended before this call reported its result; it may have taken effect." } as const;
const notice = { kind: "text", messageId: "T1:notice",
  text: "Some tool calls may have taken effect without a confirmed result; check them before repeating this request." } as const;
const scenarios = {
  "unknown-result": turn(1, "Do it", [
    { ...unknown, title: "write", input: {} },
    { kind: "text", text: "Reply", messageId: "T1:agent:3" },
    notice,
  ]),
  stopping: turn(1, "Stop during lookup", [{ ...unknown, title: "lookup", input: { query: "one" } }, notice], cancelled),
  "two-sockets": [...firstQueued, ...queued],
  "resume-queued": [...firstQueued, ...turn(2, "Two", [
    { ...progress, status: "failed", output: "The turn ended before this call took effect." },
    { kind: "text", text: "Reply", messageId: "T2:agent:3" },
  ])],
  "missed-before-next": [...turn(1, "A", "Answer A"), ...turn(2, "B", "Answer B")],
  "direct-retry": turn(1, "Once", "Answer"),
  "retry-behind-open": [...turn(1, "Current", "Live"), ...turn(2, "Old", "History")],
  "stop-running": turn(1, "Still queued", [], cancelled),
  "stop-pending": turn(1, "Pending", [], cancelled),
  "cancel-queued": cancelledQueue,
  "cancel-queued-snapshot": cancelledQueue,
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
  "response-reset": recovered,
  "resume-reset": recovered,
  "idle-missed": [...turn(1, "First", "Earlier"), ...turn(2, "Next", "Later")],
  "deleted-echo": [...turn(2, "X", "Answer X"), ...turn(3, "Y", "Answer Y")],
  "deleted-echo-queued": [...turn(1, "First", "Answer First"), ...turn(3, "X", "Answer X"), ...turn(4, "Y", "Answer Y")],
};

test.each(Object.entries(scenarios))("replays %s through the v2 reducers", async (name, expected) => {
  const { default: frames }: { default: Frame[] } = await import(`./__fixtures__/acp-wire/${name}.json`);
  const sockets = new Set(frames.map((frame) => frame.socket));
  expect(sockets.has("A")).toBe(true);
  // Reset scripts reconnect A as B. C is the independent clean replay.
  const reset = name.startsWith("deleted-echo") || name.endsWith("-reset");
  if (reset) {
    expect([...sockets]).toEqual(["A", "B", "C"]);
    expect(frames).toContainEqual({ socket: "A", close: 1011 });
    sockets.delete("B");
  }
  const clean = reset ? replay(frames.filter((frame) => frame.socket === "C")) : undefined;
  for (const socket of sockets) {
    const reconnect = reset && socket === "A";
    const events = frames.filter((frame) => frame.socket === socket || (reconnect && frame.socket === "B"));
    const { log, foreground, stopping, afterReplay, revoked } = socket === "C" && clean ? clean : replay(events);
    if (reconnect && clean) {
      expect(log, "after 1011 the transcript equals a clean replay").toEqual(clean.log);
      if (name === "prompt-reset" || name === "response-reset") {
        expect(afterReplay).toEqual([...clean.log, {
          id: "O1", role: "user", optimistic: false, deliveryFailed: true, draftKey: "K1",
          parts: [{ kind: "text", text: "Once" }],
        }]);
      }
    }
    let transcript = expected;
    if (name === "resume-queued" && socket === "A") transcript = [...firstQueued, ...turn(2, "Two", [progress], running)];
    if (name === "projections" && socket === "B") transcript = turn(1, "Lookup", [
      { kind: "reasoning", messageId: "T1:agent:0", text: "Private thought" },
      { kind: "tool", id: "T1:tool:1", title: "lookup", status: "completed", input: { query: "one" }, output: "Private output" },
      answer,
    ]);
    expect(log.map(({ role, id, turnId, parts, status }) =>
      role === "user" ? { role, id, parts } : { role, turnId, parts, status })).toEqual(transcript);
    const sequence = transcript.flatMap((entry) => {
      if (!entry.turnId) return [];
      const id = entry.turnId.split(":")[0];
      return entry.status?.type === "running" ? [id] : [id, undefined];
    });
    if (revoked || (name === "resume" && socket === "C")) sequence.push(...sequence);
    const initialIdle = socket === "A" && ["resume", "missed-before-next", "idle-missed"].includes(name)
      || socket === "B" && ["two-sockets", "failure"].includes(name);
    if (initialIdle) sequence.unshift(undefined);
    if (reconnect && name.startsWith("deleted-echo")) sequence.unshift("T1");
    if (name === "stop-running" || (name === "stopping" && socket === "A")) {
      sequence.unshift("T1");
      const index = events.findLastIndex((frame) => "dir" in frame && frame.dir === "in" && "method" in frame.message
        && SessionUpdate.isStateUpdate(frame.message.params.update) && frame.message.params.update.state === "running");
      expect(index).toBeGreaterThan(0);
      // Old clients fold the extra running into the same assistant, including its live tool parts.
      const before = replay(events.slice(0, index)).log;
      expect(replay(events.slice(0, index + 1)).log).toEqual(before);
      expect(log).toEqual(replay(events.filter((_, i) => i !== index)).log);
      expect(stopping).toEqual([false, true, false]);
    } else if (name === "stopping") expect(stopping).toEqual([true, false]);
    expect(foreground).toEqual(sequence);
  }
});
