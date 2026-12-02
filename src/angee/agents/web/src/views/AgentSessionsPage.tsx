import * as React from "react";
import { useNavigate, useRouter } from "@tanstack/react-router";
import {
  EmptyState, ErrorBanner, Glyph, LoadingPanel, NavLink, PrimaryPanePublisher, SessionRail, SessionRailItem, SkeletonText, StatusDot, buttonVariants, statusLabel, useStatusTone, useRouteHref, useRouteRecordId, useRouteSearch, routeSearchParam, updateRouteSearch } from "@angee/ui";

import { useAgentsT } from "../i18n";
import type { AcpSessionNavigation } from "../acp-session";
import { AgentChat } from "./AgentChat";
import { AgentSessionsRail } from "./AgentSessionsRail";
import { KeptAliveAgents, useOpenedAgents } from "./useOpenedAgents";
import { useChatAgents } from "./useChatAgents";

/** The session URL owns selection while the shared rail and ACP runtime render it. */
export function AgentSessionsPage(): React.ReactElement {
  const statusTone = useStatusTone();
  const t = useAgentsT();
  const navigate = useNavigate();
  const router = useRouter();
  const routeHref = useRouteHref();
  const selectedId = useRouteRecordId() ?? null;
  const search = useRouteSearch();
  const selectedSessionId = routeSearchParam(search, "session") || undefined;
  const navigateSession = React.useCallback((id: string, replace = false) => {
    void navigate({ to: ".", search: updateRouteSearch({ session: id }), replace, state: true });
  }, [navigate]);
  const prepareSessionChange = React.useCallback(() => {
    const origin = router.history.location;
    return (sessionId: string) => {
      if (router.history.location !== origin) return false;
      navigateSession(sessionId);
      return true;
    };
  }, [navigateSession, router]);
  const agentsHref = routeHref("agents.agents");
  const sessionHref = React.useCallback(
    (id: string) => routeHref("agents.session", { id }),
    [routeHref],
  );

  const { agents, error, loading } = useChatAgents();
  const active = agents.find((agent) => agent.agent_id === selectedId);

  // Heal absent or stale selections against the same roster that drives the drawer.
  React.useEffect(() => {
    const first = agents[0];
    if (first && !active) {
      void navigate({ to: sessionHref(first.agent_id), search: updateRouteSearch({ session: undefined }), replace: true });
    }
  }, [active, agents, navigate, sessionHref]);

  const activeId = active?.agent_id;
  const { openedIds } = useOpenedAgents({ selectedId: activeId });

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
            key={agent.agent_id}
            active={agent.agent_id === selectedId}
            status={
              <StatusDot
                tone={statusTone(agent.status)}
                label={statusLabel(agent.status)}
              />
            }
            handle={agent.model_handle || undefined}
            render={<NavLink href={router.buildLocation({ to: sessionHref(agent.agent_id), search: updateRouteSearch({ session: undefined })(search) }).href} variant="inline" />}
          >
            {agent.agent_name}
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

  if (error) {
    return <ErrorBanner description={t("agent.rosterFailed")} />;
  }

  if (agents.length === 0) {
    return (
      <>
        <PrimaryPanePublisher node={rail} />
        <EmptyState
          icon="agent"
          title={t("agent.noChatAgent")}
          actions={
            <NavLink className={buttonVariants({ variant: "primary", size: "sm" })} href={agentsHref} variant="unstyled">
              {t("agent.setupAssistant")}
            </NavLink>
          }
          fill
        />
      </>
    );
  }

  return (
    <>
      <PrimaryPanePublisher node={rail} />
      <div className="min-w-0 flex-1 min-h-0">
        <KeptAliveAgents
          openedIds={openedIds}
          selectedId={activeId}
          renderAgent={(id) => {
            const agent = agents.find((item) => item.agent_id === id);
            if (!agent) return null;
            return <AgentChat
              agentId={id}
              view={{ kind: "record", type: "agents/agent", sqid: id }}
              modelHandle={agent.model_handle}
              sessionId={(id === activeId ? selectedSessionId : undefined)
                ?? (agent.runs_in_process ? agent.session_id : undefined)}
              prepareSessionChange={id === activeId ? prepareSessionChange : undefined}
              renderSessionNavigation={(sessions) => id === activeId ? <SessionNavigation rail={rail} sessions={sessions} selectedId={selectedSessionId} navigate={navigateSession} /> : null}
            />;
          }}
        />
      </div>
    </>
  );
}

function SessionNavigation({ rail, sessions, selectedId, navigate }: { rail: React.ReactNode; sessions: AcpSessionNavigation; selectedId?: string; navigate: (id: string, replace?: boolean) => void }): React.ReactElement {
  // Dispatch each route selection once; a newly created id precedes its URL update.
  const routedSession = React.useRef<string | undefined>(undefined);
  React.useEffect(() => {
    if (!sessions.ready) return;
    if (!selectedId && sessions.currentId) navigate(sessions.currentId, true);
    else if (selectedId && selectedId !== routedSession.current) {
      routedSession.current = selectedId;
      if (selectedId !== sessions.currentId) sessions.select(selectedId, sessions.items.find((item) => item.sessionId === selectedId)?.cwd ?? "/workspace");
    }
  }, [selectedId, sessions.currentId, sessions.ready, sessions.items, sessions.select, navigate]);
  const node = React.useMemo(() => <div className="flex h-full min-h-0 flex-col">
    {rail}
    <AgentSessionsRail sessions={{ ...sessions, select: (id) => navigate(id) }} />
  </div>, [rail, sessions, navigate]);
  return <PrimaryPanePublisher node={node} />;
}
