import type { ReactElement } from "react";
import { useAuthoredQuery } from "@angee/refine";
import {
  DropdownMenu, EmptyState, ErrorBanner, Glyph, LoadingPanel, NavLink, buttonVariants, recordTargetHref,
  useRouteHref, useRuntimeAuth, type DashboardWidgetRenderProps,
} from "@angee/ui";

import { CHAT_AVAILABILITY_MODELS, HomeAgent } from "../documents";
import { useAgentsT } from "../i18n";
import { AgentChat } from "../views/AgentChat";
import { RoutedAgentChat } from "../views/RoutedAgentChat";
import { AGENT_TOOLS_TAB } from "../views/agent-record";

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
  const configureHref = agent?.can_configure
    ? recordTargetHref(routeHref("agents.agent", { id: agent.agent_id }), { tab: AGENT_TOOLS_TAB })
    : undefined;
  if (!agent?.can_chat) return <EmptyState
    title={greeting}
    description={t(configureHref ? "home.setup" : "home.unavailable")}
    actions={<NavLink
      href={configureHref ?? routeHref("agents.templates")}
      className={buttonVariants({ variant: "primary" })} variant="unstyled"
    >{t(configureHref ? "home.setupAction" : "agent.browseTemplates")}</NavLink>}
    fill
  />;

  const Chat = presentation === "page" ? RoutedAgentChat : AgentChat;
  return <Chat
    key={agent.agent_id}
    agentId={agent.agent_id}
    agentName={agent.agent_name}
    presentation={presentation === "page" ? "page" : "panel"}
    conversationMenuItems={configureHref ? (
      <DropdownMenu.LinkItem href={configureHref} closeOnClick>
        <Glyph decorative name="settings" />
        {t("home.configure")}
      </DropdownMenu.LinkItem>
    ) : null}
    welcome={<EmptyState
      title={greeting}
      description={t("home.intro", { name: agent.agent_name })}
      className="min-h-0 border-0 bg-transparent py-8"
    />}
  />;
}
