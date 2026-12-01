import type { Parent, PhrasingContent, Root, RootContent, Text } from "mdast";
import { decodeString } from "micromark-util-decode-string";
import { useMemo, type ReactElement } from "react";
import ReactMarkdown, {
  defaultUrlTransform,
  type Components,
} from "react-markdown";
import remarkGfm from "remark-gfm";

import { cn } from "../lib/cn";
import { NavLink } from "../ui/nav-link";
import { useWikilinkResolver, type WikilinkResolver } from "./wikilink";

// Rendered markdown prose: the one prose class and heading scale for every
// read-only markdown surface (the widget read side, the file preview). Kept apart
// from the editor so the preview chunk loads react-markdown without CodeMirror.

const PREVIEW_PLUGINS = [remarkGfm];

const PROSE_CLASS = cn(
  "max-w-none text-13 leading-6 text-fg [overflow-wrap:anywhere] [&>:first-child]:mt-0",
  "[&_p]:my-2 [&_h1]:my-3 [&_h1]:text-22 [&_h1]:font-semibold [&_h1]:leading-tight",
  "[&_h2]:my-2 [&_h2]:text-15 [&_h2]:font-semibold [&_h2]:leading-snug",
  "[&_h3]:my-2 [&_h3]:text-sm [&_h3]:font-semibold",
  "[&_ul]:my-2 [&_ul]:list-disc [&_ul]:pl-5",
  "[&_ol]:my-2 [&_ol]:list-decimal [&_ol]:pl-5",
  "[&_li]:my-1 [&_li>p]:my-0",
  "[&_.contains-task-list]:list-none [&_.contains-task-list]:pl-0 [&_.task-list-item_input]:mr-2 [&_.task-list-item_input]:accent-brand",
  "[&_img]:my-4 [&_img]:max-w-full [&_img]:rounded-8 [&_hr]:my-6 [&_hr]:border-border-subtle",
  "[&_blockquote]:my-3 [&_blockquote]:border-l-2 [&_blockquote]:border-border-subtle [&_blockquote]:pl-3 [&_blockquote]:text-fg-muted",
  "[&_pre]:my-3 [&_pre]:overflow-x-auto [&_pre]:rounded-6 [&_pre]:bg-inset [&_pre]:p-3",
  "[&_code]:rounded-6 [&_code]:bg-inset [&_code]:px-1 [&_code]:font-mono [&_code]:text-2xs",
  "[&_pre_code]:bg-transparent [&_pre_code]:p-0",
  "[&_a]:text-link [&_a]:underline",
  "[&_table]:my-3 [&_table]:w-full [&_table]:border-collapse",
  "[&_th]:border [&_th]:border-border-subtle [&_th]:bg-sheet-2 [&_th]:px-2 [&_th]:py-1 [&_th]:text-left",
  "[&_td]:border [&_td]:border-border-subtle [&_td]:px-2 [&_td]:py-1",
);

const WIKILINK_PREFIX = "wikilink:";
const WIKILINK_PATTERN = /\[\[([^\[\]|\n]+?)(?:\|([^\[\]\n]+?))?\]\]/g;
const LINE_BREAK = /\r\n?|\n/;

/** Transform only source bracket pairs that CommonMark parsed as prose. */
function remarkWikilinks() {
  return (tree: Root, file: { toString(): string }): void => transformWikilinks(tree, file.toString());
}

function transformWikilinks(node: Parent, source: string): void {
  node.children = node.children.flatMap<RootContent>((child) => {
    if (child.type === "text") return splitWikilinks(child, source);
    if (child.type !== "link" && child.type !== "linkReference" && "children" in child) {
      transformWikilinks(child, source);
    }
    return [child];
  });
}

function escapedAt(source: string, position: number): boolean {
  let start = position;
  while (source[start - 1] === "\\") start--;
  return (position - start) % 2 === 1;
}

function splitWikilinkDestination(value: string): [string, string] {
  const hash = value.indexOf("#");
  return hash === -1 ? [value, ""] : [value.slice(0, hash), value.slice(hash + 1)];
}

function decodeWikilinkPart(value: string): string {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

function splitWikilinks(node: Text, source: string): PhrasingContent[] {
  const startOffset = node.position?.start.offset;
  const endOffset = node.position?.end.offset;
  if (!node.value.includes("[[") || startOffset === undefined || endOffset === undefined) return [node];
  const sourceLines = source.slice(startOffset, endOffset).split(LINE_BREAK);
  const lines = node.value.split(LINE_BREAK);
  const value = lines.join("\n");
  const out: PhrasingContent[] = [];
  let cursor = 0;
  let lineOffset = 0;
  for (const [lineIndex, line] of lines.entries()) {
    const raw = sourceLines[lineIndex] ?? "";
    const decoded = decodeString(raw);
    if (decoded.endsWith(line)) {
      // Parsed continuation lines can omit quote/list prefixes. Align the
      // parsed suffix before translating the raw match into text offsets.
      const prefixLength = decoded.length - line.length;
      for (const match of raw.matchAll(WIKILINK_PATTERN)) {
        if (escapedAt(raw, match.index)) continue;
        const start = decodeString(raw.slice(0, match.index)).length - prefixLength;
        const spelling = decodeString(match[0]);
        if (start < 0 || !line.startsWith(spelling, start)) continue;
        const absolute = lineOffset + start;
        if (absolute > cursor) out.push({ type: "text", value: value.slice(cursor, absolute) });
        const target = decodeString(match[1] ?? "").trim();
        const display = decodeString(match[2] ?? match[1] ?? "").trim();
        const [title, fragment] = splitWikilinkDestination(target);
        const suffix = fragment ? `#${encodeURIComponent(fragment)}` : "";
        out.push({
          type: "link",
          url: `${WIKILINK_PREFIX}${encodeURIComponent(title.trim())}${suffix}`,
          children: [{ type: "text", value: display }],
        });
        cursor = absolute + spelling.length;
      }
    }
    lineOffset += line.length + 1;
  }
  if (out.length === 0) return [node];
  if (cursor < value.length) out.push({ type: "text", value: value.slice(cursor) });
  return out;
}

function wikilinkComponents(resolve: WikilinkResolver): Components {
  return {
    a({ href, children }) {
      if (typeof href !== "string" || !href.startsWith(WIKILINK_PREFIX)) {
        return <a href={href}>{children}</a>;
      }
      const [rawTitle, rawFragment] = splitWikilinkDestination(href.slice(WIKILINK_PREFIX.length));
      const title = decodeWikilinkPart(rawTitle);
      const { href: targetHref, onActivate, broken } = rawFragment
        ? resolve(title, decodeWikilinkPart(rawFragment))
        : resolve(title);
      if (targetHref && !broken) return <NavLink href={targetHref} variant="inline">{children}</NavLink>;
      return (
        <button
          type="button"
          disabled={!onActivate}
          onClick={onActivate}
          className={cn(
            "rounded-4 font-medium underline decoration-dotted underline-offset-2 outline-none focus-visible:focus-ring",
            broken
              ? "text-danger-text/80"
              : "text-link hover:bg-brand-soft",
          )}
        >
          {children}
        </button>
      );
    },
  };
}

/** Render a markdown string as styled prose (GFM). The reusable read primitive
 * behind the markdown widgets and any read-only markdown surface. A
 * {@link WikilinkProvider} ancestor makes `[[wikilinks]]` clickable.
 * @kind fragment
 */
export function Markdown({
  value,
  className,
}: {
  value: string | null | undefined;
  className?: string;
}): ReactElement {
  const resolve = useWikilinkResolver();
  const components = useMemo(() => resolve ? wikilinkComponents(resolve) : undefined, [resolve]);
  return (
    <div className={cn(PROSE_CLASS, className)}>
      <ReactMarkdown
        remarkPlugins={resolve ? [...PREVIEW_PLUGINS, remarkWikilinks] : PREVIEW_PLUGINS}
        components={components}
        urlTransform={
          resolve
            ? (url) =>
                url.startsWith(WIKILINK_PREFIX) ? url : defaultUrlTransform(url)
            : undefined
        }
      >
        {value ?? ""}
      </ReactMarkdown>
    </div>
  );
}
