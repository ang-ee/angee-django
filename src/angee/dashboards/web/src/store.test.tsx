// @vitest-environment happy-dom

import * as React from "react";
import { createRoot, type Root } from "react-dom/client";
import { failedWriteOutcome } from "@angee/refine";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { dashboardStore } from "./store";

const mocks = vi.hoisted(() => ({ mutate: vi.fn(), query: vi.fn() }));

vi.mock("@angee/refine", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@angee/refine")>()),
  useAuthoredQuery: mocks.query,
  useAuthoredMutation: () => [mocks.mutate],
}));

type Store = ReturnType<typeof dashboardStore.useDashboard>;

let root: Root;
let host: HTMLDivElement;
let store!: Store;

function Probe(): null {
  store = dashboardStore.useDashboard({ scope: "personal", id: "dsh_1" });
  return null;
}

beforeEach(async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  mocks.mutate.mockReset();
  mocks.query.mockReset().mockReturnValue({ data: undefined, error: null, isFetching: false, refetch: vi.fn() });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  await React.act(async () => root.render(<Probe />));
});
afterEach(async () => {
  await React.act(async () => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
});

const snapshot: Parameters<Store["duplicate"]>[1]["snapshot"] = { schemaVersion: 1, columns: 12, widgets: [] };

test.each([
  { status: "absent", can_edit: true },
  { status: "ready", id: "dsh_1", revision: 1, snapshot, name: "Saved", can_edit: true },
])("retains a cached $status answer through a failed refetch", async (dashboard) => {
  mocks.query.mockReturnValue({ data: { dashboard }, error: null, isFetching: false });
  await React.act(async () => root.render(<Probe />));
  const expected = store.state;
  expect(expected.status).toBe(dashboard.status);
  expect(expected.capabilities.canEdit).toBe(true);

  mocks.query.mockReturnValue({ data: { dashboard }, error: new Error("Network failure"), isFetching: false });
  await React.act(async () => root.render(<Probe />));
  expect(store.state).toEqual(expected);
});

test("shows an initial read failure when no server answer is cached", async () => {
  const error = new Error("Network failure");
  mocks.query.mockReturnValue({ data: undefined, error, isFetching: false });
  await React.act(async () => root.render(<Probe />));
  expect(store.state).toMatchObject({ status: "error", error });
});

test("retains a settled widget visibility answer through a failed refetch", async () => {
  const useVisibility = dashboardStore.useWidgetVisibility!;
  let visibility: ReturnType<typeof useVisibility> | undefined;
  function VisibilityProbe(): null {
    visibility = useVisibility([{ resource: "projects.Task", key: "queue__slug", value: "incoming" }]);
    return null;
  }
  const data = { dashboard_widget_visibility: [true] };
  mocks.query.mockReturnValue({ data, error: null });
  await React.act(async () => root.render(<VisibilityProbe />));
  expect(visibility).toEqual({ allowed: [true], loading: false, error: null });

  mocks.query.mockReturnValue({ data, error: new Error("Network failure") });
  await React.act(async () => root.render(<VisibilityProbe />));
  expect(visibility).toEqual({ allowed: [true], loading: false, error: null });
});

test.each([
  ["a keyed create's conflict without a current revision is its spent key", "create", { status: "conflict", message: "Key used.", current_revision: null }, "conflict"],
  ["a keyed duplicate's conflict without a current revision is its spent key", "duplicate", { status: "conflict", message: "Key used.", current_revision: null }, "conflict"],
  ["a conflict with a current revision is a stale one", "duplicate", { status: "conflict", message: "Changed.", current_revision: 4 }, "refused"],
  ["an unkeyed save's conflict is no spent key", "save", { status: "conflict", message: "The persisted dashboard identity is no longer current.", current_revision: null }, "refused"],
  ["an in-band error is the server's answer", "create", { status: "error", message: "Name taken." }, "refused"],
] as const)("%s: the store throws the refusal typed, as its readers classify it", async (_name, write, payload, outcome) => {
  const answer = { create_personal_dashboard: payload, duplicate_dashboard: payload, save_dashboard: payload };
  mocks.mutate.mockResolvedValueOnce(answer);
  const refusal = await (write === "create"
    ? store.createPersonal({ name: "Q4", idempotencyKey: "draft-key" })
    : write === "duplicate"
      ? store.duplicate({ scope: "personal", id: "dsh_1" }, { name: "Q4", idempotencyKey: "draft-key", snapshot })
      : store.save({ target: { scope: "personal", id: "dsh_1" }, snapshot, persistedId: "dsh_1", expectedRevision: 3 })
  ).catch((error: unknown) => error);
  expect(refusal).toBeInstanceOf(Error);
  // A spent key is told in the create's own words; every other refusal in the server's.
  const told = outcome !== "conflict" ? payload.message
    : write === "create" ? "An earlier attempt already created a personal dashboard." : "An earlier attempt already made a copy of this dashboard.";
  expect((refusal as Error).message).toContain(told);
  expect(failedWriteOutcome(refusal)).toBe(outcome);
});
