import type { Tone } from "@angee/ui";

/** The run-state words workflows adds to the composed status vocabulary: a declared node
 * without an execution row is neutral rather than waiting; a hold is attention. The native
 * step statuses (skipped, canceled, …) keep the framework's tones. */
export const WORKFLOW_STATUS_TONES = { unreached: "neutral", plan_running: "neutral", plan_complete: "success", decision: "warning", run: "warning" } satisfies Record<string, Tone>;

/** The server's step statuses (``StepRunStatus``), one list for every place a step's state is read. */
export const STEP_STATUSES: readonly string[] = ["ready", "running", "waiting", "succeeded", "failed", "canceled", "skipped"];
/** The statuses of a step still under way. */
export const LIVE_STEP_STATUSES: ReadonlySet<string> = new Set(["ready", "running", "waiting"]);

const READS_AS_TONES = { neutral: "neutral", attention: "warning" } as const satisfies Record<string, Tone>;

/**
 * The tone a succeeded run's badge takes from how its workflow says a reader takes its result
 * (`outcome_reads_as`): an override for `value`, the badge's own value, when the run succeeded and its
 * result is not a plain success; nothing otherwise. One rule for every place a run's state is shown.
 */
export function runOutcomeTone(
  run: { status?: string | null; outcome_reads_as?: string | null },
  value: string | null | undefined,
): Record<string, Tone> | undefined {
  if (!value || String(run.status ?? "").toLowerCase() !== "succeeded") return undefined;
  const reads = run.outcome_reads_as;
  const tone = reads === "neutral" || reads === "attention" ? READS_AS_TONES[reads] : undefined;
  return tone ? { [value]: tone } : undefined;
}
