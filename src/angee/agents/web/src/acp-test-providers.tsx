import { createUiTestProviders, type UiTestProviderOptions } from "@angee/ui/testing";
import { ToastProvider } from "@angee/ui";
import type { DataProvider, DocumentVariables } from "@angee/refine";
import { testDataResource } from "@angee/metadata/testing";
import type { ComponentProps } from "react";

import type { DocumentType } from "@angee/gql/console";

import { AGENT_SESSION_MODEL, AgentChatEndpointMutation, AgentSessionAccessDocument, AgentRoster, HomeAgent, RenderAgentPrompt, ResolveSessionForView, type AgentChatEndpoint, type AgentRosterItem } from "./documents";
import type { FakeAcpAgent } from "./acp-test-agent";

const sessionResource = testDataResource(AGENT_SESSION_MODEL, {
  modelName: "agent_session", resourceType: "agents/session",
  grantable: [
    { relation: "viewer", label: "Viewer", permission: "share", subjects: [] },
    { relation: "commenter", label: "Commenter", permission: "share", subjects: [] },
  ],
});

/** Native Refine reads/mutations over a fixture provider; only the server boundary is fake. */
export interface AcpProviderOptions {
  homeAgent?: DocumentType<typeof HomeAgent>["home_agent"];
  sessionBootstrap?: AgentChatEndpoint["session_bootstrap"];
  canStart?: boolean;
  dataAccess?: (variables: DocumentVariables<typeof AgentSessionAccessDocument>) =>
    DocumentType<typeof AgentSessionAccessDocument>["agent_session_access"] | Promise<DocumentType<typeof AgentSessionAccessDocument>["agent_session_access"]>;
  sessionAccess?: (id: string) => { status: string; permissions: string[] } | null;
  modelHandle?: string;
  expiresAt?: () => string;
  mint?: () => Promise<void>;
  renderPrompt?: () => Promise<string>;
  resources?: UiTestProviderOptions["resources"];
  agents?: readonly AgentRosterItem[];
  preferredAgentId?: string;
  onPreferredAgentRead?: () => void;
}
export function createAcpTestProviders(agent: FakeAcpAgent, protocolVersion: number = agent.version, options: AcpProviderOptions = {}) {
  const providers = createUiTestProviders({
    resources: options.sessionBootstrap ? [sessionResource, ...(options.resources ?? [])] : options.resources,
    queryClientConfig: { defaultOptions: { queries: { retry: false, staleTime: Infinity } } },
    dataProvider: {
      getOne: async ({ id, resource }: Parameters<DataProvider["getOne"]>[0]) => {
        if (resource !== "agent_sessions" || typeof id !== "string" || !agent.sessions.has(id)) return { data: null };
        const access = options.sessionAccess ? options.sessionAccess(id) : { status: "IDLE", permissions: ["comment", "write", "manage"] };
        return { data: access && { id, title: agent.sessions.get(id)?.title, ...access } };
      },
      custom: async ({ meta }: Parameters<NonNullable<DataProvider["custom"]>>[0]) => {
        if (meta?.gqlMutation === AgentChatEndpointMutation) {
          await options.mint?.();
          return { data: { agent_chat_endpoint: {
            url: "/acp/agents/agt-1/", token: "", expires_at: options.expiresAt?.() ?? "", mcp_servers: {},
            model_handle: options.modelHandle ?? "", protocol_version: protocolVersion, can_start: options.canStart ?? true,
            session_bootstrap: options.sessionBootstrap ?? null,
          } } };
        }
        if (meta?.gqlMutation === RenderAgentPrompt) return { data: { render_agent_prompt: await options.renderPrompt?.() ?? "" } };
        if (meta?.gqlQuery === AgentSessionAccessDocument) {
          const variables = meta.gqlVariables as DocumentVariables<typeof AgentSessionAccessDocument>;
          return { data: { agent_session_access: await options.dataAccess?.(variables) ?? null } };
        }
        if (meta?.gqlQuery === HomeAgent) return { data: { home_agent: options.homeAgent ?? null } };
        if (meta?.gqlQuery === AgentRoster) return { data: { chat_agents: options.agents ?? [{
          agent_id: "agt-1", agent_name: "Scout", status: "running",
          model_handle: "", owner_name: null,
        }] } };
        if (meta?.gqlQuery === ResolveSessionForView) {
          options.onPreferredAgentRead?.();
          return { data: {
            resolve_session_for_view: options.preferredAgentId ? { agent_id: options.preferredAgentId } : null,
          } };
        }
        throw new Error("Unexpected authored test operation");
      },
    },
  });
  function Provider({ children, ...props }: ComponentProps<typeof providers.Provider>) {
    return <providers.Provider {...props}><ToastProvider>{children}</ToastProvider></providers.Provider>;
  }
  return { ...providers, Provider };
}
