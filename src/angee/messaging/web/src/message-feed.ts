import { keysetFeedRows, type KeysetFeedPage, type KeysetFeedCursor, type KeysetFeedWindow, type KeysetFeedRevalidation, type DocumentData } from "@angee/refine";
import type { InfiniteData } from "@tanstack/react-query";
import type { ThreadTranscriptRevalidateDocument, ThreadTranscriptRow } from "./documents";

/** The server owns chronology; the client compares opaque order keys only. */
export function messageFeedRows<TMessage extends Pick<ThreadTranscriptRow, "id" | "feed_order_key">>(
  data: InfiniteData<KeysetFeedPage<TMessage>, KeysetFeedCursor> | undefined,
): TMessage[] {
  // A message the reader cannot read carries no order key; it sorts after every keyed one.
  return keysetFeedRows(data, (left, right) => {
    const leftKey = left.feed_order_key ?? "";
    const rightKey = right.feed_order_key ?? "";
    return leftKey < rightKey ? 1 : leftKey > rightKey ? -1 : 0;
  });
}

/** Adapt Messaging's wire vocabulary to the schema-independent feed owner. */
export function messageFeedWindow<TMessage extends { id: string }>(
  page: Omit<KeysetFeedWindow<TMessage>, "rows"> & { messages: readonly TMessage[] },
): KeysetFeedWindow<TMessage> {
  const { messages, ...window } = page;
  return { ...window, rows: messages };
}

export function messageFeedRevalidation<TMessage extends { id: string }>(
  page: Omit<DocumentData<typeof ThreadTranscriptRevalidateDocument>["thread_message_feed_revalidate"], "messages"> & { messages: readonly TMessage[] },
): KeysetFeedRevalidation<TMessage> {
  const { messages, ...revalidation } = page;
  return { ...revalidation, rows: messages };
}
