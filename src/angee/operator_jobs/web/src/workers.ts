import { useOperatorConnection, useOperatorQuery, useOperatorSubscription } from "@angee/operator/runtime";
import { useAuthoredQuery, type DocumentData } from "@angee/refine";
import { useEffect, useState } from "react";

import { JobsStatusQuery } from "./documents";
import { WorkerLatestJobRun, WorkerServices } from "./documents.daemon";

export type Sample = NonNullable<DocumentData<typeof JobsStatusQuery>["jobsStatus"]>;

function joinWorker(
  worker: Sample["workers"][number],
  freshness: Sample["freshness"],
  services?: DocumentData<typeof WorkerServices>["services"],
  run?: DocumentData<typeof WorkerLatestJobRun>["latestJobRun"],
  restartJob?: string | null,
) {
  const name = worker.role && `celery-${worker.role}`;
  const service = services?.find(row => row.name === name);
  if (worker.classification !== "missing" || freshness !== "fresh") {
    const stale = worker.classification === "missing" && freshness === "stale";
    return { ...worker, service, state: stale ? "missingStale" : worker.classification } as const;
  }
  const stopping = [service?.status, service?.outcome].some(state =>
    state && ["terminating", "stopping"].includes(state.toLowerCase()));
  const restarting = name && restartJob && run?.rootJob === restartJob &&
    run.status === "RUNNING" && run.currentStep === name;
  return { ...worker, service, state: stopping || restarting ? "draining" : worker.classification } as const;
}

const polling = { refetchOnMount: "always", refetchInterval: 30_000, errorNotification: false } as const;

/** TanStack skips background polling. Expire the verdict even between polls or on a failed refresh. */
export function useWorkers() {
  const jobs = useAuthoredQuery(JobsStatusQuery, { refresh: true }, polling);
  const connection = useOperatorConnection();
  const live = useOperatorSubscription(WorkerServices);
  const operation = useOperatorQuery(WorkerLatestJobRun, undefined, polling);
  const sample = jobs.isFetchedAfterMount && !jobs.isError ? jobs.data?.jobsStatus : null;
  const [now, setNow] = useState(Date.now);
  const aging = sample?.age_seconds != null || sample?.collector_age_seconds != null;
  useEffect(() => {
    if (!aging) return;
    const timer = setInterval(() => setNow(Date.now()), 1_000);
    return () => clearInterval(timer);
  }, [aging]);
  const elapsed = Math.max(0, now - jobs.dataUpdatedAt) / 1_000;
  const freshness = sample?.freshness === "fresh" && elapsed >= sample.fresh_for
    ? "stale" : sample?.freshness ?? "unknown";
  const services = connection && !live.error ? live.data?.services : undefined;
  const run = connection && !operation.isError && operation.isFetchedAfterMount ? operation.data?.latestJobRun : null;
  return {
    sample,
    loading: !jobs.isFetchedAfterMount && jobs.isFetching,
    refreshing: jobs.isFetching,
    age: sample?.age_seconds == null ? null : Math.floor(sample.age_seconds + elapsed),
    collectorAge: sample?.collector_age_seconds == null ? null : Math.floor(sample.collector_age_seconds + elapsed),
    verdict: freshness === "fresh" ? sample?.coverage ?? "unknown" : freshness,
    workers: sample?.workers.map(worker => joinWorker(worker, freshness, services, run, connection?.restartJob)) ?? [],
    refresh() {
      void jobs.refetch();
      if (connection) void operation.refetch();
    },
  };
}
