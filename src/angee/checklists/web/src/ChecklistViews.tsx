import * as React from "react";
import { rowPublicId, type Row } from "@angee/metadata";
import {
  Alert, Button, Chip, Collapsible, CountBadge, DefinitionPair, ErrorBanner, InlineEmpty, LoadingPanel, RecordReference,
  RowsListView, StatusBadge, StatusIconGroup, defaultWidgets, useStatusTone,
  type ListColumn, type StatusToneMap,
} from "@angee/ui";

import type { ChecklistFields } from "./documents.console";
import { useChecklistsT } from "./i18n";

/** The item outcomes, in the order the legend and counts show them. */
export const CHECKLIST_STATUSES = ["passed", "risk", "conflict", "unresolved", "not_checked", "not_applicable"] as const;
export type ChecklistStatus = typeof CHECKLIST_STATUSES[number];
/** The statuses a record's summary takes; a summary is never not applicable. */
export const CHECKLIST_ASSESSMENTS = ["passed", "risk", "conflict", "unresolved", "not_checked"] as const;
export type ChecklistAssessment = typeof CHECKLIST_ASSESSMENTS[number];
/** The statuses needing attention, strongest first. */
export const CHECKLIST_ATTENTION = ["conflict", "risk", "unresolved"] as const;

/** Checklists owns the status vocabulary; every badge, tile and chart reads the composed tone registry. */
export const checklistTones = {
  "checklist-passed": "success",
  "checklist-risk": "warning",
  "checklist-conflict": "danger",
  "checklist-unresolved": "muted",
  "checklist-not_applicable": "muted",
  "checklist-not_checked": "muted",
  "checklist-waiting": "warning",
} satisfies StatusToneMap;

export function checklistToneKey(status: string): string { return `checklist-${status}`; }

/** The selection a list column or record read needs from a node's `checklist`. */
export const CHECKLIST_FIELDS: readonly string[] = [
  ...["status", "detail", "complete", "stale", "closed", "recorded_at"].map((field) => `checklist.${field}`),
  ...["key", "label", "status", "detail", "item_keys"].map((field) => `checklist.groups.${field}`),
  ...["key", "label", "category", "blocking", "status", "detail", "stale", "recorded_at",
    "evidence.model", "evidence.id", "evidence.label",
    "waiting.model", "waiting.id", "waiting.label", "waiting.people", "waiting.mine"]
    .map((field) => `checklist.items.${field}`),
];

/**
 * What each list column selects: what its cell renders and checks, so a list asks for no item's waits and for no
 * evidence label. The items column still reads each item whole, with the records it cites by reference, so a
 * malformed item counts nothing; the server resolves cited records only for their labels.
 */
const CHECKLIST_STATUS_FIELDS: readonly string[] = ["checklist.status", "checklist.detail"];
const CHECKLIST_GROUP_FIELDS: readonly string[] = ["key", "label", "status", "detail"]
  .map((field) => `checklist.groups.${field}`);
const CHECKLIST_COUNT_FIELDS: readonly string[] = [
  "checklist.status", "checklist.complete", "checklist.stale",
  ...["key", "label", "category", "blocking", "status", "detail", "stale", "evidence.model", "evidence.id"]
    .map((field) => `checklist.items.${field}`),
];

/** Each status's label key: the type requires one for every status, and each key is a literal. */
const CHECKLIST_STATUS_LABELS = {
  passed: "status.passed",
  risk: "status.risk",
  conflict: "status.conflict",
  unresolved: "status.unresolved",
  not_checked: "status.not_checked",
  not_applicable: "status.not_applicable",
} as const satisfies Record<ChecklistStatus, string>;

function isKnownStatus(status: string): status is ChecklistStatus {
  return (CHECKLIST_STATUSES as readonly string[]).includes(status);
}

export function useChecklistStatusLabel(): (status: string) => string {
  const t = useChecklistsT();
  return React.useCallback(
    (status: string) => t(isKnownStatus(status) ? CHECKLIST_STATUS_LABELS[status] : "status.unknown"),
    [t],
  );
}

type ChecklistItem = ChecklistFields["items"][number];
type ChecklistGroup = ChecklistFields["groups"][number];
type ItemRow = ChecklistItem & { id: string; group: string };

function isEvidence(value: unknown): boolean {
  return !!value && typeof value === "object"
    && "model" in value && typeof value.model === "string" && "id" in value && typeof value.id === "string";
}

function isItem(value: unknown): value is ChecklistItem {
  return !!value && typeof value === "object"
    && "key" in value && typeof value.key === "string"
    && "label" in value && typeof value.label === "string"
    && "category" in value && (value.category === null || typeof value.category === "string")
    && "blocking" in value && typeof value.blocking === "boolean"
    && "status" in value && typeof value.status === "string"
    && "detail" in value && typeof value.detail === "string"
    && "stale" in value && typeof value.stale === "boolean"
    && "evidence" in value && Array.isArray(value.evidence) && value.evidence.every(isEvidence);
}

function isGroup(value: unknown): value is ChecklistGroup {
  return !!value && typeof value === "object"
    && "key" in value && typeof value.key === "string"
    && "label" in value && typeof value.label === "string"
    && "status" in value && typeof value.status === "string"
    && "detail" in value && typeof value.detail === "string"
    && "item_keys" in value && Array.isArray(value.item_keys) && value.item_keys.every((key) => typeof key === "string");
}

/** Resource rows are dynamic: read a row's `checklist` at their boundary, failing closed instead of inferring a pass. */
export function checklistFromRow(row: Row | null | undefined): ChecklistFields | null {
  const value = row?.checklist;
  if (!value || typeof value !== "object"
    || !("status" in value) || typeof value.status !== "string"
    || !("detail" in value) || typeof value.detail !== "string"
    || !("complete" in value) || typeof value.complete !== "boolean"
    || !("stale" in value) || typeof value.stale !== "boolean"
    || !("closed" in value) || typeof value.closed !== "boolean"
    || !("recorded_at" in value) || (value.recorded_at !== null && typeof value.recorded_at !== "string")
    || !("groups" in value) || !Array.isArray(value.groups) || !value.groups.every(isGroup)
    || !("items" in value) || !Array.isArray(value.items) || !value.items.every(isItem)) return null;
  return value as ChecklistFields;
}

/** A list cell's own part of a row's `checklist`: a column selects only what it renders, and reads only that. */
function checklistPart(row: Row | null | undefined): Record<string, unknown> | null {
  const value = row?.checklist;
  return value && typeof value === "object" ? value as Record<string, unknown> : null;
}

type ChecklistGroupSummary = Pick<ChecklistGroup, "key" | "label" | "status" | "detail">;

function isGroupSummary(value: unknown): value is ChecklistGroupSummary {
  return !!value && typeof value === "object"
    && "key" in value && typeof value.key === "string"
    && "label" in value && typeof value.label === "string"
    && "status" in value && typeof value.status === "string"
    && "detail" in value && typeof value.detail === "string";
}

export function ChecklistStatusBadge({ status }: { status: string }): React.ReactElement {
  const label = useChecklistStatusLabel();
  return <StatusBadge value={checklistToneKey(status)}>{label(status)}</StatusBadge>;
}

export function ChecklistLegend({ statuses = [...CHECKLIST_ASSESSMENTS, "not_applicable"] }: {
  statuses?: readonly string[];
}): React.ReactElement {
  const t = useChecklistsT();
  return <div className="flex flex-wrap items-center gap-x-4 gap-y-1" aria-label={t("checks")}>
    {statuses.map((status) => <ChecklistStatusBadge key={status} status={status} />)}
  </div>;
}

const DateTimeRead = defaultWidgets.datetime.read;

export interface ChecklistSectionProps {
  /** The record's checklist; `null` once read and absent, `undefined` while unread. */
  checklist: ChecklistFields | null | undefined;
  isFetching?: boolean;
  error?: string | null;
  /** The owner's own guidance in the information notice, replacing the generic help. */
  help?: React.ReactNode;
  /**
   * Act in place on what an item waits on, such as bringing a question already on the page into view.
   * Without it the item links to that record's own page.
   */
  onOpenWaiting?: (waiting: { key: string; model: string; id: string }) => void;
}

/** A settled item needs nothing from its reader: it passed, or it does not apply. */
function isSettled(item: ChecklistItem): boolean {
  return item.status === "passed" || item.status === "not_applicable";
}

/** An item's state in a reader's words: what it waits on when it waits on a person, else its status. */
function ItemState({ item }: { item: ChecklistItem }): React.ReactElement {
  const t = useChecklistsT();
  const waiting = item.waiting;
  if (!waiting || isSettled(item)) return <ChecklistStatusBadge status={item.status} />;
  return <StatusBadge value={checklistToneKey("waiting")}>{waiting.mine ? t("waiting.mine")
    : waiting.people.length ? t("waiting.people", { names: waiting.people.join(", ") }) : t("waiting.someone")}</StatusBadge>;
}

/**
 * One record's checklist as its reader needs it: what still needs someone first, in the declared
 * groups' order, then the settled checks folded into a count.
 */
export function ChecklistSection({ checklist, isFetching = false, error = null, help, onOpenWaiting }: ChecklistSectionProps): React.ReactElement {
  const t = useChecklistsT();
  const [showSettled, setShowSettled] = React.useState(false);
  const columns = React.useMemo<readonly ListColumn<ItemRow>[]>(() => [
    { field: "label", header: t("checks"), sortable: false, render: (item) => <span className="inline-flex flex-wrap items-baseline gap-x-2">
      <span>{item.label}</span>
      {item.group ? <span className="text-fg-muted">{item.group}</span> : null}
      {item.blocking ? <Chip>{t("required")}</Chip> : null}
    </span> },
    { field: "status", header: t("status"), sortable: false, render: (item) => <ItemState item={item} /> },
    { field: "detail", header: t("result"), sortable: false, interactive: true, render: (item) => {
      const waiting = isSettled(item) ? null : item.waiting;
      const target = waiting?.model && waiting.id ? { key: item.key, model: waiting.model, id: waiting.id } : null;
      return <span className="inline-flex flex-wrap items-baseline gap-x-3">
        <span>{item.detail}</span>
        {target ? onOpenWaiting
          ? <Button size="sm" variant="link" className="h-auto px-0" onClick={() => onOpenWaiting(target)}>
            {t(waiting?.mine ? "waiting.answer" : "waiting.open")}</Button>
          : <RecordReference model={target.model} id={target.id} label={t(waiting?.mine ? "waiting.answer" : "waiting.open")} />
          : null}
      </span>;
    } },
    { field: "evidence", header: t("evidence"), sortable: false, interactive: true,
      render: (item) => <div className="flex flex-wrap gap-3">
        {item.evidence.map((ref) => <RecordReference key={`${ref.model}:${ref.id}`} model={ref.model} id={ref.id}
          label={ref.label || t("recordedBy")} />)}
      </div> },
  ], [t, onOpenWaiting]);
  // Declared groups order the rows; an item outside every group follows them, in declaration order.
  const rows = React.useMemo(() => {
    const groups = new Map((checklist?.groups ?? []).flatMap((group, order) =>
      group.item_keys.map((key) => [key, { label: group.label, order }] as const)));
    return (checklist?.items ?? [])
      .map((item, index) => ({ ...item, id: item.key, group: groups.get(item.key)?.label ?? "",
        order: (groups.get(item.key)?.order ?? Number.MAX_SAFE_INTEGER / 2) * 1000 + index }))
      .sort((a, b) => a.order - b.order);
  }, [checklist]);
  const open = rows.filter((item) => !isSettled(item));
  const settled = rows.filter(isSettled);
  // A check that does not apply did not pass: the folded count says each apart.
  const inapplicable = settled.filter((item) => item.status === "not_applicable").length;
  const settledLabel = [
    settled.length - inapplicable ? t("settled", { count: settled.length - inapplicable }) : null,
    inapplicable ? t("settledNotApplicable", { count: inapplicable }) : null,
  ].filter(Boolean).join(" · ");
  // `undefined` is unread and `null` read and absent: only a read checklist may say nothing was checked.
  const loading = !checklist && !error && (isFetching || checklist === undefined);
  return <div className="space-y-4">
    {error ? <ErrorBanner description={error} /> : null}
    {loading ? <LoadingPanel loadingLabel={t("loading")} /> : null}
    <Alert tone={checklist?.stale ? "warning" : "info"}
      title={t(checklist?.closed ? "closed" : checklist?.stale ? "changed" : "title")}>
      {checklist?.closed ? t("closedHelp") : checklist?.stale ? t("changedHelp") : help ?? t("help")}
    </Alert>
    {checklist ? <>
      <div className="flex flex-wrap items-center gap-3">
        <ChecklistStatusBadge status={checklist.status} />
        {checklist.recorded_at ? <DateTimeRead value={checklist.recorded_at} /> : null}
        {!checklist.complete ? <Chip>{t("incomplete")}</Chip> : null}
      </div>
      {open.length
        ? <RowsListView rows={open} columns={columns} scope="local" presentation="embedded" emptyContent={t("noResults")} />
        : rows.length ? <InlineEmpty label={t("nothingOpen")} /> : <InlineEmpty label={t("noResults")} />}
      {settled.length ? <Collapsible.Root open={showSettled} onOpenChange={setShowSettled}>
        <Collapsible.Trigger render={<Button size="sm" variant="ghost" />}>
          <Collapsible.Icon />{settledLabel}
        </Collapsible.Trigger>
        <Collapsible.Panel>
          {showSettled ? <RowsListView rows={settled} columns={columns} scope="local" presentation="embedded" /> : null}
        </Collapsible.Panel>
      </Collapsible.Root> : null}
    </> : checklist === null && !loading ? <InlineEmpty label={t("noResults")} /> : null}
  </div>;
}

export interface ChecklistColumnOptions {
  /** The record's model label and the tab its checklist section occupies, for a cell's link. */
  recordModel: string;
  tab?: string;
}

function RecordLink({ row, options, label }: { row: Row; options: ChecklistColumnOptions; label: React.ReactNode }) {
  const id = rowPublicId(row);
  return id ? <RecordReference model={options.recordModel} id={id} tab={options.tab} label={label} /> : <>{label}</>;
}

function ChecksHeading(): React.ReactElement { return <>{useChecklistsT()("checks")}</>; }

/** One cell counting each item status, with stale and incomplete flags. */
export function checklistItemsColumn(options: ChecklistColumnOptions): ListColumn {
  return {
    field: "checklist.items", header: <ChecksHeading />, sortable: false, interactive: true,
    selectionPaths: CHECKLIST_COUNT_FIELDS,
    render: (row) => <ChecklistItemsCell row={row} options={options} />,
  };
}

function ChecklistItemsCell({ row, options }: { row: Row; options: ChecklistColumnOptions }): React.ReactElement {
  const t = useChecklistsT();
  const label = useChecklistStatusLabel();
  const statusTone = useStatusTone();
  // Fail closed: a row with a malformed item, or without its flags, counts nothing and infers no pass.
  const part = checklistPart(row);
  const items: unknown = part?.items;
  const read: readonly ChecklistItem[] | null = Array.isArray(items) && items.every(isItem) ? items : null;
  const checklist = part && read && typeof part.status === "string"
    && typeof part.complete === "boolean" && typeof part.stale === "boolean" ? part : null;
  const incomplete = Boolean(checklist && checklist.complete !== true && checklist.status !== "not_checked");
  const counts = new Map<string, number>();
  for (const item of checklist && read ? read : []) {
    const status = isKnownStatus(item.status) ? item.status : "unknown";
    counts.set(status, (counts.get(status) ?? 0) + 1);
  }
  const entries = [...CHECKLIST_STATUSES, "unknown"].flatMap((status) => {
    const count = counts.get(status);
    return count ? [{ status, count, label: label(status) }] : [];
  });
  const summaryLabel = [t("checks"), entries.length
    ? entries.map((entry) => `${entry.label}: ${entry.count}`).join(", ") : t("noResultsShort"),
  ...(checklist?.stale === true ? [t("stale")] : []), ...(incomplete ? [t("incomplete")] : [])].join(" · ");
  const summary = <span role="group" aria-label={summaryLabel} className="inline-flex flex-nowrap items-center gap-2 whitespace-nowrap">
    {entries.length ? entries.map((entry) => <span key={entry.status} className="inline-flex items-center gap-1">
      <CountBadge value={entry.count} tone={statusTone(checklistToneKey(entry.status), undefined, { unknownTone: "muted" })}
        aria-label={`${entry.label}: ${entry.count}`} />
      <span className="text-2xs text-fg-muted">{entry.label}</span>
    </span>) : <Chip>{t("noResultsShort")}</Chip>}
    {checklist?.stale === true ? <Chip tone="warning">{t("stale")}</Chip> : null}
    {incomplete ? <Chip>{t("incomplete")}</Chip> : null}
  </span>;
  return <RecordLink row={row} options={options} label={summary} />;
}

function CategoriesHeading(): React.ReactElement { return <>{useChecklistsT()("categories")}</>; }

/** One cell showing each category's status as an icon, in the server's order and with its labels. */
export function checklistCategoriesColumn(): ListColumn {
  return {
    id: "checklist-categories", field: "checklist.groups", header: <CategoriesHeading />,
    sortable: false, minWidth: 128, selectionPaths: CHECKLIST_GROUP_FIELDS,
    render: (row) => <ChecklistCategoriesCell row={row} />,
  };
}

function ChecklistCategoriesCell({ row }: { row: Row }): React.ReactElement {
  const t = useChecklistsT();
  const label = useChecklistStatusLabel();
  const statusTone = useStatusTone();
  const read = checklistPart(row)?.groups;
  const groups: readonly ChecklistGroupSummary[] = Array.isArray(read) && read.every(isGroupSummary) ? read : [];
  if (!groups.length) return <Chip>{t("noResultsShort")}</Chip>;
  return <StatusIconGroup label={t("categories")} items={groups.map((group) => {
    const tone = statusTone(checklistToneKey(group.status), undefined, { unknownTone: "muted" });
    return {
      key: group.key, label: `${group.label}: ${label(group.status)}`, description: group.detail,
      tone: tone === "success" || tone === "warning" || tone === "danger" ? tone : "muted",
      icon: group.status === "not_applicable" || group.status === "not_checked" ? "minus" : undefined,
    };
  })} />;
}

/** The record's summary status with its detail. */
export function checklistStatusColumn(options: ChecklistColumnOptions & { header: React.ReactNode }): ListColumn {
  return {
    field: "checklist.status", header: options.header, sortable: false, selectionPaths: CHECKLIST_STATUS_FIELDS,
    interactive: true, minWidth: 180,
    render: (row) => <ChecklistStatusCell row={row} options={options} />,
  };
}

function ChecklistStatusCell({ row, options }: { row: Row; options: ChecklistColumnOptions }): React.ReactElement {
  const t = useChecklistsT();
  const part = checklistPart(row);
  const read = part && typeof part.status === "string" && typeof part.detail === "string"
    ? { status: part.status, detail: part.detail } : null;
  const detail = read?.detail ?? t("noResults");
  return <DefinitionPair as="div" orientation="stacked" density="cell"
    value={<RecordLink row={row} options={options} label={<ChecklistStatusBadge status={read?.status ?? "unresolved"} />} />}
    detail={<span title={detail}>{detail}</span>} />;
}
