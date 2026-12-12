import { useEffect, useId, useMemo, useRef, useState, type ReactElement, type ReactNode } from "react";
import * as v from "valibot";
import { useAuthoredQuery, useSetAuthoredQueryData } from "@angee/refine";
import { holdsPermission, useSchemaFieldMetadata, modelMetadataForLabel } from "@angee/metadata";
import {
  Button, Card, Checkbox, ErrorBanner, FieldDescriptorControl, FieldValue, Glyph, JsonValueSchema, MetaGrid, RadioGroup, RecordReference,
  RelativeTime, StatusIcon, cn, radioGroupVariants, textRoleVariants,
  actionFormSubmitResult, formSubmitError, titleCase, useAuthoredResourceMutation, useRevealedRecordField,
} from "@angee/ui";
import { contextRecords, DecisionContext, parseDecisionContext } from "./DecisionContext";
import { DECISION_MODELS, DecideDocument, DecisionDocument, type Decision } from "./documents.console";
import { useDecisionsT } from "./i18n";
import { ProposalSchema, VerdictValuesSchema } from "./proposal";
import { DecisionProvider, DecisionOriginOutlet } from "./origin";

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
  const [choice, setChoice] = useState({ revision: decision.revision, keys: [] as string[], values: {} as v.InferOutput<typeof VerdictValuesSchema> });
  const chosen = choice.revision === decision.revision ? choice.keys : [];
  const alternatives = proposal.success ? proposal.output.alternatives : [];
  const chooseFields = alternatives.filter((alternative) => chosen.includes(alternative.key)).flatMap((alternative) =>
    Object.entries(alternative.actions).flatMap(([id, action]) => Object.entries(action.fields)
      .flatMap(([field, operation]) => operation.choose ? [{ id, field }] : [])));
  const values: v.InferOutput<typeof VerdictValuesSchema> = {};
  for (const { id, field } of chooseFields) {
    const value = choice.values[id]?.[field];
    if (value !== undefined) (values[id] ??= {})[field] = value;
  }
  const complete = chosen.length > 0 && chooseFields.every(({ id, field }) => Object.hasOwn(values[id] ?? {}, field));
  const setChosen = (keys: string[]) => setChoice((current) => ({ ...current, revision: decision.revision, keys }));
  const [error, setError] = useState<string>();
  useEffect(() => {
    setChoice((current) => current.revision === decision.revision ? current : { revision: decision.revision, keys: [], values: {} });
    setError(undefined);
  }, [decision.revision]);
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
      ...(proposal.success ? proposal.output.alternatives.flatMap((alternative) => Object.values(alternative.actions)
        .flatMap((action) => action.model ? [action.model] : [])) : []),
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
    setBusy(true); setError(undefined);
    try {
      const result = await decide({ id: decision.id, revision, chosen, values })
        .then((data) => actionFormSubmitResult(data, "decide")).catch(formSubmitError);
      if (result.status === "ok") {
        focusAfterLocalAnswer.current = true;
        setAcceptedRevision(revision);
      } else setError(result.status === "conflict" ? t("decision.conflict")
        : [...new Set([...result.issues.formErrors, ...Object.values(result.issues.fieldErrors).flat()])].join(" "));
    } finally { setBusy(false); }
  };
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
    const summary = <p ref={closedRef} tabIndex={-1} className={textRoleVariants({ role: detail ? "value" : "caption" })}>{decision.kind_label}{" · "}
      {!withdrawn && decision.answered_by ? <><span>{decision.answered_by.display_name}</span>{" · "}</> : null}<span>{withdrawn
      ? t("decision.withdrawn", { name: decision.answered_by?.display_name ?? t("decision.operator") })
      : supplied.success && verdict.success && proposal.success ? <>{t("decision.chose", { labels: "" })}{alternatives.filter((alternative) => verdict.output.includes(alternative.key)).map((alternative, index) =>
        <span key={alternative.key}>{index ? "; " : ""}{alternative.label}{Object.entries(alternative.actions).flatMap(([id, action]) => Object.entries(action.fields)
          .filter(([field, operation]) => operation.choose && Object.hasOwn(supplied.output[id] ?? {}, field))
          .map(([field]) => <span key={`${id}:${field}`}>: {fieldValue(id, field, supplied.output[id]![field]!, action.model)}</span>))}</span>)}</>
      : t("decision.chose", { labels: decision.verdict_label ?? "" })}</span>
      {decision.answered_at ? <>{" · "}<RelativeTime value={decision.answered_at} /></> : null}</p>;
    if (!detail) return summary;
    // The decision's page: the question's origin, reason, every alternative with the chosen
    // ones marked and their retained values, then the records and facts it was decided on.
    const chosenKeys = verdict.success ? verdict.output : [];
    return <DecisionProvider value={{ decision }}><section aria-label={decision.kind_label ?? undefined} data-decision={decision.id} className="grid min-w-0 gap-3">
      {summary}
      {!inStep ? <div className={textRoleVariants({ role: "caption" })}><DecisionOriginOutlet />
        {decision.requester ? <>{" · "}{t("decision.requestedBy", { name: decision.requester.display_name })}</> : null}</div> : null}
      <DecisionContext context={context} reasonOnly />
      {proposal.success ? <ul aria-label={t("decision.decided")} className="grid gap-1.5">
        {alternatives.map((alternative) => {
          const picked = chosenKeys.includes(alternative.key);
          return <li key={alternative.key} className={cn("flex items-start gap-2 rounded-6 border px-2.5 py-2", picked ? "border-brand bg-brand-tint" : "border-border-subtle text-fg-muted")}>
            <StatusIcon tone={picked ? "success" : "muted"} icon={picked ? "circle-check" : "minus"} size="sm" className="mt-0.5" />
            <span className="min-w-0 flex-1"><span className={picked ? "font-medium" : undefined}>{alternative.label}</span>
              {picked ? <span className="mt-1 grid gap-1.5">{Object.entries(alternative.actions).map(([id, actions]) =>
                <span key={id} className="grid gap-1">
                  {id !== selfId ? recordLink(id) : null}
                  <MetaGrid rows={Object.entries(actions.fields).map(([field, operation]) => ({
                    id: field,
                    label: fieldLabel(id, field, actions.model),
                    value: operation.choose
                      ? fieldValue(id, field, supplied.success ? supplied.output[id]?.[field] ?? null : null, actions.model)
                      : operation.set === undefined ? t("decision.currentValue") : fieldValue(id, field, operation.set, actions.model),
                  }))} />
                </span>)}</span> : null}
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
  const changes = (alternative: v.InferOutput<typeof ProposalSchema>["alternatives"][number]) =>
    <span className="mt-1 grid gap-1.5">{Object.entries(alternative.actions).map(([id, actions]) =>
      <span key={id} className="grid gap-1">
        {id !== selfId ? recordLink(id) : null}
        <MetaGrid rows={Object.entries(actions.fields).map(([field, operation]) => ({
          id: field,
          label: fieldLabel(id, field, actions.model),
          value: (() => {
            if (operation.choose) return chosen.includes(alternative.key) ? <FieldDescriptorControl
              key={`${decision.revision}:${id}:${field}`} resource={actions.model ?? records.find((record) => record.record_id === id)?.record_model ?? ""}
              field={{ name: field }} where={operation.choose.filter} value={values[id]?.[field]} disabled={locked || !canAnswer}
              onChange={(next) => setChoice((current) => ({ ...current, values: { ...current.values,
                [id]: { ...current.values[id], [field]: v.parse(JsonValueSchema, next) } } }))} /> : t("decision.chooseValue");
            if (operation.set === undefined) return t("decision.currentValue");
            return fieldValue(id, field, operation.set, actions.model);
          })(),
        }))} />
      </span>)}</span>;
  const editField = alternatives.flatMap((alternative) => Object.keys(alternative.actions[selfId ?? ""]?.fields ?? {}))[0];
  return <DecisionProvider value={{ decision }}><Card asChild className={cn("min-w-0 p-3 shadow-none", highlighted && "border-brand ring-2 ring-brand/30")}>
    <section ref={ref} aria-label={decision.kind_label ?? undefined} data-decision={decision.id}>
      <div className="flex min-w-0 items-start gap-2"><StatusIcon tone="warning" size="sm" icon="help" className="mt-0.5" />
        <div className="min-w-0 flex-1"><h2 className={cn(textRoleVariants({ role: "value" }), "font-semibold [overflow-wrap:anywhere]")}>{decision.kind_label}</h2>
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
