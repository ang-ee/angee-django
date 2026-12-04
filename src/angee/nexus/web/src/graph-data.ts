import {
  type GraphViewEdge,
  type GraphViewEdgeStyle,
  type GraphViewNode,
  graphNodeStyle,
} from "@angee/ui";
import * as v from "valibot";

const NodeKindSchema = v.picklist(["root", "party", "circle", "identity", "relationship_target"]);
export type NodeKind = v.InferOutput<typeof NodeKindSchema>;
export type EdgeKind =
  | "tie_weak"
  | "tie_medium"
  | "tie_strong"
  | "tie_fading"
  | "relationship"
  | "membership"
  | "identity";

const RecordPointerSchema = v.pipe(
  v.object({
    model: v.pipe(v.string(), v.nonEmpty()),
    record_id: v.pipe(v.string(), v.nonEmpty()),
  }),
  v.transform(({ model, record_id }) => ({ model, id: record_id })),
);
type RecordPointer = v.InferOutput<typeof RecordPointerSchema>;
type PartyRecordPointer = RecordPointer & { model: "parties.Person" | "parties.Organization" | "parties.Party" };
const NodeMetaSchema = v.object({
  cadence: v.fallback(v.optional(v.object({ cadence_days: v.optional(v.number()) })), undefined),
});
const EdgeMetaSchema = v.object({
  gravity: v.fallback(v.optional(v.number()), undefined),
  is_fading: v.fallback(v.optional(v.boolean()), undefined),
  kind_name: v.fallback(v.optional(v.string()), undefined),
  kind_inverse_name: v.fallback(v.optional(v.string()), undefined),
});
type NodeMeta = v.InferOutput<typeof NodeMetaSchema> & { record?: RecordPointer };
type EdgeMeta = v.InferOutput<typeof EdgeMetaSchema> & { record?: RecordPointer };

function recordPointer(value: unknown): RecordPointer | undefined {
  const parsed = v.safeParse(RecordPointerSchema, value);
  return parsed.success ? parsed.output : undefined;
}

export type NexusNode = GraphViewNode<NodeKind, NodeMeta> & { title: string };
export type NexusEdge = GraphViewEdge<EdgeKind, EdgeMeta>;

export const nodeStyles = {
  root: graphNodeStyle("var(--brand)", "brand", { background: "var(--brand-soft)", width: 190, height: 78 }),
  party: graphNodeStyle("var(--border-subtle)", "neutral", { width: 190, height: 78 }),
  circle: graphNodeStyle("var(--purple)", "brand", { background: "var(--purple-soft)", width: 190, height: 78 }),
  identity: graphNodeStyle("var(--info)", "info", { background: "var(--info-soft)", width: 190, height: 78 }),
  relationship_target: graphNodeStyle("var(--border-strong)", "neutral", { width: 190, height: 78 }),
};

export const edgeStyles = {
  tie_weak: { stroke: "var(--border-strong)", strokeWidth: 1 },
  tie_medium: { stroke: "var(--brand)", strokeWidth: 2 },
  tie_strong: { stroke: "var(--brand)", strokeWidth: 4 },
  tie_fading: { stroke: "var(--warning)", strokeWidth: 3 },
  relationship: { stroke: "var(--success)", strokeWidth: 2 },
  membership: { stroke: "var(--purple)", strokeWidth: 1.5 },
  identity: { stroke: "var(--info)", strokeWidth: 1 },
} satisfies Record<EdgeKind, GraphViewEdgeStyle>;

export function graphNodes(value: unknown): NexusNode[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item) => {
    if (!isObject(item) || typeof item.id !== "string") return [];
    const kind = v.safeParse(NodeKindSchema, item.kind);
    if (!kind.success) return [];
    const meta = v.safeParse(NodeMetaSchema, item.meta);
    return [{
      id: item.id,
      kind: kind.output,
      title: typeof item.title === "string" ? item.title : item.id,
      code: typeof item.code === "string" ? item.code : undefined,
      detail: typeof item.detail === "string" ? item.detail : undefined,
      meta: meta.success ? { ...meta.output, record: recordPointer(item.meta) } : undefined,
    }];
  });
}

export function graphEdges(value: unknown): NexusEdge[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((item) => {
    if (!isObject(item) || typeof item.id !== "string" || typeof item.source !== "string" || typeof item.target !== "string") return [];
    const parsed = v.safeParse(EdgeMetaSchema, item.meta);
    const meta = parsed.success ? { ...parsed.output, record: recordPointer(item.meta) } : undefined;
    return [{
      id: item.id,
      source: item.source,
      target: item.target,
      kind: edgeKind(typeof item.kind === "string" ? item.kind : "", meta),
      label: typeof item.label === "string" || typeof item.label === "number" ? String(item.label) : undefined,
      meta,
    }];
  });
}

export function isPartyRecord(record: RecordPointer | undefined): record is PartyRecordPointer {
  return record?.model === "parties.Person" || record?.model === "parties.Organization" || record?.model === "parties.Party";
}

function edgeKind(kind: string, meta: EdgeMeta | undefined): EdgeKind {
  if (kind === "tie") {
    if (meta?.is_fading) return "tie_fading";
    const gravity = typeof meta?.gravity === "number" ? meta.gravity : 0;
    if (gravity >= 4) return "tie_strong";
    if (gravity >= 1.5) return "tie_medium";
    return "tie_weak";
  }
  if (kind === "relationship" || kind === "membership" || kind === "identity") return kind;
  return "relationship";
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}
