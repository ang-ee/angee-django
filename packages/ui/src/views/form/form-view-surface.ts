import * as React from "react";
import { get, useWatch } from "react-hook-form";
import { developmentMode } from "../../lib/development-mode";
import { useLatestRef } from "../../lib/use-latest-ref";
import {
  resourceLifecycle,
  canDeleteRecord,
  lineReadSelectionPaths,
  modelFieldForPath,
  refineResourceName,
  relationRepresentationForPath,
  useModelMetadata,
  useSchemaFieldMetadata,
  type DataResourceMetadata,
  type ModelMetadata,
  type Row,
} from "@angee/metadata";
import { refineFieldsFromPaths } from "@angee/refine";
import { useOne } from "@refinedev/core";

import {
  EMPTY_CONTAINERS, composedContainerChildren, modelChain, useAppRuntime, useContainer, useDeveloperMode,
} from "../../runtime";
import { useUiT, type UiTranslate } from "../../i18n";
import {
  hasDirectPageElement,
  hasPageField,
  isRelationListField,
  pageChildren,
  pageElementKind,
  parsePageActions,
  parsePageFields,
  parsePageGroups,
  parsePageTabs,
  type FieldDescriptor,
  type GroupDescriptor,
  type TabDescriptor,
  type TabLabel,
} from "../page";
import {
  fieldsWithMetadataDefaults,
  relationFieldInfoForDescriptor,
  relationListFieldInfo,
  type RelationFieldInfo,
} from "../resource/model-metadata-defaults";
import { repairChoosable } from "../resource/implementation-fields";
import { useRepairChoicesOperation } from "../resource/resource-operations";
import type { RecordActionDescriptor, RecordDeleteAction } from "./RecordActionBar";
import { useArchiveActions } from "../resource/archive";
import { useTrashActions } from "../resource/trash";
import { displayedRailGroups, recordRailGroups, visibleRecordRailGroups, type RecordRailGroupProps } from "./form-view-rail";
import { rowDependentChildren, useContainerAdmission } from "./container-admission";
import { resolveFieldLabels, resolveGroupLabels } from "./field-labels";
import {
  addFieldSelection,
  displayedFormFields,
  EDITABLE_LINES_SECTION,
  fieldErrorMessages,
  flattenedFormFields,
  formDisplaysGroup,
  formFieldLabel,
  formSections,
  formViewFieldLayout,
  isEmptySection,
  recordRepresentationValue,
  recordSubtitleParts,
  titleText,
  withModeLockedFields,
  visibleSections,
  type FormSectionModel,
} from "./form-view-model";
import {
  useFormViewRecordChrome,
  type FormViewRecordChromeSurface,
} from "./use-form-view-record-chrome";
import {
  useFormViewSave,
  type FormSubmit,
  type FormViewAcknowledgedSource,
  type FormViewSaveSurface,
} from "./use-form-view-save";

export type {
  FormNextSave,
  FormSubmit,
  FormSubmitAcknowledgement,
  FormSubmitContext,
  FormViewAcknowledgedSource,
} from "./use-form-view-save";
export { acknowledgeFormSubmit } from "./use-form-view-save";

export type RecordPresentation = "document" | "workspace";

export interface RecordFieldFocusOptions {
  /** The pane holding the field; a sheet field, one in the trailing lines or one a pane group declares needs none. */
  recordTabId?: string;
}

/** One pane beneath the sheet: the trailing editable lines, a pane group or a saved-record tab. */
export interface FormViewPane {
  id: string;
  label: TabLabel;
  icon?: React.ReactNode;
  badge?: React.ReactNode;
}

export interface RecordPanelContext {
  recordId: string;
  reload: () => void;
  form: FormViewSaveSurface;
  /**
   * Bring one registered RHF field into sight and focus it: select the pane holding it (see
   * `RecordFieldFocusOptions`), open a collapsed section holding it, and focus its control once
   * that pane is the selected one.
   */
  focusField: (path: string, options?: RecordFieldFocusOptions) => void;
  /**
   * The text of the label the form shows for its field `name`, so a pane that reports on a field
   * names it as the form does: undefined for a field the form does not hold, one it shows without
   * a label, or one whose label is not text.
   */
  fieldLabel: (name: string) => string | undefined;
}

export interface RecordToolbarContext {
  recordId: string | null;
  record: Row | null;
  patchRecord: (patch: Record<string, unknown>) => void;
  reload: () => void;
  form: FormViewSaveSurface;
}

export interface RecordTabDescriptor {
  id: string;
  label: TabLabel;
  /**
   * Fill the content area beneath the sheet and the pane strip. The pane is a flex
   * column, so its content fills it with `flex-1`.
   */
  presentation?: "full-bleed";
  icon?: React.ReactNode;
  /** Rendered as a `Tabs.Count` beside the label (a count, a status dot). */
  badge?: React.ReactNode;
  /** Active lets a retained panel suspend queries and shell publications. */
  render: (context: RecordPanelContext & { active: boolean }) => React.ReactNode;
  /** Shown only while the loaded record and the form's resource satisfy it; absent until the record loads. */
  visibleWhen?: (record: Row, resource: DataResourceMetadata | null) => boolean;
  /**
   * Keep the panel's React state and effects mounted while inactive. Base UI
   * mounts it eagerly; render receives active=false and must suspend its reads
   * and shell publications explicitly. Persistent effects such as unsaved-edit
   * navigation guards remain mounted. This differs from React Activity, which
   * tears down hidden effects, including those guards.
   */
  keepMounted?: boolean;
}

export interface UseFormViewSurfaceProps {
  resource: string;
  id?: string | null;
  /** Lock fields and generated CRUD; explicitly declared custom actions remain available. */
  readOnly?: boolean;
  fields?: readonly FieldDescriptor[];
  groups?: readonly GroupDescriptor[];
  children?: React.ReactNode;
  actions?: readonly RecordActionDescriptor[];
  returning?: readonly string[];
  /** Override the resource metadata fields rendered in the header facts line. */
  contextFields?: readonly string[];
  defaultValues?: Record<string, unknown>;
  acknowledgedSource?: FormViewAcknowledgedSource;
  onSaved?: (row: Row) => void;
  /** Called after the native trash action succeeds, for example to close a routed record. */
  onTrashed?: () => void;
  submit?: FormSubmit;
  createSubmit?: FormSubmit;
  /** Additional model caches refreshed after an accepted save. */
  invalidateModels?: readonly string[];
  /** Read-only policy evaluated on the saved record, never on the local draft. */
  readOnlyWhen?: (record: Row) => boolean;
  /** Called before a native field owner applies the first value in an interaction. */
  onFieldInteractionStart?: (path: string) => void;
  /** Called when that native field interaction is complete. */
  onFieldInteractionCommit?: (path: string) => void;
  /** Called after the native form baseline has been restored. */
  onDiscarded?: () => void;
  /** Saved-record panes beneath the sheet. */
  recordTabs?: readonly RecordTabDescriptor[];
  /** Selected pane when an outer owner, such as the router, controls it. */
  recordTab?: string;
  /** Called when the selected pane changes. */
  onRecordTabChange?: (tab: string) => void;
  /**
   * Initial pane, or a rule choosing it from the record. A rule runs once per record, when the
   * record and its pane fields have loaded; a later change to the record does not move the pane.
   * The routed pane and the viewer's own choice win over either. An id that names no visible
   * pane falls back to the first pane.
   */
  defaultRecordTab?: string | ((record: Row) => string | undefined);
  /** The trailing editable lines' pane label; a declared `lines` group is titled by its own label. */
  linesTabLabel?: React.ReactNode;
  deleteAction?: RecordDeleteAction;
  deleteVisibleWhen?: (record: Row) => boolean;
}

export interface FormViewSurface
  extends FormViewSaveSurface,
    FormViewRecordChromeSurface {
  t: UiTranslate;
  /** The selected pane; undefined when the record has none. */
  activeRecordTab: string | undefined;
  /** The field a reveal names to the sheet's sections until that reveal is done, so a collapsed one holding it opens; null otherwise. */
  requestedFocusPath: string | null;
  setActiveRecordTab: (tab: string) => void;
  isCreate: boolean;
  modelMetadata: ModelMetadata | null;
  formFields: readonly FieldDescriptor[];
  /** Metadata-backed fields rendered in the record header, outside the form. */
  contextFields: readonly FieldDescriptor[];
  /** Readable audit principals appended to the header facts line. */
  attributionFields: readonly FieldDescriptor[];
  relationByField: ReadonlyMap<string, RelationFieldInfo>;
  /** Fields rendered by the relation multi-select, with the related model it lists. */
  relationListByField: ReadonlyMap<string, RelationFieldInfo>;
  titleField: FieldDescriptor | undefined;
  titlePlacementField: FieldDescriptor | undefined;
  titleFieldMessages: readonly string[];
  statusField: FieldDescriptor | undefined;
  bodyField: FieldDescriptor | undefined;
  /** The sheet's sections, always shown; a declared `lines` group that is no pane holds the editable lines. */
  sections: readonly FormSectionModel[];
  /** The declared `pane` groups, each filling its own pane beneath the sheet; a `lines` group among them is the lines pane. */
  paneSections: readonly FormSectionModel[];
  /** The trailing editable lines' pane label. */
  linesLabel: React.ReactNode;
  /**
   * The pane holding the editable lines: the reserved one when they trail the form as its first
   * pane (none of its sections, admitted or not, declares them), a declared `lines` group's own
   * `pane` where it is declared, and none while the sheet holds them or the form edits none.
   */
  linesPane: string | undefined;
  railGroups: readonly RecordRailGroupProps[];
  subtitleParts: readonly React.ReactNode[];
  declaredActions: readonly RecordActionDescriptor[];
  genericActions: readonly RecordActionDescriptor[];
  actionsBlocked: boolean;
  recordPanelContext: RecordPanelContext | null;
  recordToolbarContext: RecordToolbarContext;
  /** The visible saved-record tabs. */
  recordTabList: readonly RecordTabDescriptor[];
  /** The visible panes beneath the sheet, in strip order: trailing lines, saved-record tabs, then pane groups. */
  panes: readonly FormViewPane[];
  /** Whether the pane strip shows: only with two or more panes. */
  tabbed: boolean;
  /** A default-tab rule has not chosen for this record yet: no record panel mounts until it does. */
  recordTabPending: boolean;
  visibleDeleteAction: RecordDeleteAction | undefined;
}

const EMPTY_RECORD_TABS: readonly RecordTabDescriptor[] = [];

/** Compose declarations, metadata, save state, and record chrome into one surface. */
export function useFormViewSurface({
  resource,
  id,
  readOnly = false,
  fields,
  groups,
  children,
  actions,
  returning,
  contextFields,
  defaultValues,
  acknowledgedSource,
  onSaved,
  onTrashed,
  submit,
  createSubmit,
  invalidateModels,
  readOnlyWhen,
  onFieldInteractionStart,
  onFieldInteractionCommit,
  onDiscarded,
  recordTabs,
  recordTab,
  onRecordTabChange,
  defaultRecordTab,
  linesTabLabel,
  deleteAction,
  deleteVisibleWhen,
}: UseFormViewSurfaceProps): FormViewSurface {
  const t = useUiT();
  const developerMode = useDeveloperMode();
  // The viewer's own choice on this record, and the default a rule chose for which record.
  const [localRecordTab, setLocalRecordTab] = React.useState<string | null>(null);
  const [ruledRecordTab, setRuledRecordTab] = React.useState<{ key: string; tab: string | undefined } | null>(null);
  const ruledRecordKey = `${resource}\u0000${id ?? ""}`;
  const requestedRecordTab = recordTab ?? localRecordTab
    ?? (typeof defaultRecordTab === "function"
      ? ruledRecordTab?.key === ruledRecordKey ? ruledRecordTab.tab : undefined
      : defaultRecordTab);
  const setActiveRecordTab = React.useCallback((tab: string) => {
    if (recordTab === undefined) setLocalRecordTab(tab);
    onRecordTabChange?.(tab);
  }, [onRecordTabChange, recordTab]);
  const hasFieldChildren = hasPageField(children);
  const hasGroupChildren = hasDirectPageElement(children, "group");
  if (
    (fields !== undefined && hasFieldChildren) ||
    (groups !== undefined && hasGroupChildren)
  ) {
    throw new Error(
      "FormView cannot mix the fields/groups props with element children.",
    );
  }
  const childFields = React.useMemo(() => parsePageFields(children), [children]);
  const childGroups = React.useMemo(() => parsePageGroups(children), [children]);
  const childActions = React.useMemo(() => parsePageActions(children), [children]);
  const modelMetadata = useModelMetadata(resource);
  const schemaMetadata = useSchemaFieldMetadata();
  const dataResource = modelMetadata?.resource ?? null;
  const modelLabel = dataResource?.modelLabel ?? "";
  const canonicalResource = dataResource?.canonicalLabel ?? modelLabel;
  const canonicalMetadata = useModelMetadata(canonicalResource);
  // Children of `form#…` show on every form; a model's own, and its MTI parent's, on its records.
  const models = React.useMemo(
    () => modelChain(canonicalResource, modelLabel),
    [canonicalResource, modelLabel],
  );
  // The record projection reads every candidate's fields, whichever implementation the row turns
  // out to be; sections and the rail then show, per record, the children that record admits.
  const sectionEntries = useContainer<React.ReactNode>("form#sections", { models, projection: true });
  const primaryActionFieldEntries = useContainer("form#actions", { models, projection: true });
  const menuActionFieldEntries = useContainer("form#actions-menu", { models, projection: true });
  const chromeFieldEntries = useContainer("form#chrome", { models, projection: true });
  const railEntries = useContainer<React.ReactNode>("form#rail", { models, projection: true });
  const sectionAdmits = useContainerAdmission("form#sections", models, dataResource?.implFields);
  const railAdmits = useContainerAdmission("form#rail", models, dataResource?.implFields);
  const rowDependentSections = React.useMemo(() => rowDependentChildren(sectionEntries), [sectionEntries]);
  const isCreate = id == null;
  // Whether this form displays a declared group for a record: its sections, its panes and its fields
  // ask this, a contribution's tabs for their child's permission and admission, and its actions for
  // their child's admission alone.
  const displaysGroup = React.useCallback(
    (group: Pick<GroupDescriptor, "savedOnly" | "permission" | "containerChild">, record: Row | null) =>
      formDisplaysGroup(group, record, { isCreate, admits: sectionAdmits }),
    [isCreate, sectionAdmits],
  );
  // A create form knows no implementation: originals stand and the row-decided children that need
  // one are no part of it, so they neither number its groups nor raise its sequences.
  const formSectionEntries = React.useMemo(
    () => isCreate
      ? sectionEntries.filter((entry) => displaysGroup(rowDependentSections.has(entry.id) ? { containerChild: entry.id } : {}, null))
      : sectionEntries,
    [displaysGroup, isCreate, rowDependentSections, sectionEntries],
  );
  React.useEffect(() => {
    if (!developmentMode()) return;
    for (const entry of sectionEntries) {
      for (const child of pageChildren(entry.content as React.ReactNode)) {
        const marker = React.isValidElement(child)
          ? pageElementKind(child.type)
          : null;
        if (marker === "group" || marker === "action" || marker === "tab") {
          continue;
        }
        console.warn(
          `FormView container "${entry.address}" child "${entry.id}" `
            + `has unsupported direct marker "${marker ?? "unmarked"}"; `
            + "only Group, Action, and Tab declarations are discovered.",
        );
      }
    }
  }, [sectionEntries]);
  const contributedDeclarations = React.useMemo(
    () =>
      // Contributed groups and tabs keep the container's order (its sequences and
      // before/after); a non-decreasing sequence interleaves them with the page's own groups at 0.
      formSectionEntries.reduce<{ floor: number; declarations: ContributedFormDeclaration[] }>(({ floor, declarations }, entry, entryOrder) => {
        const sequence = Math.max(floor, entry.sequence ?? 0);
        // A child the row decides (an `impl` child, a variant or its original) shows on the records that admit it.
        const rowDependent = rowDependentSections.has(entry.id);
        // A contribution's permission gates every group and tab it declares.
        const gate = {
          ...(entry.permission !== undefined ? { permission: entry.permission } : {}),
          ...(rowDependent ? { containerChild: entry.id } : {}),
        };
        return { floor: sequence, declarations: [...declarations,
          ...parsePageGroups(entry.content as React.ReactNode).map(
            (group, childOrder) => ({
              kind: "group" as const,
              group: { ...group, ...gate },
              sequence,
              order: entryOrder * 1000 + childOrder,
            }),
          ),
          ...parsePageTabs(entry.content as React.ReactNode).map(
            (tab, childOrder) => ({
              kind: "tab" as const,
              tab: entry.permission === undefined && !rowDependent ? tab : { ...tab, visibleWhen: (record: Row, resource: DataResourceMetadata | null) =>
                displaysGroup(gate, record) && (tab.visibleWhen?.(record, resource) ?? true) },
              sequence,
              order: entryOrder * 1000 + childOrder,
            }),
          ),
        ] };
      }, { floor: Number.NEGATIVE_INFINITY, declarations: [] }).declarations,
    [displaysGroup, formSectionEntries, rowDependentSections],
  );
  const contributedGroups = React.useMemo(
    () =>
      contributedDeclarations.flatMap((declaration) =>
        declaration.kind === "group" ? [declaration.group] : [],
      ),
    [contributedDeclarations],
  );
  const contributedGroupSequences = React.useMemo(
    () =>
      contributedDeclarations.flatMap((declaration) =>
        declaration.kind === "group" ? [declaration.sequence] : [],
      ),
    [contributedDeclarations],
  );
  // Section actions keep the child they came from, so the record decides the row-dependent ones.
  const contributedActions = React.useMemo(
    () =>
      formSectionEntries.flatMap((entry) =>
        parsePageActions(entry.content as React.ReactNode).map((action) => ({
          action,
          ...(rowDependentSections.has(entry.id) ? { containerChild: entry.id } : {}),
        })),
      ),
    [formSectionEntries, rowDependentSections],
  );
  // A canonical section may depend on a parent field omitted by a child's
  // projection. Read that field from its declared owner, never select invalid
  // child fields or require every consumer to duplicate the parent projection.
  const contributionFields = React.useMemo(() => [
    ...contributedDeclarations.flatMap((declaration) => declaration.kind === "tab"
      ? declaration.tab.requiredFields ?? [] : []),
    ...sectionEntries.flatMap((entry) => entry.requiredFields ?? []),
    ...primaryActionFieldEntries.flatMap((entry) => entry.requiredFields ?? []),
    ...menuActionFieldEntries.flatMap((entry) => entry.requiredFields ?? []),
    ...chromeFieldEntries.flatMap((entry) => entry.requiredFields ?? []),
    ...railEntries.flatMap((entry) => entry.requiredFields ?? []),
  ], [chromeFieldEntries, menuActionFieldEntries, primaryActionFieldEntries, railEntries, sectionEntries, contributedDeclarations]);
  const canonicalTabFields = React.useMemo(() => [...new Set(
    contributionFields.filter((path) => {
          const head = path.split(".")[0]!;
          return canonicalResource !== modelLabel
            && !modelMetadata?.fields[head]
            && canonicalMetadata?.fields[head]?.readable !== false
            && Boolean(canonicalMetadata?.fields[head]);
        }),
  )], [canonicalMetadata, canonicalResource, contributionFields, modelLabel, modelMetadata]);
  const { containers = EMPTY_CONTAINERS, i18n } = useAppRuntime();
  // A declared label may be an addon message key; it reads as text from here on.
  const declaredFields = React.useMemo(
    () => resolveFieldLabels(fields ?? childFields, i18n),
    [childFields, fields, i18n],
  );
  const baseGroups = groups ?? childGroups;
  // The form's groups are the page's own, then the contributed ones: their sequences, their sections
  // and the record's fields read that order.
  const pageGroupCount = baseGroups.length;
  const declaredGroups = React.useMemo(
    () => resolveGroupLabels([...baseGroups, ...contributedGroups], i18n),
    [baseGroups, contributedGroups, i18n],
  );
  // A form whose page or layers declare a `lines` group shows its lines only there, so
  // narrowing that section away hides them; with no declaration they trail the form.
  const linesDeclared = React.useMemo(
    () => baseGroups.some((group) => group.lines)
      || composedContainerChildren<React.ReactNode>(containers, "form#sections", models)
        .some((child) => parsePageGroups(child.content).some((group) => group.lines)),
    [baseGroups, containers, models],
  );
  const declaredGroupSequences = React.useMemo(
    () => [
      ...baseGroups.map(() => 0),
      ...contributedGroupSequences,
    ],
    [baseGroups, contributedGroupSequences],
  );
  const pageActions = actions ?? childActions;
  const declaredResolvedFields = React.useMemo(
    () => fieldsWithMetadataDefaults(declaredFields, modelMetadata, schemaMetadata),
    [declaredFields, modelMetadata, schemaMetadata],
  );
  const declaredResolvedGroups = React.useMemo(
    () => declaredGroups.map((group) => ({
      ...group,
      fields: fieldsWithMetadataDefaults(group.fields, modelMetadata, schemaMetadata),
    })),
    [declaredGroups, modelMetadata, schemaMetadata],
  );
  // The resource's repair read (its generated document, on the resource's own schema), which the lock and
  // the save both ask: without it no repair is offered.
  const repairOperation = useRepairChoicesOperation(dataResource);
  const repairAvailable = repairOperation.target !== null;
  // The mode lock for one record: a create-only selector stays choosable on an edit while the key
  // the record stores is not registered (`repairChoosable`, the one owner of that question). It reads
  // the stored row only, so a pick does not re-lock it.
  const lockedFor = React.useCallback((record: Row | null) => {
    const choosable = (field: FieldDescriptor) => repairChoosable(modelMetadata, record, field.name, repairAvailable);
    return {
      fields: withModeLockedFields(declaredResolvedFields, isCreate, choosable),
      groups: declaredResolvedGroups.map((group) => ({
        ...group, fields: withModeLockedFields(group.fields, isCreate, choosable),
      })),
    };
  }, [declaredResolvedFields, declaredResolvedGroups, isCreate, modelMetadata, repairAvailable]);
  // Every candidate, with no record: each create-only field locked on an edit.
  const { fields: resolvedFields, groups: resolvedGroups } = React.useMemo(() => lockedFor(null), [lockedFor]);
  const railGroups = React.useMemo(() => isCreate ? [] : recordRailGroups(railEntries).map((group) => ({
    ...group,
    fields: (group.fields ?? []).map((row) => ({
      ...row,
      field: withModeLockedFields(fieldsWithMetadataDefaults(resolveFieldLabels([row.field], i18n), modelMetadata), false)[0]!,
    })),
  })), [i18n, isCreate, modelMetadata, railEntries]);
  const regularFormFields = React.useMemo(
    () => flattenedFormFields(resolvedFields, resolvedGroups),
    [resolvedFields, resolvedGroups],
  );
  const formFields = React.useMemo(
    () => flattenedFormFields(regularFormFields, railGroups.map((group) => ({
      fields: (group.fields ?? []).map((row) => row.field),
      actions: [],
    }))),
    [regularFormFields, railGroups],
  );
  const resolvedContextFields = React.useMemo(() => fieldsWithMetadataDefaults(
    (contextFields ?? modelMetadata?.resource.contextFields ?? [])
      .filter((name) => modelMetadata?.fields[name]?.readable !== false && Boolean(modelMetadata?.fields[name]))
      .map((name) => ({ name, readOnly: true })),
    modelMetadata,
    schemaMetadata,
  ), [contextFields, modelMetadata, schemaMetadata]);
  // Who and when: the by-field (its label projection when readable) and the matching stamp.
  const attributionFields = React.useMemo(() => fieldsWithMetadataDefaults(
    ["created_by", "updated_by", "created_at", "updated_at"].flatMap((name) => {
      const owner = modelMetadata?.fields[name];
      if (!owner || owner.readable === false) return [];
      const labelName = `${name}_label`;
      const label = name.endsWith("_by") ? modelMetadata?.fields[labelName] : undefined;
      return [{ name: label && label.readable !== false ? labelName : name, readOnly: true }];
    }),
    modelMetadata,
    schemaMetadata,
  ), [modelMetadata, schemaMetadata]);
  // `formFields` registers every candidate so any record's values load; one record's form is its own
  // fields and those of the groups it displays and of its rail rows. Its layout and its save read these.
  // `basis` is the record the lock reads: the save passes its edit's basis, the record the draft was made against.
  const regularFormFieldsFor = React.useCallback(
    (record: Row | null, basis: Row | null = record) => {
      const locked = lockedFor(basis);
      return displayedFormFields(locked.fields, locked.groups, (group) => displaysGroup(group, record), pageGroupCount);
    },
    [displaysGroup, lockedFor, pageGroupCount],
  );
  // Without a record no rail row is the form's: a create has no rail, and an edit's record is loading.
  const formFieldsFor = React.useCallback(
    (record: Row | null, basis: Row | null = record) => flattenedFormFields(regularFormFieldsFor(record, basis),
      (record ? displayedRailGroups(railGroups, record, railAdmits, modelMetadata) : [])
        .map((group) => ({ fields: (group.fields ?? []).map((row) => row.field), actions: [] }))),
    [modelMetadata, railAdmits, railGroups, regularFormFieldsFor],
  );
  const defaultSlugSource = React.useMemo(
    () => formFields.find((field) => field.title)?.name,
    [formFields],
  );
  const fieldByName = React.useMemo(
    () => new Map(formFields.map((field) => [field.name, field])),
    [formFields],
  );
  const hasConditionalFields = React.useMemo(
    () => formFields.some((field) => field.showWhen || field.resolve),
    [formFields],
  );
  const relationByField = React.useMemo(() => {
    const map = new Map<string, RelationFieldInfo>();
    for (const field of formFields) {
      if (field.options) continue;
      const info = relationFieldInfoForDescriptor(field, modelMetadata, schemaMetadata);
      if (info) map.set(field.name, info);
    }
    return map;
  }, [formFields, modelMetadata, schemaMetadata]);
  // To-many relations the relation multi-select edits: the picker's target per field.
  const relationListByField = React.useMemo(() => {
    const map = new Map<string, RelationFieldInfo>();
    for (const field of formFields) {
      if (!isRelationListField(field)) continue;
      const info = relationListFieldInfo(field.name, modelMetadata, schemaMetadata);
      if (info) map.set(field.name, info);
    }
    return map;
  }, [formFields, modelMetadata, schemaMetadata]);
  const selection = React.useMemo(() => {
    const paths = new Set<string>(["id"]);
    if (!isCreate && modelMetadata?.fields.permissions?.readable !== false && modelMetadata?.fields.permissions) {
      paths.add("permissions");
    }
    if (!isCreate) {
      for (const flag of resourceLifecycle(dataResource, modelMetadata).flagFields) {
        if (flag) paths.add(flag);
      }
    }
    if (!isCreate && modelMetadata?.fields.redacted_fields?.readable !== false && modelMetadata?.fields.redacted_fields) {
      // The record queryset already owns this actor-specific ledger; selecting
      // it beside the row avoids a field-by-field permission query.
      paths.add("redacted_fields");
    }
    for (const field of formFields) {
      // Write-only inputs (secrets such as OAuth client_secret) are projected
      // into the artifact with readable=false; render them, never select them.
      const resolved = modelMetadata ? modelFieldForPath(field.name, modelMetadata, schemaMetadata) : null;
      const fieldMetadata = resolved?.field;
      if (modelMetadata && (!fieldMetadata || fieldMetadata.readable === false)) continue;
      // A field that names its own leaf paths reads exactly those, like a column that does.
      if (field.selectionPaths) {
        for (const path of field.selectionPaths) paths.add(path);
        continue;
      }
      // A to-many relation selects its records' identity and representation,
      // the same selection a list column of that relation makes.
      const relationList = modelMetadata && fieldMetadata?.kind === "list"
        ? relationRepresentationForPath(field.name, modelMetadata, schemaMetadata)
        : null;
      if (relationList?.relationList) {
        for (const path of relationList.selectionPaths) paths.add(path);
        continue;
      }
      addFieldSelection(
        paths,
        field,
        relationByField.get(field.name),
        fieldMetadata,
        resolved?.model.resource.query.fields[fieldMetadata?.name ?? field.name],
      );
    }
    for (const field of [...resolvedContextFields, ...attributionFields]) {
      if (!modelMetadata) continue;
      const resolved = modelFieldForPath(field.name, modelMetadata, schemaMetadata);
      const fieldMetadata = resolved?.field;
      if (!fieldMetadata || fieldMetadata.readable === false) continue;
      addFieldSelection(
        paths,
        field,
        relationFieldInfoForDescriptor(field, modelMetadata, schemaMetadata) ?? undefined,
        fieldMetadata,
        resolved.model.resource.query.fields[fieldMetadata.name],
      );
      if (field.currencyField) {
        const [currencyField] = fieldsWithMetadataDefaults(
          [{ name: field.currencyField, readOnly: true }],
          modelMetadata,
          schemaMetadata,
        );
        const currency = currencyField
          ? modelFieldForPath(currencyField.name, modelMetadata, schemaMetadata)
          : null;
        if (currencyField && currency && currency.field.readable !== false) {
          addFieldSelection(
            paths,
            currencyField,
            relationFieldInfoForDescriptor(currencyField, modelMetadata, schemaMetadata) ?? undefined,
            currency.field,
            currency.model.resource.query.fields[currency.field.name],
          );
        }
      }
    }
    const lines = modelMetadata?.resource?.linesResource;
    if (lines?.field) {
      for (const path of lineReadSelectionPaths(lines, schemaMetadata)) {
        paths.add(`${lines.field}.${path}`);
      }
    }
    for (const extra of returning ?? []) paths.add(extra);
    for (const path of contributionFields) {
        if (!canonicalTabFields.includes(path)) paths.add(path);
    }
    const representation = modelMetadata?.resource.recordRepresentation;
    if (representation && modelMetadata.fields[representation]) paths.add(representation);
    // The artifact emits only projected/readable impl columns, so every name is
    // safe to select even when the form does not declare that implementation field.
    for (const field of modelMetadata?.resource?.implFields ?? []) paths.add(field);
    for (const path of Object.values(modelMetadata?.resource?.subtitle ?? {})) {
      if (path) paths.add(path);
    }
    return [...paths];
  }, [attributionFields, canonicalTabFields, contributionFields, dataResource, formFields, isCreate, modelMetadata, relationByField, resolvedContextFields, returning, schemaMetadata]);
  const refineFields = React.useMemo(
    () => refineFieldsFromPaths(selection),
    [selection],
  );

  // The save hook runs before this surface knows its panes, so it reaches `revealField` through this ref.
  const revealRef = React.useRef<(path: string) => void>(() => undefined);
  const revealForSave = React.useCallback((path: string) => revealRef.current(path), []);
  const save = useFormViewSave({
    revealField: revealForSave,
    resource,
    id,
    isCreate,
    dataResource,
    repairOperation,
    modelMetadata,
    formFields,
    formFieldsFor,
    fieldByName,
    refineFields,
    defaultValues,
    acknowledgedSource,
    onSaved,
    submit,
    createSubmit,
    invalidateModels,
    readOnlyWhen,
    onFieldInteractionStart,
    onFieldInteractionCommit,
    onDiscarded,
    defaultSlugSource,
    t,
    readOnly,
  });
  const canonicalTabSelection = React.useMemo(
    () => refineFieldsFromPaths(["id", ...canonicalTabFields]),
    [canonicalTabFields],
  );
  const canonicalRead = useOne({
    resource: refineResourceName(canonicalMetadata?.resource),
    id: id ?? undefined,
    dataProviderName: canonicalMetadata?.resource.schemaName,
    meta: { fields: canonicalTabSelection },
    queryOptions: {
      enabled: !isCreate && canonicalTabFields.length > 0 && Boolean(canonicalMetadata?.resource.roots.detail),
    },
  });
  const tabRecord = React.useMemo(() => save.displayRecord == null ? null : {
    ...(canonicalTabFields.length > 0 ? canonicalRead.result : undefined),
    ...save.displayRecord,
  }, [canonicalRead.result, canonicalTabFields, save.displayRecord]);
  const actionsBlocked = save.formIsDirty || save.pending;
  const chrome = useFormViewRecordChrome({
    dataResource,
    modelLabel,
    canonicalResource,
    id,
    isCreate,
    record: tabRecord,
    formReadOnly: save.formReadOnly,
    actionsBlocked,
  });

  // A new record, or a new fixed default, starts from the default again; a rule's identity may
  // change every render, so only whether there is one counts.
  const fixedDefaultRecordTab = typeof defaultRecordTab === "function" ? null : defaultRecordTab;
  React.useEffect(() => {
    setLocalRecordTab(null);
  }, [fixedDefaultRecordTab, resource, id]);
  const tabFieldsPending = !isCreate && canonicalTabFields.length > 0
    && Boolean(canonicalMetadata?.resource.roots.detail) && canonicalRead.query.isPending;
  // The previous record can still be displayed for a moment after the id changes.
  const tabRecordSettled = tabRecord != null && !tabFieldsPending
    && !(id != null && tabRecord.id != null && String(tabRecord.id) !== String(id));
  if (typeof defaultRecordTab === "function" && tabRecordSettled && ruledRecordTab?.key !== ruledRecordKey) {
    // Set during render, so React re-renders before painting and no fallback pane flashes first.
    setRuledRecordTab({ key: ruledRecordKey, tab: defaultRecordTab(tabRecord) });
  }
  // The sheet's own declarations for this record, never a group it does not show.
  const sheetFields = React.useMemo(
    () => regularFormFieldsFor(save.displayRecord, save.editBasis),
    [regularFormFieldsFor, save.displayRecord, save.editBasis],
  );
  const fieldLayout = React.useMemo(
    // Title, status and body come from the sheet's own fields.
    () => {
      // The sheet takes the lock from the record the save's draft was made against, as the save does.
      const locked = lockedFor(save.editBasis);
      return formViewFieldLayout(sheetFields, locked.fields, locked.groups, modelMetadata, isCreate);
    },
    [isCreate, lockedFor, modelMetadata, save.editBasis, sheetFields],
  );
  const declaredActions = React.useMemo(
    () => [
      ...pageActions,
      // Section contributions belong to the subject's menu unless explicitly placed.
      ...contributedActions.flatMap<RecordActionDescriptor>((contributed) =>
        displaysGroup(contributed, save.displayRecord)
          ? [{ ...contributed.action, placement: contributed.action.placement ?? "menu" }] : []),
    ],
    [contributedActions, displaysGroup, pageActions, save.displayRecord],
  );
  const { titleField, titlePlacementField, statusField, bodyField, gridFields, gridGroups } =
    fieldLayout;
  const recordName = React.useCallback((record: Row) => titleText(
    titleField ? record[titleField.name] : recordRepresentationValue(record, modelMetadata),
    t("form.record"),
  ), [modelMetadata, t, titleField]);
  const archiveActions = useArchiveActions(modelMetadata);
  const trashActions = useTrashActions(dataResource, { name: recordName, onTrashed });
  const genericActions = React.useMemo(
    () => isCreate || readOnly ? [] : [...(submit ? [] : archiveActions), ...trashActions],
    [archiveActions, isCreate, readOnly, submit, trashActions],
  );
  const titleFieldMessages = titleField
    ? [
        ...fieldErrorMessages(
          save.form.formState.errors[titleField.name]
            ? [save.form.formState.errors[titleField.name]]
            : [],
        ),
      ]
    : [];
  const allSections = React.useMemo(
    () => {
      const groupSections = formSections(
        gridFields,
        gridGroups,
        declaredGroupSequences,
        (group) => displaysGroup(group, save.displayRecord),
        pageGroupCount,
      );
      // A declared lines section shows only where the form edits its lines.
      const shown = groupSections.filter((section) => section.key !== EDITABLE_LINES_SECTION || save.linesActive);
      const unlabelled = shown.filter((section) => section.label == null);
      const labelled = shown
        .filter((section) => section.label != null)
        .sort(compareFormSections);
      return [...unlabelled, ...labelled];
    },
    [declaredGroupSequences, displaysGroup, gridFields, gridGroups, pageGroupCount, save.displayRecord, save.linesActive],
  );
  // The values the sheet's sections and the rail decide their conditional fields by, and whether they
  // display a field by (`displaysField`), watched while any field is conditional (`formFields` holds the
  // rail's, so they count) or whether a field of the sections the record displays is displayed depends on
  // its value (the owner, asked of the field holding none, would leave it out), and read only by those.
  const watchesValues = hasConditionalFields || allSections.some((section) => section.fields.some((field) => !save.displaysField(field, undefined)));
  const conditionValues = useWatch({ control: save.form.control, disabled: !watchesValues });
  const shownSections = watchesValues
    ? visibleSections(allSections, conditionValues, (field) => save.displaysField(field, get(conditionValues, field.name)))
    : allSections;
  const visibleRailGroups = React.useMemo(
    () => visibleRecordRailGroups(railGroups, save.displayRecord, conditionValues, modelMetadata, railAdmits, sheetFields),
    [railGroups, save.displayRecord, conditionValues, modelMetadata, railAdmits, sheetFields],
  );
  // A `pane` group fills its own pane beneath the sheet; every other section is the sheet. A pane with
  // nothing to show is no pane, as the sheet renders nothing for an empty section (`isEmptySection`).
  const sections = React.useMemo(() => shownSections.filter((section) => section.pane === undefined), [shownSections]);
  // The lines section declares no field and no content of its own: its pane holds the editable lines.
  const paneSections = React.useMemo(
    () => shownSections.filter((section) => section.pane !== undefined
      && (section.key === EDITABLE_LINES_SECTION || !isEmptySection(section))),
    [shownSections],
  );
  const subtitleParts = React.useMemo(
    () =>
      recordSubtitleParts(
        save.displayRecord,
        id,
        modelMetadata?.resource?.subtitle,
        t,
        developerMode,
      ),
    [developerMode, id, modelMetadata, save.displayRecord, t],
  );
  const recordToolbarContext = React.useMemo<RecordToolbarContext>(
    () => ({
      recordId: id ?? null,
      record: save.displayRecord,
      patchRecord: save.patchRecord,
      reload: save.reload,
      form: save,
    }),
    [id, save],
  );
  const linesLabel = linesTabLabel ?? t("lines.section");
  const linesTrailing = save.linesActive && !linesDeclared;
  const linesPane = linesTrailing ? EDITABLE_LINES_SECTION
    : paneSections.find((section) => section.key === EDITABLE_LINES_SECTION)?.pane;
  const visibleDeleteAction =
    readOnly || deleteAction === undefined ||
    !canDeleteRecord(dataResource, save.displayRecord, deleteAction.canDelete) ||
    (deleteVisibleWhen !== undefined &&
      (save.displayRecord == null || !deleteVisibleWhen(save.displayRecord)))
      ? undefined
      : deleteAction;
  const recordTabList = mergeRecordTabs(
    (isCreate ? EMPTY_RECORD_TABS : recordTabs ?? EMPTY_RECORD_TABS).filter((tab) =>
      !tab.visibleWhen || (tabRecord != null && tab.visibleWhen(tabRecord, dataResource))),
    (isCreate ? [] : contributedDeclarations).flatMap((declaration): RecordTabDescriptor[] => {
      if (declaration.kind !== "tab") return [];
      const tab = declaration.tab;
      if (tab.hidden || (tab.visibleWhen &&
        (tabRecord == null || !tab.visibleWhen(tabRecord, dataResource)))) return [];
      return [{
        id: tab.id,
        label: tab.label,
        icon: tab.icon,
        badge: tab.badge,
        render: () => tab.children,
      }];
    }),
    paneSections.map((section) => section.pane!),
    linesTrailing ? undefined : linesPane,
  );
  // The record's own fields are the sheet unless a group is declared as a pane; panes beneath it
  // hold the trailing editable lines first, then its saved-record tabs, then the pane groups in
  // their declared order: secondary facts, and the lines where a `lines` group is one of them.
  const panes: readonly FormViewPane[] = [
    ...(linesTrailing ? [{ id: EDITABLE_LINES_SECTION, label: linesLabel }] : []),
    ...recordTabList,
    ...paneSections.map((section) => ({
      id: section.pane!,
      label: section.label ?? (section.key === EDITABLE_LINES_SECTION ? linesLabel : section.pane!),
      badge: section.badge,
    })),
  ];
  // A routed, chosen or default pane that is not visible (dropped by `visibleWhen`, a permission
  // or a create form, or an unknown id) falls back to the first pane without writing it back.
  const activeRecordTab = panes.some((pane) => pane.id === requestedRecordTab) ? requestedRecordTab : panes[0]?.id;
  const pendingFocusRef = React.useRef<{ path: string; recordTabId?: string } | null>(null);
  const focusPanesRef = useLatestRef({
    paneIds: panes.map((pane) => pane.id),
    linesPane,
    fieldPanes: new Map(paneSections.flatMap((section) => section.fields.map((field) => [field.name, section.pane!] as const))),
  });
  const [focusRequest, setFocusRequest] = React.useState(0);
  const [requestedFocusPath, setRequestedFocusPath] = React.useState<string | null>(null);
  /**
   * Bring the field at `path` into sight, and move no focus: select the pane that holds it (the
   * visible pane `options.recordTabId` names, else the lines pane for a path under the lines
   * field, else the pane group declaring it; none for a field the sheet shows), and name it to the
   * sheet's sections (`requestedFocusPath`) so a collapsed one holding it opens. The one owner of
   * which pane holds a field, and the only thing that selects a pane for a refused save; returns the
   * pane it selected, undefined when it selected none.
   */
  const revealField = React.useCallback((path: string, options?: RecordFieldFocusOptions): string | undefined => {
    const { paneIds, linesPane, fieldPanes } = focusPanesRef.current;
    const linePath = save.linesField !== null
      && (path === save.linesField || path.startsWith(`${save.linesField}.`));
    // The sheet always shows; only a field in a pane selects that pane.
    const target = options?.recordTabId && paneIds.includes(options.recordTabId) ? options.recordTabId
      : linesPane !== undefined && linePath ? linesPane : fieldPanes.get(path);
    setRequestedFocusPath(path);
    // A lone pane is the one shown, with no strip: selecting it would only write its id for the caller.
    if (target !== undefined && paneIds.length > 1) setActiveRecordTab(target);
    return target;
  }, [focusPanesRef, save.linesField, setActiveRecordTab]);
  revealRef.current = revealField;
  /** Reveal the field (`revealField`), then focus it through the form library once the pane it selected is the selected one. */
  const focusField = React.useCallback((path: string, options?: RecordFieldFocusOptions) => {
    pendingFocusRef.current = { path, recordTabId: revealField(path, options) };
    setFocusRequest((request) => request + 1);
  }, [revealField]);
  React.useEffect(() => {
    const pending = pendingFocusRef.current;
    if (pending?.recordTabId && pending.recordTabId !== activeRecordTab) return;
    pendingFocusRef.current = null;
    if (pending) save.form.setFocus(pending.path);
    // A reveal that asked no focus here (a refusal's, whose own owner focuses) is done too: its section saw it.
    if (requestedFocusPath !== null) setRequestedFocusPath(null);
  }, [activeRecordTab, focusRequest, requestedFocusPath, save.form]);
  const fieldLabel = React.useCallback((name: string) => formFieldLabel(fieldByName, name), [fieldByName]);
  const recordPanelContext = React.useMemo<RecordPanelContext | null>(
    () =>
      !isCreate && id != null
        ? { recordId: id, reload: save.reload, form: save, focusField, fieldLabel }
        : null,
    [fieldLabel, focusField, id, isCreate, save],
  );

  return {
    ...save,
    ...chrome,
    t,
    activeRecordTab,
    requestedFocusPath,
    setActiveRecordTab,
    isCreate,
    modelMetadata,
    formFields,
    contextFields: resolvedContextFields,
    attributionFields,
    relationByField,
    relationListByField,
    titleField,
    titlePlacementField,
    titleFieldMessages,
    statusField,
    bodyField,
    sections,
    paneSections,
    linesLabel,
    linesPane,
    railGroups: visibleRailGroups,
    subtitleParts,
    declaredActions,
    genericActions,
    actionsBlocked,
    recordPanelContext,
    recordToolbarContext,
    recordTabList,
    panes,
    // A strip of one pane only repeats its label: that pane renders beneath the sheet under its heading.
    tabbed: panes.length > 1,
    // Until a rule chooses, the fallback is a placeholder: mounting its pane would flash it.
    recordTabPending: recordTab === undefined && localRecordTab === null && !isCreate
      && typeof defaultRecordTab === "function" && ruledRecordTab?.key !== ruledRecordKey,
    visibleDeleteAction,
  };
}

type ContributedFormDeclaration =
  | {
      kind: "group";
      group: GroupDescriptor;
      sequence: number;
      order: number;
    }
  | {
      kind: "tab";
      tab: TabDescriptor;
      sequence: number;
      order: number;
    };

function compareFormSections(
  left: FormSectionModel,
  right: FormSectionModel,
): number {
  return (left.sequence ?? 0) - (right.sequence ?? 0)
    || (left.order ?? 0) - (right.order ?? 0);
}


/** Append slot-contributed record tabs after the host-declared ones, fail-fast on id collisions. */
function mergeRecordTabs(
  declared: readonly RecordTabDescriptor[],
  contributed: readonly RecordTabDescriptor[],
  groupPanes: readonly string[],
  linesGroupPane: string | undefined,
): readonly RecordTabDescriptor[] {
  const tabs =
    contributed.length === 0 ? declared : [...declared, ...contributed];
  // All panes share one id namespace. The lines pane's reserved id is no other pane's, even when the
  // lines are absent; only a `lines` group that is a pane, listed among `groupPanes`, may take it.
  const seen = new Set<string>(linesGroupPane === EDITABLE_LINES_SECTION ? [] : [EDITABLE_LINES_SECTION]);
  for (const id of [...groupPanes, ...tabs.map((tab) => tab.id)]) {
    if (seen.has(id)) {
      throw new Error(`FormView received duplicate record tab id "${id}".`);
    }
    seen.add(id);
  }
  return tabs;
}
