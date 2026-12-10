import { expect, test } from "vitest";
import { createKeyedEntry, defaultWidgets, deserializeFormSpec } from "@angee/ui";
import { captureStudioIssues, dropStudioIssue, projectStudioIssues, studioCanLink, studioFieldReaders, studioAncestors, studioBindField, studioBody, studioBodyFor, studioBodyNode, studioInputFields, studioOwnerNode, studioFixField, studioInputMode, studioInputSources, studioInputRows, studioOutputPaths, studioSnapshot, studioTargets, studioValues } from "./studio-state";

const configFields = new Map([["echo", deserializeFormSpec({ type: "object", properties: {
  target: { type: "string" }, hidden: { type: "string", hidden: true },
} }, defaultWidgets)]]);

test("submits client-addressed declarations and one key map without interpreting binding grammar", () => {
  const values = studioValues({ nodes: {
    first: { step: "echo", input: { from: ["first", "input"] }, config: { source: "first" }, next: { done: "second" } },
    second: { step: "echo", body: { step: "echo", input: { from: "first" } } },
  }, results: [{ from: "second" }], outcome_labels: { done: "Complete" } }, { first: [10, 20], second: [30, 40] });
  values.entries[0]!.key = "renamed";
  const result = studioSnapshot(values);
  expect(result).toMatchObject({ status: "ok", data: { nodeKeys: { first: "renamed", second: "second" },
    draft: { nodes: { first: { input: { from: ["first", "input"] }, config: { source: "first" }, next: { done: "second" } },
      second: { body: { input: { from: "first" } } } }, results: [{ from: "second" }], outcome_labels: { done: "Complete" } },
    layout: { first: [10, 20], second: [30, 40] },
  } });
});

test("duplicate keys identify every client id while server errors follow reorder", () => {
  const values = studioValues({ nodes: { first: { step: "echo" }, second: { step: "echo" } } }, {});
  values.entries[1]!.key = "first";
  expect(studioSnapshot(values)).toMatchObject({ status: "invalid", issues: { fieldErrors: {
    first: ["Duplicate collection key: first"], second: ["Duplicate collection key: first"],
  } } });
  values.entries.reverse();
  const captured = captureStudioIssues({ fieldErrors: { "nodes.renamed.config.target": ["Missing"] }, formErrors: [] }, new Map([["renamed", "first"]]));
  expect(projectStudioIssues(captured, values.entries, (step) => configFields.get(step) ?? [])).toEqual({ fieldErrors: { "entries.1.value.config.target": ["Missing"] }, formErrors: [] });
});

test("captured issues stay on the same node after earlier deletion and unrendered declarations reach the summary", () => {
  const values = studioValues({ nodes: { first: { step: "echo" }, second: { step: "echo" } } }, {});
  const issues = captureStudioIssues({ fieldErrors: { "nodes.second.config.target": ["Missing"], "nodes.second.body.input": ["Bad binding"],
    "nodes.second.step": ["Retired implementation"], "nodes.second.config.hidden": ["Hidden value"],
    "nodes.second.config.unknown": ["Unknown config"] }, formErrors: [] }, new Map([["second", "second"]]));
  values.entries.shift();
  values.entries[0]!.key = "renamed";
  expect(projectStudioIssues(issues, values.entries, (step) => configFields.get(step) ?? [])).toEqual({ fieldErrors: { "entries.0.value.config.target": ["Missing"] },
    formErrors: ["renamed: Bad binding", "renamed: Retired implementation", "renamed: Hidden value", "renamed: Unknown config"] });
});

test("a map body's settings issues land on its body fields; its unrendered paths reach the summary", () => {
  const values = studioValues({ nodes: { fetch: { step: "map", body: { step: "echo", config: {} } } } }, {});
  const issues = captureStudioIssues({ fieldErrors: { "nodes.fetch.body.config.target": ["Missing"], "nodes.fetch.body.step": ["Unknown step"],
    "nodes.fetch.body.input": ["Bad binding"] }, formErrors: [] }, new Map([["fetch", "fetch"]]));
  expect(projectStudioIssues(issues, values.entries, (step) => configFields.get(step) ?? [])).toEqual({ fieldErrors: {
    "entries.0.value.body.config.target": ["Missing"], "entries.0.value.body.step": ["Unknown step"] }, formErrors: ["fetch: Bad binding"] });
  expect(studioBody(values.entries[0]!.value)?.step).toBe("echo");
});

test("new client references remain opaque until Definition rekeys the submission", () => {
  const values = studioValues({ nodes: { first: { step: "echo" } }, results: [] }, {});
  const entry = createKeyedEntry({ step: "echo", label: "New", config: {}, next: {} }, "created");
  values.entries.push(entry);
  values.entries[0]!.value.next.done = [entry.clientId];
  values.document.results = [{ from: entry.clientId }];
  expect(studioSnapshot(values)).toMatchObject({ status: "ok", data: { nodeKeys: { [entry.clientId]: "created" }, draft: {
    nodes: { first: { next: { done: [entry.clientId] } } }, results: [{ from: entry.clientId }],
  } } });
});

test("invalid dotted authored keys still locate their client key control", () => {
  const values = studioValues({ nodes: { entry: { step: "echo" } } }, {});
  values.entries[0]!.key = "invalid.key";
  const captured = captureStudioIssues({ fieldErrors: { "nodes.invalid.key.[key]": ["Invalid key"] }, formErrors: [] }, new Map([["invalid.key", "entry"]]));
  expect(projectStudioIssues(captured, values.entries, (step) => configFields.get(step) ?? [])).toEqual({ fieldErrors: { "entries.0.key": ["Invalid key"] }, formErrors: [] });
});

test("editing drops only that node's path and retains the issue origin and form failures", () => {
  const captured = captureStudioIssues({ fieldErrors: {
    "nodes.first.config.target": ["Target"], "nodes.first.label": ["Label"], "nodes.second.config.target": ["Other"],
  }, formErrors: ["Load failed"] }, new Map([["first", "first"], ["second", "second"]]), "publish");
  const edited = dropStudioIssue(captured, "first", "config.target");
  expect(edited.nodes.first).toEqual({ label: ["Label"] });
  expect(edited.nodes.second).toEqual({ "config.target": ["Other"] });
  expect(edited.origin).toBe("publish");
  expect(edited.formErrors).toEqual(["Load failed"]);
});

test("a route's targets read as a list and a route may not close a cycle", () => {
  expect(studioTargets(undefined)).toEqual([]);
  expect(studioTargets("b")).toEqual(["b"]);
  expect(studioTargets(["b", "c"])).toEqual(["b", "c"]);
  const links = [{ from: "a", to: "b" }, { from: "b", to: "c" }];
  expect(studioCanLink(links, "a", "c")).toBe(true);
  expect(studioCanLink(links, "c", "a")).toBe(false);
  expect(studioCanLink(links, "a", "a")).toBe(false);
});

test("a field's readers are the other nodes whose input binds it, at the field or under output", () => {
  const { entries } = studioValues({ nodes: {
    write: { step: "agent_call", next: { done: "save" } },
    save: { step: "call_tool", label: "Call assistant tool", input: { title: { from: "write", path: ["output", "title"] } } },
    note: { step: "echo", input: { from: "write", path: ["markdown"] } },
    other: { step: "echo", input: { title: { from: "input", path: ["title"] } } },
  } }, {});
  const write = entries.find((entry) => entry.key === "write")!;
  expect(studioFieldReaders(entries, write.clientId, "title").map((entry) => entry.value.label)).toEqual(["Call assistant tool"]);
  expect(studioFieldReaders(entries, "write", "markdown").map((entry) => entry.key)).toEqual(["note"]);
  expect(studioFieldReaders(entries, "write", "unused")).toEqual([]);
});

test("a new workflow's empty draft opens as a graph with no steps", () => {
  const values = studioValues({}, {});
  expect(values.entries).toEqual([]);
});

test("a map body takes its step's default settings, not the defaults wrapper", () => {
  expect(studioBodyFor("http_request", { config: { method: "GET" } }, undefined)).toEqual({ step: "http_request", config: { method: "GET" } });
  expect(studioBodyFor("transform_data", {}, { from: "item" })).toEqual({ step: "transform_data", config: {}, input: { from: "item" } });
});

test("an input binds field by field, in the shape the draft takes", () => {
  expect(studioBindField(undefined, "data", { from: "get", path: ["body"] })).toEqual({ data: { from: "get", path: ["body"] } });
  expect(studioBindField({ data: { from: "get" } }, "data", undefined)).toEqual({});
  expect(studioBindField({ from: "get" }, "url", { from: "item", path: [] })).toEqual({ url: { from: "item" } });
  expect(studioInputMode(undefined)).toBe("default");
  expect(studioInputMode({})).toBe("fields");
  expect(studioInputMode({ from: "read", path: ["body"] })).toBe("whole");
  expect(studioInputMode({ url: { from: "item", path: ["url"] } })).toBe("fields");
});

test("a step's input fields come from its projected schema and its bindings", () => {
  expect(studioInputFields({ properties: { batches: {}, hn: {} } }, { extra: { value: 1 } }))
    .toEqual(["batches", "hn", "extra"]);
});

test("a map's body is projected under the definition's body key and belongs to its map", () => {
  expect(studioBodyNode("n1")).toBe("n1.body");
  expect(studioOwnerNode("n1.body")).toBe("n1");
  expect(studioOwnerNode("n1")).toBe("n1");
});

test("output paths list the whole output, its fields and their fields", () => {
  expect(studioOutputPaths({ properties: { output: { properties: { title: {} } }, body: {} } }))
    .toEqual([[], ["output"], ["output", "title"], ["body"]]);
});

test("output paths follow local references, so nested fields can be picked", () => {
  expect(studioOutputPaths({ properties: { items: { $ref: "#/$defs/Item" } }, $defs: { Item: { properties: { url: {} } } } }))
    .toEqual([[], ["items"], ["items", "url"]]);
});

test("input rows are titled from the input schema and mark named inputs", () => {
  expect(studioInputRows({ properties: { data: { title: "Data to reshape" }, source: {} } }, { inputs: ["source"] }, undefined))
    .toEqual([{ key: "data", label: "Data to reshape", named: false }, { key: "source", label: "source", named: true }]);
});

test("ancestors are every step that runs before, nearest first", () => {
  const node = (clientId: string, next: Record<string, string[]>) => ({ clientId, key: clientId, value: { step: "s", config: {}, next } });
  const entries = [node("a", { done: ["b"] }), node("b", { done: ["c"] }), node("c", {})] as never;
  expect(studioAncestors(entries, "c").map((entry: { key: string }) => entry.key)).toEqual(["b", "a"]);
});

test("a fixed value keeps JSON as JSON and other text as text", () => {
  expect(studioFixField({ body: { from: "write" } }, "if_exists", "UPDATE"))
    .toEqual({ body: { from: "write" }, if_exists: { value: "UPDATE" } });
  expect(studioFixField({}, "limit", "3")).toEqual({ limit: { value: 3 } });
});

test("a source binding with a deep or unlisted path still reads as a source, never as a fixed value", () => {
  expect(studioInputSources({ data: { from: "get_lobsters", path: ["body", "channel", "item", 0] } }))
    .toEqual([{ field: "data", kind: "source", sources: ["get_lobsters"], path: ["body", "channel", "item", 0] }]);
  expect(studioInputMode({ data: { other: 1 } })).toBe("custom");
});
