// @vitest-environment happy-dom

import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { print } from "graphql";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { WorkerServices } from "./documents.daemon";
import { WorkersPage } from "./WorkersPage";

const read = vi.fn();
const daemon = vi.fn();
const open = vi.fn();
vi.mock("@angee/refine", async (original) => ({
  ...await original<typeof import("@angee/refine")>(),
  useAuthoredQuery: (_doc: unknown, variables: unknown, options: object) =>
    useQuery({ queryKey: ["jobs"], queryFn: () => read(variables), ...options }),
}));
vi.mock("@angee/operator/runtime", () => ({
  useOperatorConnection: () => ({ restartJob: "deps" }),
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
  daemon.mockResolvedValue({ services: [], latestJobRun: null });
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
  return render(<QueryClientProvider client={client}><WorkersPage /></QueryClientProvider>);
}

test("the daemon read selects only the worker join fields", () => {
  expect(print(WorkerServices)).toMatchInlineSnapshot(`
    "query WorkerServices {
      services {
        name
        status
        outcome
        restarts
      }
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
  daemon.mockResolvedValue({
    services: [{ name: "celery-worker", status: state, outcome: "running", restarts: 1 }],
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
      { key: "turns.failed_recent.lost", count: 5 }, { key: "turns.pending", count: 3, age_seconds: 88 },
      { key: "steps.ready_dispatched", count: 1 }, { key: "steps.ready_dispatched_before_switch", count: 1 },
    ],
    queues: [{ name: "control", consumers: ["c@host"], ready: 4, kinds: ["control"], routed_by: [] }],
    beat: [{ name: "tick", state: "last recorded scheduling attempt", age_seconds: 60, stale: false }],
  });
  expect(await screen.findByText("control")).toBeTruthy();
  expect(screen.getByText(/heuristic/i)).toBeTruthy();
  expect(screen.getByText(/88/)).toBeTruthy();
  expect(screen.getByText(/Recent failures/)).toBeTruthy();
  expect(screen.queryByText(/before_switch/)).toBeNull();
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
