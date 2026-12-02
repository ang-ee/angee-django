import * as React from "react";
import { useNavigate, useRouter, useRouterState, type ParsedLocation } from "@tanstack/react-router";
import { PrimaryPanePublisher, routeSearchParam, updateRouteSearch } from "@angee/ui";

import type { AcpSessionCreation, AcpSessionNavigation } from "../acp-session";
import { AgentChat, type AgentChatProps } from "./AgentChat";
import { AgentSessionsRail } from "./AgentSessionsRail";

const SESSION_SEARCH_KEY = "session";

function locationKey(location: Pick<ParsedLocation, "href" | "state">): string {
  return location.state.__TSR_key ?? location.href;
}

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
  // Only the default entry that activates this chat can be filled by automatic restoration.
  const activation = React.useRef<{ pathname: string; defaultEntry?: string } | null>(null);
  if (!active) activation.current = null;
  else if (activation.current === null) {
    const { location } = router.state;
    activation.current = { pathname: location.pathname, defaultEntry: locationKey(location) };
  }
  const pathname = activation.current?.pathname;
  const entry = useRouterState({ select: ({ location }) => location.pathname === pathname ? locationKey(location) : undefined });
  if (activation.current && entry !== activation.current.defaultEntry) activation.current.defaultEntry = undefined;
  const defaultEntry = entry !== undefined && entry === activation.current?.defaultEntry;
  const selectedId = useRouterState({
    select: ({ location }) => location.pathname === pathname
      ? routeSearchParam(location.search, SESSION_SEARCH_KEY) || undefined
      : undefined,
  });
  const writeSession = React.useCallback((id: string | undefined, replace: boolean) => {
    const { location } = router.state;
    if (location.pathname !== activation.current?.pathname || locationKey(router.history.location) !== entry
      || routeSearchParam(location.search, SESSION_SEARCH_KEY) === id) return false;
    void navigate({ to: ".", search: agentSessionSearch(id), replace, state: true });
    return true;
  }, [entry, navigate, router]);
  const onSessionCreated = React.useCallback((id: string, origin: AcpSessionCreation, previousId: string | null) => {
    // The runtime captures this entry's writer when the operation starts.
    if (!selectedId || selectedId === previousId) writeSession(id, origin === "first-send" || previousId === null);
  }, [selectedId, writeSession]);
  return <AgentChat
    {...chat}
    sessionId={selectedId}
    onSessionCreated={entry === undefined ? undefined : onSessionCreated}
    renderSessionNavigation={entry === undefined ? undefined : (sessions) => (
      <RoutedSessionNavigation roster={roster} sessions={sessions} selectedId={selectedId}
        entry={entry} defaultEntry={defaultEntry} writeSession={writeSession} />
    )}
  />;
}

function RoutedSessionNavigation({
  roster, sessions, selectedId, entry, defaultEntry, writeSession,
}: {
  roster: React.ReactNode;
  sessions: AcpSessionNavigation;
  selectedId?: string;
  entry: string;
  defaultEntry: boolean;
  writeSession: (id: string | undefined, replace: boolean) => boolean;
}): React.ReactElement {
  const router = useRouter();
  const handled = React.useRef<string | undefined>(undefined);
  React.useEffect(() => {
    if (!sessions.ready || locationKey(router.history.location) !== entry) return;
    if (selectedId === undefined) {
      handled.current = undefined;
      if (defaultEntry) {
        if (sessions.currentId) writeSession(sessions.currentId, true);
      } else {
        sessions.select(null);
      }
    } else if (selectedId === sessions.unavailableId) {
      writeSession(undefined, true);
    } else if (entry !== handled.current && (
      selectedId === sessions.currentId || sessions.select(selectedId, sessions.items.find((item) => item.sessionId === selectedId)?.cwd)
    )) {
      handled.current = entry;
    }
  }, [defaultEntry, entry, router, selectedId, sessions, writeSession]);
  const node = React.useMemo(() => <div className="flex h-full min-h-0 flex-col">
    {roster}
    <AgentSessionsRail sessions={{ ...sessions, select: (id) => writeSession(id ?? undefined, sessions.currentId === null) }} />
  </div>, [roster, sessions, writeSession]);
  return <PrimaryPanePublisher node={node} />;
}
