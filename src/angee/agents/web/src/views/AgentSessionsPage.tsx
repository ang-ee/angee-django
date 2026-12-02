import * as React from "react";
import { useNavigate, useRouter } from "@tanstack/react-router";
import {
  EmptyState, Glyph, LoadingPanel, NavLink, PrimaryPanePublisher, SessionRail, SessionRailItem, SkeletonText, StatusDot, buttonVariants, useStatusTone, useRouteHref, useRouteRecordId, useRouteSearch } from "@angee/ui";

import { useAgentsT } from "../i18n";
import type { AgentChatView } from "../documents";
import { RoutedAgentChat, agentSessionSearch } from "./RoutedAgentChat";
import { KeptAliveAgents, useOpenedAgents } from "./useOpenedAgents";
import { useRunningAgents } from "./useRunningAgents";

/**
 * The full-page agent sessions view: shared rails select the running agent and its
 * ACP session; the selected session's replay and live conversation fill the rest.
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
  const agentsHref = routeHref("agents.agents");
  const sessionHref = React.useCallback(
    (id: string) => routeHref("agents.session", { id }),
    [routeHref],
  );

  // The shared running-agents owner (same hook the side-chatter uses) — live-refreshing,
  // already filtered to the running, non-template agents.
  const { running: agents, loading } = useRunningAgents();

  // Only a RUNNING agent backs a session; a stopped/removed `:id` is absent from the set.
  const selectedRunning = agents.find((agent) => agent.id === selectedId);

  // Heal the URL: no id — or an id that is not a running agent (a deep-link to a stopped or
  // removed one) — falls through to the first running agent, so we never mount a chat
  // for an id that would error on `mintEndpoint`.
  React.useEffect(() => {
    const first = agents[0];
    if (first && (!selectedId || !selectedRunning)) {
      void navigate({ to: sessionHref(first.id), search: agentSessionSearch(), replace: true });
    }
  }, [selectedId, selectedRunning, agents, navigate, sessionHref]);

  // Feed only a valid running id into the keep-alive substrate.
  const activeId = selectedRunning?.id;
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
          <NavLink className={buttonVariants({ variant: "ghost", size: "sm" })} href={agentsHref} variant="unstyled">
            <Glyph name="plus" />
            {t("sessions.new")}
          </NavLink>
        }
      >
        {agents.map((agent) => (
          <SessionRailItem
            key={agent.id}
            active={agent.id === selectedId}
            status={
              <StatusDot
                tone={statusTone(agent.runtime_status)}
                label={t("sessions.running")}
              />
            }
            handle={agent.model?.name ?? undefined}
            render={<NavLink href={router.buildLocation({ to: sessionHref(agent.id), search: agentSessionSearch()(search) }).href} variant="inline" />}
          >
            {agent.name}
          </SessionRailItem>
        ))}
      </SessionRail>
    );
  }, [agentsHref, loading, agents, selectedId, sessionHref, statusTone, t, router, search]);
  // Loading: a skeleton conversation pane beside the skeleton rail rows above.
  if (loading) {
    return (
      <>
        <PrimaryPanePublisher node={rail} />
        <LoadingPanel />
      </>
    );
  }

  // Empty: no running agent → the provision call-to-action (no rail to switch).
  if (agents.length === 0) {
    return (
      <EmptyState
        icon="agent"
        title={t("agent.noRunningAgent")}
        description={t("agent.chatUnavailable")}
        actions={
          <NavLink className={buttonVariants({ variant: "primary", size: "sm" })} href={agentsHref} variant="unstyled">
            {t("agent.setupAssistant")}
          </NavLink>
        }
        fill
      />
    );
  }

  return (
    <div className="min-w-0 flex-1 min-h-0">
      {!activeId && <PrimaryPanePublisher node={rail} />}
      <KeptAliveAgents
        openedIds={openedIds}
        selectedId={activeId}
        renderAgent={(id) => agents.some((agent) => agent.id === id) ? (
          <RoutedAgentChat agentId={id} view={viewForAgent(id)} active={id === activeId} roster={rail} />
        ) : null}
      />
    </div>
  );
}
