import * as v from "valibot";
import { DataResourceQuerySchema } from "./query-schema.js";

/** The generated resource wire contract; output types come from these schemas. */
const FieldKindSchema = v.picklist(["scalar", "enum", "relation", "list", "object"]);
const StatusDisplaySchema = v.picklist(["pill", "dot", "text"]);
const OptionalString = v.nullish(v.string());
const Strings = v.pipe(v.array(v.string()), v.readonly());
const MutationArguments = v.pipe(
  v.array(v.object({ name: v.string(), type: v.string() })),
  v.readonly(),
);
const EnumValueSchema = v.looseObject({
  value: v.string(),
  description: OptionalString,
});
const ResourceFieldSchema = v.looseObject({
  name: v.string(),
  kind: FieldKindSchema,
  scalar: OptionalString,
  values: v.optional(v.pipe(v.array(EnumValueSchema), v.readonly())),
  widget: OptionalString,
  currencyField: OptionalString,
  statusDisplay: v.nullish(StatusDisplaySchema),
  readable: v.boolean(),
  aggregatable: v.boolean(),
  creatable: v.boolean(),
  updatable: v.boolean(),
  /**
   * A create-only implementation selector (`ImplClassField(create_only=True)`): its update input
   * carries it, and its model's save allows a change only while the stored key is not registered.
   */
  createOnly: v.optional(v.boolean()),
  requiredOnCreate: v.boolean(),
  nullable: v.optional(v.boolean()),
  /** The backend `TrashMixin` flag: its resource offers the shared trash verbs. */
  trashable: v.optional(v.boolean()),
  /** The backend `ArchiveMixin` flag: default collections hide archived rows. */
  archivable: v.optional(v.boolean()),
  relationModelLabel: OptionalString,
  relationObject: v.nullish(v.boolean()),
});
const Fields = v.pipe(v.array(ResourceFieldSchema), v.readonly());
const MeasureSchema = v.looseObject({ op: v.string(), field: OptionalString, input: OptionalString });
const Measures = v.pipe(v.array(MeasureSchema), v.readonly());
const SelectionPath = v.pipe(
  v.string("must be a string."),
  v.regex(/^[_A-Za-z][_0-9A-Za-z]*(?:\.[_A-Za-z][_0-9A-Za-z]*)*$/, "must be a dotted selection path."),
);
/** Subtitles intentionally expose a closed renderer vocabulary. */
const SubtitleSchema = v.strictObject({
  created: v.nullish(SelectionPath),
  updated: v.nullish(SelectionPath),
  wordCount: v.nullish(SelectionPath),
}, "is not a supported subtitle fact.");
const LinesSchema = v.looseObject({
  field: v.string(),
  modelLabel: v.string(),
  inputType: OptionalString,
  positionField: OptionalString,
  lockField: OptionalString,
  fields: v.optional(Fields),
  defaults: v.optional(v.record(v.string(), v.union([
    v.string(), v.number(), v.boolean(), v.null(),
  ]))),
});
/** Keep extension roots while validating their string/null wire contract. */
const RootsSchema = v.objectWithRest({
  list: OptionalString,
  detail: OptionalString,
  aggregate: OptionalString,
  groups: OptionalString,
  groupsCount: OptionalString,
  create: OptionalString,
  update: OptionalString,
  save: OptionalString,
  delete: OptionalString,
  deletePreview: OptionalString,
  changes: OptionalString,
  /** `<res>_repair_choices(id, field)`: what choosing each implementation sets on one record (a repair). */
  repairChoices: OptionalString,
}, OptionalString);
const TypeNamesSchema = v.objectWithRest({
  query: OptionalString,
  node: OptionalString,
  filter: OptionalString,
  order: OptionalString,
  aggregate: OptionalString,
  grouped: OptionalString,
  groupKey: OptionalString,
  groupBySpec: OptionalString,
  groupOrder: OptionalString,
  having: OptionalString,
  createInput: OptionalString,
  updateInput: OptionalString,
  deletePayload: OptionalString,
}, OptionalString);
const SubjectTypeSchema = v.looseObject({
  type: v.string(),
  relation: OptionalString,
  resource: OptionalString,
});
const GrantableRelationSchema = v.looseObject({
  relation: v.string(),
  /** The label people see where the relation is granted, declared beside the grant on its model. */
  label: v.string(),
  permission: v.string(),
  subjects: v.pipe(v.array(SubjectTypeSchema), v.readonly()),
});
const ResourceSchema = v.looseObject({
  schemaName: v.string(),
  modelLabel: v.string(),
  resourceType: OptionalString,
  subjectField: v.optional(OptionalString),
  grantable: v.optional(v.pipe(v.array(GrantableRelationSchema), v.readonly())),
  appLabel: v.string(),
  modelName: v.string(),
  canonicalLabel: OptionalString,
  /** Model labels of the direct MTI children this schema exposes, sorted; each shares this resource's ids. */
  concreteKinds: v.optional(Strings),
  /** Model labels of the polymorphic edges whose schema declares this type a target, sorted: what its records can carry. */
  recordEdges: v.optional(Strings),
  /** Whether the shared `merge_records` verb serves this resource: its model composes `MergeableMixin`. */
  mergeable: v.optional(v.boolean()),
  /** Whether the provenance `history` surface serves this resource: its model keeps native history. */
  history: v.optional(v.boolean()),
  roots: RootsSchema,
  typeNames: TypeNamesSchema,
  rowModel: v.optional(v.picklist(["client", "server"])),
  recordRepresentation: OptionalString,
  recordSearchFields: v.optional(Strings),
  /** Fields rendered with their native widgets in the record-header facts line. */
  contextFields: v.optional(Strings),
  subtitle: v.nullish(SubtitleSchema),
  implFields: v.optional(Strings),
  capabilities: Strings,
  fields: v.optional(Fields),
  query: DataResourceQuerySchema,
  aggregateFields: Strings,
  aggregateMeasures: v.optional(Measures),
  defaultMeasures: v.optional(Measures),
  createFields: v.optional(Strings),
  updateFields: v.optional(Strings),
  requiredCreateFields: v.optional(Strings),
  createArguments: v.optional(MutationArguments),
  updateArguments: v.optional(MutationArguments),
  saveArguments: v.optional(MutationArguments),
  revisionFields: v.optional(Strings),
  linesResource: v.nullish(LinesSchema),
});
// Anchor the resource output at the envelope boundary so published declarations
// reuse its inferred contract instead of expanding the whole schema graph again.
const ResourceWireSchema: v.GenericSchema<unknown, DataResourceMetadata> = ResourceSchema;
const SchemaMetadataSchema = v.looseObject({
  angee: v.nullish(v.looseObject({
    resources: v.nullish(v.pipe(v.array(ResourceWireSchema), v.readonly())),
  })),
});

export type ModelFieldKind = v.InferOutput<typeof FieldKindSchema>;
export type StatusDisplay = v.InferOutput<typeof StatusDisplaySchema>;
export type ModelEnumValueMetadata = v.InferOutput<typeof EnumValueSchema>;
export type DataResourceFieldMetadata = v.InferOutput<typeof ResourceFieldSchema>;
export type DataResourceAggregateMeasureMetadata = v.InferOutput<typeof MeasureSchema>;
export type DataResourceSubtitleMetadata = v.InferOutput<typeof SubtitleSchema>;
export type DataResourceLinesMetadata = v.InferOutput<typeof LinesSchema>;
export type DataResourceRootMetadata = v.InferOutput<typeof RootsSchema>;
export type DataResourceTypeMetadata = v.InferOutput<typeof TypeNamesSchema>;
export type DataResourceSubjectType = v.InferOutput<typeof SubjectTypeSchema>;
export type DataResourceGrantableRelation = v.InferOutput<typeof GrantableRelationSchema>;
export type DataResourceMetadata = v.InferOutput<typeof ResourceSchema>;
export type AngeeSchemaMetadata = v.InferOutput<typeof SchemaMetadataSchema>;

/** Parse generated metadata once, preserving extension facts and issue paths. */
export function defineAngeeSchemaMetadata(metadata: unknown): AngeeSchemaMetadata {
  const result = v.safeParse(SchemaMetadataSchema, metadata);
  if (result.success) return result.output;
  const issue = result.issues[0];
  const path = issue.path?.map(({ key }) => typeof key === "number" ? `[${key}]` : `.${String(key)}`).join("") ?? "";
  throw new Error(`schema metadata${path} ${issue.message}`);
}
