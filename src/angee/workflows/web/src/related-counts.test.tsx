// @vitest-environment happy-dom

import { cleanup, render, renderHook } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import { AppRuntimeProvider, CHATTER_CONTAINERS, RelatedCountProbe, containersFromChildren, useStatusTone, type ChatterViewContext } from "@angee/ui";

const query = vi.hoisted(() => vi.fn());
vi.mock("@angee/refine", async (original) => ({
  ...(await original<typeof import("@angee/refine")>()), useAuthoredQuery: query,
}));

import { DecisionStepsDocument, RecordRelatedRunsDocument, RunRelatedDocument } from "./documents.console";
import { currentAndEarlierRuns, decisionRunGroup, recordRunsGroup, runDecisionsGroup, runRecordsGroup } from "./related";
import { WORKFLOW_STATUS_TONES, runOutcomeTone } from "./status-tones";

afterEach(() => { cleanup(); query.mockReset(); });

const context = (model: string): ChatterViewContext => ({
  pathname: "/records/rec_1", params: { id: "rec_1" },
  route: { name: "record", path: "/records/$id", viewType: "record", modelLabel: model },
  view: { kind: "record", type: "record", sqid: "rec_1" },
});

const groupCount = (group: string, count: number) => ({ data: { related_counts: [{ group, count }] } });

test("a run's Decisions badge counts its declared related count without the run's related read", () => {
  query.mockReturnValue(groupCount("workflows.decisions", 2));
  const onCount = vi.fn();
  render(<AppRuntimeProvider runtime={{ containers: containersFromChildren(CHATTER_CONTAINERS, {
    "workflows.WorkflowRun#groups": { "workflows.decisions": runDecisionsGroup },
  }) }}><RelatedCountProbe id="related" context={context("workflows.WorkflowRun")} onCount={onCount} /></AppRuntimeProvider>);
  expect(query).toHaveBeenCalledWith(expect.anything(), { model: "workflows.WorkflowRun", id: "rec_1", groups: ["workflows.decisions"] }, expect.anything());
  expect(query).not.toHaveBeenCalledWith(RunRelatedDocument, expect.anything(), expect.anything());
  expect(onCount).toHaveBeenLastCalledWith("related", 2);
});

test("a decision's Run badge counts its declared related count without the decision's steps", () => {
  query.mockReturnValue(groupCount("workflows.run", 1));
  render(<AppRuntimeProvider runtime={{ containers: containersFromChildren(CHATTER_CONTAINERS, {
    "decisions.Decision#groups": { "workflows.run": decisionRunGroup },
  }) }}><RelatedCountProbe id="related" context={context("decisions.Decision")} onCount={vi.fn()} /></AppRuntimeProvider>);
  expect(query).toHaveBeenCalledWith(expect.anything(), { model: "decisions.Decision", id: "rec_1", groups: ["workflows.run"] }, expect.anything());
  expect(query).not.toHaveBeenCalledWith(DecisionStepsDocument, expect.anything(), expect.anything());
});

test("a record's Runs badge counts its declared related count without the timeline read", () => {
  query.mockReturnValue(groupCount("workflows.runs", 3));
  const onCount = vi.fn();
  render(<AppRuntimeProvider runtime={{ containers: containersFromChildren(CHATTER_CONTAINERS, {
    "related#groups": { "workflows.runs": recordRunsGroup },
  }) }}><RelatedCountProbe id="related" context={context("example.Record")} onCount={onCount} /></AppRuntimeProvider>);
  expect(query).toHaveBeenCalledWith(expect.anything(), { model: "example.Record", id: "rec_1", groups: ["workflows.runs"] }, expect.anything());
  expect(query).not.toHaveBeenCalledWith(RecordRelatedRunsDocument, expect.anything(), expect.anything());
  expect(onCount).toHaveBeenLastCalledWith("related", 3);
});

test("a run's derived distinct Records count waits for the Links pane", () => {
  render(<AppRuntimeProvider runtime={{ containers: containersFromChildren(CHATTER_CONTAINERS, {
    "workflows.WorkflowRun#groups": { "workflows.records": runRecordsGroup },
  }) }}><RelatedCountProbe id="related" context={context("workflows.WorkflowRun")} onCount={vi.fn()} /></AppRuntimeProvider>);
  expect(query).not.toHaveBeenCalledWith(RunRelatedDocument, expect.anything(), expect.anything());
});

/** A run as the record's Runs group reads it, newest first in a list. */
const listedRun = (id: string, workflow: string | null, finished = true) => ({
  id, display_name: `${workflow ?? "Run"} · ${id}`, finished_at: finished ? "2026-01-01T00:00:00Z" : null,
  workflow_name: workflow,
});

test("a record's Runs keep the newest run of each workflow and any still going in sight, and fold the replaced ones", () => {
  const { current, earlier } = currentAndEarlierRuns([
    listedRun("5", "Review"), listedRun("4", "Filing", false), listedRun("3", "Review"),
    listedRun("2", "Review", false), listedRun("1", "Filing"),
  ]);
  expect(current.map((run) => run.id)).toEqual(["5", "4", "2"]);
  expect(earlier.map((run) => run.id)).toEqual(["3", "1"]);
});

test("a run without a workflow is listed by its own name, so two of them never fold into each other", () => {
  const { current, earlier } = currentAndEarlierRuns([listedRun("2", null), listedRun("1", null)]);
  expect(current.map((run) => run.id)).toEqual(["2", "1"]);
  expect(earlier).toEqual([]);
});

test("a succeeded run's badge takes its tone from how its workflow says a reader takes the result", () => {
  const { result } = renderHook(() => useStatusTone(), {
    wrapper: ({ children }) => <AppRuntimeProvider runtime={{ statusTones: WORKFLOW_STATUS_TONES }}>{children}</AppRuntimeProvider>,
  });
  expect(runOutcomeTone({ status: "SUCCEEDED", outcome_reads_as: "neutral" }, "SUCCEEDED", result.current)).toEqual({ SUCCEEDED: "neutral" });
  expect(runOutcomeTone({ status: "succeeded", outcome_reads_as: "attention" }, "plan_complete", result.current)).toEqual({ plan_complete: "warning" });
  expect(runOutcomeTone({ status: "SUCCEEDED", outcome_reads_as: "success" }, "SUCCEEDED", result.current)).toBeUndefined();
  expect(runOutcomeTone({ status: "FAILED", outcome_reads_as: "neutral" }, "FAILED", result.current)).toBeUndefined();
});
