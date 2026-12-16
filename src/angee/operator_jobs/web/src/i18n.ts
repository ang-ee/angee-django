import { createNamespaceT, optionalTranslation, type UiMessageVars, type UiTranslate } from "@angee/ui/i18n";

import type { Sample, useWorkers } from "./workers";

type Workers = ReturnType<typeof useWorkers>;
type ObservationLabel =
  | `status.${Workers["verdict"]}`
  | `worker.${Workers["workers"][number]["state"]}`
  | `beat.state.${Sample["beat"][number]["state"]}`
  | `inflight.${Sample["inflight"][number]["key"]}`;

export function observationLabel(t: UiTranslate, key: ObservationLabel, vars?: UiMessageVars) {
  return optionalTranslation(t, key, vars) ?? t("status.unknown");
}

export const enOperatorJobs = {
  title: "Workers",
  refresh: "Refresh",
  logs: "Logs",
  restart: "Restart",
  loading: "Loading workers…",
  unavailable: "Worker status is unavailable.",
  collecting: "Collecting…",
  collectingFor: "Collecting for {seconds} s",
  coverage: "Coverage",
  "status.certified": "Certified",
  "status.failed": "Failed",
  "status.unknown": "Unknown",
  "status.stale": "Stale",
  age: "Sampled {seconds} s ago",
  "worker.ok": "Answering",
  "worker.missing": "Not answering",
  "worker.missingStale": "Not answering (stale)",
  "worker.draining": "Draining or stopping",
  "worker.extra": "Unexpected worker",
  "worker.duplicate": "Duplicate reply",
  "worker.older_worker": "Older worker",
  "worker.worker_error": "Worker error",
  "worker.malformed": "Malformed reply",
  service: "Service",
  serviceState_one: "{state} · {count} restart",
  serviceState_other: "{state} · {count} restarts",
  pool: "Pool",
  poolSize: "{pool} × {size}",
  separator: " · ",
  listSeparator: ", ",
  empty: "—",
  node: "Node",
  tasks: "Tasks",
  counts: "{active} active · {reserved} reserved · {scheduled} scheduled",
  queues: "Queues",
  ready: "{count} ready",
  consumers: "Consumers",
  routed: "Routed kinds",
  kinds: "Kinds",
  unacked: "Unacknowledged",
  inflight: "In flight",
  failures: "Recent failures · 1 hour",
  oldest: "oldest {seconds} s",
  deadline: "{seconds} s to deadline",
  overdueBy: "overdue by {seconds} s",
  beat: "Beat · heuristic",
  "beat.overdue": "Overdue",
  "beat.state.missing": "Missing",
  "beat.state.disabled": "Disabled",
  "beat.state.never_run": "Never run",
  "beat.state.last_recorded_scheduling_attempt": "Last recorded scheduling attempt {seconds} s ago",
  "inflight.turns_pending": "Pending turns",
  "inflight.turns_pending_dispatched": "Dispatched pending turns",
  "inflight.turns_claimed": "Claimed turns",
  "inflight.turns_awaiting_approval": "Turns awaiting approval",
  "inflight.turns_expired_unswept": "Expired turns awaiting recovery",
  "inflight.turns_failed_recent_shutdown": "Turns interrupted by shutdown",
  "inflight.turns_failed_recent_lost": "Lost turns",
  "inflight.turns_failed_recent_other": "Other turn failures",
  "inflight.steps_ready": "Ready steps",
  "inflight.steps_ready_dispatched": "Dispatched ready steps",
  "inflight.steps_running": "Running steps",
  "inflight.steps_past_deadline": "Steps past deadline",
  "inflight.attempts_failed_recent": "Failed or timed-out attempts",
  "inflight.attempts_repeat_interrupted": "Steps interrupted at least 3 times in 24 hours",
  "inflight.bridges_limit": "Bridge scan limit",
  "inflight.bridges_queued": "Queued bridges",
  "inflight.bridges_syncing": "Syncing bridges",
  "inflight.bridges_stale": "Bridges eligible for stale recovery",
  "inflight.bridges_failed_recent": "Failed bridges",
  "inflight.unknown": "Unknown observation",
} satisfies Record<ObservationLabel, string> & Record<string, string>;

export const useOperatorJobsT = createNamespaceT("operatorJobs", enOperatorJobs);
