// One assistant-ui runtime over the SDK native v1 and v2 ACP clients.
import * as React from "react";
import { createMessageQueue, SimpleImageAttachmentAdapter, useExternalStoreRuntime, type AppendMessage, type CompleteAttachment, type ThreadMessage } from "@assistant-ui/react";
import type { AvailableCommand, ContentBlock, McpServer, PromptCapabilities, RequestPermissionResponse, SessionConfigOption } from "@agentclientprotocol/sdk";
import { holdsPermission, refineResourceName, useModelMetadata, type Row } from "@angee/metadata";
import { useOne, type BaseRecord } from "@refinedev/core";
import * as v from "valibot";
import { failedWriteOutcome, invalidateAuthoredQueries, refineFieldsFromPaths, stableKey, useActiveDataProviderName, useAuthoredMutation, useInfiniteQuery, useQueryClient, type AuthoredMutate } from "@angee/refine";
import { useIdempotencyDraftOwner, useIdempotencyKeys, useLatestRef, useRuntimeViewAs } from "@angee/ui";
import type { DocumentType } from "@angee/gql/console";

import { ACP_META_NAMESPACE, configSelectChoices, connectAcp, isAcpKeyConflict, isAcpResourceNotFound, isSessionToolOption, selectSessionModel, sessionModelOption, type AcpClient, type AcpNotification, type AcpPermissionRequest } from "./acp-client";
import { convertLog, foldIntoLog, reconcileUserMessage, settleLog, type ChatMessage, type ChatPart } from "./acp-log";
import { DEFAULT_CWD, emptySession, foldIntoSession, sessionAccessChange, type AcpSession, type AcpSessionCreation, type AcpSessionNavigation } from "./acp-session";
import { openAcpTransport, type AcpTransport } from "./acp-transport";
import { AGENT_SESSION_MODEL, AgentChatEndpointMutation, AgentChatEndpointSchema, RenderAgentPrompt, agentChatViewInput, type AgentChatEndpoint, type AgentChatView, type McpServerConfig } from "./documents";
import { useAgentsT } from "./i18n";

const TOKEN_REFRESH_MARGIN_MS = 60_000;
const MAX_TIMER_MS = 2_147_483_647;
const MAX_RECONNECT_MS = 30_000;
const SESSION_ACCESS_FIELDS = refineFieldsFromPaths(["id", "title", "status", "permissions"]);
type SessionListPage = Awaited<ReturnType<AcpClient["listSessions"]>>;
class EndpointError extends Error {}
export type AcpStatus = "idle" | "connecting" | "ready" | "error" | "closed";
export interface AcpPermission { id: number; protocolVersion: 1 | 2; request: AcpPermissionRequest }
type RecordOverride = { viewKey: string; attached: boolean } | null;
interface SessionBinding {
  agentId: string;
  sessionId: string | null;
  cwd: string;
  threadId: string;
  discover: boolean;
  unavailableId?: string;
  /** Locally supplied view markers awaiting a fresh authorized replay. */
  replayContext?: Map<string, NonNullable<ChatMessage["sentContext"]>>;
}
type SessionOperationKind = "send" | "new" | "select" | "configure";
interface SessionOperation {
  kind: SessionOperationKind;
  connection: AcpClient;
  binding: SessionBinding;
  onSessionCreated?: AcpRuntimeOptions["onSessionCreated"];
  interrupt?: () => void;
  newSessionUpdates?: AcpNotification[];
}

function chatDraftScope(surface: string, sessionId: string): string {
  return `agents/chat/${surface}/${sessionId}`;
}

export interface AcpRuntimeOptions {
  agentId: string;
  /** Stable across reconnects and remounts, distinct for independent composers. */
  draftSurface: string;
  view?: AgentChatView;
  /** Explicit saved session or local draft (null) at bind time, ahead of discovery. */
  knownSessionId?: string | null;
  knownSessionCwd?: string;
  protocolVersion?: 1 | 2;
  showSessions?: boolean;
  onSessionCreated?: (id: string, origin: AcpSessionCreation, previousId: string | null) => void;
}
export interface AcpRuntime {
  runtime: ReturnType<typeof useExternalStoreRuntime>;
  protocolVersion: 1 | 2 | undefined;
  status: AcpStatus;
  readOnly: boolean;
  sessionRecord: Row | null;
  sessionClosed: boolean;
  canPost: boolean;
  canCancel: boolean;
  stopping: boolean;
  canClose: boolean;
  canInspect: boolean;
  operationPending: boolean;
  sessionChanging: boolean;
  error: string | null;
  reconnect: () => void;
  mcpServers: Record<string, McpServerConfig>;
  modelHandle: string;
  configOptions: readonly SessionConfigOption[];
  configDisabled: boolean;
  configError: string | null;
  setConfigOption: (sessionId: string, configId: string, value: string | boolean) => void;
  availableCommands: readonly AvailableCommand[];
  imageSupported: boolean;
  recordAttached: boolean;
  attachRecord: () => void;
  clearRecord: () => void;
  contextScope: string | undefined;
  /** The native session bound to the present selection, including read-only participants. */
  dataAccessSessionId: string | null;
  dataAccessSessionPending: boolean;
  renderContext: () => Promise<string>;
  sessions: AcpSessionNavigation;
  permissions: readonly AcpPermission[];
  answerPermission: (id: number, optionId: string, reason?: string) => void;
}

/**
 * One ACP runtime: v1 ends with the prompt response; v2 follows state_update and
 * accepts queued prompts. Known session ids are read once per agent binding.
 * Resume/load reconnect the same session; v1 resume retains the local transcript.
 *
 * A v2 requires_action → running update closes unanswered permission dialogs
 * when another tab answered first. We release the request as cancelled, without
 * submitting a second decision. Disconnect and unmount also release requests.
 * V2 rejection reasons travel on the selected outcome as _meta.angee.reason.
 * Ordered running/output/idle brackets attribute each turn to the oldest accepted,
 * unsettled user message. Queued acceptance never changes the foreground turn.
 * V2 sends the normalized view on session creation and, while Current view is
 * attached, on each prompt as _meta.angee.context. V1 renders prompt context.
 * Both versions auto-attach a view differing from the last locally sent context,
 * consume it on send, and allow a manual override until the view changes.
 * V2 reconnect restores known sent envelopes by message identity. Replay alone
 * lacks them. An uncertain draft retains its choice whenever the same view returns.
 */
export function useAcpRuntime(options: AcpRuntimeOptions): AcpRuntime {
  const { agentId, draftSurface, view, protocolVersion, showSessions = false } = options;
  const t = useAgentsT();
  const preview = useRuntimeViewAs();
  const readOnly = Boolean(preview.pending || preview.viewAs);
  const readOnlyRef = useLatestRef(readOnly);
  const dataProviderName = useActiveDataProviderName();
  const queryClient = useQueryClient();
  const [messages, publishMessages] = React.useState<ChatMessage[]>([]);
  // The same log is available synchronously when the native queue advances
  // before React commits a render.
  const messagesRef = React.useRef(messages);
  const setMessages = React.useCallback((update: React.SetStateAction<ChatMessage[]>) => {
    messagesRef.current = typeof update === "function" ? update(messagesRef.current) : update;
    publishMessages(messagesRef.current);
  }, []);
  const [status, publishStatus] = React.useState<AcpStatus>("idle");
  const statusRef = React.useRef<AcpStatus>("idle");
  const setStatus = React.useCallback((value: AcpStatus) => {
    statusRef.current = value;
    publishStatus(value);
  }, []);
  const [error, setError] = React.useState<string | null>(null);
  const [configError, setConfigError] = React.useState<string | null>(null);
  const [v1Running, setV1Running] = React.useState(false);
  const [v1Stopping, setV1Stopping] = React.useState(false);
  const [stopRequested, setStopRequested] = React.useState<string>();
  const [operationKind, setOperationKind] = React.useState<SessionOperationKind | null>(null);
  const operationPending = operationKind !== null;
  const sessionChanging = operationKind === "new" || operationKind === "select";
  const [pendingTurn, setPendingTurn] = React.useState(false);
  const [client, setClient] = React.useState<AcpClient | null>(null);
  const [endpoint, setEndpoint] = React.useState<AgentChatEndpoint | null>(null);
  const [session, setSession] = React.useState<AcpSession>(emptySession);
  const [activeSessionId, setActiveSessionId] = React.useState<string | null>(null);
  const keys = useIdempotencyKeys();
  const draftScope = endpoint?.protocol_version === 2 && activeSessionId ? chatDraftScope(draftSurface, activeSessionId) : null;
  useIdempotencyDraftOwner(draftScope, draftSurface);
  const [checkingSession, setCheckingSession] = React.useState<string | null>(null);
  const accessRefresh = React.useRef<Promise<unknown> | null>(null);
  const nativeSession = endpoint?.session_bootstrap != null;
  const sessionResource = useModelMetadata(nativeSession ? AGENT_SESSION_MODEL : "")?.resource;
  const access = useOne<BaseRecord & Row>({
    resource: refineResourceName(sessionResource),
    id: activeSessionId ?? "",
    dataProviderName: sessionResource?.schemaName,
    errorNotification: false,
    meta: { fields: SESSION_ACCESS_FIELDS },
    queryOptions: { enabled: !readOnly && nativeSession && Boolean(sessionResource && activeSessionId) },
  });
  const sessionRecord = !readOnly && nativeSession && !access.query.isError &&
    checkingSession !== activeSessionId && access.result?.id === activeSessionId
    ? access.result : null;
  const ready = !readOnly && status === "ready";
  const canStart = ready && endpoint?.can_start === true;
  const sessionStatus = typeof sessionRecord?.status === "string" ? sessionRecord.status.toUpperCase() : null;
  const sessionClosed = sessionStatus === "CLOSED";
  const openSession = sessionStatus !== null && !sessionClosed;
  const canPost = activeSessionId === null ? canStart : ready && (!nativeSession || (openSession && holdsPermission(sessionRecord, "comment")));
  const stopping = client?.protocolVersion === 1 ? v1Stopping
    : Boolean(session.foregroundTurnId) && (session.stopping || stopRequested === session.foregroundTurnId);
  const canCancel = ready && !stopping && activeSessionId !== null && (client?.protocolVersion !== 2 || Boolean(session.foregroundTurnId))
    && (!nativeSession || (openSession && holdsPermission(sessionRecord, "write")));
  const canClose = ready && openSession && holdsPermission(sessionRecord, "write");
  const canInspect = ready && (!nativeSession || holdsPermission(sessionRecord, "manage"));
  const running = !readOnly && (client?.protocolVersion === 2
    ? session.state !== "idle" || pendingTurn || operationKind === "send" : v1Running);
  const matchesSelection = options.knownSessionId === undefined || options.knownSessionId === activeSessionId;
  const dataAccessSessionId = nativeSession && !readOnly && matchesSelection && !sessionChanging ? activeSessionId : null;
  const dataAccessSessionPending = status === "connecting" || sessionChanging || !matchesSelection;
  const canConfigure = ready && nativeSession && openSession && matchesSelection;
  const configBusy = running || sessionStatus === "RUNNING" || sessionStatus === "AWAITING_APPROVAL";
  const actionsRef = useLatestRef({ canStart, canPost, canCancel, canInspect, canConfigure: canConfigure && !configBusy });
  const [reconnectNonce, setReconnectNonce] = React.useState(0);
  const [recordOverride, publishRecordOverride] = React.useState<RecordOverride>(null);
  const recordOverrideRef = React.useRef<RecordOverride>(null);
  const setRecordOverride = React.useCallback((override: RecordOverride) => {
    recordOverrideRef.current = override;
    publishRecordOverride(override);
  }, []);
  const viewInput = view && agentChatViewInput(view);
  const viewKey = viewInput && stableKey(viewInput);
  const contextScope = canInspect && viewKey !== undefined ? stableKey([agentId, activeSessionId, viewKey]) : undefined;
  if (recordOverride !== null && recordOverride.viewKey !== viewKey) setRecordOverride(null);
  // Render and queued sends see the same choice even when the view arrives after reconnect.
  const isRecordAttached = React.useCallback((log: ChatMessage[], sessionId: string | null, key: string, override: RecordOverride) => {
    if (override?.viewKey === key) return override.attached;
    if (endpoint?.protocol_version === 2 && sessionId) {
      const retry = keys.retryChoice(chatDraftScope(draftSurface, sessionId), key);
      if (retry !== undefined) return retry;
    }
    const last = log.findLast((message) => message.role === "user" && message.sentContext?.sessionId === sessionId && !message.deliveryFailed);
    return last?.sentContext === undefined || stableKey(last.sentContext.view) !== key;
  }, [draftSurface, endpoint?.protocol_version, keys]);
  const recordAttached = viewKey !== undefined && isRecordAttached(messages, activeSessionId, viewKey, recordOverride);
  const [permissions, setPermissions] = React.useState<AcpPermission[]>([]);
  const connectionRef = React.useRef<AcpClient | null>(null);
  const endpointRef = React.useRef<AgentChatEndpoint | null>(null);
  const sessionRef = React.useRef(emptySession);
  // Notifications can advance sessionRef before the person sees the next Stop target.
  const committedForeground = React.useRef<string | undefined>(undefined);
  React.useLayoutEffect(() => {
    committedForeground.current = session.foregroundTurnId;
  }, [session.foregroundTurnId]);
  const bindingRef = React.useRef<SessionBinding | null>(null);
  const operationRef = React.useRef<SessionOperation | null>(null);
  const optionsRef = useLatestRef(options);
  const pendingPermissions = React.useRef(new Map<number, { version: 1 | 2; resolve: (answer: RequestPermissionResponse) => void }>());
  const messageCounter = React.useRef(0);
  const permissionCounter = React.useRef(0);
  const viewRef = useLatestRef(viewInput);
  const accessRef = useLatestRef({ sessionId: activeSessionId, refetch: access.query.refetch });
  const [mintEndpoint] = useAuthoredMutation(AgentChatEndpointMutation);
  const [renderPrompt] = useAuthoredMutation(RenderAgentPrompt);
  const queryKey = React.useMemo(() => [dataProviderName, "acp", "agents", agentId, "sessions"] as const, [dataProviderName, agentId]);
  const listOptions = {
    queryKey,
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (page: SessionListPage, _pages: unknown, pageParam: string | undefined, pageParams: Array<string | undefined>) => {
      const next = page.nextCursor;
      return next && next !== pageParam && !pageParams.includes(next) ? next : undefined;
    },
  };
  // A session switch reconnects; keep the last connection's list capability so the
  // cached list stays mounted instead of collapsing to the live-session placeholder.
  // Only a reconnect in progress borrows it: a failed connection drops it, so the rail shows
  // the error and retry instead of a list that never becomes ready.
  const [lastNavigation, setLastNavigation] = React.useState<{ agentId: string; available: boolean } | null>(null);
  const clientNavigation = client ? client.canList && client.canRestore : undefined;
  if (clientNavigation !== undefined && (lastNavigation?.agentId !== agentId || lastNavigation.available !== clientNavigation)) {
    setLastNavigation({ agentId, available: clientNavigation });
  } else if (clientNavigation === undefined && lastNavigation !== null && status === "error") {
    setLastNavigation(null);
  }
  // View As tears the transport down on purpose; its preview must not list the real user's sessions.
  const navigationAvailable = !readOnly && (clientNavigation
    ?? (lastNavigation?.agentId === agentId && lastNavigation.available));
  const sessionQuery = useInfiniteQuery({
    ...listOptions,
    subscribed: showSessions && !readOnly,
    enabled: showSessions && !readOnly && status === "ready" && navigationAvailable,
    queryFn: ({ pageParam, signal }) => {
      const connection = connectionRef.current;
      if (!connection?.canList || readOnlyRef.current) throw new Error(t("sessions.unavailable"));
      return connection.listSessions(pageParam, signal);
    },
  });
  const queryRef = useLatestRef(sessionQuery);
  const dismissPermissions = React.useCallback(() => {
    for (const { resolve } of pendingPermissions.current.values()) resolve({ outcome: { outcome: "cancelled" } });
    pendingPermissions.current.clear();
    setPermissions([]);
  }, []);
  React.useEffect(() => {
    if (nativeSession && !canInspect) dismissPermissions();
  }, [nativeSession, canInspect, dismissPermissions]);
  const refreshSessions = React.useCallback(async () => {
    if (readOnlyRef.current) return;
    const filter = { queryKey, exact: true };
    const query = queryClient.getQueryCache().find(filter);
    // Let an active page commit before refetching the loaded pages.
    if (query?.state.fetchStatus === "fetching") await query.promise?.catch(() => undefined);
    const connection = connectionRef.current;
    if (readOnlyRef.current || !connection?.canList || !connection.canRestore) return;
    await queryClient.invalidateQueries(filter, { cancelRefetch: false });
  }, [queryClient, queryKey, readOnlyRef]);
  const refreshRef = useLatestRef(refreshSessions);
  const listOptionsRef = useLatestRef(listOptions);

  const resetSession = React.useCallback(() => {
    setPendingTurn(false);
    setV1Running(false);
    setV1Stopping(false);
    setStopRequested(undefined);
    setConfigError(null);
    sessionRef.current = emptySession;
    setSession(emptySession);
  }, []);
  const unloadNativeTranscript = React.useCallback((binding: SessionBinding) => {
    const log = messagesRef.current;
    for (const { id, sentContext } of log) {
      if (sentContext) (binding.replayContext ??= new Map()).set(id, sentContext);
    }
    setMessages(log.filter((message) => message.deliveryFailed));
  }, [setMessages]);
  const bindSession = React.useCallback((binding: SessionBinding) => {
    bindingRef.current = binding;
    setActiveSessionId(binding.sessionId);
    setMessages([]);
    setRecordOverride(null);
    resetSession();
    dismissPermissions();
  }, [dismissPermissions, resetSession, setMessages, setRecordOverride]);
  const beginOperation = React.useCallback((kind: SessionOperationKind): SessionOperation | undefined => {
    const connection = connectionRef.current;
    const binding = bindingRef.current;
    if (!connection || binding?.agentId !== agentId || readOnlyRef.current || statusRef.current !== "ready" || operationRef.current) return;
    const operation = { kind, connection, binding, onSessionCreated: optionsRef.current.onSessionCreated };
    operationRef.current = operation;
    setOperationKind(kind);
    return operation;
  }, [agentId, optionsRef, readOnlyRef]);
  const finishOperation = React.useCallback((operation: SessionOperation) => {
    if (operationRef.current !== operation) return;
    operationRef.current = null;
    setOperationKind(null);
  }, []);
  const forgetSession = React.useCallback((sessionId: string) => {
    // Keep other cached sessions in place while replacing the revoked page entry.
    void queryClient.cancelQueries({ queryKey });
    queryClient.setQueryData<{ pages: SessionListPage[]; pageParams: unknown[] }>(queryKey, (list) => list && {
      ...list,
      pages: list.pages.map((page) => ({ ...page, sessions: page.sessions.filter((item) => item.sessionId !== sessionId) })),
    });
    void invalidateAuthoredQueries(queryClient, [AGENT_SESSION_MODEL]);
    const binding = bindingRef.current;
    if (binding?.agentId !== agentId || binding.sessionId !== sessionId) return;
    const operation = operationRef.current;
    if (operation?.binding === binding) finishOperation(operation);
    bindSession({ agentId, sessionId: null, cwd: DEFAULT_CWD, threadId: `draft-${agentId}-${sessionId}`, discover: false, unavailableId: sessionId });
    setError(t("sessions.selectionUnavailable"));
  }, [agentId, bindSession, finishOperation, queryClient, queryKey, t]);
  const refreshSessionAccess = React.useCallback((sessionId: string, { waitForAccess = false } = {}) => {
    if (accessRef.current.sessionId !== sessionId) return;
    const pending = accessRef.current.refetch();
    if (!waitForAccess) {
      void pending.catch(() => undefined);
      return;
    }
    setCheckingSession(sessionId);
    accessRefresh.current = pending;
    const finish = () => {
      if (accessRefresh.current !== pending) return;
      accessRefresh.current = null;
      setCheckingSession(null);
    };
    void pending.then(finish, finish);
  }, [accessRef]);
  const operationIsCurrent = React.useCallback((operation: SessionOperation) =>
    operationRef.current === operation && connectionRef.current === operation.connection
      && bindingRef.current === operation.binding && optionsRef.current.agentId === operation.binding.agentId
      && !readOnlyRef.current,
  [optionsRef, readOnlyRef]);
  const applyConfigOptions = React.useCallback((configOptions: readonly SessionConfigOption[]) => {
    const next = { ...sessionRef.current, configOptions };
    sessionRef.current = next;
    setSession(next);
  }, []);
  const applyUpdate = React.useCallback((note: AcpNotification, replay: boolean) => {
    const previousState = sessionRef.current.state;
    const next = foldIntoSession(sessionRef.current, note);
    if (next.foregroundTurnId !== sessionRef.current.foregroundTurnId) setStopRequested(undefined);
    sessionRef.current = next;
    setSession(next);
    if (note.params.update.sessionUpdate === "state_update") setPendingTurn(false);
    if (note.protocolVersion === 2 && previousState === "requires_action" && next.state !== "requires_action") dismissPermissions();
    if (!replay && statusRef.current === "ready" && (note.params.update.sessionUpdate === "session_info_update" || (previousState !== "idle" && next.state === "idle"))) refreshRef.current();
  }, [dismissPermissions, refreshRef]);

  React.useEffect(() => {
    if (bindingRef.current?.agentId !== agentId) {
      const { knownSessionId, knownSessionCwd } = optionsRef.current;
      const sessionId = knownSessionId ?? null;
      bindSession({ agentId, sessionId, cwd: knownSessionCwd ?? DEFAULT_CWD, threadId: sessionId ?? `draft-${agentId}`, discover: knownSessionId === undefined });
    }
    if (readOnly) {
      const binding = bindingRef.current;
      if (endpointRef.current?.session_bootstrap && binding?.sessionId) unloadNativeTranscript(binding);
      setStatus("idle");
      setError(null);
      setClient(null);
      resetSession();
      return;
    }

    let active = true;
    let generation = 0;
    let retry = 0;
    let transport: AcpTransport | null = null;
    let refreshTimer: ReturnType<typeof setTimeout> | undefined;
    let reconnectTimer: ReturnType<typeof setTimeout> | undefined;
    const tearDown = (interruptSend = false): void => {
      clearTimeout(refreshTimer);
      clearTimeout(reconnectTimer);
      const operation = operationRef.current;
      if (operation) {
        if (interruptSend && bindingRef.current === operation.binding && optionsRef.current.agentId === operation.binding.agentId) operation.interrupt?.();
        finishOperation(operation);
      }
      connectionRef.current?.close();
      connectionRef.current = null;
      setStopRequested(undefined);
      setV1Stopping(false);
      const previousTransport = transport;
      transport = null;
      previousTransport?.close();
      dismissPermissions();
    };
    const scheduleRetry = (): void => {
      const delay = Math.min(1000 * 2 ** retry++, MAX_RECONNECT_MS);
      reconnectTimer = setTimeout(() => void connect(), delay);
    };
    const connect = async ({ silent = false } = {}): Promise<void> => {
      if (readOnlyRef.current || optionsRef.current.agentId !== agentId) return;
      const binding = bindingRef.current!;
      setError(binding.unavailableId ? t("sessions.selectionUnavailable") : null);
      ++generation;
      tearDown(true);
      const currentGeneration = generation;
      if (endpointRef.current?.session_bootstrap && binding.sessionId) unloadNativeTranscript(binding);
      const current = () => active && generation === currentGeneration && !readOnlyRef.current
        && optionsRef.current.agentId === agentId;
      const stopForDenial = (mayRemint = false) => {
        const sessionId = bindingRef.current?.sessionId;
        if (sessionId) forgetSession(sessionId);
        ++generation;
        tearDown();
        const unavailable = bindingRef.current?.unavailableId;
        // The final attachment can be revoked while the agent stays accessible.
        if (mayRemint && unavailable) void connect();
        else {
          setStatus("error");
          if (!unavailable) setError(t("chat.connectFailed"));
        }
      };
      let replayLog: ChatMessage[] | null = null;
      let revokedAttachment = false;
      if (!silent) {
        setStatus("connecting");
        setClient(null);
        resetSession();
      }
      try {
        const data = await mintEndpoint({ id: agentId });
        if (!current()) return;
        const validated = parseEndpoint(data, t("chat.unsupportedProtocol"), t("chat.connectFailed"), optionsRef.current.protocolVersion);
        if (binding.discover && validated.session_bootstrap) {
          binding.sessionId = validated.session_bootstrap.session_id;
          binding.discover = false;
        }
        endpointRef.current = validated;
        setEndpoint(validated);
        const opened = openAcpTransport(validated.url, validated.token, validated.protocol_version);
        transport = opened;
        // Watch closures during initialize/restore as well as after ready.
        void opened.closed.then((code) => {
          if (!current() || transport !== opened) return;
          if (code === 4403 && revokedAttachment) {
            // A queued saved selection already owns the next connection. A
            // local draft has no queued reconnect, so remint here for it.
            if (operationRef.current?.kind !== "select") void connect();
            return;
          }
          if (code === 4403 || code === 4401) {
            stopForDenial(code === 4403 && connectionRef.current !== null);
            return;
          }
          ++generation;
          tearDown(true);
          const selected = bindingRef.current;
          if (validated.session_bootstrap && selected?.sessionId) {
            // Grants may change while detached. Only a new native replay can
            // authorize the transcript again.
            unloadNativeTranscript(selected);
            resetSession();
          }
          setStatus("closed");
          scheduleRetry();
        });
        const connection = await connectAcp(opened, (note) => {
          if (!current()) return;
          if (validated.session_bootstrap && note.params.update.sessionUpdate === "session_info_update") {
            const { sessionId } = note.params;
            const accessChange = sessionAccessChange(note.params);
            if (accessChange === "revoked") {
              revokedAttachment = true;
              if (sessionId === bindingRef.current?.sessionId) replayLog = null;
              forgetSession(sessionId);
            } else if (accessChange === "changed") {
              void invalidateAuthoredQueries(queryClient, [AGENT_SESSION_MODEL]);
              if (sessionId === bindingRef.current?.sessionId) {
                replayLog = null;
                // The server projects for the new grant. Drop the old log and
                // generation before accepting any more transport callbacks.
                void connect();
                return;
              }
            } else {
              refreshSessionAccess(sessionId);
            }
            refreshRef.current();
            return;
          }
          if (note.params.sessionId !== bindingRef.current?.sessionId) {
            operationRef.current?.newSessionUpdates?.push(note);
            return;
          }
          applyUpdate(note, replayLog !== null);
          if (replayLog !== null) replayLog = foldIntoLog(replayLog, note, t("chat.turnFailed"), t("chat.turnStopped"));
          else setMessages((log) => foldIntoLog(log, note, t("chat.turnFailed"), t("chat.turnStopped")));
        }, (request) => {
          if (!current() || request.sessionId !== bindingRef.current?.sessionId ||
            (validated.session_bootstrap !== null && !actionsRef.current.canInspect)) return Promise.resolve({ outcome: { outcome: "cancelled" } });
          const id = ++permissionCounter.current;
          return new Promise((resolve) => {
            pendingPermissions.current.set(id, { version: opened.protocolVersion, resolve });
            setPermissions((pending) => [...pending, { id, protocolVersion: opened.protocolVersion, request }]);
          });
        });
        if (!current()) { connection.close(); opened.close(); return; }
        if (binding.discover) {
          if (connection.canList && connection.canRestore) {
            const listed = await queryClient.infiniteQuery({
              ...listOptionsRef.current, staleTime: 0,
              queryFn: ({ pageParam, signal }) => connection.listSessions(pageParam, signal),
            });
            if (!current()) return;
            const newest = listed.pages[0]?.sessions[0];
            if (newest) { binding.sessionId = newest.sessionId; binding.cwd = newest.cwd; }
          }
          binding.discover = false;
        }
        if (binding.sessionId && connection.canRestore) {
          const sessionId = binding.sessionId;
          if (connection.canLoad) replayLog = [];
          try {
            const restored = await connection.restoreSession({ sessionId, cwd: binding.cwd, mcpServers: toMcpServers(validated.mcp_servers) });
            if (current() && bindingRef.current === binding) {
              if (restored.configOptions) applyConfigOptions(restored.configOptions);
              if (validated.session_bootstrap) refreshSessionAccess(sessionId, { waitForAccess: true });
            }
          } catch (error) {
            if (!current()) return;
            if (!isAcpResourceNotFound(error)) throw error;
            replayLog = null;
            forgetSession(sessionId);
          }
        } else if (binding.sessionId) {
          // An agent without restoration needs a new session on its next send.
          binding.sessionId = null;
        }
        if (!current()) return;
        if (replayLog !== null) {
          const replayed = replayLog;
          const localContexts: NonNullable<SessionBinding["replayContext"]> = binding.replayContext ?? new Map();
          setMessages((log) => {
            for (const { id, sentContext } of log) {
              if (sentContext) localContexts.set(id, sentContext);
            }
            return [...replayed.map((message) => {
              const sentContext = localContexts.get(message.id);
              return sentContext ? { ...message, sentContext } : message;
            }), ...log.filter((message) => message.deliveryFailed)];
          });
          binding.replayContext = undefined;
          replayLog = null;
        }
        connectionRef.current = connection;
        setClient(connection);
        setActiveSessionId(bindingRef.current?.sessionId ?? null);
        setStatus("ready");
        retry = 0;
        const expires = Date.parse(validated.expires_at);
        const refresh = () => {
          const delay = expires - Date.now() - TOKEN_REFRESH_MARGIN_MS;
          if (!Number.isFinite(delay)) return;
          if (delay > MAX_TIMER_MS) refreshTimer = setTimeout(refresh, MAX_TIMER_MS);
          else if (delay > 0) refreshTimer = setTimeout(() => void connect({ silent: connection.protocolVersion === 1 && validated.session_bootstrap === null }), delay);
        };
        refresh();
      } catch (caught) {
        if (!current()) return;
        if (failedWriteOutcome(caught) === "denied") {
          stopForDenial();
          return;
        }
        ++generation;
        tearDown(true);
        if (caught instanceof EndpointError) { setStatus("error"); setError(caught.message); }
        else { setStatus("connecting"); setError(t("chat.connectFailed")); scheduleRetry(); }
      }
    };
    void connect();
    return () => {
      active = false;
      ++generation;
      tearDown(readOnlyRef.current);
    };
  }, [agentId, protocolVersion, readOnly, reconnectNonce, mintEndpoint, t, bindSession, resetSession, finishOperation, forgetSession, refreshSessionAccess, applyConfigOptions, applyUpdate, dismissPermissions, queryClient, setMessages, setStatus, listOptionsRef, optionsRef, readOnlyRef, refreshRef, actionsRef, unloadNativeTranscript]);

  const createSession = React.useCallback(async (operation: SessionOperation) => {
    const { connection } = operation;
    const config = endpointRef.current!;
    const context = viewRef.current;
    operation.newSessionUpdates = [];
    const created = await connection.newSession({
      cwd: DEFAULT_CWD, mcpServers: toMcpServers(config.mcp_servers),
      ...(connection.protocolVersion === 2 && context ? { _meta: { [ACP_META_NAMESPACE]: { context } } } : {}),
    });
    if (!operationIsCurrent(operation)) throw new Error(t("chat.responseFailed"));
    const configOptions = config.session_bootstrap !== null
      ? created.configOptions ?? []
      : await selectSessionModel(connection, created, config.model_handle, t("chat.modelUnavailable", { model: config.model_handle }));
    if (!operationIsCurrent(operation)) throw new Error(t("chat.responseFailed"));
    return { id: created.sessionId, configOptions };
  }, [operationIsCurrent, t, viewRef]);
  const publishCreated = React.useCallback((operation: SessionOperation, created: Awaited<ReturnType<typeof createSession>>, origin: AcpSessionCreation, previousId: string | null) => {
    const { id, configOptions } = created;
    applyConfigOptions(configOptions);
    for (const note of operation.newSessionUpdates ?? []) {
      if (note.params.sessionId !== id) continue;
      applyUpdate(note, false);
      setMessages((log) => foldIntoLog(log, note, t("chat.turnFailed"), t("chat.turnStopped")));
    }
    operation.newSessionUpdates = undefined;
    refreshRef.current();
    operation.onSessionCreated?.(id, origin, previousId);
  }, [applyConfigOptions, applyUpdate, refreshRef, setMessages, t]);
  const imageSupported = client?.promptCapabilities.image === true;
  const attachmentAdapter = React.useMemo(() => imageSupported ? new SimpleImageAttachmentAdapter() : undefined, [imageSupported]);
  const onNew = React.useCallback(async (message: AppendMessage, expected: SessionBinding | null): Promise<void> => {
    if (readOnlyRef.current || !expected || bindingRef.current !== expected || expected.agentId !== optionsRef.current.agentId) return;
    const userText = textOf(message);
    const restoreComposer = () => {
      const binding = bindingRef.current;
      const composer = runtimeRef.current.thread.composer;
      if (!composer.getState().text) composer.setText(userText);
      for (const attachment of message.attachments ?? []) {
        if (!composer.getState().attachments.some((item) => item.id === attachment.id)) {
          void composer.addAttachment(attachment).catch(() => {
            if (bindingRef.current === binding && !readOnlyRef.current) setError(t("chat.messageNotSent"));
          });
        }
      }
    };
    if (statusRef.current === "ready" && !actionsRef.current.canPost) {
      restoreComposer();
      return;
    }
    const optimisticId = `user-local-${++messageCounter.current}`;
    const echoParts: ChatPart[] = [];
    if (userText !== "") echoParts.push({ kind: "text", text: userText });
    for (const attachment of message.attachments ?? []) {
      for (const part of attachment.content) if (part.type === "image") echoParts.push({ kind: "image", image: part.image, filename: part.filename });
    }
    if (echoParts.length === 0) return;
    const operation = beginOperation("send");
    if (!operation) {
      const pending = operationRef.current;
      if (pending && pending.binding !== bindingRef.current) return;
      if (!pending) {
        setMessages((log) => [...log, { id: optimisticId, role: "user", deliveryFailed: true, parts: echoParts }]);
        setError(t("chat.messageNotSent"));
      }
      restoreComposer();
      return;
    }
    const { connection, binding } = operation;
    const blocks = attachmentBlocks(message.attachments, connection.promptCapabilities);
    const promptView = viewRef.current;
    const promptViewKey = promptView && stableKey(promptView);
    const override = recordOverrideRef.current;
    const promptContext = promptViewKey !== undefined && isRecordAttached(messagesRef.current, binding.sessionId, promptViewKey, override)
      ? promptView : undefined;
    setMessages((log) => [...log, { id: optimisticId, role: "user", optimistic: true, parts: echoParts }]);
    setError(null);
    let sent = false;
    let consumedOverride: RecordOverride | undefined;
    const failDelivery = (conflict = false) => {
      setMessages((log) => conflict ? reconcileUserMessage(log, optimisticId, null)
        : log.map((entry) => entry.id === optimisticId ? { ...entry, optimistic: false, deliveryFailed: true } : entry));
      const currentView = viewRef.current;
      if (consumedOverride !== undefined && recordOverrideRef.current === consumedOverride && promptViewKey !== undefined && currentView && stableKey(currentView) === promptViewKey) {
        setRecordOverride({ viewKey: promptViewKey, attached: true });
      }
      setError(t(conflict ? "chat.messageAlreadySent" : sent ? "chat.responseFailed" : "chat.messageNotSent"));
      restoreComposer();
      if (sessionRef.current.state === "idle") setPendingTurn(false);
      if (connection.protocolVersion === 1) setV1Running(false);
    };
    operation.interrupt = failDelivery;
    try {
      if (!binding.sessionId) {
        const created = await createSession(operation);
        if (!operationIsCurrent(operation)) return;
        const { id } = created;
        binding.sessionId = id;
        binding.cwd = DEFAULT_CWD;
        binding.unavailableId = undefined;
        setActiveSessionId(id);
        publishCreated(operation, created, "first-send", null);
      }
      const sessionId = binding.sessionId;
      const context = connection.protocolVersion === 1 && promptContext ? await fetchSystemContext(renderPrompt, agentId, promptContext).catch(() => "") : "";
      if (!operationIsCurrent(operation)) return;
      if (connection.protocolVersion === 1) setV1Running(true);
      else setPendingTurn(true);
      sent = true;
      const request = { sessionId, prompt: buildPromptBlocks(context, userText, connection.promptCapabilities, blocks) };
      const response = connection.protocolVersion === 1 ? connection.prompt(request) : keys.send(
        chatDraftScope(draftSurface, sessionId),
        async (key) => {
          setMessages((log) => log.map((entry) => entry.id === optimisticId ? { ...entry, draftKey: key } : entry));
          try {
            return await connection.prompt({
              ...request,
              _meta: { [ACP_META_NAMESPACE]: { idempotencyKey: key, ...(promptContext ? { context: promptContext } : {}) } },
            });
          } catch (error) {
            if (isAcpKeyConflict(error)) return { conflict: true };
            throw error;
          }
        },
        (answer) => "conflict" in answer ? "conflict" : null,
        promptViewKey === undefined ? undefined : { name: promptViewKey, enabled: promptContext !== undefined },
      );
      // V1 slash commands and empty renders omit the carrier but consume the badge.
      if (promptContext && promptViewKey !== undefined) {
        const carriesContext = connection.protocolVersion === 2 || (context !== "" && !userText.startsWith("/"));
        if (carriesContext) setMessages((log) => log.map((entry) => entry.id === optimisticId ? { ...entry, sentContext: { sessionId, view: promptContext } } : entry));
        if (recordOverrideRef.current === override) {
          consumedOverride = carriesContext ? null : { viewKey: promptViewKey, attached: false };
          setRecordOverride(consumedOverride);
        }
      }
      const result = await response;
      if (!operationIsCurrent(operation)) return;
      if ("conflict" in result) {
        failDelivery(true);
        return;
      }
      if (result.messageId !== undefined) {
        const { messageId, settled } = result;
        if (settled) setPendingTurn(false);
        setMessages((log) => {
          const accepted = reconcileUserMessage(log, optimisticId, messageId);
          return settled ? settleLog(accepted, settled, t("chat.turnFailed"), t("chat.turnStopped"), messageId) : accepted;
        });
        // The server titles a session from its first prompt: refresh only while the listed row is untitled.
        const listed = queryClient.getQueryData<{ pages: SessionListPage[] }>(queryKey)?.pages
          .flatMap((page) => page.sessions).find((item) => item.sessionId === sessionId);
        if (!listed?.title) refreshRef.current();
      }
      else setMessages((log) => settleLog(log, result.stopReason, result.failureMessage || t("chat.turnFailed"), t("chat.turnStopped"), optimisticId));
    } catch {
      if (operationIsCurrent(operation)) failDelivery();
    } finally {
      if (operationIsCurrent(operation)) {
        finishOperation(operation);
        if (connection.protocolVersion === 1) {
          setV1Running(false);
          setV1Stopping(false);
          dismissPermissions();
          refreshRef.current();
        }
      }
    }
  }, [actionsRef, agentId, beginOperation, createSession, dismissPermissions, draftSurface, finishOperation, isRecordAttached, keys, operationIsCurrent, optionsRef, publishCreated, queryClient, queryKey, readOnlyRef, refreshRef, renderPrompt, setMessages, setRecordOverride, t, viewRef]);
  const onCancel = React.useCallback(async (): Promise<void> => {
    const connection = connectionRef.current;
    const binding = bindingRef.current;
    if (!connection || !binding?.sessionId || !actionsRef.current.canCancel || binding.agentId !== optionsRef.current.agentId) return;
    const turnId = committedForeground.current;
    const operation = operationRef.current;
    if (connection.protocolVersion === 2 && (!turnId || turnId !== sessionRef.current.foregroundTurnId)) return;
    try {
      await connection.cancel(binding.sessionId, turnId);
      // cancel is a notification. Its send can finish after the target has changed.
      if (connection.protocolVersion === 1) {
        if (operation?.kind !== "send" || !operationIsCurrent(operation)) return;
        setV1Stopping(true);
        dismissPermissions();
      } else if (connectionRef.current === connection && bindingRef.current === binding
        && committedForeground.current === turnId && sessionRef.current.foregroundTurnId === turnId) {
        setStopRequested(turnId);
      }
    } catch {
      if (connectionRef.current === connection && bindingRef.current === binding && !readOnlyRef.current) setError(t("chat.responseFailed"));
    }
  }, [actionsRef, dismissPermissions, operationIsCurrent, optionsRef, readOnlyRef, t]);
  const reconnect = React.useCallback(() => {
    if (!readOnlyRef.current && !operationRef.current) setReconnectNonce((nonce) => nonce + 1);
  }, [readOnlyRef]);
  const setRecordAttached = React.useCallback((attached: boolean) => {
    const view = viewRef.current;
    if (view && !readOnlyRef.current) setRecordOverride({ viewKey: stableKey(view), attached });
  }, [readOnlyRef, setRecordOverride, viewRef]);
  const attachRecord = React.useCallback(() => setRecordAttached(true), [setRecordAttached]);
  const clearRecord = React.useCallback(() => setRecordAttached(false), [setRecordAttached]);
  const renderContext = React.useCallback(() => {
    const view = viewRef.current;
    return view && actionsRef.current.canInspect ? fetchSystemContext(renderPrompt, agentId, view) : Promise.resolve("");
  }, [actionsRef, agentId, renderPrompt, viewRef]);
  const selectSession = React.useCallback((id: string | null, cwd = DEFAULT_CWD) => {
    if (id === bindingRef.current?.sessionId) return true;
    const operation = beginOperation("select");
    if (!operation) return false;
    bindSession({ agentId, sessionId: id, cwd, threadId: id ?? `draft-${agentId}-${operation.binding.sessionId}`, discover: false });
    if (id === null) {
      setError(null);
      finishOperation(operation);
    } else {
      setReconnectNonce((nonce) => nonce + 1);
    }
    return true;
  }, [agentId, beginOperation, bindSession, finishOperation]);
  const newSession = React.useCallback(async () => {
    if (!actionsRef.current.canStart) return null;
    const operation = beginOperation("new");
    if (!operation) return null;
    try {
      const created = await createSession(operation);
      if (!operationIsCurrent(operation)) return null;
      const { id } = created;
      bindSession({ agentId, sessionId: id, cwd: DEFAULT_CWD, threadId: id, discover: false });
      setError(null);
      publishCreated(operation, created, "new", operation.binding.sessionId);
      return id;
    } catch {
      if (operationIsCurrent(operation)) setError(t("chat.responseFailed"));
      return null;
    } finally {
      finishOperation(operation);
    }
  }, [actionsRef, agentId, beginOperation, bindSession, createSession, finishOperation, operationIsCurrent, publishCreated, t]);
  const setConfigOption = React.useCallback((sessionId: string, configId: string, value: string | boolean) => {
    if (!actionsRef.current.canConfigure || bindingRef.current?.sessionId !== sessionId) return;
    const option = sessionRef.current.configOptions.find((item) => item.id === configId);
    if (!option || option.currentValue === value) return;
    if (typeof value === "boolean") {
      if (!isSessionToolOption(option)) return;
    } else if (option.type !== "select" || option.category !== "model"
      || !configSelectChoices(option).some((choice) => choice.value === value)) return;
    const operation = beginOperation("configure");
    if (!operation) return;
    const selectedId = optionsRef.current.knownSessionId;
    const current = () => operationIsCurrent(operation) && optionsRef.current.knownSessionId === selectedId;
    setConfigError(null);
    const request = typeof value === "boolean" ? { sessionId, configId, type: "boolean" as const, value } : { sessionId, configId, value };
    void operation.connection.setSessionConfigOption(request).then(({ configOptions }) => {
      if (current()) applyConfigOptions(configOptions);
    }).catch(() => {
      if (current()) setConfigError(t("chat.settingsUpdateFailed"));
    }).finally(() => finishOperation(operation));
  }, [actionsRef, applyConfigOptions, beginOperation, finishOperation, operationIsCurrent, optionsRef, t]);
  const answerPermission = React.useCallback((id: number, optionId: string, reason?: string) => {
    if (readOnlyRef.current || (endpointRef.current?.session_bootstrap != null && !actionsRef.current.canInspect)) return;
    const pending = pendingPermissions.current.get(id);
    if (!pending) return;
    pendingPermissions.current.delete(id);
    const text = reason?.trim();
    pending.resolve({ outcome: { outcome: "selected", optionId, ...(pending.version === 2 && text ? { _meta: { [ACP_META_NAMESPACE]: { reason: text } } } : {}) } });
    setPermissions((items) => items.filter((permission) => permission.id !== id));
  }, [actionsRef, readOnlyRef]);
  const onNewRef = useLatestRef(onNew);
  const binding = bindingRef.current;
  // Old native composers can finish preparing attachments after switching threads.
  // Their old adapter and queue still refer to the binding that owns that send.
  const append = React.useCallback((message: AppendMessage) => onNewRef.current(message, binding), [binding, onNewRef]);
  const queue = React.useMemo(() => {
    const controller = createMessageQueue({
      run: (message) => { void append(message).finally(() => controller.notifyIdle()); },
    });
    return controller;
  }, [append]);
  React.useSyncExternalStore(queue.subscribe, () => queue.adapter.items, () => queue.adapter.items);
  // Keep the local draft id and queue through first send. V2 releases the queue on
  // prompt acceptance; the ACP session owns queued turns after that point.
  const threadId = binding?.threadId ?? options.knownSessionId ?? `draft-${agentId}`;
  const messageRepository = React.useMemo(() => convertLog(messages, running), [messages, running]);
  const runtime = useExternalStoreRuntime<ThreadMessage>({
    isRunning: running,
    isDisabled: !ready || sessionChanging, isSendDisabled: !canPost || operationPending,
    isLoading: status === "connecting" && activeSessionId !== null,
    messageRepository, onNew: append, onCancel, adapters: { attachments: attachmentAdapter,
      threadList: { threadId, threads: [{ id: threadId,
        remoteId: activeSessionId ?? undefined, status: "regular" }],
      },
    },
    queue: client?.protocolVersion === 2 ? queue.adapter : undefined,
  });
  const runtimeRef = useLatestRef(runtime);
  const loadMore = React.useCallback(() => {
    const query = queryRef.current;
    if (readOnlyRef.current || operationRef.current || !query.hasNextPage || query.isFetching) return;
    void query.fetchNextPage({ cancelRefetch: false });
  }, [queryRef, readOnlyRef]);
  const unavailableId = binding?.unavailableId;
  const currentCwd = activeSessionId === null ? undefined : binding?.cwd;
  const sessions = React.useMemo<AcpSessionNavigation>(() => ({
    currentId: activeSessionId, currentCwd, native: nativeSession, unavailableId, available: navigationAvailable,
    // The endpoint grants creation; `ready` only disables the button, so it stays put across reconnects.
    ready: ready && !operationPending, canCreate: endpoint?.can_start === true, items: sessionQuery.data?.pages.flatMap((page) => page.sessions) ?? [],
    loading: sessionQuery.isFetching && !sessionQuery.data,
    hasMore: navigationAvailable && sessionQuery.hasNextPage, fetching: sessionQuery.isFetching,
    loadMore,
    error: !readOnly && sessionQuery.error ? t("sessions.listFailed") : null,
    select: selectSession, create: newSession, refresh: refreshSessions,
  }), [activeSessionId, currentCwd, nativeSession, unavailableId, navigationAvailable, ready, canStart, operationPending, readOnly, sessionQuery.data, sessionQuery.isFetching, sessionQuery.hasNextPage, sessionQuery.error, t, loadMore, selectSession, newSession, refreshSessions]);
  const model = matchesSelection ? sessionModelOption(session.configOptions) : undefined;
  const modelLabel = model && configSelectChoices(model).find((choice) => choice.value === model.currentValue)?.name;
  return {
    runtime, protocolVersion: client?.protocolVersion, status: readOnly ? "idle" : status, readOnly, operationPending, sessionChanging,
    sessionRecord, sessionClosed, canPost, canCancel, stopping, canClose, canInspect,
    error: readOnly ? null : error, reconnect,
    mcpServers: endpoint?.mcp_servers ?? {}, modelHandle: modelLabel ?? endpoint?.model_handle ?? "",
    configOptions: canConfigure ? session.configOptions : [],
    configDisabled: operationPending || configBusy, configError: canConfigure ? configError : null, setConfigOption,
    availableCommands: session.availableCommands, imageSupported, recordAttached,
    attachRecord, clearRecord, contextScope, dataAccessSessionId, dataAccessSessionPending, renderContext, permissions, answerPermission, sessions,
  };
}

function parseEndpoint(data: DocumentType<typeof AgentChatEndpointMutation> | undefined, unsupported: string, invalid: string, explicit?: 1 | 2): AgentChatEndpoint {
  const payload = data?.agent_chat_endpoint;
  if (payload && ((payload.protocol_version !== 1 && payload.protocol_version !== 2) || (explicit !== undefined && explicit !== payload.protocol_version))) throw new EndpointError(unsupported);
  const parsed = v.safeParse(AgentChatEndpointSchema, payload);
  if (!parsed.success) throw new EndpointError(invalid);
  return parsed.output;
}
async function fetchSystemContext(
  renderPrompt: AuthoredMutate<typeof RenderAgentPrompt>,
  agentId: string, view: ReturnType<typeof agentChatViewInput>,
): Promise<string> {
  const data = await renderPrompt({ id: agentId, view }, { errorNotification: false });
  return data?.render_agent_prompt ?? "";
}
function toMcpServers(servers: Record<string, McpServerConfig>): McpServer[] {
  return Object.entries(servers).map(([name, config]) => ({
    type: "http", name, url: config.url,
    headers: Object.entries(config.headers ?? {}).map(([key, value]) => ({ name: key, value })),
  }));
}

/** Opaque identifier for the embedded view-context resource (its content is inline). */
const CONTEXT_RESOURCE_URI = "angee:///agent/system-context";

/**
 * Build the ACP prompt for one send. Context and the user's text are each their OWN `ContentBlock`
 * (context as an embedded `resource` when the agent advertises `embeddedContext`, else a plain
 * `text` block) — never string-merged. A `/command` send carries NO context block: claude-agent-acp
 * runs a slash command only when the message is a clean "/command" — any extra block (an embedded
 * resource becomes a URI-link text block in the SDK message) makes the SDK treat it as prose and
 * invoke the model instead. A normal send leads with context. Attachments always trail; the empty
 * user-text block is omitted so an image-only send carries only its image.
 */
export function buildPromptBlocks(
  context: string,
  userText: string,
  capabilities: PromptCapabilities | null,
  attachments: ContentBlock[] = [],
): ContentBlock[] {
  // A slash command must reach the agent as a clean "/command" message, so it carries no context.
  const contextBlock: ContentBlock | null =
    userText.startsWith("/") || context === ""
      ? null
      : capabilities?.embeddedContext === true
        ? { type: "resource", resource: { uri: CONTEXT_RESOURCE_URI, text: context, mimeType: "text/markdown" } }
        : { type: "text", text: context };
  const blocks: ContentBlock[] = [];
  if (contextBlock !== null) blocks.push(contextBlock);
  if (userText !== "") blocks.push({ type: "text", text: userText });
  blocks.push(...attachments);
  return blocks;
}

/**
 * Map the composer's attachments to ACP `image` ContentBlocks for the prompt, gated on the
 * agent advertising `image`. Only image parts are mapped; non-image (file) parts are skipped —
 * the storage `resource_link` path (an agent-reachable URI minted by the storage addon) is a
 * deferred follow-up, not re-uploaded from the chat addon.
 */
export function attachmentBlocks(
  attachments: readonly CompleteAttachment[] | undefined,
  capabilities: PromptCapabilities | null,
): ContentBlock[] {
  if (attachments === undefined || capabilities?.image !== true) return [];
  const blocks: ContentBlock[] = [];
  for (const attachment of attachments) {
    for (const part of attachment.content) {
      if (part.type !== "image") continue;
      const block = dataUrlToImageBlock(part.image);
      if (block !== null) blocks.push(block);
    }
  }
  return blocks;
}

/** Split a `data:<mime>;base64,<data>` URL (what `SimpleImageAttachmentAdapter` yields) into an
 *  ACP `image` block, whose `data` is RAW base64 — not a data: URL — paired with its mime type.
 *  Returns null for anything that is not a base64 data URL. */
export function dataUrlToImageBlock(dataUrl: string): ContentBlock | null {
  const match = /^data:([^;]+);base64,(.*)$/s.exec(dataUrl);
  if (match === null) return null;
  const [, mimeType, data] = match;
  if (mimeType === undefined || data === undefined) return null;
  return { type: "image", data, mimeType };
}

/** Extract the plain text of a composer message. */
function textOf(message: AppendMessage): string {
  return message.content
    .map((part) => (part.type === "text" ? part.text : ""))
    .join("")
    .trim();
}
