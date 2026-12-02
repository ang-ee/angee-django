import type { ReactElement } from "react";
import { useAuthoredQuery } from "@angee/refine";
import { EmptyState, ErrorBanner, LoadingPanel, NavLink, PrimaryPanePublisher, buttonVariants, useRouteHref, useRuntimeAuth } from "@angee/ui";

import { HomeAgent } from "../documents";
import { useAgentsT } from "../i18n";
import { AgentChat } from "./AgentChat";
import { AgentSessionsRail } from "./AgentSessionsRail";

/** The installed chief of staff, composed onto the same ACP chat and history owners. */
export function AgentHomePage(): ReactElement {
  const t = useAgentsT();
  const { user } = useRuntimeAuth();
  const routeHref = useRouteHref();
  const query = useAuthoredQuery(HomeAgent, {}, { models: ["agents.Agent", "agents.InferenceModel"], errorNotification: false });
  const agent = query.data?.home_agent;
  const greeting = user?.name ? t("home.greeting", { name: user.name }) : t("home.greetingAnonymous");

  if (query.isLoading) return <LoadingPanel />;
  if (query.error) return <ErrorBanner description={t("home.loadFailed")} />;
  if (!agent?.can_chat) return <EmptyState
    title={greeting}
    description={t(agent?.can_configure ? "home.setup" : "home.unavailable")}
    actions={agent?.can_configure ? <NavLink
      href={routeHref("agents.agent", { id: agent.agent_id })}
      className={buttonVariants({ variant: "primary" })} variant="unstyled"
    >{t("home.configure")}</NavLink> : undefined}
    fill
  />;

  return <div className="min-h-0 min-w-0 flex-1">
    <AgentChat
      key={agent.agent_id}
      agentId={agent.agent_id}
      agentName={agent.agent_name}
      view={{ kind: "dashboard", type: "agents/home" }}
      includeViewContext={false}
      presentation="page"
      sessionId={agent.runs_in_process ? agent.session_id : undefined}
      welcome={<EmptyState
        title={greeting}
        description={t("home.intro", { name: agent.agent_name })}
        className="min-h-0 border-0 bg-transparent py-8"
      />}
      renderSessionNavigation={(sessions) => <PrimaryPanePublisher node={<AgentSessionsRail sessions={sessions} />} />}
    />
  </div>;
}
