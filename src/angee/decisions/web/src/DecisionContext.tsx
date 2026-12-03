import { useId, type ReactElement, type ReactNode } from "react";
import * as v from "valibot";
import {
  EMPTY_VALUE, ErrorBanner, JsonScalarSchema, JsonValueSchema, MetaGrid, RecordReference, RecordReferencePreview, ScrollArea,
  SectionEyebrow, definitionPairVariants, statusLabel, Table, TableBody, TableCell, TableHead, TableHeader, TableRow,
  textRoleVariants, titleCase, useResolvedWidget, useUiT, type JsonValue, type RecordTargetSearch,
} from "@angee/ui";

import { useDecisionsT } from "./i18n";

const ReferenceSchema = v.strictObject({
  model: v.string(),
  id: v.string(),
  pointer: v.optional(v.string(), ""),
  label: v.optional(v.string(), ""),
  tab: v.nullish(v.string(), null),
  page: v.nullish(v.pipe(v.number(), v.integer()), null),
  search: v.optional(v.record(v.string(), v.nullable(v.string())), {}),
});
const FactFields = {
  pointer: v.string(),
  label: v.string(),
  authority: v.picklist(["source", "correction", "unverified"]),
  evidence: v.optional(v.array(ReferenceSchema), []),
  widget: v.nullish(v.string()),
  row: v.optional(v.record(v.string(), JsonValueSchema), {}),
};
/** `DecisionFact` with `columns`: rows of one JSON scalar per heading, and no widget and no widget row. */
const TableFactSchema = v.pipe(v.strictObject({
  ...FactFields,
  columns: v.pipe(v.array(v.string()), v.minLength(1)),
  value: v.array(v.array(JsonScalarSchema)),
}), v.check((fact) => fact.widget == null && !Object.keys(fact.row).length
  && fact.value.every((row) => row.length === fact.columns.length)));
const PlainFactSchema = v.strictObject({ ...FactFields, value: JsonValueSchema });
const DecisionContextSchema = v.strictObject({
  reason: v.optional(v.string(), ""),
  facts: v.optional(v.array(v.union([TableFactSchema, PlainFactSchema])), []),
  references: v.optional(v.array(ReferenceSchema), []),
});
export type ParsedDecisionContext = v.SafeParseResult<typeof DecisionContextSchema>;
type Reference = v.InferOutput<typeof ReferenceSchema>;
type PlainFact = v.InferOutput<typeof PlainFactSchema>;
type TableFact = v.InferOutput<typeof TableFactSchema>;
type Fact = PlainFact | TableFact;
type Indexed<T> = { fact: T; index: number };
type Run = Indexed<TableFact> | [Indexed<PlainFact>, ...Indexed<PlainFact>[]];

/** Check a question's stored context once; a card passes the result to each `DecisionContext` it draws. */
export function parseDecisionContext(context: unknown): ParsedDecisionContext {
  return v.safeParse(DecisionContextSchema, context);
}

/** Every record a context cites: its references, then each fact's evidence; none for an invalid context.
 * The twin of `DecisionContext.records()` in angee/decisions/contracts.py. */
export function contextRecords(context: ParsedDecisionContext): Reference[] {
  return context.success ? [...context.output.references, ...context.output.facts.flatMap((fact) => fact.evidence)] : [];
}

/** Project the decisions-owned context contract with canonical record links and exact targets.
 *
 * A card draws the reason (`reasonOnly`) in every placement, so that instance alone reports an invalid context: one
 * alert per card. */
export function DecisionContext({ context, reasonOnly = false, representedRecords = [] }: {
  context: ParsedDecisionContext; reasonOnly?: boolean; representedRecords?: readonly string[];
}): ReactElement | null {
  const t = useDecisionsT();
  if (!context.success) return reasonOnly ? <ErrorBanner description={t("context.invalid")} /> : null;
  // Why the question is asked is the first thing its reader needs: body text, not a caption.
  if (reasonOnly) return context.output.reason ? <p className={`${textRoleVariants({ role: "value" })} mt-1`}>{context.output.reason}</p> : null;
  const facts = context.output.facts.filter((fact) => fact.value !== null && fact.value !== "");
  const references = context.output.references.filter((reference) => !representedRecords.includes(reference.id));
  if (!facts.length && !references.length) return null;
  const notes = { correction: t("context.correction"), unverified: t("context.unverified") };
  // A value that is not the source's says so in words beside its label, the mail's words: "set by a person", "not confirmed".
  const label = (fact: Fact) => <>{fact.label}{fact.authority === "source" ? null : <span> {notes[fact.authority]}</span>}</>;
  const evidence = (fact: Fact, heading: "h3" | "h4") => {
    const shown = fact.evidence.filter((reference) => !representedRecords.includes(reference.id));
    return shown.length ? <References heading={heading} title={t("context.evidenceFor", { label: fact.label })} references={shown} /> : null;
  };
  // The grouping rule, written twice: in order, each run of consecutive plain facts is one grid and each table fact
  // stands alone. Its twin is `fact_runs` in angee/decisions/contracts.py.
  const runs = facts.reduce<Run[]>((grouped, fact, index) => {
    const last = grouped.at(-1);
    if ("columns" in fact) grouped.push({ fact, index });
    else if (Array.isArray(last)) last.push({ fact, index });
    else grouped.push([{ fact, index }]);
    return grouped;
  }, []);
  return <section aria-label={t("context.title")} className="min-w-0 space-y-2 [overflow-wrap:anywhere]">
    {facts.length ? <section aria-label={t("context.facts")} className="space-y-1">
      <SectionEyebrow as="h2">{t("context.facts")}</SectionEyebrow>
      {runs.map((run) => Array.isArray(run)
        ? <MetaGrid key={`${run[0].fact.pointer}:${run[0].index}`} rows={run.map(({ fact, index }) => {
          const cited = evidence(fact, "h3");
          return {
            id: `${fact.pointer}:${index}`,
            label: label(fact),
            value: <>
              <FactValue value={fact.value} widget={fact.widget} row={fact.row} />
              {cited ? <div className="ml-1 inline-block align-baseline">{cited}</div> : null}
            </>,
          };
        })} />
        : <FactTable key={`${run.fact.pointer}:${run.index}`} fact={run.fact} label={label(run.fact)}>{evidence(run.fact, "h4")}</FactTable>)}
    </section> : null}
    <References title={t("context.references")} references={references} />
  </section>;
}

/** A table fact: its label as a heading over its column headings and rows, scrolling sideways inside the card. */
function FactTable({ fact, label, children }: { fact: TableFact; label: ReactNode; children?: ReactNode }): ReactElement {
  const heading = useId();
  return <div className="min-w-0 space-y-1">
    <h3 id={heading} className={definitionPairVariants().label()}>{label}</h3>
    <ScrollArea scrollbars="horizontal" viewportProps={{ role: "group", "aria-labelledby": heading }}>
      <Table aria-labelledby={heading}>
        <TableHeader><TableRow>{fact.columns.map((column, index) => <TableHead key={index} wrap>{column}</TableHead>)}</TableRow></TableHeader>
        <TableBody>{fact.value.length
          ? fact.value.map((row, rowIndex) => <TableRow key={rowIndex}>{row.map((cell, index) =>
            <TableCell key={index} wrap><FactValue value={cell} /></TableCell>)}</TableRow>)
          : <TableRow><TableCell colSpan={fact.columns.length} wrap>{EMPTY_VALUE}</TableCell></TableRow>}</TableBody>
      </Table>
    </ScrollArea>
    {children}
  </div>;
}

export function FactValue({ value, widget, row, relationModel, label, tab, search, options, emptyLabel = EMPTY_VALUE }: {
  value: JsonValue; widget?: string | null; row?: Record<string, JsonValue>; relationModel?: string | null; label?: string;
  options?: readonly { value: string; description?: string | null }[]; emptyLabel?: string;
} & RecordTargetSearch): ReactElement {
  const t = useUiT();
  const definition = useResolvedWidget(widget ?? "text");
  if (relationModel && typeof value === "string") return <RecordReference model={relationModel} id={value} label={label} tab={tab} search={search} />;
  if (widget && definition) return <definition.read value={value} row={row} />;
  if (Array.isArray(value)) return <span>{value.map((item, index) => <span key={index}>{index ? "; " : ""}<FactValue value={item} /></span>)}</span>;
  if (value !== null && typeof value === "object") return <span>{Object.entries(value).filter(([, item]) => item !== null && item !== "").map(([name, item], index) =>
    <span key={name}>{index ? " · " : ""}<span className="text-fg-muted">{titleCase(name)} </span><FactValue value={item} /></span>,
  )}</span>;
  // A choice value outside its options reads as a humanized word, never the stored token.
  return <span>{value === null ? emptyLabel : typeof value === "boolean" ? t(value ? "list.yes" : "list.no")
    : options?.find((option) => option.value === value)?.description ?? (options && typeof value === "string" ? statusLabel(value) : value)}</span>;
}

function References({ title, references, heading: Heading = "h2" }: {
  title: string; references: readonly Reference[]; heading?: "h2" | "h3" | "h4";
}): ReactElement | null {
  if (!references.length) return null;
  return <section aria-label={title} className="inline-flex flex-wrap gap-1">
    <Heading className="sr-only">{title}</Heading>
    <ul className="flex min-w-0 flex-wrap gap-2">{references.map((reference, index) =>
      <li key={`${reference.model}:${reference.id}:${index}`} className="min-w-0 max-w-full">
        <RecordReferencePreview {...reference} label={reference.label || undefined} />
      </li>,
    )}</ul>
  </section>;
}
