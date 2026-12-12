// @vitest-environment happy-dom
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeAll, expect, test, vi } from "vitest";

import { CatalogueStory } from "./WorkflowsPage.stories";
import { subjectModelField } from "./WorkflowsPage";

beforeAll(() => {
  class ResizeObserverStub { observe(): void {} unobserve(): void {} disconnect(): void {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
});

test("opens a workflow from the catalogue with its retained versions and recent runs", async () => {
  render(<CatalogueStory list />);
  const workflow = await screen.findByRole("link", { name: /record_review/ });
  expect(new URL(workflow.getAttribute("href")!, "https://example.test").pathname).toBe("/workflows/wfl_review");
  expect(screen.getByRole("button", { name: "New workflow" })).toBeTruthy();
  fireEvent.click(workflow);
  expect(await screen.findByRole("heading", { level: 1, name: "Record review" })).toBeTruthy();
  fireEvent.click(screen.getByRole("tab", { name: "Versions" }));
  expect(await screen.findByText("usr_operator")).toBeTruthy();
  fireEvent.click(screen.getByRole("tab", { name: "Recent runs" }));
  expect(await screen.findByText("Failed")).toBeTruthy();
  // The workflow's own fields stay on the sheet above every pane.
  expect(screen.getByText("A retained review process.")).toBeTruthy();
});

test("versions and recent runs are filtered by the open workflow using native list transport", async () => {
  const onRequest = vi.fn();
  render(<CatalogueStory onRequest={onRequest} />);
  fireEvent.click(await screen.findByRole("tab", { name: "Versions" }));
  await screen.findByText("usr_operator");
  fireEvent.click(screen.getByRole("tab", { name: "Recent runs" }));
  await screen.findAllByText("Failed");
  const versions = onRequest.mock.calls.find(([entry]) => entry.fields.includes("workflowversion"))?.[0];
  expect(versions?.variables.where).toEqual({ _and: [{ workflow: { _eq: "wfl_review" } }] });
  // Recent runs group by status: the groups read is scoped to the workflow and carries each group's first page.
  const runs = onRequest.mock.calls.find(([entry]) => entry.fields.includes("workflowrun_groups") && entry.variables.with_rows === true)?.[0];
  expect(runs?.variables.where).toEqual({ version__workflow: { _eq: "wfl_review" } });
  expect(onRequest.mock.calls.some(([entry]) => entry.fields.includes("workflowrun"))).toBe(false);
});

test("the workflow trigger tab uses its canonical scope and routes retained policies", async () => {
  const onRequest = vi.fn();
  render(<CatalogueStory onRequest={onRequest} />);
  fireEvent.click(await screen.findByRole("tab", { name: "Triggers" }));
  const trigger = await screen.findByRole("link", { name: "Open Review admission" });
  expect(trigger.getAttribute("href")).toBe("/workflows/triggers/wft_review");
  const request = onRequest.mock.calls.find(([entry]) => entry.fields.includes("trigger"))?.[0];
  expect(request?.variables.where).toEqual({ _and: [{ workflow: { _eq: "wfl_review" } }] });
  expect(screen.getByRole("button", { name: /New/ })).toBeTruthy();
});

test("unreadable workflows show an empty state without a retry action", async () => {
  render(<CatalogueStory unavailable />);
  expect(await screen.findByRole("heading", { name: "Record unavailable" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
});

test("writers default to Studio while readers open their first pane without authoring reads", async () => {
  const onRequest = vi.fn();
  const { unmount } = render(<CatalogueStory writer onRequest={onRequest} />);
  const studio = await screen.findByRole("tab", { name: "Studio" });
  await waitFor(() => expect(studio.getAttribute("aria-selected")).toBe("true"));
  expect(await screen.findByRole("button", { name: "Save draft" })).toBeTruthy();
  const studioPanel = screen.getByRole("tabpanel", { name: "Studio" });
  expect(studioPanel.className).toContain("flex-1");
  expect(studioPanel.className).toContain("overflow-hidden");
  expect(studioPanel.className).not.toContain("max-w-[1100px]");
  // Full-bleed panes keep the document header, so switching panes never moves the header or strip.
  expect(screen.getByRole("heading", { name: "Record review" }).className).toContain("text-22");
  fireEvent.click(await screen.findByTestId("rf__node-entry"));
  fireEvent.change(await screen.findByRole("textbox", { name: "Key" }), { target: { value: "retained" } });
  fireEvent.click(screen.getByRole("tab", { name: "Versions" }));
  expect(await screen.findByRole("tabpanel", { name: "Versions" })).toHaveProperty("className", expect.stringContaining("max-w-[1100px]"));
  await waitFor(() => expect(screen.queryByRole("tab", { name: "Node inspector" })).toBeNull());
  fireEvent.click(screen.getByRole("tab", { name: "Studio" }));
  expect((await screen.findByRole("textbox", { name: "Key" }) as HTMLInputElement).value).toBe("retained");
  unmount();
  onRequest.mockClear();
  render(<CatalogueStory onRequest={onRequest} />);
  const versions = await screen.findByRole("tab", { name: "Versions" });
  await waitFor(() => expect(versions.getAttribute("aria-selected")).toBe("true"));
  expect(screen.queryByRole("tab", { name: "Studio" })).toBeNull();
  expect(onRequest.mock.calls.some(([request]) => request.fields.includes("workflow_step_choices"))).toBe(false);
});

test("transport errors offer the shared reload action", async () => {
  render(<CatalogueStory queryError />);
  await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy(), { timeout: 10000 });
  expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
  expect(screen.queryByText("Record unavailable")).toBeNull();
}, 15000);

test("the subject model is editable on New and before a version, read-only after", () => {
  expect(subjectModelField({})).toEqual({ readOnly: false });
  expect(subjectModelField({ editable_fields: [] })).toEqual({ readOnly: false });
  expect(subjectModelField({ editable_fields: ["name", "description", "subject_model"] })).toEqual({ readOnly: false });
  expect(subjectModelField({ editable_fields: ["name", "description"] })).toEqual({ readOnly: true });
});
