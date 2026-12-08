import * as React from "react";
// Presentational chat primitives — styled slots for an agent/comment chat surface.
// No `@assistant-ui`/`streamdown` coupling: a consumer (the agents addon) wires the
// streaming runtime and markdown around these. Tokens + `tone`/`Fill` follow the base
// design system; copy routes through `useUiT`.

import { forwardRef } from "react";
import type {
  ButtonHTMLAttributes,
  HTMLAttributes,
  ReactElement,
  ReactNode,
} from "react";

import { useUiT } from "../../i18n";
import { barVariants } from "../../layouts/bar";
import { cn } from "../../lib/cn";
import { useRender, type UseRenderRenderProp } from "../../lib/slot";
import type { Tone } from "../../lib/tones";
import { tv } from "../../lib/variants";
import { ToolbarRoot } from "../../ui/toolbar";
import { Chip } from "../../ui/chip";
import { CodeBlock } from "../../ui/code";
import { POPUP_BASE, POPUP_LIST } from "../../ui/popover";
import { StatusDot } from "../../ui/status-icon";
import { Skeleton } from "../../ui/skeleton";
import { textRoleVariants } from "../../ui/text";
import { formatJson } from "../../widgets/json-format";

// ---------------------------------------------------------------------------
// Header
// ---------------------------------------------------------------------------

export interface ChatHeaderProps extends Omit<HTMLAttributes<HTMLElement>, "title"> {
  title: ReactNode;
  subtitle?: ReactNode;
  statusLabel?: ReactNode;
  statusTone?: Tone;
  actions?: ReactNode;
}

/** Chat surface header: a status dot, title/subtitle, an optional status tag, and an
 *  actions row (cog / clear / reconnect as ghost `sm` Buttons).
 * @kind region
 * @region aside-head
 */
export function ChatHeader({
  title,
  subtitle,
  statusLabel,
  statusTone = "neutral",
  actions,
  className,
  ...props
}: ChatHeaderProps): ReactElement {
  return (
    <header
      className={cn("border-b border-border-subtle bg-sheet-2 px-3 py-2", className)}
      {...props}
    >
      <div className="flex min-w-0 items-center gap-2">
        <StatusDot tone={statusTone} aria-hidden />
        <div className="min-w-0 flex-1">
          <div className="truncate text-13 font-medium text-fg">{title}</div>
          {subtitle ? <div className={textRoleVariants({ role: "caption", truncate: true })}>{subtitle}</div> : null}
        </div>
        {statusLabel ? (
          <Chip tone={statusTone}>
            {statusLabel}
          </Chip>
        ) : null}
      </div>
      {actions ? (
        <div className="mt-2 flex items-center justify-end gap-1.5">{actions}</div>
      ) : null}
    </header>
  );
}

export interface ChatBarProps extends Omit<HTMLAttributes<HTMLElement>, "title"> {
  /** The leading slot — e.g. a status dot + an agent/thread chooser. */
  start?: ReactNode;
  /** The trailing slot — e.g. a single overflow (⋯) menu. */
  end?: ReactNode;
}

/** A dense, single-row chat header frame: a leading `start` slot (status + chooser) and a
 *  trailing `end` slot (overflow menu), divided by a bottom border. Pure presentation — the
 *  consumer composes the chooser/menu; this owns only the dense bar layout, a `Toolbar`.
 * @kind region
 * @region command-band
 */
export function ChatBar({ start, end, className, ...props }: ChatBarProps): ReactElement {
  return (
    <ToolbarRoot
      render={<header />}
      className={cn(
        barVariants({
          edge: "bottom",
          tone: "sheet2",
          gap: 2,
          justify: "between",
        }),
        // `px-3 py-2` is the chat bar's intentional snug rhythm (off the bar pad
        // scale), so it rides on top of the recipe.
        "px-3 py-2",
        className,
      )}
      {...props}
    >
      <div className="flex min-w-0 items-center gap-2">{start}</div>
      {end ? <div className="flex shrink-0 items-center gap-1.5">{end}</div> : null}
    </ToolbarRoot>
  );
}

// ---------------------------------------------------------------------------
// Session rail (thread/session switcher list)
// ---------------------------------------------------------------------------
// A semantic `nav > ul > li > a` list for switching between sessions/threads (the
// full-page agent sessions view backs it with its running-agents query). Distinct
// from a Menu (these are navigable destinations, not commands) and from a Select
// listbox (the active row is `aria-current="page"`, not `aria-selected`). Pure
// presentation — the consumer supplies the status slot and the router `Link` via
// `render`.

export interface SessionRailProps extends Omit<HTMLAttributes<HTMLElement>, "title"> {
  /** Accessible name for the nav landmark (e.g. "Running agents"). */
  label: string;
  /** Optional header slot above the list — e.g. a "+ New" control. */
  action?: ReactNode;
  /** Marks the list busy while sessions load; the rail renders its own skeleton rows meanwhile. */
  busy?: boolean;
  /** How many skeleton rows a busy rail shows (default 5). */
  busyCount?: number;
  /** The hint shown when there are no sessions and the rail is not busy. */
  empty?: ReactNode;
  children?: ReactNode;
}

/** The left rail of a sessions view: a labelled `nav` with an optional header action
 *  ("+ New") over a scrollable `ul` of `SessionRailItem` rows.
 * @kind region
 * @region explorer-pane
 */
export function SessionRail({
  label,
  action,
  busy,
  busyCount = 5,
  empty,
  className,
  children,
  ...props
}: SessionRailProps): ReactElement {
  const rows = React.Children.toArray(children);
  return (
    <nav
      aria-label={label}
      // Fills its host (a collapsible Workbench primary pane owns width, border,
      // and bg); keeps only the inner nav > ul scaffold.
      className={cn("flex h-full min-h-0 w-full flex-col", className)}
      {...props}
    >
      {action ? <div className="border-b border-border-subtle p-2">{action}</div> : null}
      <ul aria-busy={busy || undefined} className="min-h-0 flex-1 space-y-0.5 overflow-y-auto p-2">
        {busy && rows.length === 0
          ? Array.from({ length: busyCount }, (_, index) => (
            <li key={index} aria-hidden className="px-2 py-1.5"><Skeleton shape="text" size="md" /></li>
          ))
          : rows.length === 0 && empty
            ? <li className={cn(textRoleVariants({ role: "meta" }), "px-2 py-3")}>{empty}</li>
            : rows}
      </ul>
    </nav>
  );
}

// This is a communication-specific multi-slot session row (status dot + name +
// muted handle) that the consumer binds to a link or button via `render`.
/**
 * @kind token
 */
export const sessionRailItemVariants = tv({
  base: "flex min-h-8 w-full items-center gap-2 rounded-6 px-2 py-1 text-left text-13 text-fg-2 no-underline outline-none transition-colors hover:bg-inset hover:text-fg focus-visible:focus-ring",
  variants: {
    active: {
      true: "selected font-medium hover:selected",
      false: "",
    },
  },
  defaultVariants: { active: false },
});

export interface SessionRailItemProps {
  /** Whether this row is the open session — sets `aria-current="page"` + `data-active`. */
  active?: boolean;
  /** Leading status slot — e.g. a `StatusDot` for the session's runtime status. */
  status?: ReactNode;
  /** Trailing muted handle slot — e.g. the model handle. */
  handle?: ReactNode;
  /** A router `Link` or session-selection button (defaults to a plain `<a>`). */
  render?: UseRenderRenderProp<{ active: boolean }>;
  className?: string;
  /** The row's primary label (the session/agent name). */
  children: ReactNode;
}

/** One session rail row: a `<li>` wrapping a link or button supplied via `render`,
 *  with a leading status slot, a truncated name, and an optional muted handle.
 *  The active row carries `aria-current="page"` and a `data-active` highlight.
 * @owner SessionRail
 */
export function SessionRailItem({
  active = false,
  status,
  handle,
  render,
  className,
  children,
}: SessionRailItemProps): ReactElement {
  const anchor = useRender<{ active: boolean }, HTMLElement>({
    defaultTagName: "a",
    render,
    state: { active },
    props: {
      "aria-current": active ? "page" : undefined,
      "data-active": active || undefined,
      className: sessionRailItemVariants({ active, className }),
      children: (
        <>
          {status}
          {/* Name on the first line, the handle (e.g. the model) as a caption below it. */}
          <span className="flex min-w-0 flex-1 flex-col">
            <span className="truncate">{children}</span>
            {handle ? (
              <span className={textRoleVariants({ role: "caption", truncate: true })} title={typeof handle === "string" ? handle : undefined}>{handle}</span>
            ) : null}
          </span>
        </>
      ),
    },
  });
  return <li>{anchor}</li>;
}

// ---------------------------------------------------------------------------
// Message bubble
// ---------------------------------------------------------------------------

export type ChatBubbleRole = "user" | "assistant" | "system";

export interface ChatBubbleProps extends Omit<HTMLAttributes<HTMLDivElement>, "role"> {
  role: ChatBubbleRole;
  /** `conversation`: a reading-column transcript — the user's message in a soft bubble,
   *  the assistant's as plain full-width text. Default: both as bubbles. */
  layout?: "bubbles" | "conversation";
}

/** A role-aligned message bubble: user trails right on brand fill, assistant/system lead
 *  left on a bordered sheet.
 * @kind fragment
 */
export function ChatBubble({ role, layout = "bubbles", className, children, ...props }: ChatBubbleProps): ReactElement {
  const conversation = layout === "conversation" && role !== "system";
  return (
    <div
      className={cn("flex", role === "user" ? "justify-end" : "justify-start", className)}
      {...props}
    >
      <div
        className={conversation
          ? cn("min-w-0 text-13 leading-relaxed text-fg",
            role === "user" ? "max-w-[88%] rounded-12 border border-border-subtle bg-sheet-2 px-4 py-2.5" : "w-full")
          : cn(
            "max-w-[88%] rounded-6 px-3 py-2 text-13 leading-relaxed shadow-xs",
            role === "user"
              ? "bg-brand text-on-brand"
              : "border border-border-subtle bg-sheet-2 text-fg",
          )}
      >
        {children}
      </div>
    </div>
  );
}

export interface ChatTypingIndicatorProps {
  /** Overrides the announced label (defaults to `chat.typing`). */
  label?: ReactNode;
  className?: string;
}

/** An animated three-dot "thinking" indicator for a started-but-empty assistant turn.
 *  Presentation only — the consumer gates it on the runtime's running state (e.g. the
 *  assistant-ui `ThreadPrimitive.If running` filter on the last empty message). The dots are
 *  `aria-hidden`; an `aria-live="polite"` label (default `chat.typing`) announces it to
 *  assistive tech, and the motion is gated behind `motion-safe`.
 * @kind fragment
 */
export function ChatTypingIndicator({ label, className }: ChatTypingIndicatorProps): ReactElement {
  const t = useUiT();
  return (
    <div aria-live="polite" className={cn("flex items-center gap-1.5", className)}>
      <span className="sr-only">{label ?? t("chat.typing")}</span>
      <span aria-hidden className="flex items-center gap-1">
        <span className="size-1.5 rounded-full bg-fg-muted motion-safe:animate-bounce [animation-delay:-0.3s]" />
        <span className="size-1.5 rounded-full bg-fg-muted motion-safe:animate-bounce [animation-delay:-0.15s]" />
        <span className="size-1.5 rounded-full bg-fg-muted motion-safe:animate-bounce" />
      </span>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Slash-command palette (presentational slots)
// ---------------------------------------------------------------------------
// Styled, assistant-ui-free slots a consumer composes into a trigger/slash popover.
// The popover binding (e.g. assistant-ui's `Unstable_TriggerPopover`) supplies the
// listbox `role`/`id`/`aria-*` and the per-item `role`/`data-highlighted` via a Slot
// merge, so each slot must SPREAD the merged props + ref and never hard-set those.

export type ChatCommandListProps = HTMLAttributes<HTMLDivElement>;

/** The floating command-palette panel: a popover-surfaced, scrollable list. The binding
 *  merges `role="listbox"`/`id`/`aria-*` onto it, so it only spreads props + ref.
 * @kind fragment
 */
export const ChatCommandList = forwardRef<HTMLDivElement, ChatCommandListProps>(
  function ChatCommandList({ className, ...props }, ref) {
    return <div ref={ref} className={cn(POPUP_BASE, POPUP_LIST, className)} {...props} />;
  },
);

export interface ChatCommandItemProps
  extends Omit<ButtonHTMLAttributes<HTMLButtonElement>, "children"> {
  label: ReactNode;
  description?: ReactNode;
}

/** One command row: a left-aligned label over an optional muted description. The binding
 *  merges `role="option"`/`data-highlighted`/handlers onto the button, so it spreads the
 *  rest + ref and only owns the visual.
 * @kind fragment
 */
export const ChatCommandItem = forwardRef<HTMLButtonElement, ChatCommandItemProps>(
  function ChatCommandItem({ label, description, className, ...props }, ref) {
    return (
      <button
        ref={ref}
        type="button"
        className={cn(
          "flex w-full flex-col items-start gap-0.5 rounded-6 px-2 py-1.5 text-left outline-none data-[highlighted]:bg-inset",
          className,
        )}
        {...props}
      >
        <span className="text-13 text-fg">{label}</span>
        {description ? <span className={textRoleVariants({ role: "caption", truncate: true })}>{description}</span> : null}
      </button>
    );
  },
);

export interface ChatCommandEmptyProps {
  children: ReactNode;
  className?: string;
}

/** The "no matching commands" row shown when the query filters every command out.
 * @kind fragment
 */
export function ChatCommandEmpty({ children, className }: ChatCommandEmptyProps): ReactElement {
  return <div className={cn(textRoleVariants({ role: "caption" }), "px-2 py-1.5", className)}>{children}</div>;
}

// ---------------------------------------------------------------------------
// Tool call + reasoning + context
// ---------------------------------------------------------------------------

export interface ToolFallbackProps {
  toolName: string;
  /** ACP tool-call status; falls back to a running/complete/error label derived from
   *  `result`/`isError` when absent. */
  status?: string;
  input?: unknown;
  result?: unknown;
  isError?: boolean;
  /** `quiet`: one muted line whose details stay collapsed until asked for (a reading transcript). */
  density?: "card" | "quiet";
}

/** A tool-call card with its name and status. Calls with input or output disclose
 *  scrollable details, open until a result arrives.
 * @kind fragment
 */
export function ToolFallback({
  toolName,
  status,
  input,
  result,
  isError = false,
  density = "card",
}: ToolFallbackProps): ReactElement {
  const t = useUiT();
  const hasResult = result !== undefined && result !== null;
  const hasInput = input !== undefined && input !== null;
  const label = status ?? (!hasResult ? t("chat.tool.status.running") : isError ? t("chat.tool.status.error") : t("chat.tool.status.complete"));
  const quiet = density === "quiet";
  const frame = quiet ? "mb-1 text-2xs text-fg-muted" : "mb-2 rounded-6 border border-border-subtle bg-inset px-2 py-1 text-2xs";
  const heading = <>{toolName}<span className={cn("ml-1", !quiet && "text-fg-muted")}>({label})</span></>;
  if (!hasInput && !hasResult) return <div className={cn(frame, !quiet && "font-medium")}>{heading}</div>;
  return (
    <details className={frame} open={quiet ? undefined : !hasResult}>
      <summary className={quiet ? "cursor-pointer rounded-4 outline-none hover:text-fg focus-visible:focus-ring" : "cursor-pointer font-medium"}>{heading}</summary>
      {hasInput ? (
        <CodeBlock wrap tone="muted" className="mt-1 max-h-32 overflow-auto">
          {`${t("chat.tool.input")}: ${toolText(input)}`}
        </CodeBlock>
      ) : null}
      {hasResult ? (
        <CodeBlock wrap tone={isError ? "danger" : "muted"} className="mt-1 max-h-32 overflow-auto">
          {`${t("chat.tool.result")}: ${toolText(result)}`}
        </CodeBlock>
      ) : null}
    </details>
  );
}

export interface MessageReasoningFrameProps {
  children: ReactNode;
  className?: string;
}

/** A muted, collapsible "Thinking" frame for an assistant reasoning/thought stream.
 * @kind fragment
 */
export function MessageReasoningFrame({ children, className }: MessageReasoningFrameProps): ReactElement {
  const t = useUiT();
  return (
    <details className={cn("my-1 rounded-6 border border-border-subtle bg-inset px-2 py-1 text-2xs", className)}>
      <summary className="cursor-pointer font-medium text-fg-muted">{t("chat.reasoning.label")}</summary>
      <CodeBlock wrap tone="muted" className="mt-1 max-h-48 overflow-auto">
        {children}
      </CodeBlock>
    </details>
  );
}

export interface ContextBlockProps {
  label: ReactNode;
  children: ReactNode;
  className?: string;
}

/** A collapsible block for a (long) system-context / metadata payload — used in the chat
 *  header's settings popover to show the rendered `<system_context>`.
 * @kind fragment
 */
export function ContextBlock({ label, children, className }: ContextBlockProps): ReactElement {
  return (
    <details className={cn("rounded-6 border border-border-subtle bg-inset px-3 py-2", className)}>
      <summary className="cursor-pointer text-2xs font-medium text-fg-muted">{label}</summary>
      <CodeBlock wrap tone="muted" className="mt-2 max-h-48 overflow-auto text-2xs">
        {children}
      </CodeBlock>
    </details>
  );
}

/** A tool payload as text: raw when it already is text, JSON otherwise. */
function toolText(value: unknown): string {
  if (value == null) return "";
  return typeof value === "string" ? value : formatJson(value);
}
