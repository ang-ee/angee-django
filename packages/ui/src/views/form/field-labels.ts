import type * as React from "react";

import { resolveLabelKey, type LabelKey, type LabelKeyResolver } from "../../lib/labels";
import type { FieldDescriptor } from "../page/Field";
import type { GroupDescriptor, ResolvedGroupDescriptor } from "../page/Group";

/** The descriptor with every message-key label and description (its own, its object and item templates) resolved through the runtime.
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export function resolveFieldLabels<TField extends FieldDescriptor>(fields: readonly TField[], i18n: LabelKeyResolver | null): readonly TField[] {
  return fields.map((field) => resolveFieldLabel(field, i18n));
}

/** A field as declared (`FieldProps`): its label and description may still be message keys. */
type DeclaredLabels = { label?: React.ReactNode | LabelKey; description?: React.ReactNode | LabelKey };

function resolveFieldLabel<TField extends FieldDescriptor>(field: TField, i18n: LabelKeyResolver | null): TField {
  // A message-key label or description rides in the descriptor until here (`FieldProps`).
  const declared: DeclaredLabels = field;
  const label = resolveLabelKey(declared.label, i18n);
  const description = resolveLabelKey(declared.description, i18n);
  const objectTemplate = field.objectTemplate ? resolveFieldLabels(field.objectTemplate, i18n) : undefined;
  const itemTemplate = field.itemTemplate ? resolveFieldLabel(field.itemTemplate, i18n) : undefined;
  if (label === field.label && description === field.description && objectTemplate === undefined
    && itemTemplate === undefined) return field;
  return {
    ...field,
    label,
    ...(description === field.description ? {} : { description }),
    ...(objectTemplate ? { objectTemplate } : {}),
    ...(itemTemplate ? { itemTemplate } : {}),
  };
}

/** Groups with their own (label and hint) and their fields' message-key labels resolved.
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export function resolveGroupLabels<TGroup extends GroupDescriptor>(
  groups: readonly TGroup[], i18n: LabelKeyResolver | null,
): readonly (Omit<TGroup, "label" | "hint"> & ResolvedGroupDescriptor)[] {
  return groups.map((group) => ({
    ...group,
    label: resolveLabelKey(group.label, i18n),
    ...(group.hint === undefined ? {} : { hint: resolveLabelKey(group.hint, i18n) }),
    fields: resolveFieldLabels(group.fields, i18n),
  }));
}
