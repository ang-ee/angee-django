import { useAuthoredQuery } from "@angee/refine";

import { AGENT_SESSION_MODEL, AgentRoster, CHAT_AVAILABILITY_MODELS } from "../documents";

const EMPTY_ROSTER = [] as const;

/** The actor's accessible agents, shared by the drawer and sessions page. */
export function useChatAgents() {
  const { data, isFetching, error } = useAuthoredQuery(AgentRoster, undefined, {
    models: [...CHAT_AVAILABILITY_MODELS, AGENT_SESSION_MODEL],
    errorNotification: false,
  });
  return {
    agents: data?.chat_agents ?? EMPTY_ROSTER,
    loading: isFetching && data === undefined,
    error: data === undefined ? error : null,
  };
}
