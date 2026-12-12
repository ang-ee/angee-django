import * as v from "valibot";
import {
  JsonValueSchema, formSpecHasControlForPath, keyedCollectionFromRecord, keyedCollectionToRecord,
  type JsonValue, type KeyedCollection, type GraphEditorLayout, type FormSubmitResult, type ValidationErrors,
  type FormSpecFieldDescriptor,
} from "@angee/ui";

// Unknown declarations survive edits; Definition owns document and binding validation.
/** A map node's body: a step and its settings and input, with no routes of its own. */
const BodyProjection = v.looseObject({
  step: v.string(), label: v.optional(v.string()),
  config: v.optional(v.record(v.string(), v.unknown())),
  input: v.optional(v.unknown()),
});
const NodeProjection = v.looseObject({
  step: v.string(), label: v.optional(v.string(), ""),
  config: v.optional(v.record(v.string(), v.unknown()), {}),
  next: v.optional(v.record(v.string(), v.union([v.string(), v.array(v.string())])), {}),
  input: v.optional(v.unknown()),
  body: v.optional(BodyProjection),
});
// A new workflow starts with an empty draft: no nodes yet.
const DocumentProjection = v.looseObject({ nodes: v.optional(v.record(v.string(), NodeProjection), {}) });
const PublicationProjection = v.looseObject({
  nodes: v.record(v.string(), NodeProjection),
  contributions: v.optional(v.array(v.looseObject({
    addon: v.string(), at: v.string(), nodes: v.array(v.string()),
  })), []),
});
const LayoutProjection = v.record(v.string(), v.tuple([v.number(), v.number()]));
export const OutcomesProjection = v.record(v.string(), v.string());
const DiagnosticsProjection = v.array(v.object({
  node: v.nullable(v.string()), path: v.array(v.union([v.string(), v.number()])), code: v.string(), message: v.string(),
}));
export type StudioNode = v.InferOutput<typeof NodeProjection>;
export type StudioBody = v.InferOutput<typeof BodyProjection>;
export type StudioContribution = { key: string; value: StudioNode; sourceAddon: string; point: string };
export type StudioPublication = { nodes: Record<string, StudioNode>; contributions: readonly StudioContribution[] };
export type StudioValues = {
  entries: KeyedCollection<StudioNode>;
  layout: GraphEditorLayout;
  document: Record<string, unknown>;
};
export type IssueOrigin = "saved" | "save" | "publish" | "local";
/** Retained refusals: by node and path, by top-level declaration path, and the draft-wide rest. */
export type StudioIssues = {
  nodes: Record<string, Record<string, readonly string[]>>; declarations: Record<string, readonly string[]>;
  formErrors: readonly string[]; origin?: IssueOrigin;
};
export const EMPTY_ISSUES: StudioIssues = { nodes: {}, declarations: {}, formErrors: [] };

/** A map node's body: the step that runs for each item, when the node declares one. */
export function studioBody(value: StudioNode): StudioBody | undefined {
  return value.body;
}

const BODY_SUFFIX = ".body";
/** The node a map's body is projected as, keyed as the definition keys it (`map_body_key`). */
export function studioBodyNode(clientId: string): string {
  return `${clientId}${BODY_SUFFIX}`;
}
/** The map node a projected body belongs to; any other node is its own. */
export function studioOwnerNode(node: string): string {
  return node.endsWith(BODY_SUFFIX) ? node.slice(0, -BODY_SUFFIX.length) : node;
}

const BodyDefaults = v.object({ config: v.optional(v.record(v.string(), v.unknown()), {}) });

/** A map's new body: the picked step with its type's default settings, keeping an input already bound. */
export function studioBodyFor(step: string, defaults: unknown, input: unknown): StudioBody {
  const { config } = v.parse(BodyDefaults, defaults ?? {});
  return input !== undefined ? { step, config, input } : { step, config };
}

/** Loaded authored keys also serve as the session's initial client identities. */
export function studioValues(draft: unknown, layout: unknown): StudioValues {
  const { nodes, ...document } = v.parse(DocumentProjection, v.parse(JsonValueSchema, draft));
  return { entries: keyedCollectionFromRecord(nodes), document,
    layout: Object.fromEntries(Object.entries(v.parse(LayoutProjection, layout ?? {}))
      .map(([id, [x, y]]) => [id, { x, y }])) };
}

/** Project immutable contributed nodes and provenance without adding them to the authored form. */
export function studioPublication(document: unknown): StudioPublication {
  const parsed = v.safeParse(PublicationProjection, document);
  if (!parsed.success) return { nodes: {}, contributions: [] };
  const contributions = parsed.output.contributions.flatMap((contribution) => contribution.nodes.flatMap((key) => {
    const value = parsed.output.nodes[key];
    return value ? [{ key, value, sourceAddon: contribution.addon, point: contribution.at }] : [];
  }));
  return { nodes: parsed.output.nodes, contributions };
}

/** Read the draft's declared insertion names without interpreting their graph policy. */
export function studioPointNames(values: StudioValues): readonly string[] {
  const points = values.document.points;
  return points !== null && typeof points === "object" && !Array.isArray(points)
    ? Object.keys(points).sort()
    : [];
}

/** Send client-addressed declarations unchanged; Definition performs every re-key. */
export function studioSnapshot(values: StudioValues): FormSubmitResult<{
  draft: JsonValue; layout: Record<string, readonly [number, number]>;
  nodeKeys: Record<string, string>; clientIdByKey: ReadonlyMap<string, string>;
}> {
  const snapshot = keyedCollectionToRecord(values.entries);
  if (snapshot.status !== "ok") return snapshot;
  return { status: "ok", data: {
    draft: v.parse(JsonValueSchema, { ...values.document, nodes: Object.fromEntries(values.entries.map((entry) => [entry.clientId, entry.value])) }),
    layout: Object.fromEntries(Object.entries(values.layout).map(([id, point]) => [id, [point.x, point.y] as const])),
    nodeKeys: Object.fromEntries(snapshot.data.keyByClientId), clientIdByKey: snapshot.data.clientIdByKey,
  } };
}

/** Capture server paths against the submission's keys, independently of array order. */
export function captureStudioIssues(issues: ValidationErrors, ids: ReadonlyMap<string, string>, origin: IssueOrigin = "save"): StudioIssues {
  const nodes: StudioIssues["nodes"] = {};
  const declarations: Record<string, string[]> = {};
  const formErrors = [...issues.formErrors];
  for (const [path, messages] of Object.entries(issues.fieldErrors)) {
    // A refusal of a top-level declaration (results, blocks, ...) stays at its path: the form cannot fix it there.
    if (!path.startsWith("nodes.") && path !== "nodes" && path !== "__all__" && path !== "") {
      (declarations[path] ??= []).push(...messages);
      continue;
    }
    const key = path.startsWith("nodes.")
      ? [...ids.keys()].sort((a, b) => b.length - a.length).find((key) => path === `nodes.${key}` || path.startsWith(`nodes.${key}.`))
      : path;
    const id = key === undefined ? undefined : ids.get(key);
    if (id === undefined) { formErrors.push(...messages); continue; }
    const suffix = key !== undefined && path.startsWith(`nodes.${key}.`) ? path.slice(`nodes.${key}.`.length) : "[key]";
    const fields = nodes[id] ??= {};
    fields[suffix] = [...(fields[suffix] ?? []), ...messages];
  }
  return { nodes, declarations, formErrors, origin };
}

/** Forget refusals only for the edited control, retaining other nodes and form failures. */
export function dropStudioIssue(issues: StudioIssues, id: string, path: string): StudioIssues {
  const fields = issues.nodes[id];
  if (!fields) return issues;
  const retained = Object.fromEntries(Object.entries(fields).filter(([issuePath]) =>
    !(issuePath === path || issuePath.startsWith(`${path}.`) || path.startsWith(`${issuePath}.`))));
  if (Object.keys(retained).length === Object.keys(fields).length) return issues;
  const nodes = { ...issues.nodes };
  if (Object.keys(retained).length) nodes[id] = retained;
  else delete nodes[id];
  return { ...issues, nodes };
}

/** Re-project stable issues to today's form paths; unrendered declarations stay visible. */
export function projectStudioIssues(issues: StudioIssues, entries: StudioValues["entries"], configFields: (step: string) => readonly FormSpecFieldDescriptor[]): ValidationErrors {
  const fieldErrors: ValidationErrors["fieldErrors"] = {};
  const formErrors = [...issues.formErrors];
  for (const [id, fields] of Object.entries(issues.nodes)) {
    const index = entries.findIndex((entry) => entry.clientId === id);
    const entry = entries[index];
    if (!entry) continue;
    for (const [path, messages] of Object.entries(fields)) {
      const suffix = path === "[key]" ? "key" : `value.${path}`;
      // A map body's settings are edited under the node too: `body.config.*` against the body step's fields.
      const body = entry.value.body;
      const bodyStep = body?.step;
      if (path === "[key]" || path === "label" || path === "config"
          || (path.startsWith("config.") && formSpecHasControlForPath(configFields(entry.value.step), path.slice("config.".length), entry.value.config))
          || (bodyStep !== undefined && (path === "body.step" || path === "body.config"
            || (path.startsWith("body.config.") && formSpecHasControlForPath(configFields(bodyStep), path.slice("body.config.".length), body?.config ?? {}))))) {
        fieldErrors[`entries.${index}.${suffix}`] = messages;
      } else formErrors.push(...messages.map((message) => `${entry.key}: ${message}`));
    }
  }
  return { fieldErrors, formErrors };
}

export function diagnosticErrors(diagnostics: unknown): ValidationErrors {
  const fieldErrors: Record<string, string[]> = {};
  const formErrors: string[] = [];
  for (const issue of v.parse(DiagnosticsProjection, diagnostics)) {
    if (issue.path.length) (fieldErrors[issue.path.join(".")] ??= []).push(issue.message);
    else formErrors.push(issue.message);
  }
  return { fieldErrors, formErrors };
}

const SourceBindingProjection = v.object({
  from: v.union([v.string(), v.array(v.string())]),
  path: v.optional(v.array(v.union([v.string(), v.number()])), []),
  project: v.optional(v.boolean()),
});
const ValueBindingProjection = v.object({ value: v.unknown() });
/** One declared input binding read for display; Definition validates and resolves it. */
export type StudioInputSource = { field?: string } & (
  | { kind: "source"; sources: readonly string[]; path: readonly (string | number)[] }
  | { kind: "value"; value: unknown }
);

/** Read a node's declared input: null when it takes its default input, undefined when the shape is unreadable. */
export function studioInputSources(input: unknown): readonly StudioInputSource[] | null | undefined {
  if (input === undefined || input === null) return null;
  const read = (value: unknown, field?: string): StudioInputSource | undefined => {
    const source = v.safeParse(SourceBindingProjection, value);
    if (source.success) return { field, kind: "source",
      sources: typeof source.output.from === "string" ? [source.output.from] : source.output.from, path: source.output.path };
    const fixed = v.safeParse(ValueBindingProjection, value);
    return fixed.success ? { field, kind: "value", value: fixed.output.value } : undefined;
  };
  const whole = read(input);
  if (whole?.kind === "source") return [whole];
  if (typeof input !== "object" || Array.isArray(input)) return undefined;
  const fields = Object.entries(input).map(([field, value]) => read(value, field));
  return fields.every((field) => field !== undefined) ? fields : undefined;
}

/**
 * The other nodes whose input reads one output field of a node: a source naming the node
 * (by key or client id) whose path starts at the field, or at the step's ``output`` object.
 */
export function studioFieldReaders(entries: StudioValues["entries"], id: string, field: string): StudioValues["entries"] {
  const node = entries.find((entry) => entry.clientId === id || entry.key === id);
  if (!node) return [];
  const names = new Set([node.clientId, node.key]);
  return entries.filter((entry) => entry.clientId !== node.clientId && (studioInputSources(entry.value.input) ?? []).some((source) =>
    source.kind === "source" && source.sources.some((from) => names.has(from))
    && (source.path[0] === field || (source.path[0] === "output" && source.path[1] === field))));
}

/** A route's targets as a list, whatever form the draft holds them in. */
export function studioTargets(targets: StudioNode["next"][string] | undefined): readonly string[] {
  return targets === undefined ? [] : typeof targets === "string" ? [targets] : targets;
}

/** Whether a route from one node to another keeps the graph acyclic: the target must not already lead back. */
export function studioCanLink(links: readonly { from: string; to: string }[], from: string, to: string): boolean {
  const visited = new Set<string>();
  const reaches = (id: string): boolean => id === from
    || (!visited.has(id) && (visited.add(id), links.some((edge) => edge.from === id && reaches(edge.to))));
  return !reaches(to);
}

/** The nodes whose routes lead to a node, by client id or authored key. */
export function studioPredecessors(entries: StudioValues["entries"], id: string): StudioValues["entries"] {
  const key = entries.find((entry) => entry.clientId === id)?.key;
  return entries.filter((entry) => Object.values(entry.value.next).some((targets) =>
    studioTargets(targets).some((target) => target === id || target === key)));
}

/** Every node that runs before a node: its predecessors and theirs, nearest first. */
export function studioAncestors(entries: StudioValues["entries"], id: string): StudioValues["entries"] {
  const seen = new Set<string>();
  const order: StudioValues["entries"][number][] = [];
  let frontier = [id];
  while (frontier.length) {
    const next: string[] = [];
    for (const current of frontier) for (const node of studioPredecessors(entries, current)) {
      if (seen.has(node.clientId) || node.clientId === id) continue;
      seen.add(node.clientId);
      order.push(node);
      next.push(node.clientId);
    }
    frontier = next;
  }
  return order;
}

/** One place an input can read from: a node (by key), the current item or the run input, and a path in it. */
export type StudioBindingSource = { from: string; path: readonly string[] };

const SchemaProperties = v.object({ properties: v.optional(v.record(v.string(), v.unknown()), {}) });
function schemaProperties(schema: unknown): Record<string, unknown> {
  const read = v.safeParse(SchemaProperties, schema);
  return read.success ? read.output.properties : {};
}

const SchemaRef = v.object({ $ref: v.string() });
const SchemaDefs = v.object({ $defs: v.optional(v.record(v.string(), v.unknown()), {}) });
/** A schema with a local `$ref` read from its root's `$defs`. */
function resolved(schema: unknown, root: unknown): unknown {
  const ref = v.safeParse(SchemaRef, schema);
  if (!ref.success || !ref.output.$ref.startsWith("#/$defs/")) return schema;
  const defs = v.safeParse(SchemaDefs, root);
  return defs.success ? defs.output.$defs[ref.output.$ref.slice("#/$defs/".length)] : schema;
}

/** The paths of an output schema a binding can name: the whole output, then its fields, nested up to three deep. */
export function studioOutputPaths(schema: unknown, depth = 3): readonly (readonly string[])[] {
  const walk = (node: unknown, prefix: readonly string[]): (readonly string[])[] => prefix.length >= depth ? []
    : Object.entries(schemaProperties(resolved(node, schema))).flatMap(([field, child]) =>
      [[...prefix, field], ...walk(child, [...prefix, field])]);
  return [[], ...walk(schema, [])];
}

/** One input a step declares, as its inspector lists it: the key, its title, and whether it is a named input. */
export type StudioInputRow = { key: string; label: string; named: boolean };

const PropertyTitle = v.object({ title: v.optional(v.string()) });
/** The inputs a step's projected input schema declares, titled from it; the configured `inputs` are marked named. */
export function studioInputRows(inputSchema: unknown, config: unknown, input: unknown): readonly StudioInputRow[] {
  const properties = schemaProperties(inputSchema);
  const named = new Set(studioInputNames(config));
  return studioInputFields(inputSchema, input).map((key) => {
    const title = v.safeParse(PropertyTitle, properties[key]);
    return { key, label: (title.success && title.output.title) || key, named: named.has(key) };
  });
}

/** The configured named inputs of a step: its `inputs` setting. */
const InputNamesProjection = v.object({ inputs: v.optional(v.array(v.unknown()), []) });
export function studioInputNames(config: unknown): readonly string[] {
  const read = v.safeParse(InputNamesProjection, config);
  return read.success ? read.output.inputs.filter((name): name is string => typeof name === "string") : [];
}

/** The input fields a step names: its node's projected input schema's fields (named inputs included), and any
 * already bound, so a binding the contract no longer has can still be cleared. */
export function studioInputFields(inputSchema: unknown, input: unknown): readonly string[] {
  const bound = (studioInputSources(input) ?? []).flatMap((source) => source.field === undefined ? [] : [source.field]);
  return [...new Set([...Object.keys(schemaProperties(inputSchema)), ...bound])];
}

/** How a step's input is declared: the default, field by field (none bound is "no input"), or one whole source. */
export type StudioInputMode = "default" | "fields" | "whole" | "custom";
export function studioInputMode(input: unknown): StudioInputMode {
  if (input === undefined || input === null) return "default";
  const sources = studioInputSources(input);
  if (!sources) return "custom";
  return sources.length === 1 && sources[0]!.field === undefined ? "whole" : "fields";
}

/** The input with one field bound to a source, or unbound when `source` is undefined. */
export function studioBindField(input: unknown, field: string, source: StudioBindingSource | undefined): Record<string, unknown> {
  const fields = studioInputMode(input) === "fields" ? { ...(input as Record<string, unknown>) } : {};
  if (source) fields[field] = studioBinding(source);
  else delete fields[field];
  return fields;
}

/** Give one input field a fixed value: typed text that reads as JSON is kept as that JSON, other text as text. */
export function studioFixField(input: unknown, field: string, text: string): Record<string, unknown> {
  const fields = studioInputMode(input) === "fields" ? { ...(input as Record<string, unknown>) } : {};
  let value: unknown = text;
  try { value = JSON.parse(text); } catch { /* plain text */ }
  fields[field] = { value };
  return fields;
}

/** The binding shape `save_workflow_draft` takes for one source. */
export function studioBinding(source: StudioBindingSource): { from: string; path?: string[] } {
  return source.path.length ? { from: source.from, path: [...source.path] } : { from: source.from };
}

/** One problem a person can act on, addressed to its node's client id or its declaration's path when it has one. */
export type StudioProblem = { node?: string; declaration?: string; message: string };

/** Every retained refusal and live outcome issue, node by node, then by declaration, then the draft-wide ones. */
export function studioProblems(issues: StudioIssues, outcomeIssues: readonly { node: string; message: string }[]): readonly StudioProblem[] {
  return [
    ...Object.entries(issues.nodes).flatMap(([node, fields]) => Object.values(fields).flat().map((message) => ({ node, message }))),
    ...outcomeIssues.map(({ node, message }) => ({ node, message })),
    ...Object.entries(issues.declarations).flatMap(([declaration, messages]) =>
      messages.map((message) => ({ declaration, message }))),
    ...issues.formErrors.map((message) => ({ message })),
  ];
}

/** The node keys the inspector edits; any other key a node carries is listed read-only. */
const EDITED_NODE_KEYS: ReadonlySet<string> = new Set(["step", "label", "config", "next", "input", "body"]);
const EDITED_BODY_KEYS: ReadonlySet<string> = new Set(["step", "config", "input"]);

/** The draft's top-level declarations beside its nodes (results, outcome labels, blocks, ...), by key. */
export function studioDeclarations(values: Pick<StudioValues, "document">): readonly (readonly [string, unknown])[] {
  return Object.entries(values.document).filter(([key]) => key !== "nodes").sort(([a], [b]) => a.localeCompare(b));
}

/** A node's declarations the inspector does not edit (`join`, `outcome_labels`, ...), its body's under `body.`. */
export function studioNodeExtras(node: StudioNode): readonly (readonly [string, unknown])[] {
  const body = node.body;
  return [
    ...Object.entries(node).filter(([key]) => !EDITED_NODE_KEYS.has(key)),
    ...(body ? Object.entries(body).filter(([key]) => !EDITED_BODY_KEYS.has(key)).map(([key, value]) => [`body.${key}`, value] as const) : []),
  ].sort(([a], [b]) => a.localeCompare(b));
}

const same = (left: unknown, right: unknown) => JSON.stringify(left) === JSON.stringify(right);

/**
 * "Overwrite with mine" as a rebase onto the latest draft: its top-level declarations (the Studio edits none)
 * and every node only the other writer changed are theirs; a node only I changed, or added, is mine. A node
 * both changed, or one I changed and they removed (or the reverse), is mine and named in `replaced`, so the
 * person sees what the overwrite takes from the other writer before saving it.
 */
export function studioRebase(base: StudioValues, mine: StudioValues, theirs: StudioValues): {
  values: StudioValues; replaced: readonly string[];
} {
  const baseById = new Map(base.entries.map((entry) => [entry.clientId, entry]));
  const baseKeys = new Set(base.entries.map((entry) => entry.key));
  const theirsByKey = new Map(theirs.entries.map((entry) => [entry.key, entry]));
  const mineIds = new Set(mine.entries.map((entry) => entry.clientId));
  const replaced: string[] = [];
  const entries: StudioValues["entries"] = [];
  // Built here, then handed on read-only.
  const layout: Record<string, GraphEditorLayout[string]> = {};
  for (const entry of mine.entries) {
    const before = baseById.get(entry.clientId);
    const current = before ? theirsByKey.get(before.key) : undefined;
    const minePosition = mine.layout[entry.clientId];
    if (!before) {
      entries.push(entry);
      if (minePosition) layout[entry.clientId] = minePosition;
      continue;
    }
    const mineChanged = entry.key !== before.key || !same(entry.value, before.value);
    const theirsChanged = !current || !same(current.value, before.value);
    if (mineChanged) {
      if (theirsChanged) replaced.push(before.key);
      entries.push(entry);
      if (minePosition) layout[entry.clientId] = minePosition;
    } else if (current) {
      entries.push({ ...entry, value: current.value });
      const theirsPosition = theirs.layout[current.clientId] ?? minePosition;
      if (theirsPosition) layout[entry.clientId] = theirsPosition;
    }
  }
  for (const before of base.entries) {
    const current = theirsByKey.get(before.key);
    if (!mineIds.has(before.clientId) && current && !same(current.value, before.value)) replaced.push(before.key);
  }
  const taken = new Set(entries.map((entry) => entry.key));
  for (const current of theirs.entries) {
    if (baseKeys.has(current.key)) continue;
    if (taken.has(current.key)) { replaced.push(current.key); continue; }
    entries.push(current);
    const position = theirs.layout[current.clientId];
    if (position) layout[current.clientId] = position;
  }
  return { values: { entries, layout, document: theirs.document }, replaced: [...new Set(replaced)].sort() };
}
