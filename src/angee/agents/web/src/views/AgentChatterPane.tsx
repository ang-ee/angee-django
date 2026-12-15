import { useAuthoredQuery } from "@angee/refine";
import * as React from "react";
import { ChatBar, EmptyState, ErrorBanner, LazyBoundary, LoadingPanel, NavLink, buttonVariants, useRouteHref } from "@angee/ui";

import type { ChatterView } from "@angee/ui/runtime";

import { useAgentsT } from "../i18n";
import {
  CHAT_AVAILABILITY_MODELS,
  ResolveSessionForView,
  type AgentChatView,
} from "../documents";
import { AgentChooser, useAgentChooserFocus } from "./AgentChooser";
import { KeptAliveAgents, useOpenedAgents } from "./useOpenedAgents";
import { useChatAgents } from "./useChatAgents";

// The chat surface is the addon's heaviest tree (assistant-ui + streamdown).
// It's referenced eagerly here — the drawer contribution is
// registered at boot — so lazy-mount it through the shared `LazyBoundary`, the way
// the spotlight and lazy widgets do, keeping streamdown out of the boot bundle and
// in its own chunk loaded only when the user opens the agents drawer.
const AgentChat = React.lazy(() =>
  import("./AgentChat").then((module) => ({ default: module.AgentChat })),
);

/** Chat about the current view, keeping one ACP runtime per opened agent. */
export function AgentChatterPane({
  view,
}: {
  view: ChatterView | AgentChatView;
}): React.ReactElement {
  const t = useAgentsT();
  const routeHref = useRouteHref();
  const { agents, revalidating, error } = useChatAgents();
  const liveView = React.useMemo(() => normalizeAgentChatView(view), [view]);
  const sessionQuery = useAuthoredQuery(
    ResolveSessionForView,
    // The public resolver accepts a view but resolves the actor's preferred agent.
    { view: {} },
    {
      models: CHAT_AVAILABILITY_MODELS,
      errorNotification: false,
    },
  );
  const preferred = sessionQuery.data?.resolve_session_for_view;
  const [pickedId, setPickedId] = React.useState<string | null>(null);
  const picked = agents.find((agent) => agent.agent_id === pickedId);
  const defaultAgent = agents.find((agent) => agent.agent_id === preferred?.agent_id);
  const onlyAgent = agents.length === 1 ? agents[0] : undefined;
  const awaitingSelection = revalidating || (sessionQuery.isFetching && sessionQuery.data === undefined);
  const candidate = picked ?? (awaitingSelection ? undefined : defaultAgent ?? onlyAgent);
  const { openedIds } = useOpenedAgents({ selectedId: candidate?.agent_id });
  const lastOpenedId = openedIds.at(-1);
  const selectedId = candidate?.agent_id ?? (awaitingSelection && agents.some((agent) => agent.agent_id === lastOpenedId)
    ? lastOpenedId : undefined);
  const pending = awaitingSelection && !selectedId;
  const { selectAgent, destinationRef } = useAgentChooserFocus(selectedId, setPickedId);

  if (error) {
    return <ErrorBanner description={t("agent.rosterFailed")} />;
  }
  if (agents.length === 0 && !pending) {
    return (
      <EmptyState
        icon="agent"
        title={t("agent.noChatAgent")}
        actions={
          // A link wearing the button recipe: the shared idiom for a navigating verb.
          <NavLink className={buttonVariants({ variant: "primary", size: "sm" })} href={routeHref("agents.templates")} variant="unstyled">
            {t("agent.browseTemplates")}
          </NavLink>
        }
      />
    );
  }
  return (
    <>
      {pending && <LoadingPanel loadingLabel={t("chat.resolving")} />}
      {!pending && !selectedId && <ChatBar start={
        <AgentChooser agents={agents} value={null} onSelect={selectAgent} handoffFocusOnSelect />
      } />}
      <KeptAliveAgents
        openedIds={openedIds}
        selectedId={selectedId}
        renderAgent={(id) => {
          const agent = agents.find((item) => item.agent_id === id);
          if (!agent) return null;
          return (
            <LazyBoundary pending={<LoadingPanel loadingLabel={t("chat.resolving")} />}>
              <AgentChat
                draftSurface="chatter"
                agentId={id}
                active={id === selectedId}
                view={liveView}
                modelHandle={agent.model_handle}
                agents={agents}
                chooserTriggerRef={id === selectedId ? destinationRef : undefined}
                onSelectAgent={selectAgent}
              />
            </LazyBoundary>
          );
        }}
      />
    </>
  );
}

function normalizeAgentChatView(view: ChatterView | AgentChatView): AgentChatView {
  return {
    kind: view.kind,
    type: view.type,
    ...(view.sqid ? { sqid: view.sqid } : {}),
    ...(view.sqids ? { sqids: [...view.sqids] } : {}),
    ...(view.params ? { params: { ...view.params } } : {}),
  };
}
