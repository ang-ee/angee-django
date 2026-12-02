import * as React from "react";
import { useNavigate, useRouter } from "@tanstack/react-router";
import {
  EmptyState, ErrorBanner, Glyph, LoadingPanel, NavLink, PrimaryPanePublisher, SessionRail, SessionRailItem, SkeletonText, StatusDot, buttonVariants, statusLabel, useBreadcrumbLeafLabel, useStatusTone, useRouteHref, useRouteRecordId, useRouteSearch } from "@angee/ui";

import { useAgentsT } from "../i18n";
import type { AgentChatView } from "../documents";
import { AgentChooser } from "./AgentChooser";
import { RoutedAgentChat, agentSessionSearch } from "./RoutedAgentChat";
import { KeptAliveAgents, useOpenedAgents } from "./useOpenedAgents";
import { agentRosterLabel, useChatAgents } from "./useChatAgents";

/**
 * The full-page sessions view: shared rails select the agent and an accessible
 * ACP session. The selected session's replay and live conversation fill the rest.
 *
 * The rail is published into the shell's primary (left explorer) pane; this
 * component returns only the conversation content. The URL `:id`
 * is the single owner of which agent is shown — the rail rows and the heal-redirect both
 * write it, and the page's parent route stays mounted across `:id` changes, which is the
 * substrate keep-alive needs. Each opened agent renders one stable `<RoutedAgentChat>` and only
 * the selected one is shown (the rest hidden but kept alive), so switching back restores
 * that agent's own transcript with zero cross-wiring — the exact keep-alive owners
 * `useOpenedAgents`/`KeptAliveAgents` share with the side-chatter, so the two switchers can
 * never drift.
 */
export function AgentSessionsPage(): React.ReactElement {
  const statusTone = useStatusTone();
  const t = useAgentsT();
  const navigate = useNavigate();
  const router = useRouter();
  const routeHref = useRouteHref();
  const selectedId = useRouteRecordId() ?? null;
  const search = useRouteSearch();
  const templatesHref = routeHref("agents.templates");
  const sessionHref = React.useCallback(
    (id: string) => routeHref("agents.session", { id }),
    [routeHref],
  );

  const { agents, error, loading, revalidating } = useChatAgents();
  const selected = agents.find((agent) => agent.agent_id === selectedId);
  useBreadcrumbLeafLabel(selected && agentRosterLabel(selected, t));
  const onlyAgent = agents.length === 1 ? agents[0] : undefined;
  const focusAgentId = React.useRef<string | null>(null);
  const chooseAgent = React.useCallback((id: string) => {
    focusAgentId.current = id;
    void navigate({ to: sessionHref(id), search: agentSessionSearch() });
  }, [navigate, sessionHref]);
  const focusHeading = React.useCallback((heading: HTMLHeadingElement | null) => {
    if (!heading || focusAgentId.current !== selectedId) return;
    queueMicrotask(() => {
      if (heading.isConnected && !heading.closest("[hidden]") && focusAgentId.current === selectedId) {
        focusAgentId.current = null;
        heading.focus({ preventScroll: true });
      }
    });
  }, [selectedId]);

  React.useEffect(() => {
    if (revalidating || selected || agents.length === 0) return;
    const target = onlyAgent ? sessionHref(onlyAgent.agent_id) : selectedId ? routeHref("agents.sessions") : undefined;
    if (target) void navigate({ to: target, search: agentSessionSearch(), replace: true });
  }, [revalidating, selected, selectedId, onlyAgent, agents.length, navigate, routeHref, sessionHref]);

  const activeId = selected?.agent_id;
  const { openedIds } = useOpenedAgents({ selectedId: activeId });

  // A stable per-agent view envelope (mirrors `AgentChatPanel`): the agent-as-record view
  // that drives the per-send `<system_context>`. Cached per id so its identity never churns.
  const viewCacheRef = React.useRef(new Map<string, AgentChatView>());
  const viewForAgent = React.useCallback((id: string): AgentChatView => {
    const cache = viewCacheRef.current;
    let view = cache.get(id);
    if (!view) {
      view = { kind: "record", type: "agents/agent", sqid: id };
      cache.set(id, view);
    }
    return view;
  }, []);

  // The rail published into the shell primary pane (memoized so it republishes only when the
  // roster / selection changes): skeleton rows while loading, the live switcher once loaded,
  // and nothing in the empty state (the provision call-to-action lives in the content below).
  const rail = React.useMemo<React.ReactNode | null>(() => {
    if (loading) {
      return (
        <SessionRail label={t("sessions.railLabel")} busy>
          <li className="px-2 py-1.5"><SkeletonText lines={4} /></li>
        </SessionRail>
      );
    }
    if (agents.length === 0) {
      return null;
    }
    return (
      <SessionRail
        label={t("sessions.railLabel")}
        className="h-auto max-h-[40%] shrink-0"
        action={
          <NavLink className={buttonVariants({ variant: "ghost", size: "sm" })} href={templatesHref} variant="unstyled">
            <Glyph name="plus" />
            {t("agent.browseTemplates")}
          </NavLink>
        }
      >
        {agents.map((agent) => (
          <SessionRailItem
            key={agent.agent_id}
            active={agent.agent_id === selectedId}
            status={
              <StatusDot
                tone={statusTone(agent.status)}
                label={statusLabel(agent.status)}
              />
            }
            handle={agent.model_handle || undefined}
            render={<NavLink href={router.buildLocation({ to: sessionHref(agent.agent_id), search: agentSessionSearch()(search) }).href} variant="inline" />}
          >
            {agentRosterLabel(agent, t)}
          </SessionRailItem>
        ))}
      </SessionRail>
    );
  }, [templatesHref, loading, agents, selectedId, sessionHref, statusTone, t, router, search]);
  // Loading: a skeleton conversation pane beside the skeleton rail rows above.
  if (loading) {
    return (
      <>
        <PrimaryPanePublisher node={rail} />
        <LoadingPanel />
      </>
    );
  }

  if (error) {
    return <ErrorBanner description={t("agent.rosterFailed")} />;
  }
  if (agents.length === 0 && !revalidating) {
    return (
      <EmptyState
        icon="agent"
        title={t("agent.noChatAgent")}
        actions={
          <NavLink className={buttonVariants({ variant: "primary", size: "sm" })} href={templatesHref} variant="unstyled">
            {t("agent.browseTemplates")}
          </NavLink>
        }
        fill
      />
    );
  }
  return (
    <div className="min-w-0 flex-1 min-h-0">
      {!activeId && <>
        <PrimaryPanePublisher node={rail} />
        {revalidating && <LoadingPanel loadingLabel={t("chat.resolving")} />}
        {!revalidating && !onlyAgent && <EmptyState
          icon="agent"
          title={t("sessions.chooseConversation")}
          actions={<AgentChooser agents={agents} value={null} onSelect={chooseAgent} handoffFocusOnSelect />}
          fill
        />}
      </>}
      <KeptAliveAgents
        openedIds={openedIds}
        selectedId={activeId}
        renderAgent={(id) => {
          const agent = agents.find((item) => item.agent_id === id);
          return agent ? <RoutedAgentChat
            agentId={id}
            agentName={agent.agent_name}
            agentLabel={agentRosterLabel(agent, t)}
            headingRef={id === activeId ? focusHeading : undefined}
            view={viewForAgent(id)}
            active={id === activeId}
            roster={rail}
          /> : null;
        }}
      />
    </div>
  );
}
