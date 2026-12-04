import { useMemo, type ReactElement, type ReactNode } from "react";
import { useModelMetadata } from "@angee/metadata";

import { makeContext, useContainer, useResourceRecordHrefLookup, type CoreContainer } from "../../runtime";
import { ContainerOutlet, containerHasContent } from "../../lib/container-outlet";
import { useOpenBeside } from "../../communication/chatter-context";
import { PaneRow, type PaneRowProps } from "../../communication/pane-list";
import { ChipList } from "../../ui/chip";
import { NavLink } from "../../ui/nav-link";
import { relationFieldInfoForResource } from "../resource/model-metadata-defaults";
import { recordTargetHref, type RecordTargetSearch } from "../resource/record-navigation-context";
import { useRelationSelectedOption, useRelationSelectedOptions } from "./relation-options";

export interface RecordReferenceProps extends RecordTargetSearch {
  model: string;
  id: string;
  /** A retained display label avoids another record read. */
  label?: ReactNode;
  /** All references on this page. References of one model share a bounded label read. */
  references?: readonly RecordReferenceIdentity[];
}

type RecordReferenceIdentity = Pick<RecordReferenceProps, "model" | "id">;

/**
 * Display a record through its metadata and follow its registered record route.
 * Where the view's aside offers a drill-in for the record's model, a plain click
 * opens the record there, beside the view; the link itself still names the
 * record's own page.
 * @kind fragment
 */
export function RecordReference({ model, id, label, references, tab, search }: RecordReferenceProps): ReactElement {
  const recordHref = useResourceRecordHrefLookup();
  const openBeside = useOpenBeside(model, id, search);
  const content = label || (references
    ? <BatchedRecordReferenceLabel model={model} id={id} references={references} />
    : <RecordReferenceLabel model={model} id={id} />);
  const href = recordHref(model, id);
  const className = "max-w-full whitespace-normal text-left leading-snug [overflow-wrap:anywhere]";
  return href ? <NavLink href={recordTargetHref(href, { tab, search })} variant="inline" className={className} onClick={openBeside}>{content}</NavLink> : <span className={className}>{content}</span>;
}

/** Opt-in record previews contributed by the record's addon.
 * @kind contribution
 */
export const REFERENCE_CONTAINERS: readonly CoreContainer[] = [
  { address: "reference#preview", models: true },
];

const ReferenceContext = makeContext<RecordReferenceProps>("RecordReferencePreview");

/** Identity and navigation supplied to a model's preview contribution.
 * @kind null
 * @reason Runtime context for an addon-owned record preview.
 */
export function useRecordReference(): RecordReferenceProps {
  return ReferenceContext.use();
}

/** Show the owning addon's preview when contributed, otherwise its canonical link.
 * @owner RecordReference
 */
export function RecordReferencePreview(props: RecordReferenceProps): ReactElement {
  const models = useMemo(() => [props.model], [props.model]);
  const entries = useContainer("reference#preview", { models });
  return <ReferenceContext.Provider value={props}>
    {containerHasContent(entries) ? <ContainerOutlet entries={entries} /> : <RecordReference {...props} />}
  </ReferenceContext.Provider>;
}

export interface RecordReferenceRowProps extends Pick<RecordReferenceProps, "model" | "id" | "tab" | "search">,
  Pick<PaneRowProps, "icon" | "detail" | "meta" | "sub"> {
  /** All references in this list. Rows of one model share one bounded, cached label read. */
  references: readonly RecordReferenceIdentity[];
}

/**
 * A record pointer with metadata-owned labels, batched per model without changing list order.
 * Like `RecordReference`, it opens the record beside the view where the aside offers a drill-in for its model.
 * @owner RecordReference
 */
export function RecordReferenceRow({ model, id, references, tab, search, icon = "link", ...props }: RecordReferenceRowProps): ReactElement {
  const label = useBatchedRecordReferenceLabel(model, id, references);
  const href = useResourceRecordHrefLookup()(model, id);
  const openBeside = useOpenBeside(model, id, search);
  return <PaneRow {...props} icon={icon} title={label}
    href={href ? recordTargetHref(href, { tab, search }) : undefined} onClick={openBeside} />;
}

/** Related records as one chip each, every chip a {@link RecordReference}. */
export function RecordReferenceChips({ model, records }: {
  model: string;
  /** Each record's id, its label when loaded, and its own `#rrggbb` colour when its model has one. */
  records: readonly { id: string; label?: string; color?: string }[];
}): ReactElement {
  return <ChipList items={records.map(({ id, label, color }) => ({
    id, label: <RecordReference model={model} id={id} label={label} />, color,
  }))} />;
}

function RecordReferenceLabel({ model, id }: RecordReferenceIdentity): ReactElement {
  const metadata = useModelMetadata(model);
  const selected = useRelationSelectedOption(relationFieldInfoForResource(model, metadata), id);
  return <>{selected?.value === id ? selected.label : id}</>;
}

function BatchedRecordReferenceLabel({ model, id, references }: RecordReferenceIdentity & {
  references: readonly RecordReferenceIdentity[];
}): ReactElement {
  return <>{useBatchedRecordReferenceLabel(model, id, references)}</>;
}

function useBatchedRecordReferenceLabel(model: string, id: string, references: readonly RecordReferenceIdentity[]): string {
  const metadata = useModelMetadata(model);
  const ids = useMemo(() => [...new Set(references.filter((reference) => reference.model === model)
    .map((reference) => reference.id))].sort(), [model, references]);
  const options = useRelationSelectedOptions(relationFieldInfoForResource(model, metadata), ids, []);
  return options.find((option) => option.value === id)?.label ?? id;
}
