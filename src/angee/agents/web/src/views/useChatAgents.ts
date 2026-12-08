import { USER_MODEL } from "@angee/iam";
import { useAuthoredQuery } from "@angee/refine";

import { AGENT_SESSION_MODEL, AgentRoster, CHAT_AVAILABILITY_MODELS, type AgentRosterItem } from "../documents";
import type { useAgentsT } from "../i18n";

const EMPTY_ROSTER = [] as const;

/** Distinguish same-named instances by their readable human owner. */
export function agentRosterLabel(agent: AgentRosterItem, t: ReturnType<typeof useAgentsT>): string {
  return agent.owner_name ? t("chat.agentWithOwner", { name: agent.agent_name, owner: agent.owner_name }) : agent.agent_name;
}

/** The actor's accessible agents, shared by the drawer and sessions page. */
export function useChatAgents() {
  const { data, isFetching, error } = useAuthoredQuery(AgentRoster, undefined, {
    models: [...CHAT_AVAILABILITY_MODELS, AGENT_SESSION_MODEL, USER_MODEL],
    errorNotification: false,
  });
  return {
    agents: data?.chat_agents ?? EMPTY_ROSTER,
    loading: isFetching && data === undefined,
    revalidating: isFetching,
    error: data === undefined ? error : null,
  };
}
