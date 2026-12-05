import { slug } from "github-slugger";
import type { Root } from "hast";
import { useCallback, useEffect, useId, useMemo, useRef, useState, type ReactElement } from "react";
import ReactMarkdown, {
  defaultUrlTransform,
  type Components,
  type Options,
} from "react-markdown";
import rehypeSlug from "rehype-slug";
import remarkGfm from "remark-gfm";
import { visit } from "unist-util-visit";

import { RemoteImagesBlockedNotice } from "../fragments/RemoteImagesBlockedNotice";
import { cn } from "../lib/cn";
import { useAppRuntime } from "../runtime";
import { NavLink } from "../ui/nav-link";
import { decodeWikilinkPart, remarkWikilinks, splitWikilinkDestination, WIKILINK_PREFIX } from "./markdown-wikilinks";
import { useWikilinkContext, type WikilinkResolver } from "./wikilink";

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

function headingId(prefix: string, fragment: string): string {
  return prefix + slug(fragment);
}

function rehypeHeadingLinks(prefix: string) {
  return (tree: Root): void => {
    const ids = new Set<string>();
    visit(tree, "element", (node) => {
      const id = node.properties.id;
      if (/^h[1-6]$/.test(node.tagName) && typeof id === "string" && id.startsWith(prefix)) ids.add(id);
    });
    visit(tree, "element", (node) => {
      const { href, dataFootnoteRef, dataFootnoteBackref } = node.properties;
      if (dataFootnoteRef || dataFootnoteBackref) return;
      if (node.tagName !== "a" || typeof href !== "string" || !href.startsWith("#") || href === "#") return;
      const id = headingId(prefix, decodeWikilinkPart(href.slice(1)));
      if (ids.has(id)) node.properties.href = `#${encodeURIComponent(id)}`;
    });
  };
}

function wikilinkComponents(resolve: WikilinkResolver): Components {
  return {
    a({ href, children, node: _node, ...props }) {
      if (typeof href !== "string" || !href.startsWith(WIKILINK_PREFIX)) {
        return <a href={href} {...props}>{children}</a>;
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

/** Whether an image source resolves over HTTP(S) to another origin. Relative,
 * same-origin, data and blob sources are local to this policy.
 */
function isCrossOriginImageSource(source: string): boolean {
  const value = source.trim();
  if (!/^(?:https?:|\/\/)/i.test(value)) return false;
  const page = globalThis.location?.href;
  if (!page) return true;
  try {
    const image = new URL(value, page);
    return ["http:", "https:"].includes(image.protocol) && image.origin !== new URL(page).origin;
  } catch {
    return false;
  }
}

function BlockedRemoteImage({ onBlocked }: { onBlocked: () => void }): null {
  useEffect(onBlocked, [onBlocked]);
  return null;
}

function MarkdownDocument({
  value,
  resolve,
  remoteImages,
  headingPlugins,
}: {
  value: string;
  resolve?: WikilinkResolver;
  remoteImages?: boolean;
  headingPlugins: NonNullable<Options["rehypePlugins"]>;
}): ReactElement {
  const [loadRemoteImages, setLoadRemoteImages] = useState(false);
  const [hasBlockedRemoteImages, setHasBlockedRemoteImages] = useState(false);
  const blocksRemoteImages = remoteImages === false && !loadRemoteImages;
  const markRemoteImageBlocked = useCallback(() => setHasBlockedRemoteImages(true), []);
  const components = useMemo<Components>(() => ({
    ...(resolve ? wikilinkComponents(resolve) : {}),
    img({ node: _node, src, ...props }) {
      if (blocksRemoteImages && typeof src === "string" && isCrossOriginImageSource(src)) {
        return <BlockedRemoteImage onBlocked={markRemoteImageBlocked} />;
      }
      return <img src={src} {...props} />;
    },
  }), [blocksRemoteImages, markRemoteImageBlocked, resolve]);
  return (
    <>
      {blocksRemoteImages && hasBlockedRemoteImages ? (
        <RemoteImagesBlockedNotice
          className="mb-3 rounded-6 border border-border-subtle bg-inset"
          onLoad={() => setLoadRemoteImages(true)}
        />
      ) : null}
      <ReactMarkdown
        remarkPlugins={resolve ? [...PREVIEW_PLUGINS, remarkWikilinks] : PREVIEW_PLUGINS}
        rehypePlugins={headingPlugins}
        components={components}
        urlTransform={
          resolve
            ? (url, key) =>
                key === "href" && url.startsWith(WIKILINK_PREFIX) ? url : defaultUrlTransform(url)
            : undefined
        }
      >
        {value}
      </ReactMarkdown>
    </>
  );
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
  const { resolve, documentId, fragment } = useWikilinkContext() ?? {};
  const { remoteImages } = useAppRuntime();
  const prose = useRef<HTMLDivElement>(null);
  const instanceId = useId();
  const prefix = documentId
    ? `markdown-heading-document:${encodeURIComponent(documentId)}:`
    : `markdown-heading-${instanceId}-`;
  const headingPlugins = useMemo<NonNullable<Options["rehypePlugins"]>>(() => [
    [rehypeSlug, { prefix }],
    [rehypeHeadingLinks, prefix],
  ], [prefix]);
  useEffect(() => {
    if (!fragment || !prose.current) return;
    const resolved = decodeWikilinkPart(fragment);
    const heading = prose.current.querySelector<HTMLElement>(`#${CSS.escape(headingId(prefix, resolved))}`)
      ?? (resolved.startsWith(prefix) ? prose.current.querySelector<HTMLElement>(`#${CSS.escape(resolved)}`) : null);
    // The record read can finish after the router has already tried to scroll.
    heading?.scrollIntoView?.();
  }, [fragment, prefix, value]);
  const source = value ?? "";
  return (
    <div ref={prose} className={cn(PROSE_CLASS, className)}>
      <MarkdownDocument
        key={`${remoteImages === undefined ? "unset" : String(remoteImages)}:${source}`}
        value={source}
        resolve={resolve}
        remoteImages={remoteImages}
        headingPlugins={headingPlugins}
      />
    </div>
  );
}
