// @vitest-environment happy-dom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, expect, test, vi } from "vitest";
import { useRouter } from "@tanstack/react-router";
import { StudioStory } from "./WorkflowStudio.stories";
import { studioRunBlocked } from "./WorkflowStudio";
import type { GraphEditorProps } from "@angee/ui";
import { recordFocusCalls } from "@angee/ui/testing";
const guards = vi.hoisted(() => ({ callbacks: [] as unknown[] }));
const graph = vi.hoisted(() => ({ props: undefined as GraphEditorProps | undefined, router: undefined as ReturnType<typeof useRouter> | undefined }));
vi.mock("@angee/ui", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@angee/ui")>();
  return { ...actual, GraphEditor: (props: GraphEditorProps) => {
    graph.props = props;
    graph.router = useRouter();
    return <actual.GraphEditor {...props} />;
  }, useUnsavedChangesNavigationGuard: (options: Parameters<typeof actual.useUnsavedChangesNavigationGuard>[0]) => {
    guards.callbacks.push(options.isDirtyNow);
    return actual.useUnsavedChangesNavigationGuard(options);
  } };
});

beforeAll(() => {
  class ResizeObserverStub { observe(): void {} unobserve(): void {} disconnect(): void {} }
  vi.stubGlobal("ResizeObserver", ResizeObserverStub);
});
afterEach(() => { cleanup(); guards.callbacks = []; graph.props = undefined; graph.router = undefined; });


/** The Studio drives GraphEditor through its props; the canvas shows no Connections list. */
function editor(): GraphEditorProps {
  if (!graph.props) throw new Error("GraphEditor has not rendered");
  return graph.props;
}
function nodeId(key: string): string | undefined {
  return graph.props?.nodes.find((node) => node.code === key)?.id;
}
function hasLink(from: string, port: string, to: string): boolean {
  return Boolean(graph.props?.links.some((link) => link.from === nodeId(from) && link.port === port && link.to === nodeId(to)));
}

/** The draft's problems list, where every issue is listed once. */
function problemsList(): Promise<HTMLElement> {
  return screen.findByRole("region", { name: "Problems" });
}

test("Studio composes the native readable initial view in a filling canvas without a minimap", async () => {
  render(<StudioStory linked />);
  await waitFor(() => expect(hasLink("entry", "done", "second")).toBe(true));
  expect(graph.props).toMatchObject({ layoutOptions: { rankdir: "LR" }, initialView: { minZoom: 1, align: "start", ready: true }, connectionList: false });
  expect(graph.props?.miniMap).toBeUndefined();
  expect(screen.queryByRole("heading", { name: "Connections" })).toBeNull();
  expect(document.querySelector(".react-flow__minimap")).toBeNull();
  const canvas = screen.getByTestId("workflow-studio-canvas");
  expect(canvas.className).toContain("flex-1");
  expect(canvas.className).toContain("min-h-0");
  expect(canvas.className).not.toMatch(/vh|rem/);
});

async function selectEntry() {
  const node = await screen.findByTestId("rf__node-entry");
  fireEvent.click(node);
  return screen.findByRole("textbox", { name: "Key" });
}

test("generated inspector edits, undo, save, and publication use the native owners", async () => {
  const requests = vi.fn();
  render(<StudioStory onRequest={requests} />);
  const key = await selectEntry();
  expect(await screen.findByText("Selected record")).toBeTruthy();
  fireEvent.focus(key);
  fireEvent.change(key, { target: { value: "renamed" } });
  fireEvent.blur(key);
  fireEvent.click(screen.getByRole("button", { name: "Undo" }));
  await waitFor(() => expect((key as HTMLInputElement).value).toBe("entry"));
  fireEvent.click(screen.getByRole("button", { name: "Redo" }));
  await waitFor(() => expect((key as HTMLInputElement).value).toBe("renamed"));
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Save draft" }).matches("[disabled], [aria-disabled='true']")).toBe(true));
  const save = requests.mock.calls.map(([request]) => request).find((request) => request.fields.includes("save_workflow_draft"));
  expect(save.variables).toMatchObject({ revision: 1, nodeKeys: { entry: "renamed" }, layout: { entry: [80, 60] }, draft: {
    nodes: { entry: { config: { target: "nte_7", threshold: 1 } } }, results: [{ from: "entry" }],
  } });
  fireEvent.click(screen.getByRole("button", { name: "Publish" }));
  expect(await screen.findByText("Published version 2")).toBeTruthy();
  expect(await screen.findByText(/record_parent/)).toBeTruthy();
});

test("conflicts keep edits and overwrite submits the observed revision", async () => {
  const requests = vi.fn();
  render(<StudioStory conflict onRequest={requests} />);
  const key = await selectEntry();
  fireEvent.change(key, { target: { value: "mine" } });
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  expect(await screen.findAllByText("Draft changed since it was loaded.")).toHaveLength(1);
  fireEvent.click(await screen.findByRole("button", { name: "Overwrite with mine" }));
  await waitFor(() => expect(requests.mock.calls.map(([request]) => request).filter((request) => request.fields.includes("save_workflow_draft"))).toHaveLength(2));
  const saves = requests.mock.calls.map(([request]) => request).filter((request) => request.fields.includes("save_workflow_draft"));
  expect(saves.map((request) => request.variables.revision)).toEqual([1, 2]);
  expect(saves[1].variables.nodeKeys.entry).toBeTruthy();
});

test("discard reloads the server draft and clears the conflict", async () => {
  render(<StudioStory conflict />);
  const key = await selectEntry();
  fireEvent.change(key, { target: { value: "mine" } });
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  fireEvent.click(await screen.findByRole("button", { name: "Discard mine and load latest" }));
  fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Discard mine and load latest" }));
  await waitFor(() => expect(screen.queryByRole("button", { name: "Overwrite with mine" })).toBeNull());
  fireEvent.click(await screen.findByTestId("rf__node-entry"));
  expect((await screen.findByRole("textbox", { name: "Key" }) as HTMLInputElement).value).toBe("entry");
});

test("a failed latest read preserves edits and keeps conflict recovery available", async () => {
  render(<StudioStory conflict failLatest />);
  const key = await selectEntry();
  fireEvent.change(key, { target: { value: "mine" } });
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  fireEvent.click(await screen.findByRole("button", { name: "Discard mine and load latest" }));
  fireEvent.click(within(await screen.findByRole("alertdialog")).getByRole("button", { name: "Discard mine and load latest" }));
  expect(await screen.findByText("Request failed.", {}, { timeout: 10000 })).toBeTruthy();
  expect((screen.getByRole("textbox", { name: "Key" }) as HTMLInputElement).value).toBe("mine");
  expect(screen.getByRole("button", { name: "Overwrite with mine" }).matches("[disabled], [aria-disabled='true']")).toBe(false);
  fireEvent.change(key, { target: { value: "still_mine" } });
  expect(screen.getByText("Request failed.")).toBeTruthy();
}, 15000);

test("publication issues locate the generated config field and flag its node", async () => {
  render(<StudioStory invalid />);
  await selectEntry();
  fireEvent.click(screen.getByRole("button", { name: "Publish" }));
  expect(await within(await problemsList()).findByText("Threshold is too small.")).toBeTruthy();
  expect(await screen.findByText("Issues")).toBeTruthy();
  expect(screen.getByText("Draft could not be published. Resolve the highlighted issues.")).toBeTruthy();
  const threshold = screen.getByRole("textbox", { name: "Threshold" });
  fireEvent.change(threshold, { target: { value: "2" } });
  await waitFor(() => expect(screen.queryByText("Threshold is too small.")).toBeNull());
  fireEvent.change(screen.getByRole("textbox", { name: "Label" }), { target: { value: "Changed label" } });
  expect(screen.queryByText("Threshold is too small.")).toBeNull();
});

test.each([[true, false, "Draft could not be saved. Resolve the highlighted issues."],
  [false, true, "Draft saved. Resolve the highlighted issues before publishing."]] as const)(
  "save issues distinguish refusal from acknowledgement (%s, %s)", async (saveInvalid, savedDiagnostics, message) => {
    render(<StudioStory saveInvalid={saveInvalid} savedDiagnostics={savedDiagnostics} />);
    const key = await selectEntry();
    fireEvent.change(key, { target: { value: "entry" } });
    fireEvent.change(screen.getByRole("textbox", { name: "Label" }), { target: { value: "Edited" } });
    fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
    expect(await screen.findByText(message)).toBeTruthy();
    expect(within(await problemsList()).getByText("Threshold is too small.")).toBeTruthy();
    if (saveInvalid) expect(screen.queryByText(/Draft saved\./)).toBeNull();
  });

test("a refused save brings focus from Save to the banner that says the draft was not saved", async () => {
  render(<StudioStory saveInvalid />);
  const key = await selectEntry();
  fireEvent.change(key, { target: { value: "entry" } });
  fireEvent.change(screen.getByRole("textbox", { name: "Label" }), { target: { value: "Edited" } });
  const save = screen.getByRole("button", { name: "Save draft" });
  await waitFor(() => expect(save.matches("[disabled], [aria-disabled='true']")).toBe(false));
  // A click moves no focus in the test DOM: Save holds it first, as a person's press leaves it.
  save.focus();
  const recorder = recordFocusCalls();
  try {
    fireEvent.click(save);
    // The save form's own form-level reason; the studio's issue banner beside it is not this form's.
    const banner = (await screen.findByText("Could not save the draft.")).closest<HTMLElement>("[role='alert']");
    expect(banner).not.toBeNull();
    await waitFor(() => expect(document.activeElement).toBe(banner));
    // The banner is what was asked to take focus, and the test DOM shows it can.
    expect(recorder.calls.map((call) => ({ banner: call.target === banner, takesFocus: call.takesFocus })))
      .toEqual([{ banner: true, takesFocus: true }]);
  } finally {
    recorder.restore();
  }
});

test("an unused invalid FormSpec cannot break the Studio or its working inspector", async () => {
  render(<StudioStory badUnusedSchema />);
  await selectEntry();
  expect(screen.getByRole("textbox", { name: "Threshold" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "Save draft" })).toBeTruthy();
});

test("editing keeps the navigation blocker's live dirtiness callback stable", async () => {
  render(<StudioStory />);
  const key = await selectEntry();
  fireEvent.change(key, { target: { value: "first_edit" } });
  fireEvent.change(key, { target: { value: "second_edit" } });
  expect(guards.callbacks.length).toBeGreaterThan(1);
  expect(new Set(guards.callbacks).size).toBe(1);
});

test("local duplicate-key refusal uses its own message and never acknowledges a save", async () => {
  const requests = vi.fn();
  render(<StudioStory linked onRequest={requests} />);
  await screen.findByTestId("rf__node-entry");
  fireEvent.click(screen.getByTestId("rf__node-second"));
  fireEvent.change(await screen.findByRole("textbox", { name: "Key" }), { target: { value: "entry" } });
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  expect(await screen.findByText("Draft could not be saved. Node keys must be unique.")).toBeTruthy();
  expect(screen.queryByText(/Draft saved\./)).toBeNull();
  expect(requests.mock.calls.some(([request]) => request.fields.includes("save_workflow_draft"))).toBe(false);
});

test("configured outcome issues are visible and flag their node", async () => {
  render(<StudioStory outcomeIssue />);
  expect(await within(await problemsList()).findByText("This step's configured outcome is invalid.")).toBeTruthy();
  expect(await screen.findByText("Issues")).toBeTruthy();
});

test("an empty persisted layout displays automatic horizontal positions without a dirty draft, and saves them on explicit save", async () => {
  const requests = vi.fn();
  render(<StudioStory linked emptyLayout onRequest={requests} />);
  await selectEntry();
  expect(screen.getByRole("button", { name: "Save draft" }).matches("[disabled], [aria-disabled='true']")).toBe(true);
  expect(screen.getByTestId("rf__node-entry").style.transform).not.toBe(screen.getByTestId("rf__node-second").style.transform);
  fireEvent.change(screen.getByRole("textbox", { name: "Label" }), { target: { value: "Edited" } });
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await waitFor(() => expect(requests.mock.calls.some(([request]) => request.fields.includes("save_workflow_draft"))).toBe(true));
  const save = requests.mock.calls.map(([request]) => request).find((request) => request.fields.includes("save_workflow_draft"));
  expect(Object.keys(save.variables.layout).sort()).toEqual(["entry", "second"]);
  expect(save.variables.layout.second[0]).toBeGreaterThan(save.variables.layout.entry[0]);
  expect(save.variables.layout.second[1]).toBe(save.variables.layout.entry[1]);
});

test("the palette finds a step by its summary and says when nothing matches", async () => {
  render(<StudioStory />);
  await screen.findByTestId("rf__node-entry");
  fireEvent.click(screen.getByRole("button", { name: "Add step" }));
  const search = await screen.findByPlaceholderText("Search 1 steps");
  fireEvent.change(search, { target: { value: "unchanged" } });
  expect(await screen.findByRole("option", { name: /^Echo/ })).toBeTruthy();
  fireEvent.change(search, { target: { value: "no such step" } });
  expect(await screen.findByText("No step matches.")).toBeTruthy();
});

test("palette excludes internal steps and structural edits persist layout", async () => {
  const requests = vi.fn();
  render(<StudioStory onRequest={requests} />);
  await screen.findByTestId("rf__node-entry");
  fireEvent.click(screen.getByRole("button", { name: "Add step" }));
  expect(screen.queryByRole("option", { name: /^Internal/ })).toBeNull();
  fireEvent.click(await screen.findByRole("option", { name: /^Echo/ }));
  const key = await screen.findByRole("textbox", { name: "Key" });
  expect((key as HTMLInputElement).value).toBe("echo");
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await waitFor(() => expect(requests.mock.calls.some(([request]) => request.fields.includes("save_workflow_draft"))).toBe(true));
  const save = requests.mock.calls.map(([request]) => request).find((request) => request.fields.includes("save_workflow_draft"));
  const created = Object.entries(save.variables.nodeKeys).find(([, key]) => key === "echo")?.[0];
  expect(created).toBeTruthy();
  expect(save.variables.layout[created!]).toEqual([440, 80]);
  expect(save.variables.draft.nodes[created!].step).toBe("echo");
});

test("adding from a port, inserting, disconnecting, deleting and moving compose GraphEditor", async () => {
  const requests = vi.fn();
  render(<StudioStory onRequest={requests} />);
  await selectEntry();
  await waitFor(() => expect(editor().readOnly).toBe(false));
  act(() => editor().onAddFromPort("entry", "done", { x: 300, y: 60 }));
  fireEvent.click(await screen.findByRole("option", { name: /^Echo/ }));
  await waitFor(() => expect(hasLink("entry", "done", "echo")).toBe(true));
  act(() => editor().onInsertOnLink({ from: "entry", port: "done", to: nodeId("echo")! }, { x: 300, y: 200 }));
  fireEvent.click(await screen.findByRole("option", { name: /^Echo/ }));
  expect((await screen.findByRole("textbox", { name: "Key" }) as HTMLInputElement).value).toBe("echo_2");
  await waitFor(() => expect(hasLink("entry", "done", "echo_2")).toBe(true));
  act(() => editor().onUnlink({ from: "entry", port: "done", to: nodeId("echo_2")! }));
  act(() => editor().onDelete([nodeId("echo_2")!]));
  const entry = screen.getByTestId("rf__node-entry");
  fireEvent.click(entry);
  fireEvent.keyDown(entry, { key: "ArrowRight" });
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await waitFor(() => expect(requests.mock.calls.some(([request]) => request.fields.includes("save_workflow_draft"))).toBe(true));
  const save = requests.mock.calls.map(([request]) => request).find((request) => request.fields.includes("save_workflow_draft"));
  expect(save.variables.draft.nodes.entry.next).toEqual({});
  expect(Object.values(save.variables.nodeKeys)).toEqual(["entry", "echo"]);
  expect(save.variables.layout.entry).toEqual([85, 60]);
});

test("a declared config relation uses the native picker and submits its record identity", async () => {
  const requests = vi.fn();
  render(<StudioStory onRequest={requests} />);
  await selectEntry();
  fireEvent.click(await screen.findByRole("combobox", { name: "Target record: Selected record" }));
  fireEvent.click(await screen.findByRole("option", { name: "Another record" }));
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await waitFor(() => expect(requests.mock.calls.some(([request]) => request.fields.includes("save_workflow_draft"))).toBe(true));
  const save = requests.mock.calls.map(([request]) => request).find((request) => request.fields.includes("save_workflow_draft"));
  expect(save.variables.draft.nodes.entry.config.target).toBe("nte_8");
});

test("monitor-only Studio displays the draft and inspector without editing controls", async () => {
  render(<StudioStory readOnly />);
  fireEvent.click(await screen.findByTestId("rf__node-entry"));
  expect(await screen.findByText("Selected record")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Add step" }).matches("[disabled], [aria-disabled='true']")).toBe(true);
  expect(screen.getByRole("button", { name: "Publish" }).matches("[disabled], [aria-disabled='true']")).toBe(true);
  expect(screen.queryByRole("textbox", { name: "Key" })).toBeNull();
});

test("Studio projects extension points and immutable contributed nodes with their source addon", async () => {
  const requests = vi.fn();
  render(<StudioStory extended onRequest={requests} />);
  expect(await screen.findByText(/Extension points: after_entry/)).toBeTruthy();
  const contributed = await screen.findByTestId("rf__node-contributed_review");
  expect(graph.props?.nodes.find((node) => node.id === "contributed_review")).toMatchObject({
    readOnly: true, detail: "Contributed by tests.extcontrib",
  });
  fireEvent.click(contributed);
  expect(screen.getAllByText("Contributed by tests.extcontrib").length).toBeGreaterThan(0);
  expect(screen.getByText("after_entry")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Delete selection" }).matches("[disabled], [aria-disabled='true']")).toBe(true);

  fireEvent.click(screen.getByTestId("rf__node-entry"));
  fireEvent.change(await screen.findByRole("textbox", { name: "Label" }), { target: { value: "Edited entry" } });
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await waitFor(() => expect(requests.mock.calls.some(([request]) => request.fields.includes("save_workflow_draft"))).toBe(true));
  const save = requests.mock.calls.map(([request]) => request).find((request) => request.fields.includes("save_workflow_draft"));
  expect(save.variables.draft.nodes.contributed_review).toBeUndefined();
  expect(save.variables.layout.contributed_review).toBeUndefined();
});

test("typing config keeps graph outcomes and editing available until the history group commits", async () => {
  let release: (() => void) | undefined;
  let reads = 0;
  const gate = () => ++reads === 1 ? Promise.resolve() : new Promise<void>((resolve) => { release = resolve; });
  const requests = vi.fn();
  render(<StudioStory outcomesGate={gate} onRequest={requests} />);
  await selectEntry();
  const threshold = screen.getByRole("textbox", { name: "Threshold" });
  await waitFor(() => expect(editor().readOnly).toBe(false));
  const count = requests.mock.calls.filter(([request]) => request.fields.includes("workflow_step_outcomes")).length;
  fireEvent.focus(threshold);
  fireEvent.change(threshold, { target: { value: "12" } });
  fireEvent.change(threshold, { target: { value: "123" } });
  expect(requests.mock.calls.filter(([request]) => request.fields.includes("workflow_step_outcomes"))).toHaveLength(count);
  fireEvent.blur(threshold);
  await waitFor(() => expect(requests.mock.calls.filter(([request]) => request.fields.includes("workflow_step_outcomes"))).toHaveLength(count + 1));
  expect(editor().readOnly).toBe(false);
  expect(screen.getByRole("button", { name: "Delete selection" }).matches("[disabled], [aria-disabled='true']")).toBe(false);
  release?.();
});

test("undo and redo cannot erase conflict recovery controls", async () => {
  render(<StudioStory conflict />);
  const key = await selectEntry();
  fireEvent.focus(key);
  fireEvent.change(key, { target: { value: "mine" } });
  fireEvent.blur(key);
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await screen.findByRole("button", { name: "Overwrite with mine" });
  fireEvent.click(screen.getByRole("button", { name: "Undo" }));
  expect(screen.getByRole("button", { name: "Overwrite with mine" })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Redo" }));
  expect(screen.getByRole("button", { name: "Discard mine and load latest" })).toBeTruthy();
});

test("new nodes have distinct accessible keys and never reuse a deleted node key or identity", async () => {
  const requests = vi.fn();
  render(<StudioStory onRequest={requests} />);
  await selectEntry();
  const add = async () => {
    fireEvent.click(screen.getByRole("button", { name: "Add step" }));
    fireEvent.click(await screen.findByRole("option", { name: /^Echo/ }));
  };
  await add();
  await waitFor(() => expect(nodeId("echo")).toBeTruthy());
  act(() => editor().onDelete([nodeId("echo")!]));
  await add();
  await waitFor(() => expect(nodeId("echo_2")).toBeTruthy());
  const ids = requests.mock.calls.filter(([request]) => request.fields.includes("workflow_step_outcomes"))
    .flatMap(([request]) => request.variables.configurations).filter((entry) => entry.node !== "entry").map((entry) => entry.node);
  expect(new Set(ids).size).toBe(2);
  expect(nodeId("echo")).toBeUndefined();
});

test("a hidden retained Studio keeps its navigation guard and selection opens the inspector pane", async () => {
  render(<StudioStory retained />);
  fireEvent.click(await screen.findByRole("button", { name: "Collapse inspector" }));
  const key = await selectEntry();
  expect(screen.getByTestId("pane-state").textContent).toBe("false:workflow-inspector");
  fireEvent.change(key, { target: { value: "retained" } });
  fireEvent.click(screen.getByRole("button", { name: "Hide studio" }));
  expect(screen.queryByRole("textbox", { name: "Key" })).toBeNull();
  fireEvent.click(screen.getByRole("link", { name: "Leave studio" }));
  expect(await screen.findByRole("alertdialog", { name: "Unsaved changes - leave without saving?" })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Stay" }));
  fireEvent.click(screen.getByRole("button", { name: "Show studio" }));
  expect((await screen.findByRole("textbox", { name: "Key" }) as HTMLInputElement).value).toBe("retained");
  expect(screen.getByTestId("workflow-studio-canvas").className).toContain("flex-1");
  expect(screen.getByTestId("workflow-studio-canvas").className).toContain("min-h-0");
});

test("an edited Studio lets a move within its page through without asking", async () => {
  render(<StudioStory retained />);
  const key = await selectEntry();
  fireEvent.change(key, { target: { value: "edited" } });
  const router = graph.router!;
  const pathname = router.history.location.pathname;
  act(() => { void router.history.push(`${pathname}?panel=inspector`); });
  await waitFor(() => expect(router.history.location.search).toBe("?panel=inspector"));
  expect(screen.queryByRole("alertdialog")).toBeNull();
  expect(router.history.location.pathname).toBe(pathname);
});

test("links wait for their declared source handles on the first outcomes load", async () => {
  let release: (() => void) | undefined;
  const gate = () => new Promise<void>((resolve) => { release = resolve; });
  render(<StudioStory linked outcomesGate={gate} />);
  await screen.findByTestId("rf__node-entry");
  await waitFor(() => expect(release).toBeTypeOf("function"));
  expect(hasLink("entry", "done", "second")).toBe(false);
  await act(async () => { release?.(); });
  await waitFor(() => expect(hasLink("entry", "done", "second")).toBe(true));
});

test("adding a client identity retains issues on existing nodes", async () => {
  render(<StudioStory invalid />);
  await selectEntry();
  fireEvent.click(screen.getByRole("button", { name: "Publish" }));
  await within(await problemsList()).findByText("Threshold is too small.");
  fireEvent.click(screen.getByRole("button", { name: "Add step" }));
  fireEvent.click(await screen.findByRole("option", { name: /^Echo/ }));
  await waitFor(() => expect(nodeId("echo")).toBeTruthy());
  fireEvent.click(screen.getByTestId("rf__node-entry"));
  await screen.findByRole("textbox", { name: "Key" });
  expect(within(await problemsList()).getByText("Threshold is too small.")).toBeTruthy();
  expect(screen.getByText("Issues")).toBeTruthy();
});

test("an input issue shows in the summary and on the binding; an unrendered config issue only in the summary", async () => {
  render(<StudioStory unrenderedIssues />);
  await selectEntry();
  fireEvent.click(screen.getByRole("button", { name: "Publish" }));
  const problems = await problemsList();
  expect(await within(problems).findByText("Missing binding.")).toBeTruthy();
  expect(within(problems).getByText("Unknown config field.")).toBeTruthy();
  // The binding a person edits says what is wrong with it, beside its picker.
  expect(await screen.findAllByText(/Missing binding\./)).toHaveLength(2);
  expect(screen.getAllByText(/Unknown config field\./)).toHaveLength(1);
});

test("an input binds field by field from an earlier step's output", async () => {
  const requests = vi.fn();
  render(<StudioStory linked onRequest={requests} />);
  fireEvent.click(await screen.findByTestId("rf__node-second"));
  const source = await screen.findByRole("combobox", { name: "Source of focus" });
  expect(source.textContent).toContain("data");
  fireEvent.click(source);
  const unbound = await screen.findByRole("option", { name: "Not bound" });
  fireEvent.pointerDown(unbound, { pointerType: "mouse" });
  fireEvent.click(unbound);
  // `focus` was only a binding, not a field Echo declares, so its row goes with it.
  await waitFor(() => expect(screen.queryByRole("combobox", { name: "Source of focus" })).toBeNull());
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await waitFor(() => expect(requests.mock.calls.some(([request]) => request.fields.includes("save_workflow_draft"))).toBe(true));
  const save = requests.mock.calls.map(([request]) => request).find((request) => request.fields.includes("save_workflow_draft"));
  // With its one binding gone the step takes no input at all: the draft says so as `input: {}`.
  expect(save.variables.draft.nodes.second.input).toEqual({});
});


test("picking Fixed value keeps the stored binding until a value is typed", async () => {
  const requests = vi.fn();
  render(<StudioStory linked onRequest={requests} />);
  fireEvent.click(await screen.findByTestId("rf__node-second"));
  const source = await screen.findByRole("combobox", { name: "Source of focus" });
  fireEvent.click(source);
  const fixed = await screen.findByRole("option", { name: "Fixed value" });
  fireEvent.pointerDown(fixed, { pointerType: "mouse" });
  fireEvent.click(fixed);
  const box = await screen.findByRole("textbox", { name: "Fixed value of focus" });
  // An empty box written nowhere: the draft is still clean, so nothing is saved.
  fireEvent.blur(box);
  expect((screen.getByRole("button", { name: "Save draft" }) as HTMLButtonElement).getAttribute("aria-disabled")).toBe("true");
  fireEvent.change(box, { target: { value: "UPDATE" } });
  fireEvent.blur(box);
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await waitFor(() => expect(requests.mock.calls.some(([request]) => request.fields.includes("save_workflow_draft"))).toBe(true));
  const save = requests.mock.calls.map(([request]) => request).find((request) => request.fields.includes("save_workflow_draft"));
  expect(save.variables.draft.nodes.second.input).toEqual({ focus: { value: "UPDATE" } });
});


test("config issues are reapplied after history resets the form", async () => {
  render(<StudioStory invalid />);
  await selectEntry();
  const threshold = screen.getByRole("textbox", { name: "Threshold" });
  fireEvent.focus(threshold);
  fireEvent.change(threshold, { target: { value: "2" } });
  fireEvent.blur(threshold);
  fireEvent.click(screen.getByRole("button", { name: "Save draft" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Publish" }).matches("[disabled], [aria-disabled='true']")).toBe(false));
  fireEvent.focus(threshold);
  fireEvent.change(threshold, { target: { value: "3" } });
  fireEvent.blur(threshold);
  fireEvent.click(screen.getByRole("button", { name: "Undo" }));
  fireEvent.click(screen.getByRole("button", { name: "Publish" }));
  await within(await problemsList()).findByText("Threshold is too small.");
  fireEvent.click(screen.getByRole("button", { name: "Redo" }));
  expect(within(await problemsList()).getByText("Threshold is too small.")).toBeTruthy();
});

// Undo and redo replay whole frames in one step: a subscriber never sees a step half built. A replay
// that wrote the form one registered name at a time would hand the graph an entry with no `step`.
test("undo removes an added step and redo brings it back", async () => {
  const errors = vi.spyOn(console, "error").mockImplementation(() => undefined);
  render(<StudioStory />);
  await screen.findByTestId("rf__node-entry");
  fireEvent.click(screen.getByRole("button", { name: "Add step" }));
  fireEvent.click(await screen.findByRole("option", { name: /^Echo/ }));
  await waitFor(() => expect(nodeId("echo")).toBeTruthy());
  fireEvent.click(screen.getByRole("button", { name: "Undo" }));
  await waitFor(() => expect(nodeId("echo")).toBeUndefined());
  fireEvent.click(screen.getByRole("button", { name: "Redo" }));
  await waitFor(() => expect(nodeId("echo")).toBeTruthy());
  expect(errors.mock.calls.map(([first]) => String(first)).filter((message) => message.includes("TypeError"))).toEqual([]);
  errors.mockRestore();
});

test("undo brings back a deleted step and redo removes it again", async () => {
  render(<StudioStory linked />);
  fireEvent.click(await screen.findByTestId("rf__node-second"));
  fireEvent.click(await screen.findByRole("button", { name: "Delete selection" }));
  await waitFor(() => expect(nodeId("second")).toBeUndefined());
  fireEvent.click(screen.getByRole("button", { name: "Undo" }));
  await waitFor(() => expect(nodeId("second")).toBeTruthy());
  fireEvent.click(screen.getByRole("button", { name: "Redo" }));
  await waitFor(() => expect(nodeId("second")).toBeUndefined());
});

test("a node reads its label, else its step type, over its key; an unrouted error gets no port", async () => {
  render(<StudioStory linked />);
  await waitFor(() => expect(hasLink("entry", "done", "second")).toBe(true));
  expect(editor().nodes.find((node) => node.code === "entry")).toMatchObject({ title: "Entry", kindLabel: "Entry", detail: "Echo", ariaLabel: "Entry (entry)" });
  expect(editor().nodes.map((node) => node.ports.map((port) => port.id))).toEqual([["done"], ["done"]]);
  fireEvent.click(screen.getByRole("button", { name: "Add step" }));
  fireEvent.click(await screen.findByRole("option", { name: /^Echo/ }));
  await waitFor(() => expect(nodeId("echo")).toBeTruthy());
  expect(editor().nodes.find((node) => node.code === "echo")).toMatchObject({ title: "Echo", kindLabel: "Echo" });
  act(() => editor().onLink({ from: "entry", port: "error", to: nodeId("echo")! }));
  await waitFor(() => expect(editor().nodes.find((node) => node.code === "entry")?.ports.map((port) => port.id)).toEqual(["done", "error"]));
});

test("the inspector reads header, settings, inputs, output and next, with each input's source and the fixed output closed", async () => {
  render(<StudioStory linked />);
  await waitFor(() => expect(hasLink("entry", "done", "second")).toBe(true));
  fireEvent.click(screen.getByTestId("rf__node-second"));
  const label = await screen.findByRole("textbox", { name: "Label" });
  const inspector = label.closest("header")!.parentElement!;
  expect(within(inspector).getAllByRole("heading").map((heading) => heading.textContent))
    .toEqual(["Second", "Settings", "Input", "Output · 1 field, read-only", "Next"]);
  expect(within(inspector).getByText("second")).toBeTruthy();
  expect(within(inspector).getByText("Return the input unchanged.")).toBeTruthy();
  expect(within(inspector).getByText("Entry / data")).toBeTruthy();
  const output = within(inspector).getByRole("button", { name: /^Output/ });
  expect(output.getAttribute("aria-expanded")).toBe("false");
  fireEvent.click(output);
  expect(await within(inspector).findByText(/required/)).toBeTruthy();
  expect(within(inspector).getByRole("combobox", { name: "Next step for Error" }).textContent).toContain("Ends the run");
});

test("Next reroutes, removes and inserts on a route from the inspector", async () => {
  render(<StudioStory linked />);
  await waitFor(() => expect(hasLink("entry", "done", "second")).toBe(true));
  await selectEntry();
  const done = screen.getByRole("combobox", { name: "Next step for Done" });
  expect(done.textContent).toContain("Second (second)");
  fireEvent.click(screen.getByRole("button", { name: "More for Done" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "Remove route" }));
  await waitFor(() => expect(hasLink("entry", "done", "second")).toBe(false));
  expect(screen.queryByRole("button", { name: "Delete selection" })).toBeTruthy();
  fireEvent.click(screen.getByRole("combobox", { name: "Next step for Done" }));
  const second = await screen.findByRole("option", { name: "Second (second)" });
  fireEvent.pointerDown(second, { pointerType: "mouse" });
  fireEvent.click(second);
  await waitFor(() => expect(hasLink("entry", "done", "second")).toBe(true));
  fireEvent.click(screen.getByRole("button", { name: "More for Done" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "Insert a step here" }));
  fireEvent.click(await screen.findByRole("option", { name: /^Echo/ }));
  await waitFor(() => expect(hasLink("entry", "done", "echo")).toBe(true));
  await waitFor(() => expect(hasLink("echo", "done", "second")).toBe(true));
  expect(hasLink("entry", "done", "second")).toBe(false);
});

test("the steps panel marks steps in use, counts each group and says where a step from a route goes", async () => {
  render(<StudioStory linked />);
  await waitFor(() => expect(hasLink("entry", "done", "second")).toBe(true));
  await selectEntry();
  fireEvent.click(screen.getByRole("button", { name: "More for Done" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "Insert a step here" }));
  const dialog = await screen.findByRole("dialog");
  expect(within(dialog).getByText("Adds after Entry › Done")).toBeTruthy();
  // The server's category reads as given, its count beside it; a group with a step in use is open.
  const group = within(dialog).getByRole("button", { name: "Core steps 1" });
  expect(group.getAttribute("aria-expanded")).toBe("true");
  expect(within(dialog).getByText("in use")).toBeTruthy();
  expect(within(dialog).getByRole("option", { name: /Echo/ })).toBeTruthy();
});

test("one outcome leads to several steps that then run side by side", async () => {
  render(<StudioStory linked />);
  await waitFor(() => expect(hasLink("entry", "done", "second")).toBe(true));
  fireEvent.click(screen.getByRole("button", { name: "Add step" }));
  fireEvent.click(await screen.findByRole("option", { name: /^Echo/ }));
  await waitFor(() => expect(nodeId("echo")).toBeTruthy());
  await selectEntry();
  fireEvent.click(screen.getByRole("button", { name: "More for Done" }));
  fireEvent.click(await screen.findByRole("menuitem", { name: "Also go to another step" }));
  const routes = await screen.findAllByRole("combobox", { name: "Next step for Done" });
  expect(routes).toHaveLength(2);
  fireEvent.click(routes[1]!);
  const echo = await screen.findByRole("option", { name: "Echo (echo)" });
  fireEvent.pointerDown(echo, { pointerType: "mouse" });
  fireEvent.click(echo);
  await waitFor(() => expect(hasLink("entry", "done", "echo")).toBe(true));
  expect(hasLink("entry", "done", "second")).toBe(true);
});

test("Run starts the published version only where the Studio can start it", () => {
  const record = { permissions: ["read", "comment"], subject_model: "", published: { number: 1, document: {}, input_schema: {} } };
  expect(studioRunBlocked(record, 1)).toBeNull();
  expect(studioRunBlocked(record, null)).toBe("studio.runUnpublished");
  expect(studioRunBlocked({ ...record, permissions: ["read"] }, 1)).toBe("studio.runNotAllowed");
  expect(studioRunBlocked({ ...record, subject_model: "notes.Note" }, 1)).toBe("studio.runFromRecord");
  expect(studioRunBlocked({ ...record, published: { ...record.published, input_schema: { required: ["topic"] } } }, 1))
    .toBe("studio.runNeedsInput");
});
