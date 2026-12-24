import type { ReactNode } from "react";

import type { LabelKey } from "../../lib/labels";

import type { ActionDescriptor } from "./Action";
import type { FieldDescriptor } from "./Field";
import { PAGE_ELEMENT_SLOT } from "./types";

export interface GroupProps {
  /** The section title: rendered content, or an addon message key the form resolves. */
  label?: ReactNode | LabelKey;
  /** One sentence beside the label saying what the group holds or where it comes from; a message key resolves as `label` does. */
  hint?: ReactNode | LabelKey;
  /** Who reads this group, shown at the heading's right. */
  audience?: ReactNode;
  columns?: number;
  collapsible?: boolean;
  defaultOpen?: boolean;
  /** Saved-record content following this group's declared fields. */
  content?: ReactNode;
  /** Shown only on a saved record: a create form omits the group and its fields. */
  savedOnly?: boolean;
  /**
   * This section holds the form's editable lines. Declared, the lines render here,
   * titled by `label`, and only while this group is shown, so a `#sections` child
   * carrying it is narrowed like any section; undeclared, they trail the form as
   * its first pane. With `pane` the lines are that pane, in this group's place
   * among the form's pane groups.
   */
  lines?: boolean;
  /**
   * The group is its own pane beneath the sheet, with this id, titled by `label`,
   * instead of a sheet section. Its fields stay bound to the record's form. Pane
   * groups follow the saved-record tabs in their declared order.
   */
  pane?: string;
  children?: ReactNode;
}

/** A group as declared: its label and hint may be addon message keys until the form resolves them. */
export interface GroupDescriptor {
  label?: ReactNode | LabelKey;
  hint?: ReactNode | LabelKey;
  audience?: ReactNode;
  columns?: number;
  collapsible?: boolean;
  defaultOpen?: boolean;
  fields: readonly FieldDescriptor[];
  actions: readonly ActionDescriptor[];
  content?: ReactNode;
  savedOnly?: boolean;
  /** The section holds the form's editable lines. */
  lines?: boolean;
  /** The section is the pane with this id rather than part of the sheet. */
  pane?: string;
  /**
   * Projected record permission required to show this group; set from a contribution. Where the
   * record lacks it, or on a create, which has no record, a field only this group declares is not
   * one of the form's fields: it is neither checked nor saved, and no default or create seed of it
   * is sent.
   */
  permission?: string;
  /** The container child that contributed it, when the record decides (its `impl` or a variant); set by FormView. */
  containerChild?: string;
}

/** A group with its label and hint resolved to rendered content (`resolveGroupLabels`). */
export type ResolvedGroupDescriptor = Omit<GroupDescriptor, "label" | "hint"> & { label?: ReactNode; hint?: ReactNode };

function GroupMarker(_props: GroupProps): null {
  return null;
}

/**
 * @kind contribution
 */
export const Group = Object.assign(GroupMarker, {
  [PAGE_ELEMENT_SLOT]: "group" as const,
});
