import type { ReactElement } from "react";
import { useAuthoredQuery } from "@angee/refine";
import {
  DropdownMenu, EmptyState, ErrorBanner, Glyph, LoadingPanel, NavLink, buttonVariants, recordTargetHref,
  useDraftScope, useRouteHref, useRuntimeAuth, type DashboardWidgetRenderProps,
} from "@angee/ui";

import { CHAT_AVAILABILITY_MODELS, HomeAgent } from "../documents";
import { useAgentsT } from "../i18n";
import { AgentChat } from "../views/AgentChat";
import { RoutedAgentChat } from "../views/RoutedAgentChat";
import { AGENT_TOOLS_TAB } from "../views/agent-record";

/** The installed chief of staff in either the dashboard page or a grid widget. */
export default function AngeeWidget({ presentation, spec }: DashboardWidgetRenderProps): ReactElement {
  const t = useAgentsT();
  const draftSurface = useDraftScope(`widget/${encodeURIComponent(spec.id)}`);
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
    >{t(agent?.can_configure ? "home.setupAction" : "agent.browseTemplates")}</NavLink>}
    fill
  />;

  const configureHref = agent.can_configure_tools
    ? recordTargetHref(routeHref("agents.agent", { id: agent.agent_id }), { tab: AGENT_TOOLS_TAB })
    : undefined;
  const chat = {
    agentId: agent.agent_id,
    agentName: agent.agent_name,
    conversationMenuItems: configureHref ? (
      <DropdownMenu.LinkItem href={configureHref} closeOnClick>
        <Glyph decorative name="settings" />
        {t("home.configure")}
      </DropdownMenu.LinkItem>
    ) : null,
    welcome: <EmptyState
      title={greeting}
      description={t("home.intro", { name: agent.agent_name })}
      className="min-h-0 border-0 bg-transparent py-8"
    />,
  };
  return presentation === "page"
    ? <RoutedAgentChat key={agent.agent_id} {...chat} presentation="page" />
    : <AgentChat key={agent.agent_id} {...chat} presentation="panel" draftSurface={draftSurface} />;
}
