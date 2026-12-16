import {
  Button, DetailSection, EmptyState, NavLink, RecordHeader, StatusBadge, useDrawerState, useRouteHref,
} from "@angee/ui";

import { useOperatorJobsT } from "./i18n";
import { useWorkers, type Sample } from "./workers";

const lists: Record<string, string> = {
  turns: "agents.sessions", steps: "workflows.runs", attempts: "workflows.runs", bridges: "integrate.integrations",
};

function Inflight({ rows, failures = false }: { rows: Sample["inflight"]; failures?: boolean }) {
  const t = useOperatorJobsT();
  const href = useRouteHref();
  // The page has no drain cutoff. Before-switch counts would duplicate current reservations.
  const items = rows.filter(({ key }) =>
    !key.endsWith("_before_switch") && (key.split(".")[1] === "failed_recent") === failures);
  if (!items.length) return null;
  return (
    <DetailSection title={t(failures ? "failures" : "inflight")} rows={items.map(row => {
      const route = lists[row.key.split(".")[0] ?? ""];
      const link = route && href.maybe(route);
      const label = link ? <NavLink href={link} variant="inline">{t(row.key)}</NavLink> : t(row.key);
      const detail = row.age_seconds != null ? t("oldest", { seconds: Math.floor(row.age_seconds) })
        : row.seconds_to_deadline != null ? t("deadline", { seconds: Math.floor(row.seconds_to_deadline) }) : null;
      return [label, [row.count ?? t("unknown"), detail].filter(value => value != null).join(" · ")] as const;
    })} />
  );
}

export function WorkersPage() {
  const t = useOperatorJobsT();
  const href = useRouteHref();
  const drawer = useDrawerState();
  const { sample, loading, refreshing, age, verdict, workers, refresh } = useWorkers();
  return (
    <div className="flex min-h-0 flex-1 flex-col bg-canvas">
      <RecordHeader density="compact" title={t("title")} actions={<>
        <Button size="sm" variant="secondary" onClick={() => drawer.open("bottom", "operator.logs")}>{t("logs")}</Button>
        <Button size="sm" disabled={refreshing} onClick={refresh}>{t("refresh")}</Button>
      </>} />
      {!sample ? <EmptyState fill title={t(loading ? "loading" : "unavailable")} /> : (
        <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-auto p-3">
          <DetailSection title={t("coverage")}>
            <div className="flex flex-wrap items-center gap-3">
              <StatusBadge value={verdict}>{t(verdict)}</StatusBadge>
              {age != null && <span>{t("age", { seconds: age })}</span>}
              {sample.collecting && <span role="status">{t("collecting")}</span>}
            </div>
            {sample.findings.length > 0 && <ul className="mt-2 list-inside list-disc">
              {sample.findings.map((finding, i) => <li key={i}>{finding}</li>)}
            </ul>}
          </DetailSection>
          <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
            {workers.map((worker, i) => (
              <DetailSection key={i} title={<div className="flex flex-wrap items-center justify-between gap-2">
                {worker.role ?? worker.node ?? t("unknown")}
                <StatusBadge value={worker.state}>{t(worker.state)}</StatusBadge>
              </div>} rows={[
                [t("node"), worker.node],
                [t("pool"), worker.pool && `${worker.pool} × ${worker.concurrency}`],
                [t("queues"), worker.queues.join(", ")],
                [t("tasks"), worker.active != null ? t("counts", {
                  active: worker.active, reserved: worker.reserved ?? t("unknown"), scheduled: worker.scheduled ?? t("unknown"),
                }) : null],
                [t("service"), worker.service && <>
                  {t("serviceState", {
                    state: worker.service.status || worker.service.outcome || t("unknown"),
                    count: worker.service.restarts,
                  })}
                  {" · "}<NavLink href={href("operator.services.detail", { name: worker.service.name })} variant="inline">
                    {t("restart")}
                  </NavLink>
                </>],
              ]} />
            ))}
          </div>
          <div className="grid gap-3 lg:grid-cols-2">
            <DetailSection title={t("queues")} rows={[
              ...sample.queues.map(q => [q.name, <div className="space-y-1">
                <strong>{q.ready == null ? t("unknown") : t("ready", { count: q.ready })}</strong>
                <div>{t("consumers")} · {q.consumers.join(", ") || "—"}</div>
                {!!q.kinds.length && <div>{t("kinds")} · {q.kinds.join(", ")}</div>}
                {!!q.routed_by.length && <div>{t("routed")} · {q.routed_by.join(", ")}</div>}
              </div>] as const),
              [t("unacked"), sample.unacked ?? t("unknown")],
            ]} />
            <Inflight rows={sample.inflight} />
            <Inflight rows={sample.inflight} failures />
            <DetailSection title={t("beat")} rows={sample.beat.map(row => [
              row.name, <>{t(`beat.${row.state}`, { seconds: Math.floor(row.age_seconds ?? 0) })}
                {row.stale && <StatusBadge value="stale">{t("stale")}</StatusBadge>}</>,
            ])} />
          </div>
        </div>
      )}
    </div>
  );
}
