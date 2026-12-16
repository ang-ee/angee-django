import {
  Button, DetailSection, EmptyState, NavLink, RecordHeader, StatusBadge, useDrawerState, useRouteHref,
} from "@angee/ui";

import { observationLabel, useOperatorJobsT } from "./i18n";
import { useWorkers, type Sample } from "./workers";

const lists: Record<string, string> = {
  turns: "agents.sessions", steps: "workflows.runs", attempts: "workflows.runs", bridges: "integrate.integrations",
};

function Inflight({ rows, failures = false }: { rows: Sample["inflight"]; failures?: boolean }) {
  const t = useOperatorJobsT();
  const href = useRouteHref();
  const items = rows.filter(({ key }) => key.includes("_failed_recent") === failures);
  if (!items.length) return null;
  return (
    <DetailSection title={t(failures ? "failures" : "inflight")} rows={items.map(row => {
      const route = lists[row.key.split("_")[0] ?? ""];
      const link = route && href.maybe(route);
      const text = observationLabel(t, `inflight.${row.key}`);
      const label = link ? <NavLink href={link} variant="inline">{text}</NavLink> : text;
      const remaining = row.seconds_to_deadline;
      const detail = row.age_seconds != null ? t("oldest", { seconds: Math.floor(row.age_seconds) })
        : remaining == null ? null
        : t(remaining < 0 ? "overdueBy" : "deadline", { seconds: Math.floor(Math.abs(remaining)) });
      return [label, [row.count ?? t("status.unknown"), detail].filter(value => value != null).join(t("separator"))] as const;
    })} />
  );
}

export function WorkersPage() {
  const t = useOperatorJobsT();
  const href = useRouteHref();
  const drawer = useDrawerState();
  const unknown = t("status.unknown");
  const { sample, loading, refreshing, age, collectorAge, verdict, workers, refresh } = useWorkers();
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
              <StatusBadge value={verdict}>{observationLabel(t, `status.${verdict}`)}</StatusBadge>
              {age != null && <span>{t("age", { seconds: age })}</span>}
              {sample.collecting && <span role="status">
                {collectorAge == null ? t("collecting") : t("collectingFor", { seconds: collectorAge })}
              </span>}
            </div>
            {sample.findings.length > 0 && <ul className="mt-2 list-inside list-disc">
              {sample.findings.map((finding, i) => <li key={i}>{finding}</li>)}
            </ul>}
          </DetailSection>
          <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
            {workers.map((worker, i) => (
              <DetailSection key={i} title={<div className="flex flex-wrap items-center justify-between gap-2">
                {worker.role ?? worker.node ?? unknown}
                <StatusBadge value={worker.state}>{observationLabel(t, `worker.${worker.state}`)}</StatusBadge>
              </div>} rows={[
                [t("node"), worker.node],
                [t("pool"), worker.pool && worker.concurrency != null
                  ? t("poolSize", { pool: worker.pool, size: worker.concurrency }) : worker.pool],
                [t("queues"), worker.queues.join(t("listSeparator"))],
                [t("tasks"), worker.active != null ? t("counts", {
                  active: worker.active, reserved: worker.reserved ?? unknown, scheduled: worker.scheduled ?? unknown,
                }) : null],
                [t("service"), worker.service && <>
                  {t("serviceState", {
                    state: worker.service.status || worker.service.outcome || unknown,
                    count: worker.service.restarts,
                  })}
                  {t("separator")}
                  <NavLink href={href("operator.services.detail", { name: worker.service.name })} variant="inline">
                    {t("restart")}
                  </NavLink>
                </>],
              ]} />
            ))}
          </div>
          <div className="grid gap-3 lg:grid-cols-2">
            <DetailSection title={t("queues")} rows={[
              ...sample.queues.map(q => [q.name, <div className="space-y-1">
                <strong>{q.ready == null ? unknown : t("ready", { count: q.ready })}</strong>
                <div>{t("consumers")}{t("separator")}{q.consumers.join(t("listSeparator")) || t("empty")}</div>
                {!!q.kinds.length && <div>{t("kinds")}{t("separator")}{q.kinds.join(t("listSeparator"))}</div>}
                {!!q.routed_by.length && <div>{t("routed")}{t("separator")}{q.routed_by.join(t("listSeparator"))}</div>}
              </div>] as const),
              [t("unacked"), sample.unacked ?? unknown],
            ]} />
            <Inflight rows={sample.inflight} />
            <Inflight rows={sample.inflight} failures />
            <DetailSection title={t("beat")} rows={sample.beat.map(row => [
              row.name, <>{observationLabel(t, `beat.state.${row.state}`, { seconds: Math.floor(row.age_seconds ?? 0) })}
                {row.stale && <>{t("separator")}<StatusBadge value="stale">{t("beat.overdue")}</StatusBadge></>}</>,
            ])} />
          </div>
        </div>
      )}
    </div>
  );
}
