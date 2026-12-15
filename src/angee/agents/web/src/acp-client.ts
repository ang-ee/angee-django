import * as v1 from "@agentclientprotocol/sdk";
import * as v2 from "@agentclientprotocol/sdk/experimental/v2";
import { jsonObjectFromUnknown } from "@angee/ui";

import type { AcpTransport } from "./acp-transport";

export type AcpNotification =
  | { protocolVersion: 1; params: v1.SessionNotification }
  | { protocolVersion: 2; params: v2.UpdateSessionNotification };
export type AcpPermissionRequest = v1.RequestPermissionRequest | v2.RequestPermissionRequest;
export const ACP_META_NAMESPACE = "angee";
export const ACP_TURN_FAILED = "_angee/failed";

export type AcpPromptResult =
  | { messageId: string; settled?: string; stopReason?: never; failureMessage?: never }
  | { stopReason: v1.StopReason; messageId?: never; failureMessage?: never }
  | { stopReason: typeof ACP_TURN_FAILED; messageId?: never; failureMessage: string };

/** The two SDK APIs adapted to the operations consumed by the one chat runtime. */
export interface AcpClient {
  protocolVersion: 1 | 2;
  promptCapabilities: v1.PromptCapabilities;
  canList: boolean;
  canLoad: boolean;
  canRestore: boolean;
  newSession: (request: v1.NewSessionRequest) => Promise<v1.NewSessionResponse>;
  restoreSession: (request: v1.LoadSessionRequest) => Promise<Pick<v1.LoadSessionResponse, "configOptions">>;
  listSessions: (cursor?: string, signal?: AbortSignal) => Promise<v1.ListSessionsResponse>;
  prompt: (request: v1.PromptRequest) => Promise<AcpPromptResult>;
  cancel: (sessionId: string, turnId?: string) => Promise<void>;
  setSessionConfigOption: (request: v1.SetSessionConfigOptionRequest) => Promise<v1.SetSessionConfigOptionResponse>;
  close: () => void;
}

/** Construct the version-specific SDK client; each SDK validates its own wire boundary. */
export async function connectAcp(
  transport: AcpTransport,
  onUpdate: (note: AcpNotification) => void,
  onPermission: (request: AcpPermissionRequest) => Promise<v1.RequestPermissionResponse>,
): Promise<AcpClient> {
  if (transport.protocolVersion === 2) {
    const connection = v2.client({ name: "angee-web" })
      .onNotification(v2.methods.client.session.update, ({ params }) => onUpdate({ protocolVersion: 2, params }))
      .onRequest(v2.methods.client.session.requestPermission, ({ params }) => onPermission(params))
      .connect(transport.stream);
    await transport.ready;
    const init = await connection.agent.request(v2.methods.agent.initialize, {
      protocolVersion: v2.PROTOCOL_VERSION,
      info: { name: "angee-web", version: "0.0.0" },
      capabilities: {},
    });
    const session = init.capabilities?.session;
    const prompt = session?.prompt;
    return {
      protocolVersion: 2,
      promptCapabilities: { image: prompt?.image != null, embeddedContext: prompt?.embeddedContext != null },
      // In v2, session/list and session/resume are baseline session methods.
      canList: session != null,
      canLoad: session != null,
      canRestore: session != null,
      newSession: async (request) => {
        const result = await connection.agent.request(v2.methods.agent.session.new, {
          ...request, mcpServers: toV2Servers(request.mcpServers),
        });
        return { sessionId: result.sessionId, configOptions: result.configOptions && v2ConfigOptions(result.configOptions) };
      },
      restoreSession: async (request) => {
        const result = await connection.agent.request(v2.methods.agent.session.resume, {
          ...request, mcpServers: toV2Servers(request.mcpServers), replayFrom: { type: "start" },
        });
        return { configOptions: result.configOptions && v2ConfigOptions(result.configOptions) };
      },
      listSessions: (cursor, signal) => connection.agent.request(v2.methods.agent.session.list, { cursor }, { cancellationSignal: signal }),
      prompt: async (request) => {
        const { messageId, _meta } = await connection.agent.request(v2.methods.agent.session.prompt, request);
        const settled = jsonObjectFromUnknown(_meta?.[ACP_META_NAMESPACE])?.settled;
        return typeof settled === "string" ? { messageId, settled } : { messageId };
      },
      cancel: (sessionId, turnId) => connection.agent.notify(v2.methods.agent.session.cancel, {
        sessionId, ...(turnId !== undefined ? { _meta: { [ACP_META_NAMESPACE]: { turnId } } } : {}),
      }),
      setSessionConfigOption: async (request) => {
        const result = await connection.agent.request(v2.methods.agent.session.setConfigOption, {
          ...request, type: typeof request.value === "boolean" ? "boolean" : "id",
        });
        return { configOptions: v2ConfigOptions(result.configOptions) };
      },
      close: () => connection.close(),
    };
  }
  const connection = v1.client({ name: "angee-web" })
    .onNotification(v1.methods.client.session.update, ({ params }) => onUpdate({ protocolVersion: 1, params }))
    .onRequest(v1.methods.client.session.requestPermission, ({ params }) => onPermission(params))
    .connect(transport.stream);
  await transport.ready;
  const init = await connection.agent.request(v1.methods.agent.initialize, {
    protocolVersion: v1.PROTOCOL_VERSION, clientCapabilities: { session: { configOptions: { boolean: {} } } },
  });
  return {
    protocolVersion: 1,
    promptCapabilities: init.agentCapabilities?.promptCapabilities ?? {},
    canList: init.agentCapabilities?.sessionCapabilities?.list != null,
    canLoad: init.agentCapabilities?.loadSession === true,
    canRestore: init.agentCapabilities?.loadSession === true || init.agentCapabilities?.sessionCapabilities?.resume != null,
    newSession: (request) => connection.agent.request(v1.methods.agent.session.new, request),
    restoreSession: (request) => connection.agent.request(
      init.agentCapabilities?.loadSession ? v1.methods.agent.session.load : v1.methods.agent.session.resume,
      request,
    ),
    listSessions: (cursor, signal) => connection.agent.request(v1.methods.agent.session.list, { cursor }, { cancellationSignal: signal }),
    prompt: async (request) => {
      try {
        const result = await connection.agent.request(v1.methods.agent.session.prompt, request);
        return { stopReason: result.stopReason };
      } catch (error) {
        // V1's prompt RPC also reports settlement. This specific error means
        // the server accepted the prompt and the turn later failed.
        if (error instanceof v1.RequestError && jsonObjectFromUnknown(error.data)?.code === "AGENT_TURN_FAILED") {
          return { stopReason: ACP_TURN_FAILED, failureMessage: error.message.trim() };
        }
        throw error;
      }
    },
    cancel: (sessionId) => connection.agent.notify(v1.methods.agent.session.cancel, { sessionId }),
    setSessionConfigOption: (request) => connection.agent.request(v1.methods.agent.session.setConfigOption, request),
    close: () => connection.close(),
  };
}

/** The server has a receipt for different content under this draft key. */
export function isAcpKeyConflict(error: unknown): boolean {
  return error instanceof v2.RequestError && jsonObjectFromUnknown(error.data)?.code === "CREATION_KEY_CONFLICT";
}

/** The native restore error covers both missing and inaccessible sessions. */
export function isAcpResourceNotFound(error: unknown): boolean {
  return error instanceof v1.RequestError && error.code === v1.RequestError.resourceNotFound().code;
}

export type AcpSelectOption = Extract<v1.SessionConfigOption, { type: "select" }>;
export type AcpBooleanOption = Extract<v1.SessionConfigOption, { type: "boolean" }>;

export function isSessionToolOption(option: v1.SessionConfigOption): option is AcpBooleanOption {
  return option.type === "boolean" && option.category === "_angee_tools";
}

export function sessionModelOption(options: readonly v1.SessionConfigOption[]): AcpSelectOption | undefined {
  return options.find((option): option is AcpSelectOption => option.type === "select" && option.category === "model");
}

export function configSelectChoices(
  option: Pick<AcpSelectOption, "options"> | Pick<v2.SessionConfigSelect, "options">,
): v1.SessionConfigSelectOption[] {
  return option.options.flatMap((entry) => "options" in entry ? entry.options : [entry]);
}

/** Apply the configured model when starting a session with an external ACP agent. */
export async function selectSessionModel(
  connection: Pick<AcpClient, "setSessionConfigOption">,
  session: v1.NewSessionResponse,
  modelHandle: string,
  unavailable: string,
): Promise<readonly v1.SessionConfigOption[]> {
  const options = session.configOptions ?? [];
  const option = sessionModelOption(options);
  if (!modelHandle || !option) return options;
  const match = configSelectChoices(option).find((value) => value.value === modelHandle || value.name === modelHandle);
  if (!match) throw new Error(unavailable);
  if (option.currentValue === match.value) return options;
  const { configOptions } = await connection.setSessionConfigOption({
    sessionId: session.sessionId, configId: option.id, value: match.value,
  });
  return configOptions;
}

function toV2Servers(servers: v1.McpServer[]): v2.McpServer[] {
  return servers.map((server) => "type" in server ? server : { ...server, type: "stdio" });
}

/** Normalize the SDK's two known option variants onto the existing v1 types. */
export function v2ConfigOptions(options: v2.SessionConfigOption[] | undefined): v1.SessionConfigOption[] {
  const normalized: v1.SessionConfigOption[] = [];
  for (const option of options ?? []) {
    if (v2.SessionConfigOption.isSelect(option)) {
      const { configId, ...select } = option;
      normalized.push({
        ...select, id: configId, options: configSelectChoices(option),
      });
    } else if (v2.SessionConfigOption.isBoolean(option)) {
      const { configId, ...toggle } = option;
      normalized.push({ ...toggle, id: configId });
    }
  }
  return normalized;
}
