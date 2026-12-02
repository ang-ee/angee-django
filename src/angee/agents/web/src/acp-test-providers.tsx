import { createUiTestProviders } from "@angee/ui/testing";
import type { DataProvider } from "@angee/refine";

import type { DocumentType } from "@angee/gql/console";

import { AgentChatEndpointMutation, AgentRoster, HomeAgent, RenderAgentPrompt, type AgentChatEndpoint } from "./documents";
import type { FakeAcpAgent } from "./acp-test-agent";

/** Native Refine reads/mutations over a fixture provider; only the server boundary is fake. */
export interface AcpProviderOptions {
  homeAgent?: DocumentType<typeof HomeAgent>["home_agent"];
  sessionBootstrap?: AgentChatEndpoint["session_bootstrap"];
  modelHandle?: string;
  expiresAt?: () => string;
  mint?: () => Promise<void>;
  renderPrompt?: () => Promise<string>;
}
export function createAcpTestProviders(agent: FakeAcpAgent, protocolVersion: number = agent.version, options: AcpProviderOptions = {}) {
  return createUiTestProviders({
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
        if (meta?.gqlQuery === AgentRoster) return { data: { agents: [{
          id: "agt-1", name: "Scout", runtime_status: "RUNNING",
          is_template: false, updated_at: "2026-10-02", model: null,
        }] } };
        throw new Error("Unexpected authored test operation");
      },
    },
  });
}
