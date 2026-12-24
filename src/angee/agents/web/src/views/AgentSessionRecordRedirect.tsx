import * as React from "react";
import { useAuthoredQuery } from "@angee/refine";
import { EmptyState, ErrorBanner, LoadingPanel, useRouteHref, useRouteParam } from "@angee/ui";
import { useNavigate, useRouter, useRouterState } from "@tanstack/react-router";

import { AGENT_SESSION_MODEL, AgentSessionRecordDocument } from "../documents";
import { useAgentsT } from "../i18n";
import { agentSessionRouteEntry, agentSessionSearch } from "./RoutedAgentChat";

/** Open a readable session reference where it is read: a recorded one has no agent to chat with. */
export function AgentSessionRecordRedirect(): React.ReactElement {
  const t = useAgentsT();
  const id = useRouteParam("id") ?? "";
  const navigate = useNavigate();
  const router = useRouter();
  const entry = useRouterState({
    select: ({ location, resolvedLocation }) => agentSessionRouteEntry(resolvedLocation ?? location),
  });
  const routeHref = useRouteHref();
  const query = useAuthoredQuery(AgentSessionRecordDocument, { id }, {
    enabled: Boolean(id), models: [AGENT_SESSION_MODEL], errorNotification: false,
  });
  const session = id && !query.isFetching && !query.error ? query.data?.agent_sessions_by_pk : null;
  const recordHref = session && (session.agent_id
    ? routeHref("agents.session", { id: session.agent_id })
    : routeHref("agents.recorded-session", { id: session.id }));
  const destination = id ? recordHref : routeHref("agents.sessions");
  const sessionId = session?.agent_id ? session.id : undefined;

  React.useEffect(() => {
    if (!destination || agentSessionRouteEntry(router.history.location) !== entry) return;
    void navigate({
      to: destination, search: agentSessionSearch(sessionId), replace: true, state: true,
    });
  }, [destination, entry, navigate, router, sessionId]);

  if (destination || query.isFetching) return <LoadingPanel loadingLabel={t("sessions.opening")} />;
  if (query.error) return <ErrorBanner description={t("sessions.selectionUnavailable")} />;
  return <EmptyState icon="comments" title={t("sessions.selectionUnavailable")} />;
}
