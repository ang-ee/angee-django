import * as React from "react";
import { useAuthoredQuery } from "@angee/refine";
import { EmptyState, ErrorBanner, LoadingPanel, useRouteHref, useRouteParam } from "@angee/ui";
import { useNavigate } from "@tanstack/react-router";

import { AGENT_SESSION_MODEL, AgentSessionRecordDocument } from "../documents";
import { useAgentsT } from "../i18n";
import { agentSessionSearch } from "./RoutedAgentChat";

/** Open a readable session reference in the native Sessions view. */
export function AgentSessionRecordRedirect(): React.ReactElement {
  const t = useAgentsT();
  const id = useRouteParam("id") ?? "";
  const navigate = useNavigate();
  const routeHref = useRouteHref();
  const query = useAuthoredQuery(AgentSessionRecordDocument, { id }, {
    enabled: Boolean(id), models: [AGENT_SESSION_MODEL], errorNotification: false,
  });
  const session = id && !query.error ? query.data?.agent_sessions_by_pk : null;
  const recordHref = session && routeHref("agents.session", { id: session.agent_id });
  const destination = id ? recordHref : routeHref("agents.sessions");
  const sessionId = session?.id;

  React.useEffect(() => {
    if (destination) void navigate({
      to: destination, search: agentSessionSearch(sessionId), replace: true, state: true,
    });
  }, [destination, navigate, sessionId]);

  if (query.error) return <ErrorBanner description={t("sessions.selectionUnavailable")} />;
  if (destination || query.isFetching) return <LoadingPanel loadingLabel={t("sessions.opening")} />;
  return <EmptyState icon="comments" title={t("sessions.selectionUnavailable")} />;
}
