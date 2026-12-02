import * as React from "react";
import { useNavigate, useRouter, useRouterState } from "@tanstack/react-router";
import { PrimaryPanePublisher, routeSearchParam, updateRouteSearch } from "@angee/ui";

import type { AcpSessionCreation, AcpSessionNavigation } from "../acp-session";
import { AgentChat, type AgentChatProps } from "./AgentChat";
import { AgentSessionsRail } from "./AgentSessionsRail";

const SESSION_SEARCH_KEY = "session";

/** Change the session selection while retaining the route's unrelated search. */
export function agentSessionSearch(id?: string) {
  return updateRouteSearch({ [SESSION_SEARCH_KEY]: id });
}

type RoutedAgentChatProps = Omit<AgentChatProps, "sessionId" | "onSessionCreated" | "renderSessionNavigation"> & {
  active?: boolean;
  roster?: React.ReactNode;
};

/** A page chat owns the active route's session selection and primary pane for its lifetime. */
export function RoutedAgentChat({ active = true, roster, ...chat }: RoutedAgentChatProps): React.ReactElement {
  const navigate = useNavigate();
  const router = useRouter();
  // Keep the route that activated this chat so a late callback can't target a different page.
  const pathnameRef = React.useRef<string | undefined>(undefined);
  if (!active) pathnameRef.current = undefined;
  else pathnameRef.current ??= router.state.location.pathname;
  const pathname = pathnameRef.current;
  const selectedId = useRouterState({
    select: ({ location }) => location.pathname === pathname
      ? routeSearchParam(location.search, SESSION_SEARCH_KEY) || undefined
      : undefined,
  });
  const writeSession = React.useCallback((id: string | undefined, replace: boolean) => {
    const { location } = router.state;
    if (location.pathname !== pathnameRef.current || routeSearchParam(location.search, SESSION_SEARCH_KEY) === id) return false;
    void navigate({ to: ".", search: agentSessionSearch(id), replace, state: true });
    return true;
  }, [navigate, router]);
  const onSessionCreated = React.useCallback((id: string, origin: AcpSessionCreation, previousId: string | null) => {
    const { location } = router.state;
    if (location.pathname !== pathnameRef.current) return;
    const selected = routeSearchParam(location.search, SESSION_SEARCH_KEY);
    // A Back/Forward intent entered while creation was pending has priority.
    if (!selected || selected === previousId) writeSession(id, origin === "first-send" || previousId === null);
  }, [router, writeSession]);
  return <AgentChat
    {...chat}
    sessionId={selectedId}
    onSessionCreated={active ? onSessionCreated : undefined}
    renderSessionNavigation={active
      ? (sessions) => <RoutedSessionNavigation roster={roster} sessions={sessions} selectedId={selectedId} writeSession={writeSession} />
      : undefined}
  />;
}

function RoutedSessionNavigation({
  roster, sessions, selectedId, writeSession,
}: {
  roster: React.ReactNode;
  sessions: AcpSessionNavigation;
  selectedId?: string;
  writeSession: (id: string | undefined, replace: boolean) => boolean;
}): React.ReactElement {
  const handled = React.useRef<string | undefined>(undefined);
  React.useEffect(() => {
    if (!sessions.ready) return;
    if (selectedId === undefined) {
      handled.current = undefined;
      if (sessions.currentId) writeSession(sessions.currentId, true);
    } else if (selectedId === sessions.unavailableId) {
      writeSession(undefined, true);
    } else if (selectedId !== handled.current && (
      selectedId === sessions.currentId || sessions.select(selectedId, sessions.items.find((item) => item.sessionId === selectedId)?.cwd)
    )) {
      handled.current = selectedId;
    }
  }, [selectedId, sessions, writeSession]);
  const node = React.useMemo(() => <div className="flex h-full min-h-0 flex-col">
    {roster}
    <AgentSessionsRail sessions={{ ...sessions, select: (id) => writeSession(id, sessions.currentId === null) }} />
  </div>, [roster, sessions, writeSession]);
  return <PrimaryPanePublisher node={node} />;
}
