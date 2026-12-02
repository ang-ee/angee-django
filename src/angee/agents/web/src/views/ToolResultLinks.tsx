import { NavLink, RecordReference, useResourceViewHref } from "@angee/ui";
import * as v from "valibot";

import { useAgentsT } from "../i18n";

const Text = v.pipe(v.string(), v.trim(), v.nonEmpty());
const RecordResult = v.object({
  model: Text,
  id: v.pipe(v.string(), v.regex(/^(?!\.{1,2}$)[^\s/\\?#]+$/)),
  label: Text,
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

/** Linked records and queries supplied by a completed tool's structured output. */
export function ToolResultLinks({ result }: { result: unknown }) {
  const t = useAgentsT();
  const parsed = v.safeParse(ToolResult, result);
  if (!parsed.success) return null;

  return (
    <div role="group" aria-label={t("chat.toolSources")} className="mb-2 flex flex-wrap gap-x-3 gap-y-1 text-13 empty:hidden">
      {parsed.output.references.map((raw, index) => {
        const reference = v.safeParse(RecordResult, raw);
        return reference.success ? <RecordReference key={index} {...reference.output} /> : null;
      })}
      {parsed.output.queries.map((raw, index) => {
        const query = v.safeParse(QueryResult, raw);
        return query.success ? <QueryResultLink key={index} {...query.output} /> : null;
      })}
    </div>
  );
}

function QueryResultLink({ resource, route, filter, label }: v.InferOutput<typeof QueryResult>) {
  const href = useResourceViewHref(resource, { route, queryFilter: filter });
  return href ? <NavLink href={href} variant="inline" className="max-w-full whitespace-normal text-left [overflow-wrap:anywhere]">{label}</NavLink> : null;
}
