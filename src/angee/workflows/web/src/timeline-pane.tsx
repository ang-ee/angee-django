import { useCallback, type ReactNode } from "react";
import { useDecisionFieldMarks } from "@angee/decisions";
import { useAuthoredQuery } from "@angee/refine";
import { TIMELINE_TAB_ID } from "@angee/timeline";
import { useChatter, useRecordChromeContext, type ContainerChild } from "@angee/ui";
import type { RecordTimelineProps, TimelineRecord } from "./RecordTimeline";
import { RecordTimelineAttentionDocument, RUN_MODELS } from "./documents.console";

const NO_RECORDS: Parameters<typeof useDecisionFieldMarks>[0] = [];

export function useRecordTimelineAttentionQuery(record: RecordTimelineProps["record"], enabled = true) {
  const records = Array.isArray(record) ? record : [record as TimelineRecord];
  return useAuthoredQuery(RecordTimelineAttentionDocument, { records }, {
    models: [...RUN_MODELS, "decisions.Decision", "decisions.DecisionRecord"], records,
    relatedModels: [...RUN_MODELS, "decisions.Decision"], enabled: enabled && records.length > 0 && records.every((item) => Boolean(item.id)),
  });
}

/**
 * One eager owner publishes the marks on the fields an open question would change; pressing a mark opens the
 * Timeline. It never opens the side panel by itself: the page stays the person's.
 */
export function useRecordTimelineAttention(record: RecordTimelineProps["record"]) {
  const chatter = useChatter();
  const query = useRecordTimelineAttentionQuery(record);
  const reveal = useCallback(() => {
    chatter.setActiveTab(TIMELINE_TAB_ID); chatter.setCollapsed(false);
  }, [chatter.setActiveTab, chatter.setCollapsed]);
  const entries = query.data?.record_timeline.records ?? NO_RECORDS;
  useDecisionFieldMarks(entries, reveal);
  return query.data?.record_timeline?.open_decision_count ?? 0;
}

/** Mount the record's question attention for the record a form shows. It draws nothing of its own. */
function RecordQuestionAttention(): null {
  const { canonicalResource, recordId } = useRecordChromeContext();
  useRecordTimelineAttention({ model: canonicalResource, id: recordId });
  return null;
}

/** A `form#chrome` child: the fields an open question would change are marked "Question open". */
export const recordQuestionAttention: ContainerChild<ReactNode> = { sequence: 20, content: <RecordQuestionAttention /> };
