// Folds stored turns of an imported conversation into the live chat's message log.

import type { SessionNotification } from "@agentclientprotocol/sdk";
import type { DocumentType } from "@angee/gql/console";

import { foldIntoLog, type ChatMessage } from "./acp-log";
import type { RecordedTurnsDocument } from "./documents";

type Update = SessionNotification["update"];
export type RecordedTurn = DocumentType<typeof RecordedTurnsDocument>["agent_turns"][number];

/** Replay each turn's prompt and updates through the reducer that replays a live session. */
export function recordedLog(sessionId: string, turns: readonly RecordedTurn[], compacted: string): ChatMessage[] {
  const log = turns.flatMap((turn) => turnUpdates(turn, compacted)).reduce<ChatMessage[]>(
    (current, update) => foldIntoLog(current, { protocolVersion: 1, params: { sessionId, update } }), [],
  );
  // Nothing here is running, so a call without a result reads as interrupted.
  return log.map((message) => message.role === "assistant"
    ? { ...message, status: { type: "complete", reason: "stop" } } : message);
}

function turnUpdates(turn: RecordedTurn, compacted: string): Update[] {
  const text = (sessionUpdate: "user_message_chunk" | "agent_message_chunk" | "agent_thought_chunk", value: string): Update =>
    ({ sessionUpdate, content: { type: "text", text: value } });
  // The server stores this journal in the ACP v1 update vocabulary.
  const updates: Update[] = Array.isArray(turn.updates) ? turn.updates : [];
  if (String(turn.kind).toLowerCase() === "compaction") {
    return [text("agent_message_chunk", compacted), text("agent_thought_chunk", turn.prompt), ...updates];
  }
  return turn.prompt ? [text("user_message_chunk", turn.prompt), ...updates] : updates;
}
