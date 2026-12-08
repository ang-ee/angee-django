import { slug } from "github-slugger";
import type { Element as HastElement, Root } from "hast";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type ComponentPropsWithoutRef,
  type ReactElement,
} from "react";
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
import { isCrossOriginHttpUrl } from "../lib/url-origin";
import { useRuntimeRemoteImages } from "../runtime";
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

const REMOTE_IMAGE_NOTICE = "data-remote-images-notice";

interface RemoteImagePermission {
  loaded: boolean;
  load: () => void;
}

const RemoteImagePermissionContext = createContext<RemoteImagePermission | null>(null);

/** The placeholder's readable name: authored alt text, else the remote host. */
function remoteImageLabel(source: string, alt: unknown): string {
  if (typeof alt === "string" && alt.trim()) return alt;
  try {
    return new URL(source, globalThis.location?.href ?? "https://angee.invalid").host || source;
  } catch {
    return source;
  }
}

interface RemoteImagePluginOptions {
  load: boolean;
  notice: boolean;
}

/** Replace every cross-origin image with non-fetching text before React sees
 * the tree. Reference images have already become HAST elements at this seam.
 */
function rehypeRemoteImages({ load, notice }: RemoteImagePluginOptions) {
  return (tree: Root): void => {
    let hasRemoteImages = false;
    visit(tree, "element", (node, index, parent) => {
      if (node.tagName !== "img" || typeof node.properties.src !== "string") return;
      const source = node.properties.src;
      if (!isCrossOriginHttpUrl(defaultUrlTransform(source))) return;
      hasRemoteImages = true;
      if (load || parent === undefined || index === undefined) return;
      const placeholder: HastElement = {
        type: "element",
        tagName: "span",
        properties: {
          "data-remote-image-placeholder": "",
        },
        children: [{ type: "text", value: remoteImageLabel(source, node.properties.alt) }],
      };
      parent.children[index] = placeholder;
    });
    if (hasRemoteImages && notice) {
      tree.children.unshift({
        type: "element",
        tagName: "div",
        properties: { [REMOTE_IMAGE_NOTICE]: "" },
        children: [],
      });
    }
  };
}

function RemoteImagesNoticeElement({
  node,
  ...props
}: ComponentPropsWithoutRef<"div"> & { node?: HastElement }): ReactElement {
  const permission = useContext(RemoteImagePermissionContext);
  if (node?.properties[REMOTE_IMAGE_NOTICE] !== undefined && permission) {
    return (
      <RemoteImagesBlockedNotice
        className="mb-3 rounded-6 border border-border-subtle bg-inset"
        loaded={permission.loaded}
        onLoad={permission.load}
      />
    );
  }
  return <div {...props} />;
}

const REMOTE_IMAGE_COMPONENTS: Components = { div: RemoteImagesNoticeElement };

function MarkdownDocument({
  value,
  resolve,
  headingPlugins,
  extraComponents,
}: {
  value: string;
  resolve?: WikilinkResolver;
  headingPlugins: NonNullable<Options["rehypePlugins"]>;
  extraComponents?: Components;
}): ReactElement {
  const components = useMemo<Components | undefined>(
    () => resolve || extraComponents
      ? { ...(resolve ? wikilinkComponents(resolve) : {}), ...extraComponents }
      : undefined,
    [extraComponents, resolve],
  );
  return (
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
  );
}

function WithheldMarkdownDocument({
  value,
  resolve,
  headingPlugins,
  compact,
}: {
  value: string;
  resolve?: WikilinkResolver;
  headingPlugins: NonNullable<Options["rehypePlugins"]>;
  compact: boolean;
}): ReactElement {
  const [loaded, setLoaded] = useState(false);
  const load = useCallback(() => setLoaded(true), []);
  const permission = useMemo(() => ({ loaded, load }), [load, loaded]);
  const withheldPlugins = useMemo<NonNullable<Options["rehypePlugins"]>>(
    () => [...headingPlugins, [rehypeRemoteImages, { load: loaded, notice: !compact }]],
    [compact, headingPlugins, loaded],
  );
  return (
    <RemoteImagePermissionContext.Provider value={permission}>
      <MarkdownDocument
        value={value}
        resolve={resolve}
        headingPlugins={withheldPlugins}
        extraComponents={REMOTE_IMAGE_COMPONENTS}
      />
    </RemoteImagePermissionContext.Provider>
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
  compact = false,
}: {
  value: string | null | undefined;
  className?: string;
  /** Suppress the document-level image control while retaining safe placeholders. */
  compact?: boolean;
}): ReactElement {
  const { resolve, documentId, fragment } = useWikilinkContext() ?? {};
  const remoteImages = useRuntimeRemoteImages();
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
      {remoteImages === false ? (
        <WithheldMarkdownDocument
          key={`${compact ? "compact" : "document"}:${source}`}
          value={source}
          resolve={resolve}
          headingPlugins={headingPlugins}
          compact={compact}
        />
      ) : (
        <MarkdownDocument value={source} resolve={resolve} headingPlugins={headingPlugins} />
      )}
    </div>
  );
}
