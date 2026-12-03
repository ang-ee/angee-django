import {
  createContext,
  useContext,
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

const WikilinkContext = createContext<WikilinkResolver | null>(null);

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
  children,
}: {
  resolve: WikilinkResolver;
  children: ReactNode;
}): ReactElement {
  return (
    <WikilinkContext.Provider value={resolve}>
      {children}
    </WikilinkContext.Provider>
  );
}

/**
 * @owner WikilinkProvider
 */
export function useWikilinkResolver(): WikilinkResolver | null {
  return useContext(WikilinkContext);
}
