import {
  createContext,
  useContext,
  useMemo,
  type ReactElement,
  type ReactNode,
} from "react";

/** How a `[[wikilink]]` resolves: a way to open it, and whether it is broken. */
export interface WikilinkTarget {
  /** Native record link; preserves modifier-click and opening another tab. */
  href?: string;
  /** Open the linked page; absent when the link does not resolve. */
  onActivate?: () => void;
  /** The target does not resolve to a page (rendered as a broken link). */
  broken: boolean;
}

/** Resolve the title and optional fragment of a native wikilink. */
export type WikilinkResolver = (target: string, fragment?: string) => WikilinkTarget;

interface WikilinkContextValue {
  resolve: WikilinkResolver;
  fragment: string;
  documentId?: string;
}

const WikilinkContext = createContext<WikilinkContextValue | null>(null);

/**
 * Make `[[wikilinks]]` in any descendant `Markdown` clickable by supplying a
 * resolver. Without a provider, `[[...]]` renders as plain text. Lives apart from
 * the markdown widget so a host that only needs the provider (e.g. a knowledge
 * page wrapping its content) does not pull react-markdown/CodeMirror into its
 * chunk.
 * @kind null
 * @reason Provider infrastructure: Wikilink context.
 */
export function WikilinkProvider({
  resolve,
  fragment = "",
  documentId,
  children,
}: {
  resolve: WikilinkResolver;
  /** The current location fragment, without the leading hash. */
  fragment?: string;
  /** Stable identity of the routed Markdown document, unique on the page. */
  documentId?: string;
  children: ReactNode;
}): ReactElement {
  const context = useMemo(() => ({ resolve, fragment, documentId }), [resolve, fragment, documentId]);
  return <WikilinkContext.Provider value={context}>{children}</WikilinkContext.Provider>;
}

/**
 * @owner WikilinkProvider
 */
export function useWikilinkResolver(): WikilinkResolver | null {
  return useWikilinkContext()?.resolve ?? null;
}

/** @owner WikilinkProvider */
export function useWikilinkContext(): WikilinkContextValue | null {
  return useContext(WikilinkContext);
}
