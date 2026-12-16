// The pure ACP→transcript reducer: folds `session/update` notifications into an
// immutable message log the chat runtime hands to assistant-ui. The conversion boundary
// lives here too so both ACP transports share one exhaustive ChatPart mapping.

import { ExportedMessageRepository, type ThreadMessageLike } from "@assistant-ui/react";
import { jsonObjectFromUnknown, jsonValueFromUnknown, type JsonObject, type JsonValue } from "@angee/ui";
import type { SessionNotification } from "@agentclientprotocol/sdk";
import { ContentBlock, SessionUpdate, StateUpdate, type ContentBlock as Content, type ToolCallContent, type ToolCallUpdate, type UpdateSessionNotification } from "@agentclientprotocol/sdk/experimental/v2";
import { ACP_TURN_FAILED, type AcpNotification } from "./acp-client";

export const ACP_SOURCES_META_KEY = "angee/sources";

/** Viewer-authorized message parts in arrival order. */
export type ChatPart = (
  | { kind: "text" | "reasoning"; text: string }
  | { kind: "image"; image: string; filename?: string }
  | {
      kind: "tool";
      id: string;
      title?: string;
      name?: string;
      status: string;
      outcome?: "unknown";
      input?: JsonValue;
      output?: unknown;
      content?: ToolCallContent[];
      sources?: JsonObject;
    }) & { messageId?: string };

/** A chat message held in the external store: a role and its ordered parts. */
export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  parts: ChatPart[];
  optimistic?: boolean;
  deliveryFailed?: boolean;
  draftKey?: string;
  /** Normalized view carried by this runtime's sent prompt; replay may omit it. */
  sentContext?: { sessionId: string; view: JsonObject };
  failed?: boolean;
  /** The latest foreground output was a full message containing readable text. */
  hasReadableMessage?: boolean;
  turnId?: string;
  status?: ThreadMessageLike["status"];
}

/**
 * Fold one session update into `log`, returning a NEW array with fresh objects for
 * affected messages, so assistant-ui re-renders the stream. An
 * update that changes nothing returns `log` unchanged, avoiding a needless re-render.
 */
export function foldIntoLog(log: ChatMessage[], notification: AcpNotification, failedMessage = "", stoppedMessage = ""): ChatMessage[] {
  if (notification.protocolVersion === 2) return foldV2(log, notification.params, failedMessage, stoppedMessage);
  const note = notification.params;
  // v1 history replay reports user prompts as chunks without message ids.
  if (note.update.sessionUpdate === "user_message_chunk") {
    const content = note.update.content;
    const last = log.at(-1);
    if (last?.optimistic) return log;
    const user: ChatMessage = last?.role === "user" ? last : { id: `user-${log.length}`, role: "user", parts: [] };
    const parts = appendContent(user.parts, content);
    if (parts === user.parts) return log;
    const next = { ...user, parts };
    return last === user ? [...log.slice(0, -1), next] : [...log, next];
  }
  const last = log[log.length - 1];
  const isAssistant = last !== undefined && last.role === "assistant";
  const base: ChatMessage = isAssistant
    ? last
    : { id: assistantMessageId(log, note), turnId: log.findLast((message) => message.role === "user")?.id, role: "assistant", parts: [] };
  const next = applyUpdate(base, note.update);
  if (next === base) return log;
  return isAssistant ? [...log.slice(0, -1), next] : [...log, next];
}

/** Derive the assistant id from its turn's user id, keeping re-folds stable. */
function assistantMessageId(log: ChatMessage[], note: SessionNotification): string {
  for (let index = log.length - 1; index >= 0; index -= 1) {
    const message = log[index];
    if (message?.role === "user") {
      return `assistant-${message.id.replace(/^user-/, "")}`;
    }
  }
  return `assistant-${note.sessionId}`;
}

/** Convert one chat message into assistant-ui's thread shape. */
export function convertMessage(message: ChatMessage): ThreadMessageLike {
  const content: ThreadMessageLike["content"] = message.parts.map((part) => {
    switch (part.kind) {
      case "text":
      case "reasoning":
        return { type: part.kind, text: part.text };
      case "image":
        return { type: "image" as const, image: part.image, filename: part.filename };
      case "tool": {
        const output = part.output ?? undefined;
        const blocks = part.content?.length ? part.content : undefined;
        return {
          type: "tool-call" as const,
          toolCallId: part.id,
          toolName: part.title || part.name || "",
          args: { status: part.status, outcome: part.outcome ?? null, sources: part.sources ?? null, input: part.input ?? null },
          argsText: "",
          result: output === undefined ? blocks : blocks ? { output, content: blocks } : output,
          isError: part.status === "failed" && part.outcome !== "unknown",
        };
      }
      default: {
        const exhaustive: never = part;
        return exhaustive;
      }
    }
  });
  return { id: message.id, role: message.role, status: message.status,
    metadata: { custom: { acpDeliveryFailed: message.deliveryFailed === true, acpTurnFailed: message.failed === true } },
    content };
}

/** Build a native snapshot so messages absent from the ACP log are removed from all branches. */
export function convertLog(log: ChatMessage[], running: boolean): ExportedMessageRepository {
  return ExportedMessageRepository.fromBranchableArray(log.map((entry, index) => {
    const message = convertMessage(entry);
    // V1 relies on the runtime's running state; v2 supplies per-turn status.
    const active = running && index === log.length - 1 && entry.role === "assistant" && !entry.status;
    return { parentId: log[index - 1]?.id ?? null, message: active ? { ...message, status: { type: "running" } } : message };
  }));
}

/**
 * Apply one session update to `assistant`, returning a new message — text chunks
 * coalesce into the trailing part, tool calls upsert by id, all immutably — or the same
 * reference when the update is not rendered.
 */
function applyUpdate(assistant: ChatMessage, update: SessionNotification["update"]): ChatMessage {
  switch (update.sessionUpdate) {
    case "agent_message_chunk":
    case "agent_thought_chunk":
      return update.content.type === "text"
        ? { ...assistant, parts: appendText(assistant.parts, update.content.text, undefined,
          update.sessionUpdate === "agent_thought_chunk" ? "reasoning" : "text") }
        : assistant;
    // ACP agents (e.g. Claude Code) may emit `tool_call` more than once for the same id,
    // then `tool_call_update`s for status. Both upsert
    // by id so a re-sent call refreshes its part instead of appending a duplicate — which
    // assistant-ui rejects as a duplicate `toolCallId` key. `tool_call` creates the part
    // when new; `tool_call_update` only touches one that already exists.
    case "tool_call":
      return { ...assistant, parts: upsertToolPart(assistant.parts, update, true) };
    case "tool_call_update": {
      const parts = upsertToolPart(assistant.parts, update, false);
      return parts === assistant.parts ? assistant : { ...assistant, parts };
    }
    default:
      return assistant;
  }
}

/** Keep the authoritative echo and drop failed copies. A conflict has no id for the edit. */
export function reconcileUserMessage(log: ChatMessage[], optimisticId: string, messageId: string | null): ChatMessage[] {
  const local = log.find((message) => message.id === optimisticId);
  const accepted = messageId === null || log.some((message) => message.id === messageId)
    ? log.filter((message) => message.id !== optimisticId).map((message) =>
      message.id === messageId && local?.sentContext ? { ...message, sentContext: local.sentContext } : message)
    : log.map((message) => message.id === optimisticId ? { ...message, id: messageId } : message);
  return local?.draftKey ? accepted.filter((message) => !message.deliveryFailed || message.draftKey !== local.draftKey) : accepted;
}

/** Settle the identified turn; queued user echoes never determine failure attribution. */
export function settleLog(log: ChatMessage[], stopReason: string, failedMessage: string, stoppedMessage: string, turnId: string): ChatMessage[] {
  const base = assistantForTurn(log, turnId);
  const index = log.findIndex((message) => message.id === base.id);
  if (base.status?.type === "incomplete" || base.status?.type === "complete") return log;
  const status: ThreadMessageLike["status"] = stopReason === "end_turn" ? { type: "complete", reason: "stop" }
    : { type: "incomplete", reason: stopReason === "cancelled" ? "cancelled" : "error" };
  const failed = stopReason === ACP_TURN_FAILED;
  const text = failed ? base.hasReadableMessage ? "" : failedMessage : stopReason !== "end_turn" && stopReason !== "cancelled" ? stoppedMessage : "";
  const next = { ...base, status, failed, parts: text ? [...base.parts, { kind: "text" as const, text }] : base.parts };
  if (index >= 0) return log.map((message, position) => position === index ? next : message);
  return text ? insertAssistant(log, next) : log;
}

function assistantForTurn(log: ChatMessage[], turnId: string): ChatMessage {
  return log.find((message) => message.role === "assistant" && message.turnId === turnId)
    ?? { id: `assistant-${turnId}`, role: "assistant", turnId, parts: [] };
}

function insertAssistant(log: ChatMessage[], assistant: ChatMessage): ChatMessage[] {
  const userIndex = log.findIndex((message) => message.id === assistant.turnId);
  return userIndex < 0 ? [...log, assistant] : [...log.slice(0, userIndex + 1), assistant, ...log.slice(userIndex + 1)];
}

function foldV2(log: ChatMessage[], note: UpdateSessionNotification, failedMessage: string, stoppedMessage: string): ChatMessage[] {
  const update = note.update;
  // Ordered running/output/idle brackets own attribution, including on replay.
  // Queued user echoes leave the foreground entry in place until idle settles it.
  const foreground = log.find((message) => message.role === "assistant" && message.status?.type === "running");
  if (SessionUpdate.isStateUpdate(update)) {
    if (StateUpdate.isIdle(update)) return update.stopReason && foreground?.turnId
      ? settleLog(log, update.stopReason, failedMessage, stoppedMessage, foreground.turnId) : log;
    if (!StateUpdate.isRunning(update) && !StateUpdate.isRequiresAction(update)) return log;
    const oldest = log.find((message) => message.role === "user" && !message.optimistic && !message.deliveryFailed
      && !log.some((assistant) => assistant.turnId === message.id && (assistant.status?.type === "complete" || assistant.status?.type === "incomplete")));
    const base = foreground ?? (oldest ? assistantForTurn(log, oldest.id) : undefined);
    if (!base) return log;
    const next = { ...base, hasReadableMessage: false, status: { type: "running" as const } };
    return log.some((message) => message.id === base.id) ? log.map((message) => message.id === base.id ? next : message) : insertAssistant(log, next);
  }
  const user = SessionUpdate.isUserMessage(update) || SessionUpdate.isUserMessageChunk(update);
  const thought = SessionUpdate.isAgentThought(update) || SessionUpdate.isAgentThoughtChunk(update);
  if (user || thought || SessionUpdate.isAgentMessage(update) || SessionUpdate.isAgentMessageChunk(update)) {
    const base = user ? log.find((message) => message.id === update.messageId) ?? { id: update.messageId, role: "user" as const, parts: [] }
      : foreground ?? log.find((message) => message.role === "assistant" && message.parts.some((part) => part.messageId === update.messageId));
    if (!base) return log;
    let parts = base.optimistic ? [] : base.parts;
    const messageId = user ? undefined : update.messageId;
    const kind = thought ? "reasoning" : "text";
    if (SessionUpdate.isUserMessageChunk(update) || SessionUpdate.isAgentMessageChunk(update) || SessionUpdate.isAgentThoughtChunk(update)) {
      parts = appendContent(parts, update.content, messageId, kind);
    } else if (update.content !== undefined) {
      const replacement = (update.content ?? []).reduce<ChatPart[]>((acc, block) => appendContent(acc, block, messageId, kind), []);
      const position = parts.findIndex((part) => part.messageId === update.messageId);
      const retained = user ? [] : parts.filter((part) => part.messageId !== update.messageId);
      const at = position < 0 ? retained.length : position;
      parts = [...retained.slice(0, at), ...replacement, ...retained.slice(at)];
    }
    const next = { ...base, optimistic: false, parts, ...(!user ? {
      hasReadableMessage: SessionUpdate.isAgentMessage(update) && (update.content ?? []).some((block) => ContentBlock.isText(block) && block.text.trim() !== ""),
    } : {}) };
    const index = log.findIndex((message) => message.id === base.id);
    // The echo places acceptance in the ordered stream; an earlier local draft
    // must not jump ahead of a prompt already accepted from another tab.
    if (user && base.optimistic) return [...log.filter((message) => message.id !== base.id), next];
    if (index >= 0) return log.map((message, position) => position === index ? next : message);
    if (!user) return insertAssistant(log, next);
    const assistant = log.findIndex((message) => message.turnId === update.messageId);
    return assistant < 0 ? [...log, next] : [...log.slice(0, assistant), next, ...log.slice(assistant)];
  }
  const chunk = SessionUpdate.isToolCallContentChunk(update);
  if (chunk || SessionUpdate.isToolCallUpdate(update)) {
    const existing = log.find((message) => message.role === "assistant" && message.parts.some((part) => part.kind === "tool" && part.id === update.toolCallId));
    const base = existing ?? foreground;
    if (!base) return log;
    const parts = chunk
      ? upsertToolPart(base.parts, { toolCallId: update.toolCallId }, false, update.content)
      : upsertToolPart(base.parts, update, true);
    if (parts === base.parts) return log;
    const next = { ...base, parts, hasReadableMessage: false };
    return log.map((message) => message.id === base.id ? next : message);
  }
  return log;
}

function appendContent(parts: ChatPart[], block: Content, messageId?: string, kind: "text" | "reasoning" = "text"): ChatPart[] {
  if (ContentBlock.isText(block)) return appendText(parts, block.text, messageId, kind);
  if (kind === "text" && ContentBlock.isImage(block)) return [...parts, { kind: "image", image: `data:${block.mimeType};base64,${block.data}`, ...(messageId ? { messageId } : {}) }];
  return parts;
}

/** Coalesce adjacent text of the same kind and message id. */
function appendText(parts: ChatPart[], text: string, messageId?: string, kind: "text" | "reasoning" = "text"): ChatPart[] {
  if (!text) return parts;
  const last = parts[parts.length - 1];
  if (last?.kind === kind && last.messageId === messageId) {
    return [...parts.slice(0, -1), { ...last, text: last.text + text }];
  }
  return [...parts, { kind, text, ...(messageId ? { messageId } : {}) }];
}

type ToolPart = Extract<ChatPart, { kind: "tool" }>;

/** Shared ACP tool patch fields. The optional programmatic name is native to v2. */
type ToolUpdateFields = Pick<ToolCallUpdate, "toolCallId" | "title" | "name" | "status" | "rawInput" | "rawOutput" | "content" | "_meta">;

/** Keep the first part position for each tool id and apply native patch or append semantics. */
function upsertToolPart(parts: ChatPart[], update: ToolUpdateFields, create: boolean, chunk?: ToolCallContent): ChatPart[] {
  const position = parts.findIndex((part) => part.kind === "tool" && part.id === update.toolCallId);
  const existing = parts[position];
  if (existing?.kind !== "tool") return create ? [...parts, mergeToolPart(undefined, update)] : parts;
  const next = chunk === undefined ? mergeToolPart(existing, update) : { ...existing, content: [...existing.content ?? [], chunk] };
  return [...parts.slice(0, position), next, ...parts.slice(position + 1)];
}

/** Omitted ACP fields keep their previous value. Null clears the corresponding field. */
function mergeToolPart(existing: ToolPart | undefined, update: ToolUpdateFields): ToolPart {
  const sources = update._meta?.[ACP_SOURCES_META_KEY];
  const outcome = update._meta?.["angee/outcome"];
  return {
    kind: "tool",
    id: update.toolCallId,
    title: update.title === undefined ? existing?.title : update.title ?? undefined,
    name: update.name === undefined ? existing?.name : update.name ?? undefined,
    status: update.status === undefined ? existing?.status ?? "pending" : update.status ?? "pending",
    input: update.rawInput === undefined ? existing?.input : jsonValueFromUnknown(update.rawInput),
    output: update.rawOutput === undefined ? existing?.output : update.rawOutput,
    content: update.content === undefined ? existing?.content : update.content ?? undefined,
    outcome: update._meta === null ? undefined : outcome === undefined ? existing?.outcome : outcome === "unknown" ? outcome : undefined,
    sources: update._meta === null ? undefined : sources === undefined ? existing?.sources : jsonObjectFromUnknown(sources),
  };
}
