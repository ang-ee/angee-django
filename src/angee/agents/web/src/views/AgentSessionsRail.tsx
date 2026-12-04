import { useState, type ReactElement } from "react";
import type { SessionInfo } from "@agentclientprotocol/sdk";
import { Button, ErrorBanner, Glyph, SearchInput, SessionRail, SessionRailItem, SkeletonText, Tooltip, calendarDay, formatDateTime, formatDayLabel, textRoleVariants } from "@angee/ui";

import type { AcpSessionNavigation } from "../acp-session";
import { useAgentsT } from "../i18n";

const DAY_MS = 86_400_000;
type Bucket = "today" | "yesterday" | "older";
const BUCKETS: readonly Bucket[] = ["today", "yesterday", "older"];

/** Bucket by each row's own date (the list order is the server's), keeping list order within a bucket. */
function sessionBuckets(items: readonly SessionInfo[], now = new Date()): Map<Bucket, SessionInfo[]> {
  const today = Date.parse(calendarDay(now));
  const buckets = new Map<Bucket, SessionInfo[]>();
  for (const item of items) {
    const date = item.updatedAt ? new Date(item.updatedAt) : null;
    const elapsed = date && !Number.isNaN(date.getTime()) ? Math.round((today - Date.parse(calendarDay(date))) / DAY_MS) : null;
    const bucket: Bucket = elapsed === 0 ? "today" : elapsed === 1 ? "yesterday" : "older";
    buckets.set(bucket, [...(buckets.get(bucket) ?? []), item]);
  }
  return buckets;
}

/** Session navigation projects the selected transport's capabilities and Query-owned list. */
export function AgentSessionsRail({ sessions }: { sessions: AcpSessionNavigation }): ReactElement {
  const t = useAgentsT();
  const now = new Date();
  const bucketLabel = (bucket: Bucket) => bucket === "older" ? t("sessions.older")
    : formatDayLabel(bucket === "today" ? now : new Date(now.getTime() - DAY_MS), { now });
  const [query, setQuery] = useState("");
  const needle = query.trim().toLocaleLowerCase();
  // Filters the loaded sessions by title; message-text search needs a server query.
  const items = needle
    ? sessions.items.filter((item) => (item.title || t("sessions.untitled")).toLocaleLowerCase().includes(needle))
    : sessions.items;
  const buckets = sessionBuckets(items, now);
  return (
    <SessionRail
      label={t("sessions.sessionsLabel")}
      busy={sessions.loading}
      action={<div className="flex items-center gap-1.5">
        {sessions.available ? <SearchInput size="sm" className="flex-1" aria-label={t("sessions.search")} placeholder={t("sessions.search")}
          value={query} onChange={(event) => setQuery(event.currentTarget.value)} onClear={() => setQuery("")} /> : <span className="flex-1" />}
        {sessions.canCreate ? <Tooltip label={t("sessions.create")}>
          <Button size="sm" variant="secondary" aria-label={t("sessions.create")} onClick={() => { void sessions.create(); }} disabled={!sessions.ready}>
            <Glyph name="plus" />
          </Button>
        </Tooltip> : null}
      </div>}
    >
      {sessions.error ? <li><ErrorBanner description={sessions.error} actions={<Button size="sm" onClick={sessions.refresh}>{t("sessions.retry")}</Button>} /></li> : null}
      {sessions.loading ? <li><SkeletonText lines={3} /></li> : null}
      {sessions.available ? BUCKETS.filter((bucket) => buckets.has(bucket)).flatMap((bucket) => [
        // A heading row, not a session: presentation keeps it out of the list's item count.
        <li key={`group:${bucket}`} role="presentation" className={textRoleVariants({ role: "caption", className: "px-2 pb-1 pt-3 first:pt-0" })}>{bucketLabel(bucket)}</li>,
        ...buckets.get(bucket)!.map((item) => (
          <SessionRailItem key={item.sessionId} active={item.sessionId === sessions.currentId}
            render={<Button type="button" variant="ghost" size="sm" className="w-full justify-start data-[active]:selected data-[active]:font-medium"
              aria-disabled={!sessions.ready || undefined} onClick={() => { if (sessions.ready) sessions.select(item.sessionId, item.cwd); }} />}>
            {item.title || t("sessions.untitled")}
            {item.updatedAt ? <span className="sr-only">, {formatDateTime(item.updatedAt)}</span> : null}
          </SessionRailItem>
        )),
      ]).concat(needle && items.length === 0 ? [<li key="no-matches" className={textRoleVariants({ role: "caption", className: "px-2 pt-2" })}>{t("sessions.noMatches")}</li>] : []) : sessions.currentId ? <SessionRailItem active render={<Button type="button" variant="ghost" size="sm" className="w-full justify-start" disabled />}>
        {t("sessions.live")}
      </SessionRailItem> : null}
      {sessions.hasMore ? <li><Button size="sm" variant="ghost" disabled={sessions.fetching || !sessions.ready} onClick={sessions.loadMore}>
        {t("sessions.loadMore")}
      </Button></li> : null}
    </SessionRail>
  );
}
