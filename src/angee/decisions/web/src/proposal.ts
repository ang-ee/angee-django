import * as v from "valibot";
import { JsonValueSchema } from "@angee/ui";
import { ReferenceSchema } from "./DecisionContext";

const FieldActionsSchema = v.optional(v.record(v.string(), v.pipe(v.strictObject({ set: v.optional(JsonValueSchema),
  choose: v.optional(v.strictObject({ filter: v.optional(v.pipe(v.unknown(), v.check((filter) => !Array.isArray(filter)), v.record(v.string(), JsonValueSchema))),
    initial: v.optional(JsonValueSchema) })),
}), v.check((action) => !(Object.hasOwn(action, "set") && Object.hasOwn(action, "choose"))))), {});

const RecordActionsSchema = v.strictObject({
  model: v.optional(v.pipe(v.string(), v.minLength(1))),
  fields: FieldActionsSchema,
  record: v.optional(v.strictObject({ call: v.pipe(v.string(), v.regex(/^[A-Za-z][A-Za-z0-9_]*$/)), arguments: v.optional(v.record(v.string(), JsonValueSchema), {}) })),
});

/** A record an alternative would create (`Alternative.creates`): the model it creates and its fields; it calls no method. */
const CreateActionsSchema = v.strictObject({ model: v.pipe(v.string(), v.minLength(1)), fields: FieldActionsSchema });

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
  alternatives: v.pipe(v.array(v.pipe(v.strictObject({
    key: v.pipe(v.string(), v.minLength(1)),
    label: v.pipe(v.string(), v.minLength(1)),
    actions: v.optional(v.record(v.string(), RecordActionsSchema), {}),
    outcome: v.pipe(v.string(), v.minLength(1)),
    items: v.optional(v.pipe(v.array(v.union([ShownItemSchema, HiddenItemSchema])),
      v.check((items) => new Set(items.map(({ key }) => key)).size === items.length)), []),
    /** `Alternative.creates`: records the alternative would create, keyed apart from the concerned records. */
    creates: v.optional(v.record(v.string(), CreateActionsSchema), {}),
  }), v.check((alternative) => !Object.keys(alternative.creates).some((key) => Object.hasOwn(alternative.actions, key))))),
  v.minLength(1), v.check((alternatives) => new Set(alternatives.map(({ key }) => key)).size === alternatives.length)),
});

export type Alternative = v.InferOutput<typeof ProposalSchema>["alternatives"][number];
export type RecordActions = v.InferOutput<typeof RecordActionsSchema>;
export type CreateActions = v.InferOutput<typeof CreateActionsSchema>;

/** One record an alternative writes, keyed as an answer's values are: a concerned record's id, or a record-to-create's key. */
export type AlternativeTarget =
  | { readonly id: string; readonly created: false; readonly action: RecordActions }
  | { readonly id: string; readonly created: true; readonly action: CreateActions };

/** `Alternative.targets`: the concerned records an alternative changes, then the records it would create. */
export function alternativeTargets(alternative: Alternative): readonly AlternativeTarget[] {
  return [...Object.entries(alternative.actions).map(([id, action]) => ({ id, action, created: false as const })),
    ...Object.entries(alternative.creates).map(([id, action]) => ({ id, action, created: true as const }))];
}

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
