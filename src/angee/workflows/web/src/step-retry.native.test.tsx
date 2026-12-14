// @vitest-environment happy-dom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, expect, test, vi } from "vitest";
import { createRefineTestProviders } from "@angee/refine/testing";
import type { GraphQLWireRequest } from "@angee/storybook/testing";
import { TimelineStory } from "./RecordTimeline.stories";
import { RunStory } from "./RunsPage.stories";
import { mappedRunGraphFixture, runGraphFixture, stepRunFixture } from "./testing";
import type { StepRun } from "./testing/documents.console";
import { timelineFixture, timelineStep } from "./timeline-testing";

const { createClient, clearClients } = createRefineTestProviders();
beforeAll(() => {
  class ResizeObserverStub { observe(): void {} unobserve(): void {} disconnect(): void {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
  Element.prototype.scrollIntoView ??= vi.fn();
});
afterEach(() => { cleanup(); clearClients(); });

const label = "Retry accepting a possible duplicate";

test("a graph node hides retry when the result is ahead of the displayed attempt", async () => {
  const first = stepRunFixture();
  const second = stepRunFixture({ attempt: 2, requires_duplicate_acknowledgement: true });
  render(<RunStory graph={runGraphFixture(first)} steps={[second]} />);
  fireEvent.click(await screen.findByRole("tab", { name: "Graph" }));
  fireEvent.click(await screen.findByTestId("rf__node-inspect"));
  const inspector = within(screen.getByTestId("shell-chatter"));
  await inspector.findByText("R-7");
  expect(inspector.getByText(/attempt 1/)).toBeTruthy();
  expect(inspector.queryByRole("button", { name: label })).toBeNull();
});

test.each(["graph", "graph map item", "timeline", "mapped timeline", "step detail"])(
  "%s submits the reviewed attempt when the row refreshes under the open confirmation",
  async (view) => {
    const requests: GraphQLWireRequest[] = [];
    const queryClient = createClient();
    const transport = { queryClient, onRequest: (request: GraphQLWireRequest) => requests.push(request) };
    let step: Pick<StepRun, "id" | "attempt" | "status" | "wait_reason" | "failure_reason">;
    if (view === "timeline" || view === "mapped timeline") {
      const data = timelineFixture("error");
      const review = timelineStep(data, "wsr_review");
      review.requires_duplicate_acknowledgement = true;
      if (view === "mapped timeline") {
        const item = { ...review, id: "wsr_item", node_label: "Check", map_index: 0 };
        review.map_steps = [item];
        review.can_retry = false;
        step = item;
      } else {
        step = review;
      }
      render(<TimelineStory {...transport} data={data} state="error" />);
    } else if (view === "graph map item") {
      const item = stepRunFixture({ id: "wsr_item", node_key: "reviews.body", node_label: "Check source",
        is_mapped: true, requires_duplicate_acknowledgement: true });
      step = item;
      render(<RunStory {...transport} graph={mappedRunGraphFixture()} steps={[item]} />);
      fireEvent.click(await screen.findByRole("tab", { name: "Graph" }));
      fireEvent.click(await screen.findByTestId("rf__node-reviews"));
      const inspector = within(screen.getByTestId("shell-chatter"));
      fireEvent.click(await inspector.findByText("Item 1"));
      await inspector.findByText("The operation did not finish.");
      await inspector.findByRole("button", { name: label });

      // Another operator retries the item before this operator opens the dialog.
      item.attempt = 2;
      item.status = "WAITING";
      item.failure_reason = null;
      item.outcome_label = "";
      item.wait_reason = "The second attempt needs confirmation.";
      await act(async () => { await queryClient.refetchQueries({ type: "active" }); });
      await inspector.findByText(item.wait_reason);
      expect(inspector.getByText(/attempt 2/)).toBeTruthy();
      expect(inspector.getByText("Waiting")).toBeTruthy();
      expect(inspector.queryByText("The operation did not finish.")).toBeNull();
      expect(inspector.queryByText("Needs attention")).toBeNull();
    } else {
      const row = stepRunFixture({ requires_duplicate_acknowledgement: true });
      step = row;
      render(<RunStory {...transport} steps={[row]} />);
      if (view === "graph") {
        fireEvent.click(await screen.findByRole("tab", { name: "Graph" }));
        fireEvent.click(await screen.findByTestId("rf__node-inspect"));
      } else {
        fireEvent.click(await screen.findByRole("tab", { name: "Step runs" }));
        fireEvent.click(await screen.findByRole("button", { name: "Open Inspect source" }));
      }
    }
    fireEvent.click(await screen.findByRole("button", { name: label }));
    const dialog = await screen.findByRole("dialog", { name: label });
    fireEvent.click(within(dialog).getByRole("checkbox"));

    const reviewed = { id: step.id, attempt: step.attempt };
    step.attempt = (step.attempt ?? 0) + 1;
    step.status = "FAILED";
    step.wait_reason = "";
    step.failure_reason = "A later attempt failed.";
    await act(async () => { await queryClient.refetchQueries({ type: "active" }); });
    expect((await screen.findAllByText(step.failure_reason)).length).toBeGreaterThan(0);
    expect(screen.getByRole("dialog", { name: label })).toBe(dialog);
    fireEvent.click(within(dialog).getByRole("button", { name: label }));
    const confirmation = () => requests.find(({ fields }) => fields.includes("retry_step_accepting_duplicate"));
    await waitFor(() => expect(confirmation()).toBeDefined());
    expect(confirmation()?.variables).toMatchObject(reviewed);
  },
);
