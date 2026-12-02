import type { ComponentType, ReactNode } from "react";
import type { DataResourceQuery, QueryFilter } from "@angee/metadata";
import type { AuthoredMutateOptions } from "@angee/refine";
import type { ResourceListSnapshot } from "../views/resource/resource-view-surface";
import * as v from "valibot";

import { JsonValueSchema, type JsonObject } from "../widgets/json-value";

/**
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export const DASHBOARD_SCHEMA_VERSION = 1 as const;

/**
 * @kind token
 */
export const DASHBOARD_LIMITS = {
  columns: { min: 1, max: 24 },
  widgets: 100,
  snapshotBytes: 256 * 1024,
  widgetHeight: 100,
  layoutRows: 1_000,
  rowResults: 100,
  seriesBuckets: 500,
  displayTopN: { min: 1, max: 20 },
} as const;

const PositiveInteger = v.pipe(v.number(), v.integer(), v.minValue(1));
const NonNegativeInteger = v.pipe(v.number(), v.integer(), v.minValue(0));

const DashboardTargetSchema = v.variant("scope", [
  v.strictObject({ scope: v.literal("addon"), key: v.pipe(v.string(), v.minLength(1)) }),
  v.strictObject({ scope: v.literal("resource"), key: v.pipe(v.string(), v.minLength(1)) }),
  v.strictObject({ scope: v.literal("personal"), id: v.pipe(v.string(), v.minLength(1)) }),
]);

const DashboardRefreshSchema = v.variant("mode", [
  v.strictObject({ mode: v.literal("live") }),
  v.strictObject({
    mode: v.literal("interval"),
    seconds: v.pipe(PositiveInteger, v.maxValue(3_600), v.minValue(5)),
  }),
  v.strictObject({ mode: v.literal("manual") }),
]);

const WidgetMeasureSchema = v.strictObject({
  op: v.picklist(["count", "sum", "avg", "min", "max"]),
  field: v.optional(v.pipe(v.string(), v.minLength(1))),
});

const WidgetSourceSchema = v.strictObject({
  resource: v.pipe(v.string(), v.minLength(1)),
  filter: v.optional(v.record(v.string(), JsonValueSchema)),
  groups: v.optional(v.array(v.strictObject({
    field: v.pipe(v.string(), v.minLength(1)),
    granularity: v.optional(v.pipe(v.string(), v.minLength(1))),
  }))),
  sort: v.optional(v.array(v.strictObject({
    field: v.pipe(v.string(), v.minLength(1)),
    direction: v.picklist(["ASC", "DESC"]),
  }))),
  measure: v.optional(WidgetMeasureSchema),
  fields: v.optional(v.array(v.pipe(v.string(), v.minLength(1)))),
  limit: v.optional(v.pipe(PositiveInteger, v.maxValue(DASHBOARD_LIMITS.rowResults))),
  refresh: v.optional(DashboardRefreshSchema),
});

const WidgetDataSpecSchema = v.variant("shape", [
  v.strictObject({ shape: v.literal("value"), source: WidgetSourceSchema }),
  v.strictObject({ shape: v.literal("series"), source: WidgetSourceSchema }),
  v.strictObject({ shape: v.literal("rows"), source: WidgetSourceSchema }),
  v.strictObject({ shape: v.literal("resourceView"), preset: v.pipe(v.string(), v.minLength(1)) }),
  v.strictObject({
    shape: v.literal("none"),
    binding: v.optional(v.strictObject({
      dashboardKey: v.pipe(v.string(), v.minLength(1)),
      widgetId: v.pipe(v.string(), v.minLength(1)),
    })),
  }),
]);

/** Ordered row columns use the same dotted paths as the widget source fields.
 * @kind null
 * @reason Schema infrastructure: validates serialized runtime contracts.
 */
export const WidgetColumnsSchema = v.pipe(
  v.array(v.strictObject({
    path: v.pipe(v.string(), v.minLength(1)),
    label: v.optional(v.pipe(v.string(), v.minLength(1))),
  })),
  v.minLength(1),
  v.rawCheck(({ dataset, addIssue }) => {
    if (!dataset.typed) return;
    const paths = new Set<string>();
    dataset.value.forEach((column, index) => {
      if (paths.has(column.path)) {
        addIssue({
          message: "Row column paths must be unique.",
          path: [
            { type: "array", origin: "value", input: dataset.value, key: index, value: column },
            { type: "object", origin: "value", input: column, key: "path", value: column.path },
          ],
        });
      }
      paths.add(column.path);
    });
  }),
);

/** Decode optional row columns without revalidating the enclosing snapshot.
 * @kind null
 * @reason Codec and transport infrastructure: translates runtime data and addresses.
 */
export function widgetColumns(spec: { options: JsonObject }) {
  return v.safeParse(v.optional(WidgetColumnsSchema), spec.options.columns);
}

/** A readable scope row authorizes listing, independently of the widget's results. */
/** Who sees a widget: a container the reader must read, named through the resource that declares
 *  the scope — e.g. `{ resource: "projects.Task", key: "queue__slug", value: "<slug>" }`, never the
 *  container's own model.
 * @kind null
 * @reason Schema infrastructure: validates serialized runtime contracts.
 */
export const WidgetVisibilitySchema = v.strictObject({
  resource: v.pipe(v.string(), v.minLength(1)),
  key: v.pipe(v.string(), v.minLength(1)),
  value: v.pipe(v.string(), v.minLength(1)),
});
export type WidgetVisibility = v.InferOutput<typeof WidgetVisibilitySchema>;

/**
 * @kind null
 * @reason Schema infrastructure: validates serialized runtime contracts.
 */
export const WidgetSpecSchema = v.pipe(v.strictObject({
  schemaVersion: v.literal(DASHBOARD_SCHEMA_VERSION),
  id: v.pipe(v.string(), v.minLength(1)),
  definitionRef: v.optional(v.pipe(v.string(), v.minLength(1))),
  kind: v.pipe(v.string(), v.minLength(1)),
  kindVersion: PositiveInteger,
  title: v.string(),
  visibility: v.optional(WidgetVisibilitySchema),
  data: WidgetDataSpecSchema,
  options: v.record(v.string(), JsonValueSchema),
  x: NonNegativeInteger,
  y: NonNegativeInteger,
  w: PositiveInteger,
  h: v.pipe(PositiveInteger, v.maxValue(DASHBOARD_LIMITS.widgetHeight)),
  isArchived: v.boolean(),
}), v.rawCheck(({ dataset, addIssue }) => {
  if (!dataset.typed) return;
  const widget = dataset.value;
  if (widget.kind === "authored" && (widget.data.shape !== "none" || !widget.data.binding)) {
    addIssue({
      message: "Authored widgets require a binding and no data source.",
      path: [{ type: "object", origin: "value", input: widget, key: "data", value: widget.data }],
    });
  }
  if (widget.data.shape === "resourceView" && (
    typeof widget.options.fullViewRoute !== "string" || !widget.options.fullViewRoute.trim()
  )) {
    addIssue({ message: "Resource-view widgets require options.fullViewRoute.", path: [
      { type: "object", origin: "value", input: widget, key: "options", value: widget.options },
      { type: "object", origin: "value", input: widget.options, key: "fullViewRoute", value: widget.options.fullViewRoute },
    ] });
  }
  if (widget.isArchived || !("columns" in widget.options)) return;
  const optionsPath: [v.ObjectPathItem, v.ObjectPathItem] = [
    { type: "object", origin: "value", input: widget, key: "options", value: widget.options },
    { type: "object", origin: "value", input: widget.options, key: "columns", value: widget.options.columns },
  ];
  if (widget.data.shape !== "rows") {
    addIssue({ message: "options.columns is only valid for row widgets.", path: optionsPath });
    return;
  }
  const columns = widgetColumns(widget);
  if (!columns.success) {
    for (const issue of columns.issues) {
      addIssue({
        input: issue.input,
        expected: issue.expected ?? undefined,
        received: issue.received,
        message: issue.message,
        path: [...optionsPath, ...(issue.path ?? [])],
      });
    }
    return;
  }
  // Omitted source.fields selects the resource's native identity. Only the
  // server query validator knows that resource-specific default at this boundary.
  const fields = widget.data.source.fields;
  const declared = columns.output;
  if (!fields || !declared) return;
  declared.forEach((column, index) => {
    if (!fields.includes(column.path)) {
      addIssue({
        message: `Column "${column.path}" must be selected in source.fields.`,
        path: [
          ...optionsPath,
          { type: "array", origin: "value", input: declared, key: index, value: column },
          { type: "object", origin: "value", input: column, key: "path", value: column.path },
        ],
      });
    }
  });
}));

/**
 * @kind null
 * @reason Schema infrastructure: validates serialized runtime contracts.
 */
export const DashboardSnapshotSchema = v.strictObject({
  schemaVersion: v.literal(DASHBOARD_SCHEMA_VERSION),
  columns: v.pipe(
    PositiveInteger,
    v.minValue(DASHBOARD_LIMITS.columns.min),
    v.maxValue(DASHBOARD_LIMITS.columns.max),
  ),
  widgets: v.pipe(v.array(WidgetSpecSchema), v.maxLength(DASHBOARD_LIMITS.widgets)),
});

export type DashboardTarget = v.InferOutput<typeof DashboardTargetSchema>;
export type WidgetSource = v.InferOutput<typeof WidgetSourceSchema>;
export type WidgetDataSpec = v.InferOutput<typeof WidgetDataSpecSchema>;
export type WidgetColumn = v.InferOutput<typeof WidgetColumnsSchema>[number];
export type WidgetSpec = v.InferOutput<typeof WidgetSpecSchema>;
export type DashboardSnapshot = v.InferOutput<typeof DashboardSnapshotSchema>;
export type WidgetDataShape = WidgetDataSpec["shape"];

export interface DashboardDefinition {
  key: string;
  title: string;
  revision: string;
  /** Display the declared layout without offering layout edits. */
  editable?: boolean;
  /** Fill the page body with the sole, unarchived widget of a locked declaration. Defaults to a grid. */
  presentation?: "page" | "grid";
  columns?: number;
  resource?: string;
  widgets: readonly WidgetSpec[];
  routeName?: string;
  /** Code-only components for shape=none widgets, keyed by stable widget id. */
  authored?: Readonly<Record<string, ComponentType>>;
  /** Code-only list declarations keyed by the shipped resource-view preset they host. */
  views?: Readonly<Record<string, ComponentType<HostedResourceViewProps>>>;
}

export interface HostedResourceViewProps {
  /** Forward this to the standard List's onListStateChange. */
  onListStateChange: (state: ResourceListSnapshot) => void;
  /** Compact chrome: no view switcher, column chooser or selection. */
  presentation: "embedded";
  scope: "inherit";
  /** The widget owns the heading and count; `options.pager` can enable the list's native pager. */
  chrome: { heading: false; search: true; pager: boolean };
}

export interface DashboardCapabilities {
  canEdit: boolean;
  canReset: boolean;
  canTrash: boolean;
}

export type DashboardLoadState = { capabilities: DashboardCapabilities } & (
  | { status: "loading" }
  | { status: "absent" }
  | { status: "forbidden"; message?: string }
  | { status: "unavailable"; message?: string }
  | { status: "error"; error: Error }
  | {
      status: "ready";
      snapshot: DashboardSnapshot;
      persistedId: string;
      revision: number;
      name: string;
      description?: string;
      declarationRevision: string;
    });

export interface DashboardSaveCommand {
  target: DashboardTarget;
  persistedId: string | null;
  expectedRevision: number | null;
  declarationRevision?: string;
  name?: string;
  description?: string;
  snapshot: DashboardSnapshot;
}

export interface DashboardSaveResult {
  persistedId: string;
  revision: number;
  snapshot: DashboardSnapshot;
  capabilities: DashboardCapabilities;
}

export interface DashboardSummary {
  id: string;
  target: DashboardTarget;
  title: string;
  description?: string;
  owner?: string;
  resources: readonly string[];
  presets?: readonly string[];
  revision: number;
  customized: boolean;
  available: boolean;
  capabilities: DashboardCapabilities;
}

/**
 * A dashboard's store operations. A write takes the caller's `AuthoredMutateOptions` for its
 * authored call, so a surface that renders the failure itself (`MutationDialog`) raises no toast besides.
 */
export interface DashboardStoreBinding {
  state: DashboardLoadState;
  reload: () => Promise<void>;
  save: (command: DashboardSaveCommand, options?: AuthoredMutateOptions) => Promise<DashboardSaveResult>;
  reset: (target: DashboardTarget, persistedId: string, expectedRevision: number) => Promise<void>;
  createPersonal: (
    input: { name: string; description?: string; idempotencyKey: string },
    options?: AuthoredMutateOptions,
  ) => Promise<DashboardSaveResult>;
  duplicate: (target: DashboardTarget, input: { name: string; idempotencyKey: string; snapshot: DashboardSnapshot }) => Promise<DashboardSaveResult>;
}

export interface DashboardCatalogueBinding {
  summaries: readonly DashboardSummary[];
  loading: boolean;
  error: Error | null;
  refresh: () => void;
  createPersonal: DashboardStoreBinding["createPersonal"];
}

export interface DashboardStore {
  useDashboard: (target: DashboardTarget) => DashboardStoreBinding;
  useCatalogue: () => DashboardCatalogueBinding;
  /** Actor-scoped policy answers; missing or pending answers never mount gated widgets. */
  useWidgetVisibility?: (policies: readonly WidgetVisibility[]) => {
    allowed: readonly boolean[];
    loading: boolean;
    error: Error | null;
  };
}

export interface DashboardWidgetData {
  value: number | null;
  count?: number | null;
  series: readonly { key: string; label: string; value: number }[];
  rows: readonly Record<string, unknown>[];
  queryFields: DataResourceQuery["fields"];
  identity: DataResourceQuery["identity"] | null;
  fetching: boolean;
  error: Error | null;
  live: boolean;
  updatedAt: number | null;
  refetch: () => void;
}

export interface DashboardPageScope {
  resource: string;
  filter?: QueryFilter;
}

export interface DashboardWidgetRenderProps {
  spec: WidgetSpec;
  data: DashboardWidgetData;
  /** Defaults to embedded. Only a page widget owns route and shell pane state. */
  presentation?: "page" | "embedded";
  authored?: ReactNode;
  titleId?: string;
  onCountChange?: (count: number | null) => void;
  hostedView?: ComponentType<HostedResourceViewProps>;
  /** Immutable page scope for a hosted resource view, matched by its declared resource. */
  pageScope?: DashboardPageScope;
}

export interface DashboardWidgetKind {
  id: string;
  contributionId: string;
  version: number;
  label: string;
  shape: WidgetDataShape;
  defaultSize: { w: number; h: number };
  minSize: { w: number; h: number };
  Component: ComponentType<DashboardWidgetRenderProps>;
  /** Catalogue section for a source-free, independently mountable widget. */
  pickerSection?: string;
  replaces?: string;
}

export interface DashboardRegistry {
  definitions: Readonly<Record<string, DashboardDefinition>>;
  resourceDefaults: Readonly<Record<string, string>>;
  widgetKinds: Readonly<Record<string, DashboardWidgetKind>>;
  store: DashboardStore | null;
}

/**
 * Resolve the code declaration for an addon or resource dashboard.
 * @kind null
 * @reason Runtime lookup of declarations.
 */
export function dashboardDefinitionForTarget(registry: DashboardRegistry, target: DashboardTarget): DashboardDefinition | undefined {
  if (target.scope === "addon") return registry.definitions[target.key];
  if (target.scope === "resource") {
    const key = registry.resourceDefaults[target.key];
    return key ? registry.definitions[key] : undefined;
  }
  return undefined;
}

/**
 * Validate and materialize the baseline used at composition and by direct dashboard hosts.
 * @kind null
 * @reason Codec and transport infrastructure: validates and translates declarations.
 */
export function dashboardDefinitionSnapshot(definition: DashboardDefinition): DashboardSnapshot {
  if (definition.presentation === "page" && (
    definition.editable !== false || definition.widgets.length !== 1 || definition.widgets[0]?.isArchived
  )) {
    throw new Error(`Page dashboard "${definition.key}" must be locked and declare exactly one unarchived widget.`);
  }
  return parseDashboardSnapshot({
    schemaVersion: DASHBOARD_SCHEMA_VERSION,
    columns: definition.columns ?? 12,
    widgets: definition.widgets.map((widget) => ({
      ...widget,
      definitionRef: widget.definitionRef ?? widget.id,
    })),
  });
}

/**
 * @kind null
 * @reason Codec and transport infrastructure: translates runtime data and addresses.
 */
export function parseDashboardSnapshot(value: unknown): DashboardSnapshot {
  const result = v.safeParse(DashboardSnapshotSchema, value);
  if (!result.success) {
    const issue = result.issues[0];
    const path = issue.path?.map(({ key }) => `[${String(key)}]`).join("") ?? "";
    throw new Error(`Invalid dashboard snapshot${path}: ${issue.message}`);
  }
  const encoded = JSON.stringify(result.output);
  if (new TextEncoder().encode(encoded).byteLength > DASHBOARD_LIMITS.snapshotBytes) {
    throw new Error(`Dashboard snapshot exceeds ${DASHBOARD_LIMITS.snapshotBytes} bytes.`);
  }
  validateDashboardLayout(result.output);
  return result.output;
}

function validateDashboardLayout(snapshot: DashboardSnapshot): void {
  const ids = new Set<string>();
  const active = snapshot.widgets.filter((widget) => !widget.isArchived);
  for (const widget of snapshot.widgets) {
    if (ids.has(widget.id)) throw new Error(`Duplicate dashboard widget id "${widget.id}".`);
    ids.add(widget.id);
    if (widget.x + widget.w > snapshot.columns) {
      throw new Error(`Widget "${widget.id}" extends beyond the dashboard columns.`);
    }
    if (widget.y + widget.h > DASHBOARD_LIMITS.layoutRows) {
      throw new Error(`Widget "${widget.id}" extends beyond the dashboard row limit.`);
    }
  }
  for (let leftIndex = 0; leftIndex < active.length; leftIndex += 1) {
    const left = active[leftIndex]!;
    for (let rightIndex = leftIndex + 1; rightIndex < active.length; rightIndex += 1) {
      const right = active[rightIndex]!;
      const overlaps = left.x < right.x + right.w
        && right.x < left.x + left.w
        && left.y < right.y + right.h
        && right.y < left.y + left.h;
      if (overlaps) throw new Error(`Dashboard widgets "${left.id}" and "${right.id}" overlap.`);
    }
  }
}
