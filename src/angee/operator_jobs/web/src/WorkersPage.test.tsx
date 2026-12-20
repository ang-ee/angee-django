// @vitest-environment happy-dom

import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { print } from "graphql";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { WorkerLatestJobRun, WorkerServices } from "./documents.daemon";
import { WorkersPage } from "./WorkersPage";

const read = vi.fn();
const daemon = vi.fn();
const subscription = vi.fn();
const open = vi.fn();
vi.mock("@angee/refine", async (original) => ({
  ...await original<typeof import("@angee/refine")>(),
  useAuthoredQuery: (_doc: unknown, variables: unknown, options: object) =>
    useQuery({ queryKey: ["jobs"], queryFn: () => read(variables), ...options }),
}));
vi.mock("@angee/operator/runtime", () => ({
  useOperatorConnection: () => ({ restartJob: "deps" }),
  useOperatorSubscription: (doc: unknown) => subscription(doc),
  useOperatorQuery: (_doc: unknown, _variables: unknown, options: object) =>
    useQuery({ queryKey: ["daemon"], queryFn: daemon, ...options }),
}));
vi.mock("@angee/ui", async (original) => {
  const ui = await original<typeof import("@angee/ui")>();
  return {
    ...ui,
    useDrawerState: () => ({ open }),
    useRouteHref: () => ui.createRouteHref([
      { name: "operator.services.detail", path: "/operator/services/$name" },
      { name: "agents.sessions", path: "/agents/sessions" },
    ]),
  };
});

const sample = {
  freshness: "fresh", coverage: "certified", fresh_for: 15, age_seconds: 0, collecting: false,
  findings: [], workers: [], queues: [], inflight: [], beat: [], unacked: 0,
};
beforeEach(() => {
  read.mockResolvedValue({ jobsStatus: sample });
  subscription.mockReturnValue({ data: { services: [] } });
  daemon.mockResolvedValue({ latestJobRun: null });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

function mount(overrides: object = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  read.mockResolvedValue({ jobsStatus: { ...sample, ...overrides } });
  return render(<WorkersPage />, {
    wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  });
}

test("the daemon read selects only the worker join fields", () => {
  expect(print(WorkerServices)).toMatchInlineSnapshot(`
    "subscription WorkerServices {
      services {
        name
        status
        outcome
        restarts
      }
    }"
  `);
  expect(print(WorkerLatestJobRun)).toMatchInlineSnapshot(`
    "query WorkerLatestJobRun {
      latestJobRun {
        id
        rootJob
        status
        currentStep
        startedAt
      }
    }"
  `);
});

test.each(["Certified", "Failed", "Unknown"])("coverage %s", async (verdict) => {
  mount({ coverage: verdict.toLowerCase(), findings: ["worker: layout mismatch"] });
  expect(await screen.findByText(verdict)).toBeTruthy();
  expect(screen.getByText("worker: layout mismatch")).toBeTruthy();
});

test("a stale sample stays uncertified during collection", async () => {
  mount({ freshness: "stale", age_seconds: 73, collecting: true });
  expect(await screen.findByText("Stale")).toBeTruthy();
  expect(screen.queryByText("Certified")).toBeNull();
  expect(screen.getByText(/73/)).toBeTruthy();
  expect(screen.getByText(/Collecting/)).toBeTruthy();
});

const missing = { role: "worker", classification: "missing", queues: [] };
const terminating = { name: "celery-worker", status: "Terminating", restarts: 1 };

test("a stale missing reply cannot corroborate a current stop", async () => {
  subscription.mockReturnValue({ data: { services: [terminating] } });
  mount({ freshness: "stale", age_seconds: 240, workers: [missing] });
  expect(await screen.findByText(/Terminating/)).toBeTruthy();
  expect(screen.getByText("Not answering (stale)")).toBeTruthy();
  expect(screen.queryByText("Draining or stopping")).toBeNull();
});

test("a service push updates a missing reply only until its freshness expires", async () => {
  vi.useFakeTimers();
  const view = mount({ workers: [missing], fresh_for: 1, age_seconds: 14 });
  await act(() => vi.advanceTimersByTimeAsync(10));
  expect(subscription).toHaveBeenCalledWith(WorkerServices);
  expect(screen.getByText("Not answering")).toBeTruthy();
  subscription.mockReturnValue({ data: { services: [terminating] } });
  view.rerender(<WorkersPage />);
  expect(screen.getByText("Draining or stopping")).toBeTruthy();
  await act(() => vi.advanceTimersByTimeAsync(1000));
  expect(screen.getByText("Not answering (stale)")).toBeTruthy();
  expect(daemon).toHaveBeenCalledTimes(1);
  view.unmount();
});

test("a local collector ages even without a sample", async () => {
  vi.useFakeTimers();
  mount({ freshness: "unknown", coverage: "unknown", age_seconds: null, collecting: true, collector_age_seconds: 38 });
  await act(() => vi.advanceTimersByTimeAsync(10));
  await act(() => vi.advanceTimersByTimeAsync(2100));
  expect(screen.getByText("Collecting for 40 s")).toBeTruthy();
});

test("overdue work and future deadlines have distinct labels", async () => {
  mount({ inflight: [
    { key: "steps_running", count: 2, seconds_to_deadline: -120 },
    { key: "turns_claimed", count: 1, seconds_to_deadline: 54 },
  ] });
  expect(await screen.findByText(/54 s to deadline/)).toBeTruthy();
  expect(screen.getByText(/overdue by 120 s/)).toBeTruthy();
  expect(screen.queryByText(/-120/)).toBeNull();
});

test("unknown concurrency leaves just the pool name", async () => {
  mount({ workers: [{ ...missing, pool: "threads", concurrency: null }] });
  expect(await screen.findByText("Not answering")).toBeTruthy();
  expect(screen.getByText("threads")).toBeTruthy();
});

test("unknown observation and status codes show neutral labels", async () => {
  mount({
    coverage: "future_verdict",
    workers: [{ ...missing, classification: "future_worker" }],
    inflight: [{ key: "future_metric", count: 42 }],
    beat: [{ name: "tick", state: "future_beat" }],
  });
  expect(await screen.findByText("42")).toBeTruthy();
  expect(screen.getAllByText("Unknown")).toHaveLength(4);
  expect(screen.queryByText(/future_/)).toBeNull();
});

test("an overdue beat does not label coverage stale", async () => {
  mount({ beat: [{ name: "tick", state: "last_recorded_scheduling_attempt", age_seconds: 300, stale: true }] });
  expect(await screen.findByText("Certified")).toBeTruthy();
  expect(screen.getByText("Overdue")).toBeTruthy();
  expect(screen.getByText(/300 s ago ·/)).toBeTruthy();
  expect(screen.queryByText("Stale")).toBeNull();
});

test.each([
  ["missing", "Terminating", "", "", "", "Draining or stopping"],
  ["missing", "stopping", "", "", "", "Draining or stopping"],
  ["missing", "Running", "RUNNING", "deps", "celery-worker", "Draining or stopping"],
  ["missing", "Stopped", "RUNNING", "deps", "celery-worker2", "Not answering"],
  ["missing", "Running", "SUCCEEDED", "deps", "celery-worker", "Not answering"],
  ["missing", "Running", "RUNNING", "backup", "celery-worker", "Not answering"],
  ["missing", "Running", "", "", "", "Not answering"],
  ["ok", "Terminating", "", "", "", "Answering"],
])("%s with %s %s %s %s", async (classification, state, status, rootJob, currentStep, label) => {
  subscription.mockReturnValue({ data: { services: [{ ...terminating, status: state, outcome: "running" }] } });
  daemon.mockResolvedValue({
    latestJobRun: status ? { status, rootJob, currentStep } : null,
  });
  mount({ workers: [{ role: "worker", classification, queues: [] }] });
  expect(await screen.findByText(label)).toBeTruthy();
  expect(screen.getByText(/1 restart\b/)).toBeTruthy();
  expect(screen.getByRole("link", { name: "Restart" }).getAttribute("href")).toBe("/operator/services/celery-worker");
  if (label !== "Draining or stopping") expect(screen.queryByText("Draining or stopping")).toBeNull();
});

test("observations link only to lists, and logs open the shared drawer", async () => {
  mount({
    inflight: [
      { key: "turns_failed_recent_lost", count: 5 }, { key: "turns_pending", count: 3, age_seconds: 88 },
      { key: "steps_ready_dispatched", count: 1 }, { key: "bridges_failed_recent", count: 2 },
    ],
    queues: [{ name: "control", consumers: ["c@host"], ready: 4, kinds: ["control"], routed_by: [] }],
    beat: [{ name: "tick", state: "never_run", stale: false }],
  });
  expect(await screen.findByText("control")).toBeTruthy();
  expect(screen.getByText(/heuristic/i)).toBeTruthy();
  expect(screen.getByText(/88/)).toBeTruthy();
  expect(screen.getByText(/Recent failures/)).toBeTruthy();
  expect(screen.getByText("Never run")).toBeTruthy();
  expect(screen.getByText("Lost turns")).toBeTruthy();
  expect(screen.getByText("Failed bridges")).toBeTruthy();
  expect(screen.getByText("Dispatched ready steps")).toBeTruthy();
  expect(screen.getAllByRole("link").some(link => link.getAttribute("href") === "/agents/sessions")).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Logs" }));
  expect(open).toHaveBeenCalledWith("bottom", "operator.logs");
});

test("refresh on open, click and visible polling, expiring certification between reads", async () => {
  vi.useFakeTimers();
  const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  mount();
  const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  await advance(10);
  expect(read).toHaveBeenCalledWith({ refresh: true });
  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  await advance(16_000);
  expect(screen.queryByText("Certified")).toBeNull();
  expect(screen.getByText("Stale")).toBeTruthy();
  expect(read).toHaveBeenCalledTimes(2);
  await advance(14_100);
  expect(read).toHaveBeenCalledTimes(3);
  expect(daemon).toHaveBeenCalledTimes(3);
  visibility.mockReturnValue("hidden");
  document.dispatchEvent(new Event("visibilitychange"));
  await advance(60_000);
  expect(read).toHaveBeenCalledTimes(3);
  expect(daemon).toHaveBeenCalledTimes(3);
});
