// @vitest-environment happy-dom
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeAll, expect, test, vi } from "vitest";
import { decisionFixture } from "@angee/decisions/testing";
import type { GraphQLWireRequest } from "@angee/storybook/testing";
import { TimelineStory } from "./RecordTimeline.stories";
import { timelineFixture, timelineStep } from "./timeline-testing";

beforeAll(() => {
  Element.prototype.scrollIntoView ??= vi.fn();
});

test("a completed run shows its outcome, workflow name, local time and run link", async () => {
  render(<TimelineStory state="clean" />);
  expect(await screen.findByText("Plan complete")).toBeTruthy();
  expect(screen.getByRole("heading", { name: /Record review/ })).toBeTruthy();
  expect(screen.getByRole("link", { name: "Open run" }).getAttribute("href")).toBe("/workflows/runs/wfr_review");
  expect(document.querySelector('time[datetime="2026-10-03T10:00:00Z"]')).toBeTruthy();
});

test.each([
  ["decision", "Waiting for decisions"], ["clean", "Plan complete"], ["error", "Stopped on an error"],
  ["run", "Waiting for another run"], ["stopped", "Withdrawn: stopped by River"], ["interrupted", "Stopped"],
] as const)("renders the %s timeline state", async (state, label) => {
  render(<TimelineStory state={state} />);
  expect((await screen.findAllByText(label)).length).toBeGreaterThan(0);
  if (state === "error") expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
  if (state === "run") expect(screen.getByText("Waiting for Related record check")).toBeTruthy();
});

test("answers inline with the observed revision and refreshes the stepper", async () => {
  const requests: GraphQLWireRequest[] = [];
  render(<TimelineStory onRequest={(request) => requests.push(request)} />);
  fireEvent.click(await screen.findByRole("radio", { name: /Use proposed name/ }));
  fireEvent.click(screen.getByRole("button", { name: "Answer" }));
  await screen.findByText("Plan complete");
  expect(requests.find(({ fields }) => fields.includes("decide"))?.variables).toMatchObject({
    id: "dcn_review", revision: 3, chosen: ["accept"],
  });
  expect(screen.queryByRole("radio")).toBeNull();
  expect(screen.getByText("Chose: Use proposed name")).toBeTruthy();
});

test("answered cards do not nest list items outside a list", async () => {
  const { container } = render(<TimelineStory state="clean" />);
  await screen.findByText("Chose: Use proposed name");
  expect(screen.queryByText("Use proposed name", { exact: true })).toBeNull();
  expect(screen.getByText("Review the record")).toBeTruthy();
  for (const item of container.querySelectorAll("li")) {
    expect(["UL", "OL"]).toContain(item.parentElement?.tagName);
  }
});

test("a retry with possible duplicate effects uses the shared acknowledgement form", async () => {
  const requests: GraphQLWireRequest[] = [];
  render(<TimelineStory state="error" duplicateRisk onRequest={(request) => requests.push(request)} />);
  const label = "Retry accepting a possible duplicate";
  fireEvent.click(await screen.findByRole("button", { name: label }));
  const dialog = await screen.findByRole("dialog");
  fireEvent.click(within(dialog).getByRole("button", { name: label }));
  const checkbox = within(dialog).getByRole("checkbox", { name: "I understand this retry may repeat an external effect." });
  await waitFor(() => expect(checkbox.getAttribute("aria-invalid")).toBe("true"));
  expect(requests.some(({ fields }) => fields.includes("retry_step_accepting_duplicate"))).toBe(false);
  fireEvent.click(checkbox);
  fireEvent.click(within(dialog).getByRole("button", { name: label }));
  await screen.findByText("Waiting for decisions");
  expect(requests.find(({ fields }) => fields.includes("retry_step_accepting_duplicate"))?.variables.id).toBe("wsr_review");
});

test("stop confirms through the shared action before withdrawing questions", async () => {
  const requests: GraphQLWireRequest[] = [];
  render(<TimelineStory onRequest={(request) => requests.push(request)} />);
  const card = await screen.findByRole("region", { name: "Confirm the name" });
  expect((within(card).getByRole("button", { name: "Stop and do it manually" }) as HTMLButtonElement).disabled).toBe(false);
  fireEvent.click(within(card).getByRole("button", { name: "Stop and do it manually" }));
  const dialog = await screen.findByRole("alertdialog");
  expect(requests.some(({ fields }) => fields.includes("cancel_workflow_run"))).toBe(false);
  fireEvent.click(within(dialog).getByRole("button", { name: "Stop and do it manually" }));
  await screen.findByText("Withdrawn: stopped by River");
  expect(requests.find(({ fields }) => fields.includes("cancel_workflow_run"))?.variables.id).toBe("wfr_review");
  expect(screen.queryByText("May also: Check a related record")).toBeNull();
  expect(screen.queryByRole("button", { name: "Stop and do it manually" })).toBeNull();
});

test("answering refreshes the concerned form without a socket", async () => {
  const requests: GraphQLWireRequest[] = [];
  render(<TimelineStory onRequest={(request) => requests.push(request)} />);
  fireEvent.click(await screen.findByRole("radio", { name: /Use proposed name/ }));
  fireEvent.click(screen.getByRole("button", { name: "Answer" }));
  await waitFor(() => expect((screen.getByRole("textbox", { name: "Name" }) as HTMLInputElement).value,
    JSON.stringify(requests.map(({ query }) => query.slice(0, 100)))).toBe("Reviewed notes"));
});

test("routine history folds while waiting and record references link to the main record route", async () => {
  render(<TimelineStory />);
  const fold = await screen.findByRole("button", { name: "Show 7 steps done" });
  fireEvent.click(fold);
  expect(screen.getByText("Receive record")).toBeTruthy();
  expect(screen.getByRole("link", { name: /Review notes/ }).getAttribute("href")).toBe("/notes/nte_7");
  expect(screen.queryByRole("navigation", { name: "Related records" })).toBeNull();
});

test("form marks reveal the Timeline and highlight the inline decision card", async () => {
  render(<TimelineStory />);
  await screen.findByRole("button", { name: "Question open: Name" });
  expect(screen.getByRole("button", { name: "Question open: Name" }).closest("label")).toBeNull();
  const current = screen.getByText("Review the record").closest("li")!;
  expect(current.getAttribute("aria-current")).toBe("step");
  expect(current.textContent).toContain("Current step");
  expect(screen.getByRole("region", { name: "Confirm the name" }).className).toBeTruthy();
  // The side panel is the person's: it turns to the Timeline when they press the mark, not before.
  fireEvent.click(await screen.findByRole("button", { name: "Question open: Name" }));
  await waitFor(() => expect(document.querySelector('[data-decision="dcn_review"]')?.className).toContain("ring-2"));
  expect(screen.getByTestId("timeline-aside").getAttribute("data-state")).toBe("false:timeline.rail");
});

test.each(["error", "unknown"] as const)("the %s run has its own explicit status and a neutral fallback", async (state) => {
  render(<TimelineStory state={state} />);
  if (state === "error") {
    expect(await screen.findByText("A parallel branch failed.")).toBeTruthy();
    expect(screen.queryByText("Running", { exact: true })).toBeNull();
  } else expect(await screen.findByText("Unknown status")).toBeTruthy();
});

test("selection groups open questions and held runs by record or question", async () => {
  render(<TimelineStory state="set" />);
  await screen.findByText("2 records · 1 open decision · 1 run waiting or stopped");
  expect(screen.getAllByRole("region", { name: "Confirm the name" })).toHaveLength(2);
  fireEvent.click(screen.getByRole("button", { name: "By question" }));
  expect(screen.getAllByRole("region", { name: "Confirm the name" })).toHaveLength(1);
  expect(screen.getAllByText("Confirm the name").length).toBeGreaterThan(0);
  expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
});

test("question grouping distinguishes kinds that share a label", async () => {
  const data = timelineFixture("set");
  data.records[0]!.decisions.push(decisionFixture({ id: "dcn_other", kind: "other_kind", kind_label: "Confirm the name" }));
  data.open_decision_count = 2;
  render(<TimelineStory state="set" data={data} />);
  fireEvent.click(await screen.findByRole("button", { name: "By question" }));
  expect(screen.getAllByRole("heading", { level: 3, name: /Confirm the name/ })).toHaveLength(2);
});

test("an unknown note tone renders with the information treatment", async () => {
  const data = timelineFixture();
  const step = timelineStep(data, "wsr_review");
  step.notes = [...(step.notes ?? []), { message: "A new note tone", tone: "future_tone", attempt: 1 }];
  render(<TimelineStory data={data} />);
  const note = await screen.findByText("A new note tone");
  expect(note.closest('[role="status"]')?.classList.contains("bg-info-soft")).toBe(true);
});

test("notes from several attempts list under each attempt; one attempt's notes stay a flat list", async () => {
  const data = timelineFixture();
  const step = timelineStep(data, "wsr_review");
  step.notes = [...(step.notes ?? []), { message: "The source timed out.", tone: "warning", attempt: 1 },
    { message: "Read 12 rows.", tone: "info", attempt: 2 }];
  render(<TimelineStory data={data} />);
  const second = await screen.findByText("Attempt 2");
  expect(screen.getByText("Attempt 1")).toBeTruthy();
  expect(second.parentElement?.textContent).toContain("Read 12 rows.");
  expect(second.parentElement?.textContent).not.toContain("The source timed out.");
});

test("a mapping step's items stand in its place, and a step row reads by the name its step gives it", async () => {
  const data = timelineFixture("clean");
  const items = timelineStep(data, "wsr_read1");
  const item = (id: string, label: string, map_index: number): NonNullable<typeof items.map_steps>[number] => ({
    id, attempt: 1, label, node_label: "Read source", map_index, status: "SUCCEEDED", hold: null, outcome_label: "Checked",
    failure_reason: null, wait_reason: "", notes: [], can_retry: false, requires_duplicate_acknowledgement: false,
    updated_at: "2026-10-03T10:00:00Z", awaited_run: null, child_runs: [], records: [], decision: null,
  });
  items.map_steps = [item("wsr_item_0", "Supplier known", 0), item("wsr_item_1", "Totals agree", 1)];
  timelineStep(data, "wsr_read2").label = "3 checks could not be completed";
  render(<TimelineStory state="clean" data={data} />);
  expect(await screen.findByText("Supplier known")).toBeTruthy();
  expect(screen.getByText("Totals agree")).toBeTruthy();
  // The mapping step is no row of its own, and the collecting step says what it did.
  expect(screen.queryByText("Read source")).toBeNull();
  expect(screen.getByText("3 checks could not be completed")).toBeTruthy();
  expect(screen.queryByText("Identify record")).toBeNull();
});

test("a step the reader cannot read, an identity stub, keeps its node's row and shows nothing of its own", async () => {
  const data = timelineFixture("clean");
  const step = timelineStep(data, "wsr_read1");
  const stub: typeof step = {
    id: step.id, label: null, status: null, hold: null, outcome: null, outcome_label: null, failure_reason: null,
    wait_reason: null, attempt: null, page_index: null, map_total: null, map_settled: null, created_at: null, updated_at: null,
    can_retry: null, requires_duplicate_acknowledgement: null, notes: null, awaited_run: null, child_runs: null, records: null,
    decision: null, map_steps: null,
  };
  Object.assign(step, stub);
  render(<TimelineStory state="clean" data={data} />);
  // The row reads by its node's name and has no time of its own; its neighbours, read in full, keep theirs.
  const row = (await screen.findByText("Read source")).closest("li");
  expect(row?.querySelector("time")).toBeNull();
  expect(screen.getByText("Identify record").closest("li")?.querySelector("time")).not.toBeNull();
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
});

test("a mapping step that holds a note of its own keeps its row above its items", async () => {
  const data = timelineFixture("clean");
  const items = timelineStep(data, "wsr_read1");
  items.map_steps = [{
    id: "wsr_item_0", attempt: 1, label: "Supplier known", node_label: "Read source", map_index: 0, status: "SUCCEEDED", hold: null,
    outcome_label: "Checked", failure_reason: null, wait_reason: "", notes: [], can_retry: false,
    requires_duplicate_acknowledgement: false, updated_at: "2026-10-03T10:00:00Z", awaited_run: null, child_runs: [],
    records: [], decision: null,
  }];
  items.notes = [{ tone: "warning", message: "Two items were left out.", attempt: 1 }];
  render(<TimelineStory state="clean" data={data} />);
  expect(await screen.findByText("Read source")).toBeTruthy();
  expect(screen.getByText("Two items were left out.")).toBeTruthy();
  expect(screen.getByText("Supplier known")).toBeTruthy();
});
