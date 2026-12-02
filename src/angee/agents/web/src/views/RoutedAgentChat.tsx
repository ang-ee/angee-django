import * as React from "react";
import { useNavigate, useRouter, useRouterState, type ParsedLocation } from "@tanstack/react-router";
import { PrimaryPanePublisher, routeSearchParam, updateRouteSearch } from "@angee/ui";

import type { AcpSessionCreation, AcpSessionNavigation } from "../acp-session";
import { AgentChat, type AgentChatProps } from "./AgentChat";
import { AgentSessionsRail } from "./AgentSessionsRail";

const SESSION_SEARCH_KEY = "session";

declare module "@tanstack/react-router" {
  interface HistoryState {
    agentSessionDraft?: true;
  }
}

function locationKey(location: Pick<ParsedLocation, "href" | "state">): string {
  return location.state.__TSR_key ?? location.href;
}

function sessionSelection(location: ParsedLocation): string | null | undefined {
  return routeSearchParam(location.search, SESSION_SEARCH_KEY) || (location.state.agentSessionDraft === true ? null : undefined);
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
  const pathname = React.useRef<string | undefined>(undefined);
  if (!active) pathname.current = undefined;
  else pathname.current ??= router.state.location.pathname;
  const activePath = pathname.current;
  const entry = useRouterState({ select: ({ location }) => location.pathname === activePath ? locationKey(location) : undefined });
  const selectedId = useRouterState({
    select: ({ location }) => location.pathname === activePath ? sessionSelection(location) : undefined,
  });
  const writeSession = React.useCallback((id: string | null, replace: boolean) => {
    const { location } = router.state;
    if (location.pathname !== pathname.current || locationKey(router.history.location) !== entry || sessionSelection(location) === id) return false;
    void navigate({
      to: ".", search: agentSessionSearch(id ?? undefined), replace,
      state: (previous) => ({ ...previous, agentSessionDraft: id === null ? true : undefined }),
    });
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
        entry={entry} writeSession={writeSession} />
    )}
  />;
}

function RoutedSessionNavigation({
  roster, sessions, selectedId, entry, writeSession,
}: {
  roster: React.ReactNode;
  sessions: AcpSessionNavigation;
  selectedId?: string | null;
  entry: string;
  writeSession: (id: string | null, replace: boolean) => boolean;
}): React.ReactElement {
  const router = useRouter();
  const handled = React.useRef<string | undefined>(undefined);
  React.useEffect(() => {
    if (locationKey(router.history.location) !== entry) return;
    if (selectedId && selectedId === sessions.unavailableId) {
      writeSession(null, true);
      return;
    }
    if (!sessions.ready) return;
    if (selectedId === null) {
      handled.current = undefined;
      sessions.select(null);
    } else if (selectedId === undefined) {
      handled.current = undefined;
      if (sessions.currentId) writeSession(sessions.currentId, true);
    } else if (entry !== handled.current && (
      selectedId === sessions.currentId || sessions.select(selectedId, sessions.items.find((item) => item.sessionId === selectedId)?.cwd)
    )) {
      handled.current = entry;
    }
  }, [entry, router, selectedId, sessions, writeSession]);
  const node = React.useMemo(() => <div className="flex h-full min-h-0 flex-col">
    {roster}
    <AgentSessionsRail sessions={{ ...sessions, select: (id) => writeSession(id, sessions.currentId === null) }} />
  </div>, [roster, sessions, writeSession]);
  return <PrimaryPanePublisher node={node} />;
}
