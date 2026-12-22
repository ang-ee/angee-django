import * as React from "react";
import { useAuthoredQuery } from "@angee/refine";
import { Alert, EmptyState, ErrorBanner, LoadingPanel, Pager } from "@angee/ui";
import { AssistantRuntimeProvider, ThreadPrimitive, useExternalStoreRuntime, type ThreadMessage } from "@assistant-ui/react";

import { convertLog } from "../acp-log";
import { RecordedTurnsDocument } from "../documents";
import { useAgentsT } from "../i18n";
import { recordedLog } from "../recorded-log";
import { Transcript } from "./AgentChat";

const PAGE_SIZE = 20;

/** Read one page of an imported conversation. There is no composer: nothing can answer. */
export function RecordedConversation({ sessionId }: { sessionId: string }): React.ReactElement {
  const t = useAgentsT();
  const [page, setPage] = React.useState(1);
  const query = useAuthoredQuery(RecordedTurnsDocument, {
    sessionId, limit: PAGE_SIZE, offset: (page - 1) * PAGE_SIZE,
  }, { errorNotification: false });
  const turns = query.data?.agent_turns;
  const compacted = t("recorded.compacted");
  const messages = React.useMemo(() => recordedLog(sessionId, turns ?? [], compacted), [sessionId, turns, compacted]);
  const messageRepository = React.useMemo(() => convertLog(messages, false), [messages]);
  const runtime = useExternalStoreRuntime<ThreadMessage>({
    isRunning: false, isDisabled: true, messageRepository, onNew: async () => undefined,
  });

  if (query.error) return <ErrorBanner description={t("recorded.loadFailed")} />;
  if (!turns) return <LoadingPanel loadingLabel={t("recorded.loading")} />;
  const total = query.data?.agent_turns_aggregate.aggregate?.count ?? turns.length;
  if (total === 0) return <EmptyState icon="comments" title={t("recorded.noTurns")} />;
  const pager = total > PAGE_SIZE ? (
    <div className="flex justify-end">
      <Pager page={page} pageSize={PAGE_SIZE} total={total} unit={t("recorded.turns")} labelElement="span"
        disabled={query.isFetching} onPageChange={setPage} />
    </div>
  ) : null;
  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <ThreadPrimitive.Root className="flex flex-col gap-3 p-4">
        {turns.every((turn) => String(turn.kind).toLowerCase() === "prompt")
          ? <Alert tone="info">{t("recorded.promptsOnly")}</Alert> : null}
        {pager}
        <Transcript layout="conversation" />
        {pager}
      </ThreadPrimitive.Root>
    </AssistantRuntimeProvider>
  );
}
