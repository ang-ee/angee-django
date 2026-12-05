// Presentational message primitives — the multi-actor record-chatter *feed* and the
// cross-surface message atoms shared with the role-aligned chat transcript
// (`communication/chat`). No transport coupling: a consumer wires the GraphQL/urql
// data, the mutations, and any streaming runtime around these. Tokens + `tone` follow
// the base design system; copy routes through `useUiT`.

import { useEffect, useId, useMemo, useRef, useState, type HTMLAttributes, type ReactElement, type ReactNode } from "react";

import { Glyph } from "../../chrome/Glyph";
import { AbsoluteTime } from "../../fragments/AbsoluteTime";
import { RemoteImagesBlockedNotice } from "../../fragments/RemoteImagesBlockedNotice";
import { useUiT } from "../../i18n";
import { cn } from "../../lib/cn";
import { formatNumber } from "../../lib/format-number";
import { isCrossOriginHttpUrl, sameOriginUrl, urlOrigin } from "../../lib/url-origin";
import { useRootTokens } from "../../lib/use-root-tokens";
import { formatSize, isImageMime, normaliseMime } from "../../preview/model";
import { useRuntimeRemoteImages } from "../../runtime";
import { formatDayLabel, type DateFormatValue } from "../../widgets/date-format";
import { Chip, type ChipTone } from "../../ui/chip";
import { Kbd } from "../../ui/kbd";
import { textRoleVariants } from "../../ui/text";
import { Textarea, textareaVariants } from "../../ui/textarea";

// ---------------------------------------------------------------------------
// Feed
// ---------------------------------------------------------------------------

export interface MessageFeedProps extends HTMLAttributes<HTMLUListElement> {
  /** Accessible name for the feed list (e.g. "Comments"). */
  label?: string;
  /** Marks the list busy while messages load (skeleton rows render as children). */
  busy?: boolean;
}

/** A single-column, chronological message feed: a semantic `ul` of `MessageRow`
 *  items (with optional `MessageDaySeparator` rows between day groups). Unlike the
 *  role-aligned `ChatBubble` transcript, every actor renders in one left-aligned
 *  column — the direction/channel is an inline affordance on the row, never an L/R
 *  split.
 *
 *  Deliberately non-virtualized: a record chatter thread is bounded (≤50 messages),
 *  so a plain list is correct and cheaper than a virtualizer. An unbounded surface
 *  (a channel conversation transcript) must wire `useVirtualizer` instead — the
 *  `@tanstack/react-virtual` owner — rather than reaching for this feed.
 * @kind fragment
 */
export function MessageFeed({ label, busy, className, children, ...props }: MessageFeedProps): ReactElement {
  return (
    <ul
      aria-label={label}
      aria-busy={busy || undefined}
      className={cn("flex flex-col gap-4", className)}
      {...props}
    >
      {children}
    </ul>
  );
}

export interface MessageDaySeparatorProps extends Omit<HTMLAttributes<HTMLElement>, "children"> {
  /** Use div within a virtualized message row; feeds default to a list item. */
  as?: "li" | "div";
  /** The day the bucket holds; the separator labels it through `formatDayLabel`. */
  date: DateFormatValue;
  /** The calendar zone that decides the day, when the feed is read in one. */
  timeZone?: string;
}

/** An optional day-group separator row: a centered, muted label dividing the feed into
 *  day buckets. The consumer decides where the day boundaries fall; the label is the
 *  shared day label (Today, Yesterday, a weekday, then the date).
 * @kind fragment
 */
export function MessageDaySeparator({ date, timeZone, className, as: Component = "li", ...props }: MessageDaySeparatorProps): ReactElement {
  return (
    <Component className={cn("flex items-center gap-2 py-1", className)} {...props}>
      <span className="h-px flex-1 bg-border-subtle" aria-hidden />
      <span className={cn(textRoleVariants({ role: "caption" }), "shrink-0")}>{formatDayLabel(date, { timeZone })}</span>
      <span className="h-px flex-1 bg-border-subtle" aria-hidden />
    </Component>
  );
}

// ---------------------------------------------------------------------------
// Row
// ---------------------------------------------------------------------------

export interface MessageRowProps extends Omit<HTMLAttributes<HTMLLIElement>, "title"> {
  /** Leading avatar slot (e.g. an `Avatar` for the author). */
  avatar?: ReactNode;
  /** The author name / handle. */
  author?: ReactNode;
  /** The message timestamp — rendered absolutely (the clock time, full stamp as tooltip) in the row header. */
  timestamp?: Date | string | null;
  /** Calendar time zone for the timestamp label. */
  timeZone?: string;
  /** Inline meta beside the timestamp (e.g. an "edited" marker). */
  meta?: ReactNode;
  /** A direction/channel affordance (e.g. a "Email · Inbound" tag) for interleaved
   *  transport messages, rendered in the header row. */
  channel?: ReactNode;
  /** An attachments slot (download chips / thumbnails). */
  attachments?: ReactNode;
  /** A reactions slot — compose `ReactionBar`. */
  reactions?: ReactNode;
  /** A hover-revealed action row — compose `MessageActions`. */
  actions?: ReactNode;
  /** The message body / rendered parts. */
  children?: ReactNode;
}

/** One feed message: a leading avatar column and a content column carrying the author,
 *  an optional channel/direction affordance, an `AbsoluteTime`, the body, and the
 *  attachments / reactions / actions slots. The row is a `group`, so a
 *  `MessageActions` slot reveals on hover/focus. Pure presentation — every slot is
 *  composed by the consumer.
 * @kind fragment
 */
export function MessageRow({
  avatar,
  author,
  timestamp,
  timeZone,
  meta,
  channel,
  attachments,
  reactions,
  actions,
  className,
  children,
  ...props
}: MessageRowProps): ReactElement {
  return (
    <li className={cn("group flex gap-2.5", className)} {...props}>
      {avatar ? <div className="shrink-0 pt-0.5">{avatar}</div> : null}
      <div className="min-w-0 flex-1">
        {author || channel || timestamp || meta ? (
          <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
            {author ? <span className="text-13 font-medium text-fg">{author}</span> : null}
            {channel}
            {timestamp ? (
              <AbsoluteTime value={timestamp} timeZone={timeZone} className={textRoleVariants({ role: "caption" })} />
            ) : null}
            {meta ? <span className={textRoleVariants({ role: "caption" })}>{meta}</span> : null}
          </div>
        ) : null}
        {children ? <div className="mt-0.5 whitespace-pre-wrap text-13 leading-relaxed text-fg">{children}</div> : null}
        {attachments ? <div className="mt-2 space-y-1">{attachments}</div> : null}
        {reactions ? <div className="mt-2">{reactions}</div> : null}
        {actions}
      </div>
    </li>
  );
}

// ---------------------------------------------------------------------------
// Parts
// ---------------------------------------------------------------------------

export interface MessagePartMime {
  mime_type?: string | null;
  label?: string | null;
}

export interface MessagePartFile {
  id?: string | null;
  filename?: string | null;
  title?: string | null;
  url?: string | null;
  size_bytes?: number | null;
  mime_type?: MessagePartMime | null;
}

export interface MessagePartFragment {
  id?: string | null;
  text?: string | null;
}

export interface MessagePart {
  id?: string | null;
  /** Original filename and MIME type of this message's use of a file. */
  name?: string | null;
  type?: string | null;
  role?: string | null;
  fragment?: MessagePartFragment | null;
  disposition?: string | null;
  cid?: string | null;
  file?: MessagePartFile | null;
  parent?: Pick<MessagePart, "id" | "type"> | null;
}

export interface MessagePartsViewProps extends Omit<HTMLAttributes<HTMLDivElement>, "children"> {
  /** Ordered message parts as selected by the consumer's transport. */
  parts: readonly MessagePart[];
  /** Resolves a viewable/downloadable URL for a file part. */
  resolveFileUrl?: (file: MessagePartFile) => string | null | undefined;
  /** Optional per-use actions such as backlinks, supplied by the consuming addon. */
  renderPartActions?: (part: MessagePart) => ReactNode;
  /** Reveal and scroll an addressed part, including folded quoted content. */
  activePartId?: string | null;
  /** Opens a file part in the consumer's preview. Without it, an attachment chip
   *  opens the file URL in a new tab, where the server's disposition decides
   *  whether the browser shows the file or downloads it. */
  onPreviewFile?: (part: MessagePart) => void;
}

/** Renders a message's ordered MIME/JMAP part list: title/body/quote/signature text
 *  plus inline images and attachment chips. Presentation only — consumers pass the
 *  already ordered parts and a file-URL resolver; no transport or GraphQL detail lives
 *  here.
 * @kind fragment
 */
export function MessagePartsView({
  parts,
  resolveFileUrl = defaultMessagePartFileUrl,
  renderPartActions,
  activePartId,
  onPreviewFile,
  className,
  ...props
}: MessagePartsViewProps): ReactElement | null {
  const visibleParts = preferredMessageParts(parts);
  if (!visibleParts.some(hasRenderableMessagePart)) return null;
  return (
    <div className={cn("space-y-2 whitespace-normal text-13 leading-relaxed text-current", className)} {...props}>
      {visibleParts.map((part, index) =>
        hasRenderableMessagePart(part) ? (
          <MessagePartItem
            key={messagePartKey(part, index)}
            part={part}
            allParts={parts}
            resolveFileUrl={resolveFileUrl}
            actions={renderPartActions?.(part)}
            active={Boolean(part.id && activePartId === part.id)}
            onPreviewFile={onPreviewFile}
          />
        ) : null,
      )}
    </div>
  );
}

const TEXT_BODY_ROLES = new Set(["TITLE", "BODY", "QUOTED", "SIGNATURE"]);

/** One body, rendered once. MIME multipart/alternative children are ordered from least
 * to most faithful: only the last representation this view supports renders. An ingest
 * that stores the plain text as paragraph parts beside the HTML body is the same case
 * with a different parent: when an HTML body is present, its plain-text siblings
 * (title, body, quote, signature) are the lesser representation and stay hidden; files
 * and every non-text part keep rendering. */
function preferredMessageParts(parts: readonly MessagePart[]): readonly MessagePart[] {
  const preferredByParent = new Map<string, MessagePart>();
  for (const part of parts) {
    const parentId = part.parent?.id;
    if (!parentId || normaliseMime(part.parent?.type) !== "multipart/alternative") continue;
    if (!(part.fragment?.text ?? "").trim()) continue;
    const mime = normaliseMime(part.type);
    if (mime === "text/plain" || mime === "text/html") preferredByParent.set(parentId, part);
  }
  const hasHtmlBody = parts.some((part) =>
    normaliseMime(part.type) === "text/html" && (part.fragment?.text ?? "").trim() !== ""
      && !part.file && TEXT_BODY_ROLES.has(normalisePartValue(part.role) || "BODY"));
  return parts.filter((part) => {
    const text = (part.fragment?.text ?? "").trim();
    const mime = normaliseMime(part.type);
    if (hasHtmlBody && mime === "text/plain" && text && !part.file
      && TEXT_BODY_ROLES.has(normalisePartValue(part.role) || "BODY")) return false;
    const parentId = part.parent?.id;
    if (!parentId || !preferredByParent.has(parentId) || !text) return true;
    return (mime !== "text/plain" && mime !== "text/html") || preferredByParent.get(parentId) === part;
  });
}

function defaultMessagePartFileUrl(file: MessagePartFile): string | null | undefined {
  return file.url;
}

interface MessagePartItemProps {
  part: MessagePart;
  allParts: readonly MessagePart[];
  resolveFileUrl: NonNullable<MessagePartsViewProps["resolveFileUrl"]>;
  actions?: ReactNode;
  active?: boolean;
  onPreviewFile?: MessagePartsViewProps["onPreviewFile"];
}

function MessagePartItem({ part, allParts, resolveFileUrl, actions, active, onPreviewFile }: MessagePartItemProps): ReactElement | null {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => { if (active) ref.current?.scrollIntoView?.({ block: "center" }); }, [active]);
  return <div ref={ref} data-part-id={part.id} className={cn("space-y-1", active && "selected rounded-6 p-2 ring-1 ring-brand/30")}>
    <MessagePartContent part={part} allParts={allParts} resolveFileUrl={resolveFileUrl} active={active} onPreviewFile={onPreviewFile} />
    {actions}
  </div>;
}

function MessagePartContent({ part, allParts, resolveFileUrl, active, onPreviewFile }: MessagePartItemProps): ReactElement | null {
  const t = useUiT();
  const text = part.fragment?.text ?? "";
  const hasText = text.trim() !== "";
  const file = part.file;
  const fileNode = file ? renderMessagePartFile(part, file, resolveFileUrl, t, onPreviewFile) : null;
  const role = normalisePartValue(part.role);
  const textNode = hasText
    ? renderMessagePartText(text, part.type, allParts, resolveFileUrl, t)
    : null;

  if (role === "QUOTED") {
    return <QuotedMessagePart content={textNode} file={fileNode} active={active} />;
  }

  if (role === "TITLE") {
    return (
      <div className="space-y-1">
        {hasText ? <h3 className="text-sm font-semibold leading-snug text-current">{text}</h3> : null}
        {fileNode}
      </div>
    );
  }

  if (role === "SIGNATURE") {
    return (
      <div className="space-y-1 text-current opacity-70">
        {textNode}
        {fileNode}
      </div>
    );
  }

  return (
    <div className="space-y-1">
      {textNode}
      {fileNode}
    </div>
  );
}

interface QuotedMessagePartProps {
  content: ReactNode;
  file: ReactNode;
  active?: boolean;
}

function QuotedMessagePart({ content, file, active }: QuotedMessagePartProps): ReactElement | null {
  const t = useUiT();
  const [open, setOpen] = useState(false);
  useEffect(() => { if (active) setOpen(true); }, [active]);
  const contentId = useId();
  if (!content && !file) return null;
  return (
    <div className="space-y-1">
      <Chip
        tone="inherit"
        size="md"
        aria-expanded={open}
        aria-controls={contentId}
        onClick={() => setOpen((current) => !current)}
        className="opacity-75 hover:opacity-100"
      >
        {open ? t("message.parts.hideQuoted") : t("message.parts.showQuoted")}
      </Chip>
      {open ? (
        <blockquote id={contentId} className="space-y-1 border-l-2 border-current pl-3 text-current opacity-75">
          {content}
          {file}
        </blockquote>
      ) : null}
    </div>
  );
}

function renderMessagePartText(
  text: string,
  mime: string | null | undefined,
  parts: readonly MessagePart[],
  resolveFileUrl: NonNullable<MessagePartsViewProps["resolveFileUrl"]>,
  t: ReturnType<typeof useUiT>,
): ReactNode {
  if (normaliseMime(mime) !== "text/html") {
    return <div className="whitespace-pre-wrap break-words">{text}</div>;
  }
  // The first part naming a content id supplies it; the frame decides which URLs are safe.
  const inlineUrls: Record<string, string> = {};
  for (const part of parts) {
    const cid = part.cid?.trim();
    const url = part.file ? resolveFileUrl(part.file) : undefined;
    if (cid && url && !Object.hasOwn(inlineUrls, cid)) inlineUrls[cid] = url;
  }
  return <MessageHtmlFrame html={text} title={t("message.parts.htmlBody")} inlineUrls={inlineUrls} />;
}

export interface MessageHtmlFrameProps {
  /** The untrusted HTML body. */
  html: string;
  /** The frame's accessible name. */
  title: string;
  /** The body's language tag; set on the document root when it is a well-formed tag. */
  lang?: string;
  /**
   * Content id → URL for `cid:` references. The frame keeps only same-origin paths,
   * http(s) URLs, image data URLs and blob URLs, and admits images from their origins.
   */
  inlineUrls?: Readonly<Record<string, string>>;
  /**
   * Load the body's remote images from the start. An explicit caller choice wins over
   * the deployment setting; with neither, mail keeps them behind the reader control.
   */
  remoteImages?: boolean;
  className?: string;
}

/**
 * Untrusted message HTML in a sandboxed document: no scripts and no same origin;
 * links open in a new tab with no opener and no referrer; a content security policy
 * admits only inline styles and images from data, blob, same-origin addresses and
 * the inline URLs' origins. Cross-origin body images follow the explicit prop, then
 * the deployment setting, and otherwise stay behind the reader control. The
 * framed document carries the frame's title, and its body is a tab stop of its own,
 * whether or not the mail scrolls, before the mail's first link. While the body or
 * anything in the mail has keyboard focus, the document draws a ring on the frame's
 * edges in the theme's `--border-focus`, read when the document is assembled: a theme,
 * brand or light/dark switch reloads an open mail, which returns to its top and shows
 * no ring until the next Tab. The one sandbox for message HTML, shared by message
 * parts and email previews.
 * @kind fragment
 */
export function MessageHtmlFrame({
  html,
  title,
  lang,
  inlineUrls,
  remoteImages,
  className,
}: MessageHtmlFrameProps): ReactElement {
  const runtimeRemoteImages = useRuntimeRemoteImages();
  const ringColor = useRootTokens(RING_COLOR_TOKENS)["--border-focus"];
  const loadFromStart = remoteImages ?? runtimeRemoteImages ?? false;
  return (
    <MessageHtmlFrameDocument
      key={loadFromStart ? "loaded-from-start" : html}
      html={html}
      title={title}
      lang={lang}
      inlineUrls={inlineUrls}
      loadFromStart={loadFromStart}
      ringColor={ringColor}
      className={className}
    />
  );
}

function MessageHtmlFrameDocument({
  html,
  title,
  lang,
  inlineUrls,
  loadFromStart,
  ringColor,
  className,
}: Omit<MessageHtmlFrameProps, "remoteImages"> & {
  loadFromStart: boolean;
  ringColor: string;
}): ReactElement {
  const [readerLoaded, setReaderLoaded] = useState(false);
  const hasRemoteImages = imageAddresses(html).some((address) => isCrossOriginHttpUrl(address));
  const loaded = loadFromStart || readerLoaded;
  return (
    <div className={cn("flex h-96 w-full max-w-full flex-col overflow-hidden rounded-6 border border-current/20", className)}>
      {hasRemoteImages && !loadFromStart ? (
        <RemoteImagesBlockedNotice
          className="border-b border-current/20"
          loaded={readerLoaded}
          onLoad={() => setReaderLoaded(true)}
        />
      ) : null}
      <iframe
        title={title}
        sandbox="allow-popups allow-popups-to-escape-sandbox"
        referrerPolicy="no-referrer"
        srcDoc={sandboxedMessageHtml(html, title, inlineUrls ?? {}, lang, loaded, ringColor)}
        className="block min-h-0 w-full flex-1 bg-white"
      />
    </div>
  );
}

const LANGUAGE_TAG = /^[A-Za-z]{1,8}(?:-[A-Za-z0-9]{1,8})*$/;
const DATA_IMAGE_URL = /^data:image\/[a-z0-9.+-]+;base64,[a-z0-9+/=]*$/i;
const IMAGE_ATTRIBUTE = /\b(src|srcset|background|poster)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))/gi;
const CSS_IMAGE_URL = /\burl\(\s*(?:"([^"]*)"|'([^']*)'|([^\s)]+))\s*\)/gi;
/** The page token the framed document's focus ring is drawn in: the theme's solid focus color, which the controls' focus border reads. */
const RING_COLOR_TOKENS = ["--border-focus"] as const;
/** The framed document's own accent: its links, and its focus ring when the theme's color cannot be used. */
const FRAME_ACCENT = "#2457c5";
/**
 * What the framed style refuses even where the browser parses it as a color: a substitution
 * (`var(`, `env(`, `attr(`) the framed document cannot resolve, a comment that would swallow
 * the rest of the style, `<`, a way out of the `<style>`, and an escape (`\72 ed` is `red`).
 */
const UNFRAMED_COLOR = /(?:var|env|attr)\(|\/\*|[<\\]/i;

/** Image addresses named by HTML attributes or CSS `url()`. `srcset` contributes
 * each candidate; data URLs stay whole because their comma is not a separator.
 */
function imageAddresses(html: string): string[] {
  const addresses: string[] = [];
  for (const match of html.matchAll(IMAGE_ATTRIBUTE)) {
    const value = (match[2] ?? match[3] ?? match[4] ?? "").trim();
    if (!value) continue;
    if (match[1]?.toLowerCase() === "srcset" && !value.toLowerCase().startsWith("data:")) {
      for (const candidate of value.split(",")) {
        const address = candidate.trim().split(/\s+/, 1)[0];
        if (address) addresses.push(address);
      }
    } else {
      addresses.push(value);
    }
  }
  for (const match of html.matchAll(CSS_IMAGE_URL)) {
    const value = (match[1] ?? match[2] ?? match[3] ?? "").trim();
    if (value) addresses.push(value);
  }
  return addresses;
}

/**
 * `color` when the browser parses it as a color the framed style can hold, else the document's
 * own accent; with no `CSS.supports` to ask, the accent. A color with an unclosed function
 * (`rgb(1 2 3`) is refused although the browser parses it, closing the function itself: written
 * into the framed rule, its open bracket would swallow the rest of the rule.
 */
function framedRingColor(color: string): string {
  const parsed = color !== "" && typeof CSS !== "undefined" && typeof CSS.supports === "function" && CSS.supports("color", color);
  const closed = color.split("(").length === color.split(")").length;
  return parsed && closed && !UNFRAMED_COLOR.test(color) ? color : FRAME_ACCENT;
}

/**
 * While the body or anything in the mail has keyboard focus: no outline on the body, and a
 * ring fixed to the frame's edges, so it stays while the mail scrolls, on the root's own
 * `::after`, which no mail CSS on `body` or its pseudo-elements reaches. The rule sits in an
 * unnamed cascade layer, whose important declarations outrank every unlayered one of the
 * mail, and starts from `all: initial`, so nothing the mail sets on the pseudo-element stays.
 * The ring has three tones, 2px each: `color` outside, then a black line, then a white one.
 * Whatever the mail paints behind it and whatever `color` is, the black or the white line
 * holds contrast against it (at least 4.6:1 on any grey), so the ring needs nothing of the
 * theme's color but to show it.
 */
function focusRingStyle(color: string): string {
  return "body:focus-visible{outline:none!important}"
    + "@layer{html:is(:focus-visible,:has(:focus-visible))::after{all:initial!important;content:\"\"!important;"
    + "position:fixed!important;top:0!important;right:0!important;bottom:0!important;left:0!important;"
    + "z-index:2147483647!important;pointer-events:none!important;"
    + `border:2px solid ${color}!important;`
    + "box-shadow:inset 0 0 0 2px #000,inset 0 0 0 4px #fff!important}}";
}

/** A same-origin path, an http(s) URL, an image data URL or a blob URL; anything else is dropped. */
function safeInlineUrl(url: string): string | undefined {
  const value = url.trim();
  return safeMessagePartUrl(value) ?? (DATA_IMAGE_URL.test(value) || value.startsWith("blob:") ? value : undefined);
}

function sandboxedMessageHtml(
  html: string,
  title: string,
  inlineUrls: Readonly<Record<string, string>>,
  lang: string | undefined,
  remoteImages: boolean,
  ringColor: string,
): string {
  let body = html;
  const origins = new Set<string>();
  for (const [cid, raw] of Object.entries(inlineUrls)) {
    const url = safeInlineUrl(raw);
    if (!url) continue;
    const origin = url.startsWith("data:") || url.startsWith("blob:") ? null : urlOrigin(url);
    if (origin) origins.add(origin);
    body = body.replaceAll(`cid:${cid}`, escapeHtml(url));
  }
  if (!remoteImages) {
    for (const address of imageAddresses(body)) {
      const local = sameOriginUrl(address);
      if (local && (local.protocol === "http:" || local.protocol === "https:")) origins.add(local.origin);
    }
  }
  const imageSources = ["data:", "blob:", ...(remoteImages ? ["http:", "https:"] : [...origins].sort())].join(" ");
  const language = lang && LANGUAGE_TAG.test(lang) ? ` lang="${lang}"` : "";
  return `<!doctype html><html${language}><head><meta charset="utf-8"><title>${escapeHtml(title)}</title><meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src ${imageSources}; style-src 'unsafe-inline'"><meta name="referrer" content="no-referrer"><base target="_blank"><meta name="viewport" content="width=device-width, initial-scale=1"><style>html{color-scheme:light}body{box-sizing:border-box;margin:0;padding:12px;max-width:100%;overflow-wrap:anywhere;font:14px/1.5 system-ui,sans-serif;color:#172033;background:#fff}img,table,pre{max-width:100%}img{height:auto}pre{white-space:pre-wrap}a{color:${FRAME_ACCENT}}${focusRingStyle(framedRingColor(ringColor))}</style></head><body tabindex="0">${body}</body></html>`;
}

/** `value` as an attribute value, in either kind of quotes, or as text of the assembled document. */
function escapeHtml(value: string): string {
  return value.replaceAll("&", "&amp;").replaceAll('"', "&quot;").replaceAll("'", "&#39;").replaceAll("<", "&lt;");
}

function renderMessagePartFile(
  part: MessagePart,
  file: MessagePartFile,
  resolveFileUrl: NonNullable<MessagePartsViewProps["resolveFileUrl"]>,
  t: ReturnType<typeof useUiT>,
  onPreviewFile?: MessagePartsViewProps["onPreviewFile"],
): ReactElement {
  const url = safeMessagePartUrl(resolveFileUrl(file));
  const label = part.name || file.title || file.filename || t("message.parts.attachment");
  const mime = normaliseMime(file.mime_type?.mime_type);
  if (
    url &&
    normalisePartValue(part.disposition) === "INLINE" &&
    Boolean(part.cid?.trim()) &&
    isImageMime(mime)
  ) {
    return (
      <figure className="my-1 max-w-full">
        <img
          src={url}
          alt={label || t("message.parts.inlineImage")}
          loading="lazy"
          className="max-h-96 max-w-full rounded-6 border border-current/20 object-contain"
        />
      </figure>
    );
  }

  const chip = (
    <MessageAttachmentChip
      icon={<Glyph decorative name="attachment" />}
      remove={
        typeof file.size_bytes === "number" ? (
          <span className="shrink-0 text-2xs opacity-70">{formatSize(file.size_bytes)}</span>
        ) : undefined
      }
    >
      {label}
    </MessageAttachmentChip>
  );
  if (onPreviewFile) return <button type="button" className="inline-flex max-w-full rounded-6 focus-visible:focus-ring" onClick={() => onPreviewFile(part)}>{chip}</button>;
  if (!url) return chip;
  return (
    <a href={url} target="_blank" rel="noreferrer" className="inline-flex max-w-full align-middle">
      {chip}
    </a>
  );
}

function hasRenderableMessagePart(part: MessagePart): boolean {
  if (normalisePartValue(part.role) === "HEADER") return false;
  return (part.fragment?.text ?? "").trim() !== "" || (part.file !== null && part.file !== undefined);
}

function messagePartKey(part: MessagePart, index: number): string {
  return part.id || String(index);
}

function normalisePartValue(value: string | null | undefined): string {
  return (value ?? "").trim().toUpperCase();
}

function safeMessagePartUrl(url: string | null | undefined): string | undefined {
  const value = url?.trim();
  if (!value) return undefined;
  if (value.startsWith("/") && !value.startsWith("//")) return value;
  try {
    const parsed = new URL(value);
    return parsed.protocol === "http:" || parsed.protocol === "https:" ? value : undefined;
  } catch {
    return undefined;
  }
}

// ---------------------------------------------------------------------------
// Reactions
// ---------------------------------------------------------------------------

export interface Reaction {
  /** The reaction glyph (an emoji). */
  reaction: string;
  /** How many parties reacted with it. */
  count: number;
  /** Whether the current user is among them — sets `aria-pressed` + the active fill. */
  active?: boolean;
  /** Optional tooltip (e.g. the list of reactors). */
  title?: string;
}

interface ReactionGroupHandle {
  display_name?: string | null;
  value?: string | null;
}

export interface ReactionGroup {
  reaction: string;
  count: number;
  self_reacted?: boolean;
  handles: readonly ReactionGroupHandle[];
}

export interface ReactionGroupCopy {
  count: (
    values: Record<string, string> & { reaction: string; count: string },
  ) => string;
  named: (
    values: Record<string, string> & { reaction: string; names: string },
  ) => string;
}

/**
 * Projects transport reaction groups into the presentational `ReactionBar`
 * contract with the copy the caller supplies; `useReactionGroups` is the rendered
 * surface's entry and supplies the design system's own copy.
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export function reactionsFromGroups(
  groups: readonly ReactionGroup[],
  copy: ReactionGroupCopy,
): Reaction[] {
  return groups.map((group) => {
    const names = group.handles
      .map((handle) => handle.display_name || handle.value || "")
      .filter((value) => value.trim() !== "");
    return {
      reaction: group.reaction,
      count: group.count,
      active: group.self_reacted,
      title:
        names.length === 0
          ? copy.count({
              reaction: group.reaction,
              count: formatNumber(group.count),
            })
          : copy.named({
              reaction: group.reaction,
              names: names.join(", "),
            }),
    };
  });
}

/**
 * The reaction groups of one message as `ReactionBar` reactions, titled with the
 * shared copy ("👍 reaction, 2" / "👍 by Ada, Grace"): the one owner of that grammar.
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export function useReactionGroups(groups: readonly ReactionGroup[]): Reaction[] {
  const t = useUiT();
  return useMemo(() => reactionsFromGroups(groups, {
    count: (values) => t("message.reaction.groupCount", values),
    named: (values) => t("message.reaction.groupNamed", values),
  }), [groups, t]);
}

interface ReactionPillProps {
  /** The reaction glyph (an emoji). */
  reaction: string;
  /** The reactor count — omit for a count-less picker pill. */
  count?: number;
  active?: boolean;
  title?: string;
  disabled?: boolean;
  onToggle?: (reaction: string) => void;
}

/** One reaction toggle pill — the single owner of the reaction-pill markup and the
 *  `"👍 reaction[, 3]"` accessible-name convention shared by `ReactionBar` (with counts)
 *  and `ReactionPicker` (count-less). `aria-pressed` reflects the current user's own
 *  reaction; the count span renders only when a count is given. */
function ReactionPill({ reaction, count, active, title, disabled, onToggle }: ReactionPillProps): ReactElement {
  const t = useUiT();
  const label =
    count === undefined
      ? t("message.reaction.pill", { reaction })
      : t("message.reaction.pillCount", { reaction, count });
  return (
    <Chip
      size="md"
      tone="muted"
      variant="surface"
      pressed={Boolean(active)}
      disabled={disabled || !onToggle}
      title={title}
      aria-label={label}
      onClick={onToggle ? () => onToggle(reaction) : undefined}
    >
      <span aria-hidden="true">{reaction}</span>
      {count === undefined ? null : <span aria-hidden="true">{formatNumber(count)}</span>}
    </Chip>
  );
}

export interface ReactionBarProps {
  /** The reaction groups to render as toggle pills. */
  reactions: Reaction[];
  /** Toggles a reaction on click. When omitted the pills render inert (display only). */
  onToggle?: (reaction: string) => void;
  /** Disables every pill while a reaction mutation is in flight. */
  busy?: boolean;
  /** Accessible name for the group of reaction pills. */
  label?: string;
  className?: string;
}

/** The reaction pills under a message: one toggle button per reaction group. Each pill
 *  carries an accessible name (`"👍 reaction, 3"`) so the glyph + count read correctly to
 *  assistive tech, and `aria-pressed` reflects the current user's own reaction. Pure
 *  presentation — the consumer owns the reaction mutation via `onToggle`.
 * @kind fragment
 */
export function ReactionBar({ reactions, onToggle, busy, label, className }: ReactionBarProps): ReactElement | null {
  if (reactions.length === 0) return null;
  return (
    <div role="group" aria-label={label} className={cn("flex flex-wrap gap-1", className)}>
      {reactions.map(({ reaction, count, active, title }) => (
        <ReactionPill
          key={reaction}
          reaction={reaction}
          count={count}
          active={active}
          title={title}
          disabled={busy}
          onToggle={onToggle}
        />
      ))}
    </div>
  );
}

export interface ReactionPickerProps {
  /** The emoji options offered as a quick-add palette. */
  options: readonly string[];
  /** Reactions the current user has already applied — renders the matching pill pressed. */
  active?: readonly string[];
  /** Toggles a reaction on click. When omitted the pills render inert (display only). */
  onToggle?: (reaction: string) => void;
  /** Disables every pill while a reaction mutation is in flight. */
  busy?: boolean;
  /** Accessible name for the palette group. */
  label?: string;
  className?: string;
}

/** A quick-reaction *add* palette: the same reaction pills as `ReactionBar` but count-less,
 *  one per offered emoji, each toggling the current user's reaction. Shares `ReactionPill`
 *  so the pill markup and the accessible-name convention never diverge from the bar — the
 *  consumer no longer hand-rolls a divergent pill. Pure presentation; the consumer owns the
 *  reaction mutation via `onToggle`.
 * @kind fragment
 */
export function ReactionPicker({
  options,
  active,
  onToggle,
  busy,
  label,
  className,
}: ReactionPickerProps): ReactElement | null {
  if (options.length === 0) return null;
  const activeSet = new Set(active);
  return (
    <div role="group" aria-label={label} className={cn("flex flex-wrap gap-1", className)}>
      {options.map((reaction) => (
        <ReactionPill
          key={reaction}
          reaction={reaction}
          active={activeSet.has(reaction)}
          disabled={busy}
          onToggle={onToggle}
        />
      ))}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Actions (hover row)
// ---------------------------------------------------------------------------

export interface MessageActionsProps extends Omit<HTMLAttributes<HTMLDivElement>, "role"> {
  /** CSS alignment of the row within its message — `start` (lead left) or `end`
   *  (trail right). Alignment only; carries no role/direction semantics. */
  align?: "start" | "end";
}

/** A presentational action row under a message (copy, reply, edit, …). Reveals on
 *  hover/focus of the enclosing `group` message, and always shows where the primary
 *  pointer is coarse (touch), which never hovers; aligns per `align`. Transport-
 *  agnostic: the consumer composes plain buttons or a binding's action controls inside
 *  it.
 * @kind fragment
 */
export function MessageActions({ align = "start", className, children, ...props }: MessageActionsProps): ReactElement {
  return (
    <div
      className={cn(
        "mt-1 flex items-center gap-1 opacity-0 transition-opacity group-hover:opacity-100 focus-within:opacity-100 pointer-coarse:opacity-100",
        align === "end" ? "justify-end" : "justify-start",
        className,
      )}
      {...props}
    >
      {children}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Composer
// ---------------------------------------------------------------------------

export interface MessageComposerProps extends HTMLAttributes<HTMLDivElement> {
  input?: ReactNode;
  actions?: ReactNode;
  /** An attachment row above the input — chips for pending images / the current-view
   *  record (`MessageAttachmentChip`). Renders only when present. */
  attachments?: ReactNode;
  /** Keyboard-shortcut hint in the footer row, left of the actions (`<MessageComposerHint/>`).
   *  When set, the footer row renders even without actions. */
  hint?: ReactNode;
}

/** Composer frame: an optional attachment chip row, then an input slot (a textarea, or a
 *  binding's input primitive), above a footer row carrying the hint and the send/cancel
 *  actions.
 * @kind fragment
 */
export function MessageComposer({
  input,
  actions,
  attachments,
  hint,
  className,
  children,
  ...props
}: MessageComposerProps): ReactElement {
  return (
    <div className={cn("space-y-2", className)} {...props}>
      {attachments ? (
        <div className="flex flex-wrap items-center gap-1.5">{attachments}</div>
      ) : null}
      {input ?? children ?? <Textarea rows={3} resize="none" />}
      {hint || actions ? (
        <div className="flex items-center justify-between gap-2">
          <div className="min-w-0">{hint}</div>
          {actions ? <div className="flex shrink-0 items-center gap-1.5">{actions}</div> : null}
        </div>
      ) : null}
    </div>
  );
}

export interface MessageComposerHintProps {
  children?: ReactNode;
  className?: string;
  /** Which key sends: plain Enter (default), or Ctrl/Cmd+Enter with Enter for a newline. */
  submitKey?: "enter" | "mod-enter";
}

/** The keyboard-shortcut affordance under a composer; defaults to "⏎ send · ⇧⏎ newline".
 *  Pure presentation — the real keybindings live with the input the composer renders.
 * @owner MessageComposer
 */
export function MessageComposerHint({ children, className, submitKey = "enter" }: MessageComposerHintProps): ReactElement {
  const t = useUiT();
  const modEnter = submitKey === "mod-enter";
  return (
    <span className={cn(textRoleVariants({ role: "caption" }), "flex items-center gap-1.5", className)}>
      {children ?? (
        <>
          <Kbd size="sm">{modEnter ? "⌘/Ctrl ⏎" : "⏎"}</Kbd>
          <span>{t("message.composer.send")}</span>
          <span aria-hidden className="opacity-60">
            ·
          </span>
          <Kbd size="sm">{modEnter ? "⏎" : "⇧⏎"}</Kbd>
          <span>{t("message.composer.newline")}</span>
        </>
      )}
    </span>
  );
}

/** The shared textarea class for a message composer input — lets a consumer style a
 *  binding's input primitive like the default `<Textarea>`.
 * @kind token
 */
export const messageComposerInputClassName = textareaVariants({ size: "md", resize: "none" });

export interface MessageAttachmentChipProps {
  /** A leading glyph slot (e.g. paperclip / file). */
  icon?: ReactNode;
  /** The chip label (a filename, "Current view", …). */
  children: ReactNode;
  /** A trailing remove control slot — the consumer passes the binding's remove button. */
  remove?: ReactNode;
  /** When set, the label becomes a button (e.g. to inspect the attachment). */
  onClick?: () => void;
  tone?: ChipTone;
  className?: string;
}

/** A composer attachment chip: a leading icon, a truncated label, and an optional remove
 *  control. Presentation only — the consumer supplies the icon glyph and wires the remove
 *  binding (or a plain button) into the `remove` slot; an `onClick` makes the label a
 *  button (the view-record chip uses it to open an inspector).
 * @kind fragment
 */
export function MessageAttachmentChip({
  icon,
  children,
  remove,
  onClick,
  tone = "neutral",
  className,
}: MessageAttachmentChipProps): ReactElement {
  const body = (
    <>
      {icon ? <span className="flex shrink-0 items-center">{icon}</span> : null}
      <span className="truncate">{children}</span>
    </>
  );
  return (
    <Chip tone={tone} size="sm" className={cn("gap-1", className)}>
      {onClick ? (
        <button type="button" onClick={onClick} className="flex min-w-0 items-center gap-1">
          {body}
        </button>
      ) : (
        body
      )}
      {remove}
    </Chip>
  );
}
