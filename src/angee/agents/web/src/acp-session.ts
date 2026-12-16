// The pure ACP→session-state reducer: folds the latent `session/update` notifications that
// describe the live session itself — not the message transcript — into an immutable snapshot
// the chat runtime exposes outside the message log. Kept free of React and assistant-ui so
// the fold rules are unit-testable on their own (see `acp-session.test.ts`); `useAcpRuntime`
// owns the socket and holds this snapshot as state. `acp-log` owns the transcript; this owns
// foreground state and available commands.

import type { AvailableCommand, SessionConfigOption, SessionInfo, SessionNotification } from "@agentclientprotocol/sdk";
import { SessionUpdate, StateUpdate, type UpdateSessionNotification } from "@agentclientprotocol/sdk/experimental/v2";
import { isJsonObject, jsonObjectFromUnknown } from "@angee/ui";

import { ACP_META_NAMESPACE, v2ConfigOptions, type AcpNotification } from "./acp-client";

export const DEFAULT_CWD = "/workspace";

export type AcpSessionCreation = "first-send" | "new";

/** Session navigation consumes ACP facts and commands; the host Query cache owns the list. */
export interface AcpSessionNavigation {
  currentId: string | null;
  currentCwd?: string;
  native: boolean;
  /** Restore rejected this selection; the route can remove the stale id. */
  unavailableId?: string;
  available: boolean;
  ready: boolean;
  canCreate: boolean;
  items: readonly SessionInfo[];
  loading: boolean;
  error: string | null;
  hasMore: boolean;
  fetching: boolean;
  loadMore: () => void;
  /** Select a saved session or clear the selection to a local draft. */
  select: (id: string | null, cwd?: string) => boolean;
  /** Return the bound id when creation completes in the current runtime. */
  create: () => Promise<string | null>;
  refresh: () => void;
}

/** A snapshot of the live session's latent state, held outside the message transcript. */
export interface AcpSession {
  /** The agent's advertised slash commands, from `available_commands_update`. */
  availableCommands: AvailableCommand[];
  configOptions: readonly SessionConfigOption[];
  /** v2 foreground work; v1 work is bound to the prompt response instead. */
  state: "idle" | "running" | "requires_action";
  /** Public id of the foreground server turn, independent of transcript message ids. */
  foregroundTurnId?: string;
  /** The server observed a cooperative Stop on this running turn. */
  stopping: boolean;
}

/** The session state before the agent advertises anything. */
export const emptySession: AcpSession = { availableCommands: [], configOptions: [], state: "idle", stopping: false };

/** Native session-info signals invalidate the record projection and attachment. */
export function sessionAccessChange(note: SessionNotification | UpdateSessionNotification): "changed" | "revoked" | undefined {
  const update = note.update;
  if (update.sessionUpdate !== "session_info_update") return;
  const metadata = jsonObjectFromUnknown(update._meta)?.[ACP_META_NAMESPACE];
  if (!isJsonObject(metadata)) return;
  const { access } = metadata;
  if (access === "changed" || access === "revoked") return access;
}

/**
 * Fold one session update into `session`, returning a NEW snapshot when it carries latent
 * session state, or the SAME reference otherwise (mirroring `foldIntoLog`'s no-op skip, so
 * the store bails on `Object.is` and does not re-render).
 */
export function foldIntoSession(session: AcpSession, note: AcpNotification): AcpSession {
  const update = note.params.update;
  if (note.protocolVersion === 1 && note.params.update.sessionUpdate === "config_option_update") {
    return { ...session, configOptions: note.params.update.configOptions };
  }
  if (note.protocolVersion === 2 && SessionUpdate.isConfigOptionUpdate(note.params.update)) {
    return { ...session, configOptions: v2ConfigOptions(note.params.update.configOptions) };
  }
  if (SessionUpdate.isAvailableCommandsUpdate(update)) {
    return { ...session, availableCommands: update.availableCommands.map(({ name, description }) => ({ name, description })) };
  }
  if (SessionUpdate.isStateUpdate(update)) {
    if (StateUpdate.isIdle(update)) return { ...session, state: "idle", foregroundTurnId: undefined, stopping: false };
    if (StateUpdate.isRunning(update)) {
      const meta = jsonObjectFromUnknown(update._meta?.[ACP_META_NAMESPACE]);
      return { ...session, state: "running", foregroundTurnId: typeof meta?.turnId === "string" ? meta.turnId : undefined,
        stopping: meta?.stopping === true };
    }
    if (StateUpdate.isRequiresAction(update)) return { ...session, state: "requires_action" };
  }
  return session;
}
