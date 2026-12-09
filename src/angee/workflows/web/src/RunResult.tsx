import { useAuthoredQuery } from "@angee/refine";
import { MetaGrid, MetaSection, RecordReference, optionToken, useWatch } from "@angee/ui";
import { useMemo, type ReactElement } from "react";

import { RUN_MODEL, RUN_MODELS, RunRelatedDocument } from "./documents.console";
import { useWorkflowsT } from "./i18n";
import { useRecordTimelineQuery } from "./RecordTimeline";
import { runRecords } from "./related";
import { useStepRunResult, ValueRows } from "./RunGraph";

/**
 * What the open run delivered, first in its sheet: the records it created or changed, and the answer of its
 * last settled step; a failed run says it has no result and names the step it failed at.
 */
export function RunResult(): ReactElement | null {
  const id = useWatch({ name: "id" }) as unknown;
  return typeof id === "string" && id ? <RunResultSection runId={id} /> : null;
}

function RunResultSection({ runId }: { runId: string }): ReactElement | null {
  const t = useWorkflowsT();
  const related = useAuthoredQuery(RunRelatedDocument, useMemo(() => ({ run: runId }), [runId]), {
    models: [...RUN_MODELS, "decisions.Decision"], records: [{ model: RUN_MODEL, id: runId }],
  });
  const produced = runRecords(related.data).filter((record) => record.role === "created" || record.role === "changed");
  // The Progress tab's own read of this run: its steps, in the order they settled.
  const record = useMemo(() => ({ model: RUN_MODEL, id: runId }), [runId]);
  const timeline = useRecordTimelineQuery(record, true, 20, runId);
  const run = timeline.data?.record_timeline?.records.flatMap((entry) => entry.runs).find((entry) => entry.id === runId);
  const steps = run?.graph_step_runs ?? [];
  const failedAt = steps.find((step) => optionToken(step.status) === "failed");
  const last = [...steps].filter((step) => optionToken(step.status) === "succeeded")
    .sort((a, b) => String(b.updated_at).localeCompare(String(a.updated_at)))[0];
  const answer = useStepRunResult(failedAt ? undefined : last?.id);
  if (!run) return null;
  return <MetaSection title={t("run.result")}>
    {failedAt ? <p className="text-13 text-fg-muted">{t("run.noResult", { step: failedAt.label })}</p> : null}
    {produced.length ? <MetaGrid rows={produced.map((entry) => ({ id: `${entry.model}:${entry.id}`,
      label: t(`related.role.${entry.role}`), value: <RecordReference model={entry.model} id={entry.id} /> }))} /> : null}
    {answer?.output != null ? <ValueRows value={answer.output} /> : null}
  </MetaSection>;
}
