import { useEffect, useId, useMemo, useRef, useState, type ReactElement, type ReactNode } from "react";
import * as v from "valibot";
import { useAuthoredQuery, useSetAuthoredQueryData } from "@angee/refine";
import { holdsPermission, useSchemaFieldMetadata, modelMetadataForLabel } from "@angee/metadata";
import {
  Button, Card, Checkbox, ErrorBanner, FieldDescriptorControl, FieldValue, Glyph, JsonValueSchema, MetaGrid, RadioGroup, RecordReference,
  RelativeTime, StatusIcon, cn, radioGroupVariants, textRoleVariants,
  actionFormSubmitResult, formSubmitError, modelDisplayLabel, titleCase, useAuthoredResourceMutation, useRevealedRecordField,
} from "@angee/ui";
import { contextRecords, DecisionContext, parseDecisionContext } from "./DecisionContext";
import { DECISION_MODELS, DecideDocument, DecisionDocument, type Decision } from "./documents.console";
import { useDecisionsT } from "./i18n";
import { alternativeTargets, isShownItem, ProposalSchema, VerdictItemsSchema, VerdictValuesSchema, type Alternative, type AlternativeTarget, type OfferedItem } from "./proposal";
import { DecisionProvider, DecisionOriginOutlet } from "./origin";

interface Choice {
  revision: number | null;
  keys: string[];
  values: v.InferOutput<typeof VerdictValuesSchema>;
  items: v.InferOutput<typeof VerdictItemsSchema>;
}
const freshChoice = (revision: number | null): Choice => ({ revision, keys: [], values: {}, items: {} });

export interface DecisionCardProps {
  decision: Decision;
  selfId?: string;
  highlighted?: boolean;
  compact?: boolean;
  /** The decision's own page: an answered question shows its alternatives, the chosen one marked, and its context. */
  detail?: boolean;
  inStep?: { records: readonly string[] };
  onEditField?: (field: string) => void;
  actions?: ReactNode;
}

/** One card in the inbox, a record timeline and a record selection. */
export function DecisionCard({ decision: incomingDecision, selfId, highlighted, compact, detail = false, inStep, onEditField, actions }: DecisionCardProps): ReactElement {
  const t = useDecisionsT();
  const accepted = useAuthoredQuery(DecisionDocument, { id: incomingDecision.id }, {
    enabled: false,
  }).data?.decisions_by_pk;
  const acceptDecision = useSetAuthoredQueryData();
  const decision = accepted && (accepted.revision ?? 0) > (incomingDecision.revision ?? 0) ? accepted : incomingDecision;
  // A decision the reader cannot read arrives as an identity stub: every field but its id is null.
  const records = decision.records ?? [];
  const assignees = decision.assignees ?? [];
  const ref = useRef<HTMLElement>(null);
  const closedRef = useRef<HTMLParagraphElement>(null);
  const domId = useId();
  const metadata = useSchemaFieldMetadata();
  const revealed = useRevealedRecordField();
  const fieldLabel = (id: string, field: string, model?: string) => modelMetadataForLabel(metadata, model ?? records.find((record) => record.record_id === id)?.record_model ?? "")?.fields[field]?.label
    ?? titleCase(field);
  const proposal = v.safeParse(ProposalSchema, decision.proposal);
  highlighted ||= proposal.success && revealed != null && revealed.id === selfId && proposal.output.alternatives.some((alternative) =>
    Object.hasOwn(alternative.actions[selfId ?? ""]?.fields ?? {}, revealed.field));
  useEffect(() => {
    if (highlighted) ref.current?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }, [highlighted]);
  const open = decision.is_open;
  const verdict = v.safeParse(v.array(v.string()), decision.verdict);
  // The answer in progress belongs to the revision it was made on: a new revision starts from nothing, read here.
  const [stored, setStored] = useState<Choice>(() => freshChoice(decision.revision));
  const choice = stored.revision === decision.revision ? stored : freshChoice(decision.revision);
  const updateChoice = (change: (current: Choice) => Partial<Choice>) => setStored((saved) => {
    const current = saved.revision === decision.revision ? saved : freshChoice(decision.revision);
    return { ...current, ...change(current) };
  });
  const chosen = choice.keys;
  const alternatives = proposal.success ? proposal.output.alternatives : [];
  // Each chosen alternative that offers items answers with the keys selected from them, none included.
  const offering = alternatives.filter((alternative) => chosen.includes(alternative.key) && alternative.items.length);
  const items = Object.fromEntries(offering.map(({ key }) => [key, choice.items[key] ?? []]));
  const chooseFields = alternatives.filter((alternative) => chosen.includes(alternative.key)).flatMap((alternative) =>
    alternativeTargets(alternative).flatMap(({ id, action }) => Object.entries(action.fields)
      .flatMap(([field, operation]) => operation.choose ? [{ id, field, initial: operation.choose.initial }] : [])));
  const values: v.InferOutput<typeof VerdictValuesSchema> = {};
  // A value the answerer has not touched is the one the asker offered them to start from, if any.
  for (const { id, field, initial } of chooseFields) {
    const touched = choice.values[id];
    const value = touched && Object.hasOwn(touched, field) ? touched[field] : initial;
    if (value !== undefined) (values[id] ??= {})[field] = value;
  }
  const complete = chosen.length > 0 && chooseFields.every(({ id, field }) => Object.hasOwn(values[id] ?? {}, field));
  const setChosen = (keys: string[]) => updateChoice(() => ({ keys }));
  const [failure, setFailure] = useState<{ revision: number | null; message: string }>();
  const error = failure?.revision === decision.revision ? failure.message : undefined;
  const [busy, setBusy] = useState(false);
  const [acceptedRevision, setAcceptedRevision] = useState<number>();
  const locked = busy || acceptedRevision === decision.revision;
  const focusAfterLocalAnswer = useRef(false);
  useEffect(() => {
    if (!open && focusAfterLocalAnswer.current) {
      closedRef.current?.focus();
      focusAfterLocalAnswer.current = false;
    }
  }, [open, acceptedRevision]);
  const [decide] = useAuthoredResourceMutation(DecideDocument, {
    dataProviderName: "console", shouldInvalidate: (data) => data?.decide.ok === true, invalidateModels: [...new Set([...DECISION_MODELS,
      ...records.flatMap((record) => record.record_model ? [record.record_model] : []),
      ...(proposal.success ? proposal.output.alternatives.flatMap((alternative) => alternativeTargets(alternative)
        .flatMap(({ action }) => action.model ? [action.model] : [])) : []),
    ])],
    acceptResponse: (data) => {
      const answered = data?.decide.decision;
      if (!data?.decide.ok || !answered) return;
      return acceptDecision(DecisionDocument, { id: answered.id }, { decisions_by_pk: answered });
    },
  });
  const context = useMemo(() => parseDecisionContext(decision.context), [decision.context]);
  const references = contextRecords(context);
  const canAnswer = open && holdsPermission(decision, "write");
  const submit = async () => {
    const revision = decision.revision;
    if (locked || !complete || revision === null) return;
    setBusy(true); setFailure(undefined);
    try {
      const result = await decide({ id: decision.id, revision, chosen, values, ...(offering.length ? { items } : {}) })
        .then((data) => actionFormSubmitResult(data, "decide")).catch(formSubmitError);
      if (result.status === "ok") {
        focusAfterLocalAnswer.current = true;
        setAcceptedRevision(revision);
      } else setFailure({ revision, message: result.status === "conflict" ? t("decision.conflict")
        : [...new Set([...result.issues.formErrors, ...Object.values(result.issues.fieldErrors).flat()])].join(" ") });
    } finally { setBusy(false); }
  };
  /** What a target's changes are about: the concerned record's link, or the kind of record the alternative would create. */
  const targetHeading = (target: AlternativeTarget) => target.created
    ? <span className={textRoleVariants({ role: "caption" })}>{t("decision.newRecord", {
      model: modelDisplayLabel(modelMetadataForLabel(metadata, target.action.model), target.action.model) })}</span>
    : target.id !== selfId ? recordLink(target.id) : null;
  const targetKey = ({ id, created }: AlternativeTarget) => `${created ? "new" : "record"}:${id}`;
  const recordLink = (id: string) => {
    const record = records.find((record) => record.record_id === id);
    const reference = references.find((reference) => reference.id === id);
    return record?.record_model && record.record_id ? <RecordReference model={record.record_model} id={record.record_id}
      label={reference?.label || undefined} tab={reference?.tab} search={reference?.search} /> : null;
  };
  const fieldValue = (id: string, field: string, value: v.InferOutput<typeof JsonValueSchema>, model?: string) => {
    const reference = references.find((reference) => reference.id === value);
    return <FieldValue model={model ?? records.find((record) => record.record_id === id)?.record_model ?? undefined} field={field} value={value}
      relationModel={reference?.model} label={reference?.label} tab={reference?.tab} search={reference?.search}
      row={context.success ? context.output.facts.find((fact) => Object.keys(fact.row).length)?.row : undefined}
      emptyLabel={t("decision.none")} />;
  };
  if (decision.revision === null) {
    return <p className={cn(textRoleVariants({ role: "caption" }), "flex items-center gap-1.5")} data-decision={decision.id}>
      <Glyph name="lock" decorative />{t("decision.hidden")}</p>;
  }
  if (!open) {
    const withdrawn = verdict.success && verdict.output.length === 0;
    const supplied = v.safeParse(VerdictValuesSchema, decision.verdict_values);
    const selected = v.safeParse(VerdictItemsSchema, decision.verdict_items);
    const suppliedValues = supplied.success ? supplied.output : {};
    const selectedItems = selected.success ? selected.output : {};
    const summary = <p ref={closedRef} tabIndex={-1} className={textRoleVariants({ role: detail ? "value" : "caption" })}>{decision.kind_label}{" · "}
      {!withdrawn && decision.answered_by ? <><span>{decision.answered_by.display_name}</span>{" · "}</> : null}<span>{withdrawn
      ? t("decision.withdrawn", { name: decision.answered_by?.display_name ?? t("decision.operator") })
      : (supplied.success || selected.success) && verdict.success && proposal.success ? <>{t("decision.chose", { labels: "" })}{alternatives.filter((alternative) => verdict.output.includes(alternative.key)).map((alternative, index) =>
        <span key={alternative.key}>{index ? "; " : ""}{alternative.label}{alternativeTargets(alternative).flatMap(({ id, action }) => Object.entries(action.fields)
          .filter(([field, operation]) => operation.choose && Object.hasOwn(suppliedValues[id] ?? {}, field))
          .map(([field]) => <span key={`${id}:${field}`}>: {fieldValue(id, field, suppliedValues[id]![field]!, action.model)}</span>))}
          {Object.hasOwn(selectedItems, alternative.key) ? <span>: {t("decision.itemsSelected", { count: selectedItems[alternative.key]!.length })}</span> : null}</span>)}</>
      : t("decision.chose", { labels: decision.verdict_label ?? "" })}</span>
      {decision.answered_at ? <>{" · "}<RelativeTime value={decision.answered_at} /></> : null}</p>;
    if (!detail) return summary;
    // The decision's page: the question's origin, reason, every alternative with the chosen
    // ones marked and their retained values, then the records and facts it was decided on.
    const chosenKeys = verdict.success ? verdict.output : [];
    return <DecisionProvider value={{ decision }}><section aria-label={decision.kind_label ?? undefined} data-decision={decision.id} className="grid min-w-0 gap-3">
      {summary}
      {decision.kind_description ? <p className={textRoleVariants({ role: "caption" })}>{decision.kind_description}</p> : null}
      {!inStep ? <div className={textRoleVariants({ role: "caption" })}><DecisionOriginOutlet />
        {decision.requester ? <>{" · "}{t("decision.requestedBy", { name: decision.requester.display_name })}</> : null}</div> : null}
      <DecisionContext context={context} reasonOnly />
      {proposal.success ? <ul aria-label={t("decision.decided")} className="grid gap-1.5">
        {alternatives.map((alternative) => {
          const picked = chosenKeys.includes(alternative.key);
          return <li key={alternative.key} className={cn("flex items-start gap-2 rounded-6 border px-2.5 py-2", picked ? "border-brand bg-brand-tint" : "border-border-subtle text-fg-muted")}>
            <StatusIcon tone={picked ? "success" : "muted"} icon={picked ? "circle-check" : "minus"} size="sm" className="mt-0.5" />
            <span className="min-w-0 flex-1"><span className={picked ? "font-medium" : undefined}>{alternative.label}</span>
              {picked ? <span className="mt-1 grid gap-1.5">{alternativeTargets(alternative).map((target) => {
                const { id, action: actions } = target;
                return <span key={targetKey(target)} className="grid gap-1">
                  {targetHeading(target)}
                  <MetaGrid rows={Object.entries(actions.fields).map(([field, operation]) => ({
                    id: field,
                    label: fieldLabel(id, field, actions.model),
                    value: operation.choose
                      ? fieldValue(id, field, suppliedValues[id]?.[field] ?? null, actions.model)
                      : operation.set === undefined ? t("decision.currentValue") : fieldValue(id, field, operation.set, actions.model),
                  }))} />
                </span>;
              })}
                {alternative.items.length ? <DecidedItems items={alternative.items} selected={selectedItems[alternative.key] ?? []} /> : null}</span> : null}
            </span>
          </li>;
        })}
      </ul> : <ErrorBanner description={t("decision.invalidProposal")} />}
      <div className="min-w-0 border-t border-border-subtle pt-2">
        <div className="flex min-w-0 flex-wrap gap-1">{records.map((record) => record.record_id && record.record_id !== selfId
          ? <span key={record.id}>{recordLink(record.record_id)}</span> : null)}</div>
        <DecisionContext context={context} representedRecords={records.flatMap((record) => record.record_id ? [record.record_id] : [])} />
      </div>
    </section></DecisionProvider>;
  }
  const changes = (alternative: Alternative) =>
    <span className="mt-1 grid gap-1.5">{alternativeTargets(alternative).map((target) => {
      const { id, action: actions } = target;
      return <span key={targetKey(target)} className="grid gap-1">
        {targetHeading(target)}
        <MetaGrid rows={Object.entries(actions.fields).map(([field, operation]) => ({
          id: field,
          label: fieldLabel(id, field, actions.model),
          value: (() => {
            if (operation.choose) return chosen.includes(alternative.key) ? <FieldDescriptorControl
              key={`${decision.revision}:${id}:${field}`} resource={actions.model ?? records.find((record) => record.record_id === id)?.record_model ?? ""}
              field={{ name: field }} where={operation.choose.filter} value={values[id]?.[field]} disabled={locked || !canAnswer}
              onChange={(next) => updateChoice((current) => ({ values: { ...current.values,
                [id]: { ...current.values[id], [field]: v.parse(JsonValueSchema, next) } } }))} />
              : operation.choose.initial !== undefined ? fieldValue(id, field, operation.choose.initial, actions.model) : t("decision.chooseValue");
            if (operation.set === undefined) return t("decision.currentValue");
            return fieldValue(id, field, operation.set, actions.model);
          })(),
        }))} />
      </span>;
    })}
      {alternative.items.length ? <span>{t("decision.itemsOffered", { count: alternative.items.length })}</span> : null}</span>;
  const editField = alternatives.flatMap((alternative) => Object.keys(alternative.actions[selfId ?? ""]?.fields ?? {}))[0];
  return <DecisionProvider value={{ decision }}><Card asChild className={cn("min-w-0 p-3 shadow-none", highlighted && "border-brand ring-2 ring-brand/30")}>
    <section ref={ref} aria-label={decision.kind_label ?? undefined} aria-describedby={decision.kind_description ? `${domId}-kind` : undefined}
      data-decision={decision.id}>
      <div className="flex min-w-0 items-start gap-2"><StatusIcon tone="warning" size="sm" icon="help" className="mt-0.5" />
        <div className="min-w-0 flex-1"><h2 className={cn(textRoleVariants({ role: "value" }), "font-semibold [overflow-wrap:anywhere]")}>{decision.kind_label}</h2>
          {decision.kind_description ? <p id={`${domId}-kind`} className={textRoleVariants({ role: "caption" })}>{decision.kind_description}</p> : null}
          {!inStep ? <div className={cn(textRoleVariants({ role: "caption" }), "mt-0.5")}><DecisionOriginOutlet />
            {decision.requester ? t("decision.requestedBy", { name: decision.requester.display_name }) : null}{" · "}<RelativeTime value={decision.created_at} /></div> : null}
        </div>
      </div>
      <DecisionContext context={context} reasonOnly />
      {/* What the question is about comes before the choices: read, then decide. */}
      {!compact ? <div className="mt-3">
        <div className="flex min-w-0 flex-wrap gap-1">{records.map((record) => record.record_id && record.record_id !== selfId && !inStep?.records.includes(record.record_id)
          ? <span key={record.id}>{recordLink(record.record_id)}</span> : null)}</div>
        <DecisionContext context={context} representedRecords={records.flatMap((record) => record.record_id ? [record.record_id] : [])} />
      </div> : null}
      {proposal.success ? <>
        <div className={cn("mt-3", !compact && "border-t border-border-subtle pt-3")}>{proposal.output.multiple ? <div role="group" aria-label={t("decision.multipleAlternatives")} className="grid gap-1.5">
          {alternatives.map((alternative) => {
            const selected = chosen.includes(alternative.key); const styles = radioGroupVariants();
            const id = `${domId}-${alternative.key}`;
            return <div key={alternative.key} className={cn(styles.item(), "border", selected ? "border-brand bg-brand-tint" : "border-border-subtle")}>
              <Checkbox id={id} aria-label={alternative.label} checked={selected} disabled={locked || !canAnswer} onCheckedChange={(on) => setChosen(
                on ? [...new Set([...chosen, alternative.key])] : chosen.filter((key) => key !== alternative.key))} />
              <span className={styles.text()}><label htmlFor={id} className={styles.label()}>{alternative.label}</label>{changes(alternative)}</span>
            </div>;
          })}</div> : <RadioGroup aria-label={t("decision.alternatives")} className="gap-1.5" value={chosen[0] ?? null}
            disabled={locked || !canAnswer} onValueChange={(value: unknown) => setChosen([String(value)])}>
            {alternatives.map((alternative) => <RadioGroup.Item key={alternative.key} value={alternative.key} label={alternative.label}
              className={cn("border", chosen[0] === alternative.key ? "border-brand bg-brand-tint" : "border-border-subtle")}
              description={changes(alternative)} />)}
          </RadioGroup>}</div>
        {/* A chosen alternative's offered items are selected below the choices, outside its label. */}
        {offering.map((alternative) => <OfferedItems key={`${decision.revision}:${alternative.key}`} label={alternative.label}
          items={alternative.items} selected={items[alternative.key] ?? []} disabled={locked || !canAnswer}
          onChange={(keys) => updateChoice((current) => ({ items: { ...current.items, [alternative.key]: keys } }))} />)}
      </> : <ErrorBanner description={t("decision.invalidProposal")} />}
      {error ? <ErrorBanner description={error} /> : null}
      <div className="mt-2 flex flex-wrap gap-2">
        {canAnswer && proposal.success ? <Button size="sm" variant="primary" disabled={locked || !complete} onClick={() => void submit()}>{t("decision.submit")}</Button> : null}
        {onEditField && editField ? <Button size="sm" variant="ghost" onClick={() => onEditField(editField)}>{t("decision.editOnForm")}</Button> : null}
        {actions}
      </div>
      {/* Someone who cannot answer is told who can, never left with disabled choices and no reason. */}
      {!canAnswer ? <p className={cn(textRoleVariants({ role: "meta" }), "mt-2")}>{assignees.length
        ? t("decision.waitingOn", { names: assignees.map(({ display_name }) => display_name).join(", ") })
        : t("decision.cannotAnswer")}</p>
        : assignees.length ? <p className={cn(textRoleVariants({ role: "caption" }), "mt-2")}>{t("decision.mayAnswer", { names: assignees.map(({ display_name }) => display_name).join(", ") })}</p> : null}
    </section>
  </Card></DecisionProvider>;
}

type RecordIdentity = { model: string; id: string };

/** What an offered item is, as its reader is shown it: its record, or its label; a hidden item says only that it is hidden. */
function ItemLabel({ item, records }: { item: OfferedItem; records: readonly RecordIdentity[] }): ReactElement {
  const t = useDecisionsT();
  if (!isShownItem(item)) return <span className="text-fg-muted">{t("decision.itemHidden")}</span>;
  return item.record ? <RecordReference model={item.record.model} id={item.record.id} label={item.label || item.record.label || undefined}
    tab={item.record.tab} search={item.record.search} references={records} /> : <>{item.label}</>;
}

function itemRecords(items: readonly OfferedItem[]): RecordIdentity[] {
  return items.flatMap((item) => isShownItem(item) && item.record ? [item.record] : []);
}

/** A chosen alternative's offered items as a multi-select; an item its reader may not read is shown and cannot be selected. */
function OfferedItems({ label, items, selected, disabled, onChange }: {
  label: string; items: readonly OfferedItem[]; selected: readonly string[]; disabled: boolean; onChange: (keys: string[]) => void;
}): ReactElement {
  const t = useDecisionsT();
  const domId = useId();
  const selectable = items.filter(isShownItem).map(({ key }) => key);
  const records = itemRecords(items);
  const all = selectable.length > 0 && selectable.every((key) => selected.includes(key));
  // Keys are kept in authored order, whatever order they were ticked in.
  const toggle = (key: string, on: boolean) => onChange(selectable.filter((candidate) => candidate === key ? on : selected.includes(candidate)));
  return <div role="group" aria-label={t("decision.items", { label })} className="mt-2 grid gap-1 rounded-6 border border-border-subtle p-2">
    {selectable.length > 1 ? <div className="flex min-w-0 items-center gap-2 border-b border-border-subtle pb-1">
      <Checkbox id={`${domId}-all`} aria-label={t("decision.selectAll")} checked={all} indeterminate={!all && selected.length > 0}
        disabled={disabled} onCheckedChange={(on) => onChange(on ? selectable : [])} />
      <label htmlFor={`${domId}-all`} className="font-medium">{t("decision.selectAll")}</label>
    </div> : null}
    {items.map((item, index) => {
      const id = `${domId}-${index}`;
      const shown = isShownItem(item);
      return <div key={item.key} className="flex min-w-0 items-start gap-2">
        <Checkbox id={id} aria-labelledby={`${id}-label`} checked={shown && selected.includes(item.key)} disabled={disabled}
          {...(shown ? {} : { disabledReason: t("decision.itemHiddenReason") })} onCheckedChange={(on) => toggle(item.key, on)} />
        <label id={`${id}-label`} htmlFor={id} className="min-w-0 [overflow-wrap:anywhere]"><ItemLabel item={item} records={records} /></label>
      </div>;
    })}
  </div>;
}

/** An answered alternative's offered items on the decision's page, the selected ones marked. */
function DecidedItems({ items, selected }: { items: readonly OfferedItem[]; selected: readonly string[] }): ReactElement {
  const t = useDecisionsT();
  const records = itemRecords(items);
  return <ul aria-label={t("decision.itemsDecided")} className="grid gap-1">{items.map((item) => {
    const isSelected = selected.includes(item.key);
    return <li key={item.key} className={cn("flex min-w-0 items-start gap-1.5", !isSelected && "text-fg-muted")}>
      <StatusIcon tone={isSelected ? "success" : "muted"} icon={isSelected ? "circle-check" : "minus"} size="sm" className="mt-0.5"
        label={t(isSelected ? "decision.itemSelected" : "decision.itemNotSelected")} />
      <span className="min-w-0 [overflow-wrap:anywhere]"><ItemLabel item={item} records={records} /></span>
    </li>;
  })}</ul>;
}
