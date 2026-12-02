import { createUiTestProviders, type UiTestProviderOptions } from "@angee/ui/testing";
import type { DataProvider } from "@angee/refine";

import type { DocumentType } from "@angee/gql/console";

import { AgentChatEndpointMutation, AgentRoster, HomeAgent, RenderAgentPrompt, ResolveSessionForView, type AgentChatEndpoint, type AgentRosterItem } from "./documents";
import type { FakeAcpAgent } from "./acp-test-agent";

/** Native Refine reads/mutations over a fixture provider; only the server boundary is fake. */
export interface AcpProviderOptions {
  homeAgent?: DocumentType<typeof HomeAgent>["home_agent"];
  sessionBootstrap?: AgentChatEndpoint["session_bootstrap"];
  modelHandle?: string;
  expiresAt?: () => string;
  mint?: () => Promise<void>;
  renderPrompt?: () => Promise<string>;
  resources?: UiTestProviderOptions["resources"];
  agents?: readonly AgentRosterItem[];
  preferredAgentId?: string;
}
export function createAcpTestProviders(agent: FakeAcpAgent, protocolVersion: number = agent.version, options: AcpProviderOptions = {}) {
  return createUiTestProviders({
    resources: options.resources,
    queryClientConfig: { defaultOptions: { queries: { retry: false, staleTime: Infinity } } },
    dataProvider: {
      custom: async ({ meta }: Parameters<NonNullable<DataProvider["custom"]>>[0]) => {
        if (meta?.gqlMutation === AgentChatEndpointMutation) {
          await options.mint?.();
          return { data: { agent_chat_endpoint: {
            url: "/acp/agents/agt-1/", token: "", expires_at: options.expiresAt?.() ?? "", mcp_servers: {},
            model_handle: options.modelHandle ?? "", protocol_version: protocolVersion, session_bootstrap: options.sessionBootstrap ?? null,
          } } };
        }
        if (meta?.gqlMutation === RenderAgentPrompt) return { data: { render_agent_prompt: await options.renderPrompt?.() ?? "" } };
        if (meta?.gqlQuery === HomeAgent) return { data: { home_agent: options.homeAgent ?? null } };
        if (meta?.gqlQuery === AgentRoster) return { data: { chat_agents: options.agents ?? [{
          agent_id: "agt-1", agent_name: "Scout", status: "running",
          model_handle: "",
        }] } };
        if (meta?.gqlQuery === ResolveSessionForView) return { data: {
          resolve_session_for_view: options.preferredAgentId ? { agent_id: options.preferredAgentId } : null,
        } };
        throw new Error("Unexpected authored test operation");
      },
    },
  });
}
