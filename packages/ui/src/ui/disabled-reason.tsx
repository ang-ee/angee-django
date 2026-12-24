import * as React from "react";

import { shownContent } from "../lib/shown-content";
import { Tooltip, type TooltipProps } from "./tooltip";

/** A control's `disabledReason` as its owner renders it (`useDisabledReason`). */
export interface DisabledReason {
  /** The reason shown, or `null`: `null`, `false` and `""` are no reason. */
  reason: React.ReactNode;
  /** The control's `aria-describedby`: the caller's ids, then the reason's while one shows. */
  describedBy: string | undefined;
  /** The control with the reason as its tooltip and hidden description; a control given no prop as it is. */
  explain: (control: React.ReactElement<Record<string, unknown>>, side?: TooltipProps["side"]) => React.ReactElement;
}

/**
 * The one `disabledReason` mechanism behind `Button`, `Checkbox`, `Switch` and
 * `SegmentedControl`: a reason disables the control, is its tooltip and its
 * accessible description, and the control stays focusable so keyboard users reach
 * it (each owner keeps its own element focusable). A control given the prop, even
 * with no reason, keeps one element tree as the reason comes and goes, so a focused
 * control keeps its focus. `given` is whether the caller passed the prop at all.
 *
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export function useDisabledReason(
  given: boolean,
  disabledReason: React.ReactNode,
  describedBy: string | undefined,
): DisabledReason {
  const reasonId = React.useId();
  const reason = shownContent(disabledReason);
  return {
    reason,
    describedBy: reason === null ? describedBy : [describedBy, reasonId].filter(Boolean).join(" "),
    explain: (control, side) => (given ? (
      <>
        <Tooltip label={reason} disabled={reason === null} side={side}>{control}</Tooltip>
        <span id={reasonId} hidden>{reason}</span>
      </>
    ) : control),
  };
}
