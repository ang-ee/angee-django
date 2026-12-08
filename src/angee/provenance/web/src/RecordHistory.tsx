import type { ActionFieldName } from "@angee/gql/console/actions";
import { useAuthoredQuery } from "@angee/refine";
import { useModelMetadata } from "@angee/metadata";
import { Chip, Code, ComparisonRows, EmptyState, ErrorBanner, FieldValue, PaneRow, PaneRows, PaneRowsSkeleton, PaneToolbar, RecordActionBar, RecordReference, ResourcePaneFooter, SectionEyebrow, formatDateTime, optionToken, useActionResultMutation, useChatter, useContainer, useStatusTone, type ActionDescriptor, type ComparisonRow, type JsonValue, type StatusIconTone } from "@angee/ui";
import { useEffect, useMemo, useRef, useState, createElement, type ComponentType, type ReactElement, type ReactNode } from "react";

import {
  RecordHistoryDocument,
  type HistoryEntry,
  type HistoryStatement,
  type RecordHistory,
} from "./documents.console";
import { statementVerb } from "./history-entries";
import { useProvenanceT, type ProvenanceT } from "./i18n";

/** Changesets per page; the server caps a page at 100. */
export const HISTORY_PAGE_SIZE = 25;
/** Authored history enums use the addon's vocabulary, without a CRUD resource. */
const SOURCE_KIND_LABELS: Record<HistoryStatement["source_kind"], (t: ProvenanceT) => string> = {
  PERSON: (t) => t("history.sourceKind.person"),
  SYSTEM_OF_RECORD: (t) => t("history.sourceKind.systemOfRecord"),
  DIRECTORY: (t) => t("history.sourceKind.directory"),
  NETWORK: (t) => t("history.sourceKind.network"),
  IMPORT: (t) => t("history.sourceKind.import"),
  SEED: (t) => t("history.sourceKind.seed"),
  DOCUMENT: (t) => t("history.sourceKind.document"),
  EXTRACTION: (t) => t("history.sourceKind.extraction"),
  RULE: (t) => t("history.sourceKind.rule"),
};

export interface UseRecordHistoryOptions {
  enabled?: boolean;
  limit?: number;
  offset?: number;
  /** Locate this changeset's page inside the record's own history. */
  selected?: string;
  dataProviderName?: string;
}

/** One record's changesets through the shared `history` read; live changes to the record refetch it. */
export function useRecordHistory(model: string, id: string | null | undefined, options: UseRecordHistoryOptions = {}) {
  const active = (options.enabled ?? true) && Boolean(id);
  const records = useMemo(() => (id ? [{ model, id }] : []), [id, model]);
  return useAuthoredQuery(
    RecordHistoryDocument,
    { model, id: id ?? "", limit: options.limit ?? HISTORY_PAGE_SIZE, offset: options.offset ?? 0, selected: options.selected ?? null },
    {
      ...(options.dataProviderName !== undefined ? { dataProviderName: options.dataProviderName } : {}),
      enabled: active,
      keepPreviousData: true,
      models: [model],
      records,
    },
  );
}

export interface RecordHistoryTimelineProps {
  model: string;
  id: string | null | undefined;
  dataProviderName?: string;
  /** One line per changeset, no details. */
  compact?: boolean;
  /** The changeset a Timeline line opened: shown with its details and scrolled into view. */
  selected?: string;
}

/** The timeline with its read, paging and the Revert verb bound to one record. */
export function RecordHistoryTimeline({
  model,
  id,
  dataProviderName,
  compact = false,
  selected,
}: RecordHistoryTimelineProps): ReactElement {
  const t = useProvenanceT();
  const { activeTab, setActiveTab } = useChatter();
  const [page, setPage] = useState<{ model: string; id: typeof id; selected: typeof selected; offset: number } | null>(null);
  const manualPage = page?.model === model && page.id === id && page.selected === selected ? page : null;
  const query = useRecordHistory(model, id, {
    offset: manualPage?.offset ?? 0,
    selected: manualPage ? undefined : selected,
    ...(dataProviderName !== undefined ? { dataProviderName } : {}),
  });
  const [revert, revertState] = useActionResultMutation<ActionFieldName>("revert_changeset", {
    ...(dataProviderName !== undefined ? { dataProviderName } : {}),
    invalidateModels: [model],
  });
  if (!id) {
    return (
      <EmptyState
        icon="activity"
        title={t("history.noRecordTitle")}
        description={t("history.noRecordDescription")}
      />
    );
  }
  const history = query.data?.history ?? null;
  if (query.error && history === null) {
    return <ErrorBanner title={t("history.unavailable")} description={query.error.message} />;
  }
  if (history === null) {
    return query.isLoading
      ? <PaneRowsSkeleton className="px-2 py-1" loadingLabel={t("history.loading")} />
      : <ErrorBanner title={t("history.unavailable")} description={null} />;
  }
  if (history.total === 0) {
    return (
      <EmptyState
        icon="activity"
        title={t("history.emptyTitle")}
        description={t("history.emptyDescription")}
      />
    );
  }
  return (
    <HistoryTimeline
      history={history}
      compact={compact}
      selected={selected}
      fetching={query.isFetching}
      offset={history.offset}
      onPage={compact ? undefined : (offset) => {
        const clearSelection = activeTab === "provenance.history";
        setPage({ model, id, selected: clearSelection ? undefined : selected, offset });
        if (clearSelection) setActiveTab("provenance.history");
      }}
      onRevert={compact ? undefined : (entry) => revert(id, { model, changeset: entry.id })}
      reverting={revertState.fetching}
    />
  );
}

export interface HistoryTimelineProps {
  history: RecordHistory;
  compact?: boolean;
  selected?: string;
  fetching?: boolean;
  offset?: number;
  onPage?: (offset: number) => void;
  onRevert?: (entry: HistoryEntry) => Promise<void> | void;
  reverting?: boolean;
}

/** Presentation over one loaded page: one pane row per changeset, the opened one with its details below. */
export function HistoryTimeline({
  history,
  compact = false,
  selected,
  fetching = false,
  offset = 0,
  onPage,
  onRevert,
  reverting = false,
}: HistoryTimelineProps): ReactElement {
  const t = useProvenanceT();
  const [openId, setOpenId] = useState<string | null>(selected ?? null);
  useEffect(() => {
    if (selected) setOpenId(selected);
  }, [selected]);
  const statusTone = useStatusTone();
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <PaneToolbar />
      <div className="min-h-0 flex-1 overflow-y-auto px-2 py-1">
        <PaneRows>
          {history.entries.map((entry) => (
            <HistoryRow
              key={entry.id}
              entry={entry}
              record={history}
              open={!compact && openId === entry.id}
              focused={selected === entry.id}
              onToggle={compact ? undefined : () => setOpenId((current) => current === entry.id ? null : entry.id)}
              onRevert={onRevert}
              reverting={reverting}
              statusTone={statusTone}
              t={t}
            />
          ))}
        </PaneRows>
      </div>
      {/* Offset paging over the changesets: the pane footer, as under every pane list. */}
      {onPage && history.total > HISTORY_PAGE_SIZE ? (
        <ResourcePaneFooter pager={{ page: Math.floor(offset / HISTORY_PAGE_SIZE) + 1, pageSize: HISTORY_PAGE_SIZE, total: history.total }}
          disabled={fetching} pagerTotalUnit={t("history.pagerUnit")} labelElement="span"
          onPageChange={(page) => onPage((page - 1) * HISTORY_PAGE_SIZE)} />
      ) : null}
    </div>
  );
}

function HistoryRow({ entry, record, open, focused, onToggle, onRevert, reverting, statusTone, t }: {
  entry: HistoryEntry;
  record: RecordHistory;
  open: boolean;
  focused: boolean;
  onToggle?: () => void;
  onRevert: HistoryTimelineProps["onRevert"];
  reverting: boolean;
  statusTone: ReturnType<typeof useStatusTone>;
  t: ProvenanceT;
}): ReactElement {
  const ref = useRef<HTMLLIElement>(null);
  useEffect(() => {
    if (focused) ref.current?.scrollIntoView({ block: "center" });
  }, [focused]);
  const counts = [
    entry.changes.length ? t("history.changes", { count: entry.changes.length }) : null,
    entry.statements.length ? t("history.statements", { count: entry.statements.length }) : null,
  ].filter((part): part is string => part !== null);
  const failed = optionToken(entry.outcome) === "failure";
  return (
    <li ref={ref}>
      <PaneRow
        icon={failed ? "triangle-alert" : "pencil"}
        // The composed status vocabulary tones the activity; a failed outcome overrides it.
        tone={rowTone(statusTone(failed ? "failure" : entry.activity))}
        title={actionLabel(t, entry.action)}
        detail={[counts.join(" · "), failed ? t("history.outcome.failure") : null].filter(Boolean).join(" · ") || undefined}
        meta={<time dateTime={entry.recorded_at}>{formatDateTime(entry.recorded_at)}</time>}
        sub={[entry.actor ?? t("history.system"), activityLabel(t, entry.activity), entry.source_kind ? SOURCE_KIND_LABELS[entry.source_kind](t) : null, entry.change_reason]
          .filter(Boolean).join(" · ")}
        verb={onToggle ? t("history.details") : undefined}
        selected={open}
        onOpen={onToggle}
      />
      {open ? (
        <div className="ml-6 pb-2 pr-1">
          <EntryDetails entry={entry} record={record} onRevert={onRevert} reverting={reverting} t={t} />
        </div>
      ) : null}
    </li>
  );
}

/** One side of a change, as the record's form reads that field (`FieldValue`). */
function HistoryValueCell({ model, field, value, row, t }: {
  model: string; field: string; value: unknown; row: Record<string, JsonValue>; t: ProvenanceT;
}): ReactElement {
  return <span className="[overflow-wrap:anywhere]">
    <FieldValue model={model} field={field} value={(value ?? null) as JsonValue} row={row} emptyLabel={t("history.empty")} />
  </span>;
}

/** Field deltas, statement versions, merge facts and the Revert verb, under the opened row. */
function EntryDetails({ entry, record, onRevert, reverting, t }: {
  entry: HistoryEntry;
  record: RecordHistory;
  onRevert: HistoryTimelineProps["onRevert"];
  reverting: boolean;
  t: ProvenanceT;
}): ReactElement | null {
  // The values one record changed together are each other's row, so an amount reads with its currency.
  const side = (model: string, id: string, which: "old" | "new"): Record<string, JsonValue> => Object.fromEntries(
    entry.changes.filter((other) => other.model === model && other.id === id).map((other) => [other.field, (other[which] ?? null) as JsonValue]));
  const rows: ComparisonRow[] = entry.changes.map((change) => ({
    key: `${change.model}:${change.id}:${change.field}`,
    label: (
      <span className="grid gap-0.5">
        {change.model !== record.model || change.id !== record.id
          ? <RecordReference model={change.model} id={change.id} /> : null}
        <FieldName model={change.model} field={change.field} />
      </span>
    ),
    cells: {
      before: <HistoryValueCell model={change.model} field={change.field} value={change.old} row={side(change.model, change.id, "old")} t={t} />,
      after: <HistoryValueCell model={change.model} field={change.field} value={change.new} row={side(change.model, change.id, "new")} t={t} />,
    },
    changed: true,
  }));
  const revertable = onRevert !== undefined && entry.can_revert;
  if (!rows.length && !entry.statements.length && !entry.merge && !revertable) return null;
  const revertAction: ActionDescriptor = {
    id: "revert",
    label: t("history.revert"),
    placement: "toolbar",
    danger: true,
    confirm: { title: t("history.revertConfirm.title"), body: t("history.revertConfirm.body"), danger: true },
    run: async () => {
      await onRevert?.(entry);
    },
  };
  return (
    <div className="grid min-w-0 gap-3 pt-1">
      {rows.length ? (
        <ComparisonRows
          rows={rows}
          fieldLabel={t("history.field")}
          columns={[{ key: "before", label: t("history.before") }, { key: "after", label: t("history.after") }]}
        />
      ) : null}
      {entry.statements.length ? <StatementVersions statements={entry.statements} record={record} t={t} /> : null}
      {entry.merge ? <MergeFacts merge={entry.merge} t={t} /> : null}
      {revertable ? <RecordActionBar record={{ id: record.id }} actions={[revertAction]} blocked={reverting} /> : null}
    </div>
  );
}

/** The pane row's glyph tone from a status tone: the feedback intents, else muted. */
function rowTone(tone: ReturnType<ReturnType<typeof useStatusTone>>): StatusIconTone {
  return tone === "info" || tone === "success" || tone === "warning" || tone === "danger" ? tone : "muted";
}

/** A field's authored label; the wire name only when the model's metadata is not loaded. */
function FieldName({ model, field }: { model: string; field: string }): ReactElement {
  const metadata = useModelMetadata(model);
  const label = metadata?.fields[field]?.label;
  return label ? <span className="font-medium text-fg">{label}</span> : <Code>{field}</Code>;
}

/**
 * The fields one statement states, each by its label and its value as the record's form reads it
 * (`FieldValue`); the values stated together are each other's row, so an amount reads with its
 * currency. The aspect's name stands alone when the statement states no field.
 */
function StatedValues({ model, values, fallback, t }: {
  model: string; values: unknown; fallback: string; t: ProvenanceT;
}): ReactElement {
  const row = values && typeof values === "object" && !Array.isArray(values) ? values as Record<string, JsonValue> : {};
  const entries = Object.entries(row);
  if (!entries.length) return <FieldName model={model} field={fallback} />;
  return <>{entries.map(([field, value], index) => <span key={field}>{index ? "; " : ""}
    <FieldName model={model} field={field} />{": "}
    <FieldValue model={model} field={field} value={value} row={row} emptyLabel={t("history.empty")} /></span>)}</>;
}

function StatementVersions({ statements, record, t }: {
  statements: readonly HistoryStatement[];
  record: RecordHistory;
  t: ProvenanceT;
}): ReactElement {
  return (
    <section className="grid gap-1" aria-label={t("history.statementsTitle")}>
      <SectionEyebrow>{t("history.statementsTitle")}</SectionEyebrow>
      <PaneRows>
        {statements.map((statement, index) => {
          const verb = statementVerb(statement);
          return (
            <li key={`${statement.id}:${index}`}>
              <PaneRow
                icon="pencil"
                tone={verb === "withdrawn" ? "warning" : "muted"}
                // What was stated, field by field in the record's own labels, then where it came from.
                title={<StatedValues model={record.model} values={statement.values} fallback={statement.aspect} t={t} />}
                detail={statementVerbLabel(t, verb)}
                meta={statement.confidence < 1 ? t("history.statement.unsure") : undefined}
                sub={<>
                  {statement.origin}
                  {statement.evidence.map((reference) => <span key={`${reference.model}:${reference.id}:${reference.pointer}`}> · <StatementReference reference={reference} record={record} /></span>)}
                </>}
              />
            </li>
          );
        })}
      </PaneRows>
    </section>
  );
}

export interface StatementReferenceProps {
  reference: HistoryStatement["evidence"][number];
  record: Pick<RecordHistory, "model" | "id">;
}

declare module "@angee/ui/runtime" {
  interface ContainerKinds {
    "statement-references": ComponentType<StatementReferenceProps>;
  }
}

function StatementReference(props: StatementReferenceProps): ReactElement {
  const owners = useContainer<ComponentType<StatementReferenceProps>>(
    "provenance#statement-references", { models: [props.reference.model] },
  );
  if (owners.length > 1) throw new Error(`Multiple statement reference owners for ${props.reference.model}.`);
  return <span className="text-fg-muted">{owners[0]
    ? createElement(owners[0].content, props)
    : <RecordReference {...props.reference} />}</span>;
}

function MergeFacts({ merge, t }: { merge: NonNullable<HistoryEntry["merge"]>; t: ProvenanceT }): ReactElement {
  const chip = (record: NonNullable<HistoryEntry["merge"]>["absorbed"][number], note?: ReactNode): ReactElement => (
    <Chip key={`${record.model}:${record.id}`} size="sm" tone={record.retained ? "info" : "warning"}>
      <RecordReference model={record.model} id={record.id} />
      {note ? <span className="text-fg-muted"> · {note}</span> : null}
    </Chip>
  );
  return (
    <section className="grid gap-1 text-13" aria-label={t("history.mergeTitle")}>
      <SectionEyebrow>{t("history.mergeTitle")}</SectionEyebrow>
      <p className="flex flex-wrap items-center gap-1.5">
        <span className="text-fg-muted">{t("history.survivor")}</span>
        {chip(merge.survivor)}
      </p>
      <p className="flex flex-wrap items-center gap-1.5">
        <span className="text-fg-muted">{t("history.absorbed")}</span>
        {merge.absorbed.map((record) => chip(record, record.retained ? t("history.redirects") : t("history.removed")))}
      </p>
    </section>
  );
}


/** The changeset action's label; every key is named here so the bundle liveness rule sees it. */
function actionLabel(t: ProvenanceT, action: string | null | undefined): string {
  switch (optionToken(action)) {
    case "create":
      return t("history.action.create");
    case "update":
      return t("history.action.update");
    case "delete":
      return t("history.action.delete");
    default:
      return t("history.action.other");
  }
}

/** The changeset activity's label, keyed statically for the same reason. */
function activityLabel(t: ProvenanceT, activity: string | null | undefined): string {
  switch (optionToken(activity)) {
    case "manual":
      return t("history.activity.manual");
    case "pull":
      return t("history.activity.pull");
    case "push":
      return t("history.activity.push");
    case "import":
      return t("history.activity.import");
    case "merge":
      return t("history.activity.merge");
    case "revert":
      return t("history.activity.revert");
    case "seed":
      return t("history.activity.seed");
    case "system":
      return t("history.activity.system");
    case "run":
      return t("history.activity.run");
    default:
      return t("history.activity.other");
  }
}

/** A statement version's verb label (asserted, applied, withdrawn, quarantined, deprecated). */
function statementVerbLabel(t: ProvenanceT, verb: string): string {
  switch (verb) {
    case "asserted":
      return t("history.statement.asserted");
    case "applied":
      return t("history.statement.applied");
    case "withdrawn":
      return t("history.statement.withdrawn");
    case "quarantined":
      return t("history.statement.quarantined");
    case "deprecated":
      return t("history.statement.deprecated");
    default:
      return t("history.statement.other");
  }
}
