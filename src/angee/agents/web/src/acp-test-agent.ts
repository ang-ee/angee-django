// Test agent over the SDK's native ndjson streams. Clients and wire validation stay real.
import * as v1 from "@agentclientprotocol/sdk";
import * as v2 from "@agentclientprotocol/sdk/experimental/v2";

import { stableKey } from "@angee/refine";
import { jsonObjectFromUnknown } from "@angee/ui";

import type { AcpTransport } from "./acp-transport";

interface FakeSession {
  id: string;
  title: string;
  cwd: string;
  v1History: v1.SessionNotification[];
  v2History: v2.UpdateSessionNotification[];
  state: "idle" | "running" | "requires_action";
  messageIds: string[];
  receipts: Map<string, { messageId: string; content: string; settled?: string }>;
  updatedAt: string;
  stopReason?: string;
  configOptions: v1.SessionConfigOption[];
  finishPrompt?: (outcome: v1.PromptResponse | v1.RequestError) => void;
}

interface Peer {
  sessionId?: string;
  sendV1?: (note: v1.SessionNotification) => Promise<void>;
  sendV2?: (note: v2.UpdateSessionNotification) => Promise<void>;
  ask: (sessionId: string) => Promise<v1.RequestPermissionResponse | v2.RequestPermissionResponse>;
  close: () => void;
  disconnect: (code: number) => void;
}

function foreground(session: FakeSession): string | undefined {
  const id = session.messageIds[0];
  return id && session.state !== "idle" ? `turn-${id}` : undefined;
}

function stateNote(session: FakeSession): v2.UpdateSessionNotification {
  const turnId = foreground(session);
  return { sessionId: session.id, update: {
    sessionUpdate: "state_update", state: session.state,
    ...(session.stopReason ? { stopReason: session.stopReason } : {}),
    ...(session.state === "running" && turnId ? { _meta: { angee: { turnId } } } : {}),
  } };
}

const choices: v1.PermissionOption[] = [
  { optionId: "approve", name: "Approve", kind: "allow_once" },
  { optionId: "reject", name: "Reject", kind: "reject_once" },
];

export class FakeAcpAgent {
  readonly sessions = new Map<string, FakeSession>();
  readonly peers = new Set<Peer>();
  readonly restored: Array<{ method: string; sessionId: string; cwd?: string; replayFrom?: v2.ReplayFrom | null }> = [];
  readonly permissions: Array<v1.RequestPermissionResponse | v2.RequestPermissionResponse> = [];
  readonly opened: AcpTransport[] = [];
  readonly initialized: number[] = [];
  readonly initializedV1: v1.InitializeRequest[] = [];
  readonly created: Array<v1.NewSessionRequest | v2.NewSessionRequest> = [];
  readonly prompts: Array<v1.PromptRequest | v2.PromptRequest> = [];
  readonly configChanges: Array<v1.SetSessionConfigOptionRequest | v2.SetSessionConfigOptionRequest> = [];
  listCalls = 0;
  promptCalls = 0;
  echoBeforeResponse = true;
  startWork = true;
  failPrompt = false;
  dropNextPromptResponse = false;
  deferCancel = false;
  readonly cancels: Array<v1.CancelNotification | v2.CancelSessionNotification> = [];
  repeatCursor = false;
  imageSupported = false;
  beforeList?: () => Promise<void>;
  beforeNewSession?: () => Promise<void>;
  beforeModelChange?: () => Promise<void>;
  beforeConfigChange?: () => Promise<void>;
  initialConfigOptions: v1.SessionConfigOption[] = [];
  private session = 0;
  private turn = 0;

  constructor(readonly version: 1 | 2, readonly capabilities = { list: true, load: true, resume: false }) {}

  create(title = "New conversation", cwd = "/workspace"): string {
    const id = `s-${++this.session}`;
    this.sessions.set(id, { id, title, cwd, v1History: [], v2History: [], state: "idle", messageIds: [], receipts: new Map(),
      updatedAt: "2026-10-02T12:00:00Z", configOptions: this.initialConfigOptions });
    return id;
  }

  open = (_url: string, _token: string | null | undefined, version: 1 | 2): AcpTransport => {
    const toAgent = new TransformStream<Uint8Array>();
    const toClient = new TransformStream<Uint8Array>();
    let resolveClosed: (code: number) => void = () => undefined;
    const closed = new Promise<number>((resolve) => { resolveClosed = resolve; });
    const peer: Peer = { ask: async () => ({ outcome: { outcome: "cancelled" } }), close: () => undefined, disconnect: () => undefined };
    this.peers.add(peer);
    const close = (code = 1000) => { this.peers.delete(peer); resolveClosed(code); peer.close(); };
    peer.disconnect = close;
    const lifecycle = { ready: Promise.resolve(), closed, close };
    let transport: AcpTransport;
    if (version === 2) {
      const firstBracket = new Map<string, string>();
      const remember = (session: FakeSession) => {
        const id = foreground(session);
        if (id && !firstBracket.has(session.id)) firstBracket.set(session.id, id);
      };
      const connection = v2.agent({ name: "test-agent" })
        .onRequest(v2.methods.agent.initialize, ({ params }) => {
          this.initialized.push(params.protocolVersion);
          return { protocolVersion: 2, info: { name: "test-agent", version: "1" }, capabilities: { session: this.imageSupported ? { prompt: { image: {} } } : {} } };
        })
        .onRequest(v2.methods.agent.session.new, async ({ params }) => {
          this.created.push(params);
          await this.beforeNewSession?.();
          const sessionId = this.create();
          peer.sessionId = sessionId;
          if (this.beforeModelChange) this.get(sessionId).configOptions = [{
            type: "select", id: "model", category: "model", name: "Model", currentValue: "default",
            options: [{ value: "alternate", name: "Alternate" }],
          }];
          return { sessionId, configOptions: configOptionsV2(this.get(sessionId).configOptions) };
        })
        .onRequest(v2.methods.agent.session.setConfigOption, async ({ params }) => {
          return { configOptions: configOptionsV2(await this.setConfigOption(params)) };
        })
        .onRequest(v2.methods.agent.session.resume, async ({ params, client }) => {
          this.restored.push({ method: "session/resume", sessionId: params.sessionId, cwd: params.cwd, replayFrom: params.replayFrom });
          const session = this.sessions.get(params.sessionId);
          if (!session) throw v2.RequestError.resourceNotFound(params.sessionId);
          peer.sessionId = session.id;
          if (params.replayFrom?.type === "start") {
            for (const note of session.v2History) await client.notify(v2.methods.client.session.update, note);
          }
          remember(session);
          await client.notify(v2.methods.client.session.update, stateNote(session));
          return { configOptions: configOptionsV2(session.configOptions) };
        })
        .onRequest(v2.methods.agent.session.list, ({ params }) => this.list(params.cursor))
        .onRequest(v2.methods.agent.session.prompt, async ({ params }) => {
          this.prompts.push(params);
          const session = this.get(params.sessionId);
          peer.sessionId = session.id;
          this.promptCalls += 1;
          if (this.failPrompt) throw new Error("Test prompt rejected");
          const envelope = jsonObjectFromUnknown(params._meta?.angee);
          const key = envelope?.idempotencyKey;
          const content = stableKey([params.prompt, envelope?.context ?? {}]);
          const receipt = typeof key === "string" && session.receipts.get(key);
          if (receipt) {
            if (content !== receipt.content) throw new v2.RequestError(-32000, "Changed prompt", { code: "CREATION_KEY_CONFLICT" });
            return { messageId: receipt.messageId, ...(receipt.settled ? { _meta: { angee: { settled: receipt.settled } } } : {}) };
          }
          const messageId = `m-${++this.turn}`;
          if (typeof key === "string") session.receipts.set(key, { messageId, content });
          const startsWork = session.messageIds.length === 0 && session.state === "idle";
          session.messageIds.push(messageId);
          const note: v2.UpdateSessionNotification = { sessionId: session.id, update: {
            sessionUpdate: "user_message", messageId, content: params.prompt,
          } };
          const accept = async () => {
            await this.emitV2(note);
          };
          if (this.echoBeforeResponse) await accept();
          // Schedule after the handler returns, so the prompt response precedes running.
          setTimeout(() => { void (async () => {
            if (!this.echoBeforeResponse) await accept();
            if (startsWork && this.startWork) await this.state(session.id, "running");
          })(); }, this.echoBeforeResponse ? 0 : 10);
          if (this.dropNextPromptResponse) {
            this.dropNextPromptResponse = false;
            peer.disconnect(1006);
          }
          return { messageId };
        })
        .onNotification(v2.methods.agent.session.cancel, async ({ params }) => {
          this.cancels.push(params);
          const session = this.get(params.sessionId);
          const envelope = jsonObjectFromUnknown(params._meta?.angee);
          const target = envelope && "turnId" in envelope ? envelope.turnId : firstBracket.get(session.id);
          if (!this.deferCancel && target && target === foreground(session)) await this.finish(session.id, "cancelled");
        })
        .connect(v2.ndJsonStream(toClient.writable, toAgent.readable));
      peer.close = () => connection.close();
      peer.sendV2 = (note) => {
        if (note.update.sessionUpdate === "state_update" && note.update.state === "running") remember(this.get(note.sessionId));
        return connection.client.notify(v2.methods.client.session.update, note);
      };
      peer.ask = (sessionId) => connection.client.request(v2.methods.client.session.requestPermission, {
        sessionId, title: "Allow the tool?", options: choices,
        subject: { type: "tool_call", toolCall: { toolCallId: "tool-1", title: "Update record", rawInput: { id: "record-1" } } },
      });
      transport = { ...lifecycle, protocolVersion: 2, stream: v2.ndJsonStream(toAgent.writable, toClient.readable) };
    } else {
      const restore = async ({ sessionId, cwd }: Pick<v1.LoadSessionRequest, "sessionId" | "cwd">, client: v1.AgentContext, method: string) => {
        peer.sessionId = sessionId;
        this.restored.push({ method, sessionId, cwd });
        const session = this.sessions.get(sessionId);
        if (!session) throw v1.RequestError.resourceNotFound(sessionId);
        if (method === "session/load") for (const note of session.v1History) await client.notify(v1.methods.client.session.update, note);
        return { configOptions: session.configOptions };
      };
      const connection = v1.agent({ name: "test-agent" })
        .onRequest(v1.methods.agent.initialize, ({ params }) => {
          this.initialized.push(params.protocolVersion);
          this.initializedV1.push(params);
          return { protocolVersion: 1, agentCapabilities: {
            loadSession: this.capabilities.load,
          promptCapabilities: { image: this.imageSupported },
            sessionCapabilities: { ...(this.capabilities.list ? { list: {} } : {}), ...(this.capabilities.resume ? { resume: {} } : {}) },
          } };
        })
        .onRequest(v1.methods.agent.session.new, async ({ params }) => {
          this.created.push(params);
          await this.beforeNewSession?.();
          const sessionId = this.create();
          peer.sessionId = sessionId;
          return { sessionId, configOptions: this.get(sessionId).configOptions };
        })
        .onRequest(v1.methods.agent.session.setConfigOption, async ({ params }) => ({
          configOptions: await this.setConfigOption(params),
        }))
        .onRequest(v1.methods.agent.session.load, ({ params, client }) => restore(params, client, "session/load"))
        .onRequest(v1.methods.agent.session.resume, ({ params, client }) => restore(params, client, "session/resume"))
        .onRequest(v1.methods.agent.session.list, ({ params }) => this.list(params.cursor))
        .onRequest(v1.methods.agent.session.prompt, ({ params }) => {
          this.prompts.push(params);
          this.promptCalls += 1;
          if (this.failPrompt) throw new Error("Test prompt rejected");
          const session = this.get(params.sessionId);
          session.state = "running";
          peer.sessionId = session.id;
          for (const content of params.prompt) session.v1History.push({ sessionId: session.id, update: { sessionUpdate: "user_message_chunk", content } });
          return new Promise<v1.PromptResponse>((resolve, reject) => {
            session.finishPrompt = (outcome) => {
              if (outcome instanceof v1.RequestError) reject(outcome);
              else resolve(outcome);
            };
          });
        })
        .onNotification(v1.methods.agent.session.cancel, async ({ params }) => {
          this.cancels.push(params);
          if (!this.deferCancel) await this.finish(params.sessionId, "cancelled");
        })
        .connect(v1.ndJsonStream(toClient.writable, toAgent.readable));
      peer.close = () => connection.close();
      peer.sendV1 = (note) => connection.client.notify(v1.methods.client.session.update, note);
      peer.ask = (sessionId) => connection.client.request(v1.methods.client.session.requestPermission, {
        sessionId, toolCall: { toolCallId: "tool-1", title: "Allow the tool?", rawInput: { id: "record-1" } }, options: choices,
      });
      transport = { ...lifecycle, protocolVersion: 1, stream: v1.ndJsonStream(toAgent.writable, toClient.readable) };
    }
    this.opened.push(transport);
    return transport;
  };

  async chunk(sessionId: string, text: string): Promise<void> {
    const history = this.get(sessionId).v2History;
    const last = history.at(-1)?.update;
    const messageId = last && v2.SessionUpdate.isAgentMessageChunk(last) ? last.messageId : `segment-${history.length}`;
    await this.emitV2({ sessionId, update: { sessionUpdate: "agent_message_chunk", messageId, content: { type: "text", text } } });
    const note: v1.SessionNotification = { sessionId, update: { sessionUpdate: "agent_message_chunk", content: { type: "text", text } } };
    this.get(sessionId).v1History.push(note);
    await Promise.all([...this.peers].filter((peer) => peer.sessionId === sessionId).map((peer) => peer.sendV1?.(note)));
  }

  async update(sessionId: string, update: v2.SessionUpdate): Promise<void> {
    await this.emitV2({ sessionId, update });
  }

  async notifyAccess(sessionId: string, access: "changed" | "revoked"): Promise<void> {
    const note = { sessionId, update: { sessionUpdate: "session_info_update" as const, _meta: { angee: { access } } } };
    await Promise.all([...this.peers].filter((peer) => peer.sessionId === sessionId)
      .map((peer) => peer.sendV2?.(note) ?? peer.sendV1?.(note)));
  }

  disconnect(code: number, sessionId?: string): void {
    for (const peer of this.peers) {
      if (sessionId === undefined || peer.sessionId === sessionId) peer.disconnect(code);
    }
  }

  async state(sessionId: string, state: FakeSession["state"], stopReason?: string): Promise<void> {
    const session = this.get(sessionId);
    session.state = state;
    session.stopReason = stopReason;
    await this.emitV2(stateNote(session));
  }

  async finish(sessionId: string, stopReason: v1.StopReason | "_angee/failed" = "end_turn", errorText: string | null = "Stored readable error"): Promise<void> {
    if (this.version === 2 && stopReason === "_angee/failed" && errorText !== null) {
      await this.emitV2({ sessionId, update: { sessionUpdate: "agent_message", messageId: `error-${this.get(sessionId).v2History.length}`, content: [{ type: "text", text: errorText }] } });
    }
    await this.state(sessionId, "idle", stopReason);
    this.get(sessionId).finishPrompt?.(stopReason === "_angee/failed"
      ? new v1.RequestError(v1.RequestError.internalError().code, errorText ?? "The agent turn failed.", { code: "AGENT_TURN_FAILED" })
      : { stopReason });
    this.get(sessionId).finishPrompt = undefined;
    const session = this.get(sessionId);
    const ended = session.messageIds.shift();
    for (const receipt of session.receipts.values()) if (receipt.messageId === ended) receipt.settled = stopReason;
    if (session.messageIds.length) await this.state(sessionId, "running");
  }

  async ask(sessionId: string): Promise<void> {
    await this.state(sessionId, "requires_action");
    await Promise.all([...this.peers].filter((peer) => peer.sessionId === sessionId).map(async (peer) => {
      try { this.permissions.push(await peer.ask(sessionId)); } catch { /* A disconnected request belongs to its old socket. */ }
    }));
  }

  async history(title: string, text: string, cwd?: string): Promise<string> {
    const id = this.create(title, cwd);
    this.get(id).messageIds.push(`history-user-${id}`);
    await this.emitV2({ sessionId: id, update: { sessionUpdate: "user_message", messageId: `history-user-${id}`, content: [{ type: "text", text: title }] } });
    await this.state(id, "running");
    await this.emitV2({ sessionId: id, update: { sessionUpdate: "agent_message", messageId: `history-agent-${id}`, content: [{ type: "text", text }] } });
    this.get(id).v1History.push(
      { sessionId: id, update: { sessionUpdate: "user_message_chunk", content: { type: "text", text: title } } },
      { sessionId: id, update: { sessionUpdate: "agent_message_chunk", content: { type: "text", text } } },
    );
    await this.finish(id);
    return id;
  }

  close(): void { for (const transport of this.opened) transport.close(); }

  private async list(cursor?: string | null): Promise<v1.ListSessionsResponse> {
    this.listCalls += 1;
    await this.beforeList?.();
    const all = [...this.sessions.values()].reverse();
    const start = Number(cursor ?? 0);
    const sessions = all.slice(start, start + 2).map(({ id, title, cwd, updatedAt }) => ({ sessionId: id, title, cwd, updatedAt }));
    return { sessions, ...(start + 2 < all.length ? { nextCursor: this.repeatCursor && cursor ? cursor : String(start + 2) } : {}) };
  }

  private async setConfigOption(request: v1.SetSessionConfigOptionRequest | v2.SetSessionConfigOptionRequest) {
    this.configChanges.push(request);
    const { sessionId, configId, value } = request;
    await this.beforeConfigChange?.();
    if (configId === "model") await this.beforeModelChange?.();
    const session = this.get(sessionId);
    session.configOptions = session.configOptions.map((option) => {
      if (option.id !== configId) return option;
      if (option.type === "boolean" && typeof value === "boolean") return { ...option, currentValue: value };
      if (option.type === "select" && typeof value === "string") return { ...option, currentValue: value };
      return option;
    });
    return session.configOptions;
  }

  private get(id: string): FakeSession {
    const session = this.sessions.get(id);
    if (!session) throw new Error(`Unknown test session ${id}`);
    return session;
  }

  private async emitV2(note: v2.UpdateSessionNotification): Promise<void> {
    this.get(note.sessionId).v2History.push(note);
    await Promise.all([...this.peers].filter((peer) => peer.sessionId === note.sessionId).map((peer) => peer.sendV2?.(note)));
  }
}

function configOptionsV2(options: v1.SessionConfigOption[]): v2.SessionConfigOption[] {
  return options.map(({ id, ...option }) => option.type === "select" ? {
    ...option, configId: id,
    options: option.options.flatMap((entry) => "options" in entry ? entry.options : [entry]),
  } : { ...option, configId: id });
}
