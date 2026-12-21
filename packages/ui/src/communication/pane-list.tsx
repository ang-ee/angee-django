import * as React from "react";

import { Glyph } from "../chrome/Glyph";
import { useUiT } from "../i18n";
import { cn } from "../lib/cn";
import { useInAppLink } from "../lib/in-app-link";
import { shownContent } from "../lib/shown-content";
import { Chip } from "../ui/chip";
import { Avatar, type AvatarProps } from "../ui/avatar";
import { Popover, type PopoverRootProps } from "../ui/popover";
import { Skeleton, SkeletonStatus } from "../ui/skeleton";
import { StatusIcon, type StatusIconTone } from "../ui/status-icon";

/**
 * The one row anatomy of every side pane list: the Timeline rail, Tasks, the
 * Links groups, a drill-in's references. A row is a pointer: glyph or avatar, `title ·
 * detail`, a right-aligned meta (time, due), a muted second line and one verb
 * for a distinct secondary action. It is a link when its target has a page, a button when it
 * opens something beside it; an unavailable row stays listed, muted, with why. Labels name days and sections above rows. Type
 * sits on the 13/12 scale; nothing in a pane list picks its own size.
 */

export interface PaneRowProps {
  /** The leading glyph, through the status icon so tones agree across panes. */
  icon?: string;
  /** Identity in place of the glyph, inside the primary target. */
  avatar?: Pick<AvatarProps, "src" | "initials" | "alt">;
  tone?: StatusIconTone;
  /** A custom leading control (a checkbox) in place of the glyph. */
  leading?: React.ReactNode;
  title: React.ReactNode;
  /** Follows the title on the same line, muted. */
  detail?: React.ReactNode;
  /** Right-aligned on the first line: a time, a due date, a size. */
  meta?: React.ReactNode;
  /** The muted second line: actor, folded summary, assignee. */
  sub?: React.ReactNode;
  /**
   * A string describes the row's primary action in its tooltip. A node is a
   * distinct, always visible secondary control beside the row's link or button.
   */
  verb?: React.ReactNode;
  /** Draws the warning dot and emphasises the title: this row waits on the viewer. */
  needsMe?: boolean;
  selected?: boolean;
  /** A destination makes the row a native link, with the host's navigation and preload behavior. */
  href?: string;
  /**
   * Runs when the row's link is pressed, before it is followed. Preventing the event's default
   * keeps the page, for a row that opens its record beside it; the link still names the record's page.
   */
  onClick?: React.MouseEventHandler<HTMLElement>;
  target?: React.HTMLAttributeAnchorTarget;
  rel?: string;
  /** For rows that open an action without a destination. Otherwise the row is non-interactive. */
  onOpen?: () => void;
  /** The native tooltip, usually the verb. */
  label?: string;
  /**
   * The row's action is unavailable: it is listed, muted, and neither opens nor
   * navigates. It stays reachable by keyboard so its `disabledReason` is announced.
   */
  disabled?: boolean;
  /** Why the row is unavailable (implies `disabled`; null, false and "" are no reason): shown in full under the title and read as its description. */
  disabledReason?: React.ReactNode;
  /**
   * Names the row: it becomes a `group` of that name holding its control, leading control
   * and verb, so the row is found by role. The control keeps the name its content gives it.
   * An empty name is no name.
   */
  "aria-label"?: string;
  className?: string;
}

// The row's box, shared by the row and its loading skeleton so both keep one geometry.
const ROW_LAYOUT = "flex w-full items-start gap-2 rounded-6 px-2 py-2";
// The row's own control carries `aria-current`; the wrapper reads it for the selected fill.
// An unavailable row takes no hover fill: nothing happens on it.
const ROW_CLASS = `group/row ${ROW_LAYOUT} text-left has-[[aria-current=true]]:selected`;
const ROW_HOVER_CLASS = "hover:bg-canvas/70";
const TARGET_CLASS = "flex min-w-0 flex-1 gap-2 rounded-4 text-left outline-none focus-visible:focus-ring";
const UNAVAILABLE_TARGET_CLASS = "cursor-not-allowed text-fg-muted";

/**
 * @kind fragment
 */
export function PaneRow({
  icon, avatar, tone = "muted", leading, title, detail, meta, sub, verb, needsMe = false, selected, href, target, rel, onClick, onOpen, label,
  disabled = false, disabledReason, "aria-label": ariaLabel, className,
}: PaneRowProps): React.ReactElement {
  const link = useInAppLink(href, { onClick });
  const reasonId = React.useId();
  const reason = shownContent(disabledReason);
  const unavailable = disabled || reason !== null;
  const glyph = (
    <span className="relative mt-0.5 shrink-0">
      {avatar ? <Avatar size="sm" {...avatar} /> : <StatusIcon tone={tone} icon={icon ?? "activity"} size="sm" />}
      {needsMe ? <span className="absolute -right-0.5 -top-0.5 size-2 rounded-full bg-warning-text ring-2 ring-sheet" /> : null}
    </span>
  );
  const body = (
    <span className="min-w-0 flex-1">
      <span className="flex items-baseline gap-2">
        <span className="min-w-0 flex-1 truncate text-13">
          <span className={needsMe ? "font-semibold" : "font-medium"}>{title}</span>
          {detail !== undefined && detail !== null ? <span className="text-fg-muted"> · {detail}</span> : null}
        </span>
        {meta ? <span className="shrink-0 text-12 tabular-nums text-fg-muted">{meta}</span> : null}
      </span>
      {sub ? <span className="block min-w-0 truncate text-12 text-fg-muted">{sub}</span> : null}
      {/* The reason wraps rather than truncates; it is the control's description, not part of its name. */}
      {reason !== null ? <span id={reasonId} aria-hidden="true" className="block min-w-0 text-12 text-fg-muted">{reason}</span> : null}
    </span>
  );
  const common = { title: label ?? (typeof verb === "string" ? verb : undefined), "aria-current": selected ? true : undefined } as const;
  // The leading control and the verb are interactive on their own, so they sit
  // beside the row's link or button rather than inside it. An unavailable row is a
  // focusable, inert button: keyboard users reach it and hear why it does nothing.
  const control = unavailable
    ? <button type="button" aria-disabled="true" aria-current={common["aria-current"]}
      aria-describedby={reason !== null ? reasonId : undefined}
      className={cn(TARGET_CLASS, UNAVAILABLE_TARGET_CLASS)}>{leading ? null : glyph}{body}</button>
    : href
    ? <a href={href} target={target} rel={rel} {...common} {...link} className={TARGET_CLASS}>{leading ? null : glyph}{body}</a>
    : onOpen ? <button type="button" {...common} className={TARGET_CLASS} onClick={onOpen}>{leading ? null : glyph}{body}</button>
      : <span {...common} className={TARGET_CLASS}>{leading ? null : glyph}{body}</span>;
  return (
    <span role={ariaLabel ? "group" : undefined} aria-label={ariaLabel || undefined}
      className={cn(ROW_CLASS, !unavailable && ROW_HOVER_CLASS, className)}>
      {leading ? <span className="mt-0.5 shrink-0">{leading}</span> : null}
      {control}
      {verb && typeof verb !== "string" ? (
        <span className="flex shrink-0 items-center self-center text-12 text-fg-muted [&>*]:rounded-4 [&>*]:hover:bg-canvas">
          {verb}
        </span>
      ) : null}
    </span>
  );
}

/** The rows of one pane list.
 * @owner PaneRow
 */
export function PaneRows({ children, className, ...rest }: React.HTMLAttributes<HTMLUListElement>): React.ReactElement {
  return <ul className={cn("flex flex-col", className)} {...rest}>{children}</ul>;
}

const SKELETON_TITLE_WIDTHS = ["w-2/3", "w-1/2", "w-3/4", "w-3/5"] as const;

export interface PaneRowsSkeletonProps {
  /** Announced while the rows load; no loading copy is visible. */
  loadingLabel: React.ReactNode;
  rowCount?: number;
  className?: string;
}

/**
 * Rows of a pane list whose first page is loading: each keeps the row's box,
 * its leading glyph and its title and second lines, under one status that
 * announces `loadingLabel`. A pane composes it instead of drawing its own row blocks.
 * @owner PaneRow
 */
export function PaneRowsSkeleton({ loadingLabel, rowCount = 4, className }: PaneRowsSkeletonProps): React.ReactElement {
  return (
    <SkeletonStatus loadingLabel={loadingLabel} className={cn("flex flex-col", className)}>
      {Array.from({ length: Math.max(1, rowCount) }, (_, index) => (
        <div key={index} aria-hidden="true" className={ROW_LAYOUT}>
          <Skeleton shape="avatar" className="mt-0.5 size-4 shrink-0" />
          <div className="min-w-0 flex-1 space-y-2 py-0.5">
            <Skeleton shape="text" size="sm" className={SKELETON_TITLE_WIDTHS[index % SKELETON_TITLE_WIDTHS.length]} />
            <Skeleton shape="text" size="sm" className="w-1/3" />
          </div>
        </div>
      ))}
    </SkeletonStatus>
  );
}

export interface PaneLabelProps {
  children: React.ReactNode;
  /** A navigable label; its control remains separate from the expansion chevron. */
  labelAction?: React.ReactNode;
  count?: number;
  /** Folded sections open and close from their label. */
  folded?: boolean;
  onToggle?: () => void;
  /** The label's one verb (a group's "Upload", "Bind"). */
  action?: React.ReactNode;
  /**
   * Names the label's list item, which takes no name from its content, so the label is
   * found by role. The name includes the visible text, which stays the label. An empty name is no name.
   */
  "aria-label"?: string;
  className?: string;
}

/** A day or section label above rows: 12px, muted, with an optional count, fold and verb.
 * @kind fragment
 */
export function PaneLabel({ children, labelAction, count, folded, onToggle, action, "aria-label": ariaLabel, className }: PaneLabelProps): React.ReactElement {
  const t = useUiT();
  const text = (
    <>
      {onToggle ? <Glyph name={folded ? "chevron-right" : "chevron-down"} /> : null}
      <span className="truncate">{children}</span>
      {typeof count === "number" ? <span className="font-normal">· {count}</span> : null}
    </>
  );
  return (
    <li aria-label={ariaLabel || undefined}
      className={cn("group flex items-center gap-1 px-1 pb-1 pt-4 text-12 font-medium text-fg-muted first:pt-1", className)}>
      {labelAction ? <>
        {onToggle ? <button type="button" aria-expanded={!folded}
          aria-label={t(folded ? "chrome.expandItem" : "chrome.collapseItem", { label: typeof children === "string" ? children : "" })}
          onClick={onToggle} className="shrink-0 rounded-4 p-1 hover:bg-canvas focus-visible:focus-ring">
          <Glyph name={folded ? "chevron-right" : "chevron-down"} />
        </button> : null}
        <span className="min-w-0 flex-1">{labelAction}</span>
        {typeof count === "number" ? <span className="shrink-0 font-normal tabular-nums">{count}</span> : null}
      </> : onToggle ? (
        <button type="button" aria-expanded={!folded} onClick={onToggle} className="flex min-w-0 items-center gap-1 rounded-4 hover:text-fg">{text}</button>
      ) : text}
      {/* The verb shows on hover or focus, so a list of labels reads as labels, not as a column of links. */}
      {action ? <span className="ml-auto flex shrink-0 items-center text-link opacity-0 transition-opacity group-hover:opacity-100 group-focus-within:opacity-100">{action}</span> : null}
    </li>
  );
}

/** A label's verb: a small link-coloured button with a glyph.
 * @owner PaneLabel
 */
export function PaneLabelAction({ icon, children, className, ...props }: React.ComponentPropsWithRef<"button"> & { icon?: string }): React.ReactElement {
  return (
    <button type="button" {...props} className={cn("flex items-center gap-0.5 rounded-6 px-1 text-12 font-normal text-link hover:bg-canvas disabled:opacity-50", className)}>
      {icon ? <Glyph name={icon} /> : null}{children}
    </button>
  );
}

/** A group's small action picker, using the native popover's controlled or uncontrolled lifetime.
 * @owner PaneLabel
 */
export function PaneLabelPopover({ icon, label, children, ...props }: Pick<PopoverRootProps, "open" | "onOpenChange"> & {
  icon: string;
  label: string;
  children: React.ReactNode;
}): React.ReactElement {
  return <Popover.Root {...props}>
    <Popover.Trigger render={<PaneLabelAction icon={icon}>{label}</PaneLabelAction>} />
    <Popover.Portal>
      <Popover.Positioner align="end" sideOffset={4}>
        <Popover.Content aria-label={label} className="flex w-64 flex-col gap-2 p-3 text-13">{children}</Popover.Content>
      </Popover.Positioner>
    </Popover.Portal>
  </Popover.Root>;
}

export interface ScopeChipProps {
  label: React.ReactNode;
  count?: number;
  active: boolean;
  tone?: "warning";
  onClick: () => void;
}

/** A pane toolbar's scope chip: the pressed `Chip`; the count rides inside.
 * @kind fragment
 */
export function ScopeChip({ label, count, active, tone, onClick }: ScopeChipProps): React.ReactElement {
  return (
    <Chip size="sm" tone={tone ?? "muted"} pressed={active} onClick={onClick} className="whitespace-nowrap">
      {label}{typeof count === "number" ? <span className="ml-1 tabular-nums opacity-70">{count}</span> : null}
    </Chip>
  );
}
