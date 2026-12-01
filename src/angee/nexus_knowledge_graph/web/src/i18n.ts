import { createNamespaceT } from "@angee/ui/i18n";

export const enEvidenceMessages: Record<string, string> = {
  mode: "Evidence",
  "search.label": "Search evidence",
  "search.placeholder": "Search pages, messages, and party notes…",
  "search.submit": "Search",
  "search.clear": "Clear evidence search",
  "search.start": "Search for evidence and its connections",
  "search.loading": "Searching evidence",
  "search.empty": "No evidence found",
  "search.error": "Evidence search failed",
  "search.retry": "Retry",
  "search.partialDescription": "Results may be incomplete.",
  "search.partial": "Some search providers failed",
  "search.truncated": "Showing a bounded evidence graph",
  "results.label": "Ranked evidence",
  "results.rank": "Rank {rank}",
  "graph.label": "Evidence graph",
  "graph.empty": "No graph connections for these results",
  "inspector.label": "Evidence inspector",
  "inspector.empty": "Select a result, node, or connection to inspect its evidence.",
  "inspector.connectedCitations": "Sources for connected edges",
  "inspector.citations": "Supporting sources",
  "kind.page": "Knowledge page",
  "kind.message": "Message",
  "kind.party": "Party notes",
};

export const useEvidenceT = createNamespaceT("nexus-knowledge-graph", enEvidenceMessages);
export type EvidenceT = ReturnType<typeof useEvidenceT>;

export function kindLabel(t: EvidenceT, kind: string): string {
  const key = `kind.${kind}`;
  return key in enEvidenceMessages ? t(key) : kind;
}
