import { useOperatorConnection, useOperatorQuery } from "@angee/operator/runtime";
import { useAuthoredQuery, type DocumentData } from "@angee/refine";
import { useEffect, useState } from "react";

import { JobsStatusQuery } from "./documents";
import { WorkerServices } from "./documents.daemon";

export type Sample = NonNullable<DocumentData<typeof JobsStatusQuery>["jobsStatus"]>;
type Daemon = DocumentData<typeof WorkerServices>;

function joinWorker(worker: Sample["workers"][number], daemon?: Daemon, restartJob?: string | null) {
  const name = worker.role && `celery-${worker.role}`;
  const service = daemon?.services.find(row => row.name === name);
  const run = daemon?.latestJobRun;
  const stopping = [service?.status, service?.outcome].some(state =>
    state && ["terminating", "stopping"].includes(state.toLowerCase()));
  const restarting = name && restartJob && run?.rootJob === restartJob &&
    run.status === "RUNNING" && run.currentStep === name;
  const draining = worker.classification === "missing" && (stopping || restarting);
  return { ...worker, service, state: draining ? "draining" : worker.classification };
}

const polling = { refetchOnMount: "always", refetchInterval: 30_000, errorNotification: false } as const;

/** TanStack skips background polling. Expire the verdict even between polls or on a failed refresh. */
export function useWorkers() {
  const jobs = useAuthoredQuery(JobsStatusQuery, { refresh: true }, polling);
  const connection = useOperatorConnection();
  const daemon = useOperatorQuery(WorkerServices, undefined, polling);
  const sample = jobs.isFetchedAfterMount && !jobs.isError ? jobs.data?.jobsStatus : null;
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (sample?.age_seconds == null) return;
    const timer = setInterval(() => setNow(Date.now()), 1_000);
    return () => clearInterval(timer);
  }, [sample?.age_seconds]);
  const elapsed = Math.max(0, now - jobs.dataUpdatedAt) / 1_000;
  const stale = sample?.freshness === "stale" || (sample?.freshness === "fresh" && elapsed >= sample.fresh_for);
  const services = connection && !daemon.isError && daemon.isFetchedAfterMount ? daemon.data : undefined;
  return {
    sample,
    loading: !jobs.isFetchedAfterMount && jobs.isFetching,
    refreshing: jobs.isFetching,
    age: sample?.age_seconds == null ? null : Math.floor(sample.age_seconds + elapsed),
    verdict: !sample ? "unknown" : stale ? "stale" : sample.coverage,
    workers: sample?.workers.map(worker => joinWorker(worker, services, connection?.restartJob)) ?? [],
    refresh() {
      void jobs.refetch();
      if (connection) void daemon.refetch();
    },
  };
}
