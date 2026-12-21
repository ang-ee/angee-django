import * as v from "valibot";
import { JsonValueSchema } from "@angee/ui";
import { ReferenceSchema } from "./DecisionContext";

const RecordActionsSchema = v.strictObject({
  model: v.optional(v.pipe(v.string(), v.minLength(1))),
  fields: v.optional(v.record(v.string(), v.pipe(v.strictObject({ set: v.optional(JsonValueSchema),
    choose: v.optional(v.strictObject({ filter: v.optional(v.pipe(v.unknown(), v.check((filter) => !Array.isArray(filter)), v.record(v.string(), JsonValueSchema))) })),
  }), v.check((action) => !(Object.hasOwn(action, "set") && Object.hasOwn(action, "choose"))))), {}),
  record: v.optional(v.strictObject({ call: v.pipe(v.string(), v.regex(/^[A-Za-z][A-Za-z0-9_]*$/)), arguments: v.optional(v.record(v.string(), JsonValueSchema), {}) })),
});

const ItemKeySchema = v.pipe(v.string(), v.minLength(1));
/** `OfferedItem`: a record, or a typed item its asker names, that the answerer may select. */
const ShownItemSchema = v.pipe(v.strictObject({
  key: ItemKeySchema,
  record: v.nullish(ReferenceSchema, null),
  type: v.optional(v.string(), ""),
  label: v.optional(v.string(), ""),
  evidence: v.optional(v.array(ReferenceSchema), []),
}), v.check((item) => item.record !== null || item.label.trim() !== ""));
/** An offered item its reader may not read: its key alone (`Decision.proposal_for`). It cannot be selected. */
const HiddenItemSchema = v.strictObject({ key: ItemKeySchema });
export type OfferedItem = v.InferOutput<typeof ShownItemSchema> | v.InferOutput<typeof HiddenItemSchema>;
export type ShownItem = v.InferOutput<typeof ShownItemSchema>;

/** Whether the reader is shown what `item` is; a hidden item is its key alone. */
export function isShownItem(item: OfferedItem): item is ShownItem {
  return "label" in item;
}

export const VerdictValuesSchema = v.record(v.string(), v.record(v.string(), JsonValueSchema));
/** `verdict_items`: each chosen alternative that offers items, mapped to the keys its answerer selected. */
export const VerdictItemsSchema = v.record(v.string(), v.array(v.string()));

/** Alternatives are the sole source of labels, changes, offered items and continuation outcomes. */
export const ProposalSchema = v.strictObject({
  multiple: v.optional(v.boolean(), false),
  alternatives: v.pipe(v.array(v.strictObject({
    key: v.pipe(v.string(), v.minLength(1)),
    label: v.pipe(v.string(), v.minLength(1)),
    actions: v.optional(v.record(v.string(), RecordActionsSchema), {}),
    outcome: v.pipe(v.string(), v.minLength(1)),
    items: v.optional(v.pipe(v.array(v.union([ShownItemSchema, HiddenItemSchema])),
      v.check((items) => new Set(items.map(({ key }) => key)).size === items.length)), []),
  })), v.minLength(1), v.check((alternatives) => new Set(alternatives.map(({ key }) => key)).size === alternatives.length)),
});

export function decisionFieldMarks(decisions: readonly { is_open: boolean | null; proposal: unknown }[], recordId: string) {
  const marks: { field: string }[] = [];
  for (const decision of decisions) {
    if (!decision.is_open) continue;
    const parsed = v.safeParse(ProposalSchema, decision.proposal);
    if (parsed.success) {
      for (const alternative of parsed.output.alternatives) {
        for (const field of Object.keys(alternative.actions[recordId]?.fields ?? {})) {
          if (!marks.some((mark) => mark.field === field))
            marks.push({ field });
        }
      }
    }
  }
  return marks;
}
