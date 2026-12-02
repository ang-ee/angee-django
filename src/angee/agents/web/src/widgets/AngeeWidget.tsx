import type { ReactElement } from "react";
import { useAuthoredQuery } from "@angee/refine";
import {
  EmptyState, ErrorBanner, LoadingPanel, NavLink, buttonVariants,
  useRouteHref, useRuntimeAuth, type DashboardWidgetRenderProps,
} from "@angee/ui";

import { CHAT_AVAILABILITY_MODELS, HomeAgent } from "../documents";
import { useAgentsT } from "../i18n";
import { AgentChat } from "../views/AgentChat";
import { RoutedAgentChat } from "../views/RoutedAgentChat";

/** The installed chief of staff in either the dashboard page or a grid widget. */
export default function AngeeWidget({ presentation }: DashboardWidgetRenderProps): ReactElement {
  const t = useAgentsT();
  const { user } = useRuntimeAuth();
  const routeHref = useRouteHref();
  const query = useAuthoredQuery(HomeAgent, {}, { models: CHAT_AVAILABILITY_MODELS, errorNotification: false });
  const agent = query.data?.home_agent;
  const greeting = user?.name ? t("home.greeting", { name: user.name }) : t("home.greetingAnonymous");

  if (query.isLoading) return <LoadingPanel />;
  if (!query.data && query.error) return <ErrorBanner description={t("home.loadFailed")} />;
  if (!agent?.can_chat) return <EmptyState
    title={greeting}
    description={t(agent?.can_configure ? "home.setup" : "home.unavailable")}
    actions={<NavLink
      href={agent?.can_configure ? routeHref("agents.agent", { id: agent.agent_id }) : routeHref("agents.templates")}
      className={buttonVariants({ variant: "primary" })} variant="unstyled"
    >{t(agent?.can_configure ? "home.configure" : "agent.browseTemplates")}</NavLink>}
    fill
  />;

  const Chat = presentation === "page" ? RoutedAgentChat : AgentChat;
  return <Chat
    key={agent.agent_id}
    agentId={agent.agent_id}
    agentName={agent.agent_name}
    presentation={presentation === "page" ? "page" : "panel"}
    welcome={<EmptyState
      title={greeting}
      description={t("home.intro", { name: agent.agent_name })}
      className="min-h-0 border-0 bg-transparent py-8"
    />}
  />;
}
