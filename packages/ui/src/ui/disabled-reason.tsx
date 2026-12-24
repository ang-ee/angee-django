import * as React from "react";

import { shownContent } from "../lib/shown-content";
import { Tooltip, type TooltipProps } from "./tooltip";

/** The props of a control that takes a `disabledReason`, as `useDisabledReason` reads them. */
export interface DisabledReasonProps {
  /** Why the control cannot act; a reason disables it (null, false and "" are no reason). */
  disabledReason?: React.ReactNode;
  disabled?: boolean;
  tabIndex?: number;
  onKeyDownCapture?: React.KeyboardEventHandler<HTMLElement>;
  "aria-describedby"?: string;
}

/** A control's `disabledReason` as its owner renders it (`useDisabledReason`). */
export interface DisabledReason {
  /** The reason shown, or `null`: `null`, `false` and `""` are no reason. */
  reason: React.ReactNode;
  /** The control's `aria-describedby`: the caller's ids, then the reason's while one shows. */
  describedBy: string | undefined;
  /**
   * The props a Base UI span control (a checkbox, a switch) takes after the caller's: disabled while a
   * reason shows, yet kept in the tab order, swallowing Space, which would scroll the page, as Base UI
   * skips a disabled control's own key handlers.
   */
  focusable: { disabled: boolean; tabIndex?: number; onKeyDownCapture?: React.KeyboardEventHandler<HTMLElement> };
  /** The control with the reason as its tooltip and hidden description; a control given no prop as it is. */
  explain: (control: React.ReactElement<Record<string, unknown>>, side?: TooltipProps["side"]) => React.ReactElement;
}

/**
 * The one `disabledReason` mechanism behind `Button`, `Checkbox`, `Switch` and
 * `SegmentedControl`: a reason disables the control, is its tooltip and its
 * accessible description, and the control stays focusable so keyboard users reach
 * it. A control given the prop, even with no reason, keeps one element tree as the
 * reason comes and goes, so a focused control keeps its focus. It reads the
 * control's own props, whether `disabledReason` was given among them included.
 *
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export function useDisabledReason(props: DisabledReasonProps): DisabledReason {
  const reasonId = React.useId();
  const given = "disabledReason" in props;
  const reason = shownContent(props.disabledReason);
  const { onKeyDownCapture } = props;
  const swallowSpace: React.KeyboardEventHandler<HTMLElement> = (event) => {
    onKeyDownCapture?.(event);
    if (event.key === " ") event.preventDefault();
  };
  const describedBy = props["aria-describedby"];
  return {
    reason,
    describedBy: reason === null ? describedBy : [describedBy, reasonId].filter(Boolean).join(" "),
    focusable: reason === null
      ? { disabled: Boolean(props.disabled) }
      : { disabled: true, tabIndex: props.tabIndex ?? 0, onKeyDownCapture: swallowSpace },
    explain: (control, side) => (given ? (
      <>
        <Tooltip label={reason} disabled={reason === null} side={side}>{control}</Tooltip>
        <span id={reasonId} hidden>{reason}</span>
      </>
    ) : control),
  };
}
