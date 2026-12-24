import { useMemo } from "react";
import { NavLink, RecordReference, useResourceViewHref } from "@angee/ui";
import * as v from "valibot";

import { useAgentsT } from "../i18n";

const Text = v.pipe(v.string(), v.trim(), v.nonEmpty());
const RecordResult = v.object({
  model: Text,
  id: v.string(),
  /** Absent or empty: the viewer's own read of the record names it. */
  label: v.optional(v.pipe(v.string(), v.trim())),
});
const QueryResult = v.object({
  resource: Text,
  route: v.optional(Text),
  label: Text,
  filter: v.unknown(),
});
const ToolResult = v.object({
  references: v.fallback(v.array(v.unknown()), []),
  queries: v.fallback(v.array(v.unknown()), []),
});

/** Record and query links explicitly published by a completed tool. */
export function ToolResultLinks({ sources }: { sources: unknown }) {
  const t = useAgentsT();
  const links = useMemo(() => parseLinks(sources), [sources]);
  if (!links) return null;

  return (
    <div role="group" aria-label={t("chat.toolSources")} className="mb-2 flex flex-wrap gap-x-3 gap-y-1 text-13 empty:hidden">
      {links.records.map((record, index) => <RecordReference key={index} {...record} references={links.unlabelled} />)}
      {links.queries.map((query, index) => <QueryResultLink key={index} {...query} />)}
    </div>
  );
}

/** Keep the well-formed links; the unlabelled records share one bounded label read per model. */
function parseLinks(sources: unknown) {
  const parsed = v.safeParse(ToolResult, sources);
  if (!parsed.success) return null;
  const records = parsed.output.references.flatMap((raw) => {
    const record = v.safeParse(RecordResult, raw);
    return record.success ? [record.output] : [];
  });
  const queries = parsed.output.queries.flatMap((raw) => {
    const query = v.safeParse(QueryResult, raw);
    return query.success ? [query.output] : [];
  });
  return { records, unlabelled: records.filter((record) => !record.label), queries };
}

function QueryResultLink({ resource, route, filter, label }: v.InferOutput<typeof QueryResult>) {
  const href = useResourceViewHref(resource, { route, queryFilter: filter });
  return href ? <NavLink href={href} variant="inline" className="max-w-full whitespace-normal text-left [overflow-wrap:anywhere]">{label}</NavLink> : null;
}
