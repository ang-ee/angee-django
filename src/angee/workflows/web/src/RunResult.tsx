import { useAuthoredQuery } from "@angee/refine";
import { MetaGrid, MetaSection, RecordReference, optionToken } from "@angee/ui";
import { useMemo, type ReactElement } from "react";

import { RUN_MODEL, RUN_MODELS, RunRelatedDocument } from "./documents.console";
import { useWorkflowsT } from "./i18n";
import { useRecordTimelineQuery } from "./RecordTimeline";
import { runRecords } from "./related";
import { ValueRows } from "./RunGraph";
import { deliveredOutput } from "./run-graph";

/**
 * What the open run delivered, first in its sheet: its outcome, the records it created or changed, and its
 * own output (`run.output`, the workflow's declared results, as the server settled them); a failed run says
 * it has no result and names the step it failed at.
 */
export function RunResult({ runId }: { runId: string }): ReactElement | null {
  const t = useWorkflowsT();
  const related = useAuthoredQuery(RunRelatedDocument, useMemo(() => ({ run: runId }), [runId]), {
    models: [...RUN_MODELS, "decisions.Decision"], records: [{ model: RUN_MODEL, id: runId }],
  });
  const produced = runRecords(related.data).filter((record) => record.role === "created" || record.role === "changed");
  // The Progress tab's own read of this run.
  const record = useMemo(() => ({ model: RUN_MODEL, id: runId }), [runId]);
  const timeline = useRecordTimelineQuery(record, true, 20, runId);
  const run = timeline.data?.record_timeline?.records.flatMap((entry) => entry.runs).find((entry) => entry.id === runId);
  const failedAt = run?.graph_step_runs?.find((step) => optionToken(step.status) === "failed");
  // A run still under way has delivered nothing yet; its steps' outputs read on the Progress tab.
  const finished = Boolean(run?.finished_at || run?.stopped_at);
  if (!run || (!finished && !produced.length && !failedAt)) return null;
  const output = finished && !failedAt ? deliveredOutput(produced.length, run.output) : null;
  // The sheet's own sections sit 1.5rem apart; this section keeps that gap to the first of them.
  return <div className="pb-6"><MetaSection title={t("run.result")}>
    {finished && run.outcome_label ? <p className="text-13 text-fg">{run.outcome_label}</p> : null}
    {failedAt ? <p className="text-13 text-fg-muted">{t("run.noResult", { step: failedAt.label ?? "" })}</p> : null}
    {produced.length ? <MetaGrid rows={produced.map((entry) => ({ id: `${entry.model}:${entry.id}`,
      label: t(`related.role.${entry.role}`), value: <RecordReference model={entry.model} id={entry.id} /> }))} /> : null}
    {output != null && !(typeof output === "object" && Object.keys(output).length === 0)
      ? <ValueRows value={output} /> : null}
  </MetaSection></div>;
}
