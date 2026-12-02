import { useAuthoredQuery } from "@angee/refine";

import { AgentRoster } from "../documents";

const EMPTY_ROSTER = [] as const;

/** The actor's callable agents, shared by the drawer and sessions page. */
export function useChatAgents() {
  const { data, isFetching, error } = useAuthoredQuery(AgentRoster, undefined, {
    models: ["agents.Agent", "agents.AgentSession"],
    errorNotification: false,
  });
  return {
    agents: data?.chat_agents ?? EMPTY_ROSTER,
    loading: isFetching && data === undefined,
    error: data === undefined ? error : null,
  };
}
