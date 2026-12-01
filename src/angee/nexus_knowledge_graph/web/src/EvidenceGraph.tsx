import { useMemo, useState, type ReactElement } from "react";
import { useAuthoredQuery } from "@angee/refine";
import {
  Alert, Button, Chip, EmptyState, ErrorBanner, FormRoot, GraphView, LoadingPanel, PaneLabel, PaneRow,
  PaneRows, RailPanel, RecordReference, SearchInput, formatNumber, graphNodeStyle,
  useChatter, useChatterContent, type ChatterContent,
} from "@angee/ui";
import type { NexusGraphEvidenceSearchQuery } from "@angee/gql/console/graphql";

import { NexusGraphEvidenceSearch } from "./documents";
import { useEvidenceT, type EvidenceT } from "./i18n";

type Evidence = NonNullable<NexusGraphEvidenceSearchQuery["graph_search"]>;
type Citation = Evidence["hits"][number]["citation"];
type EvidenceRead = ReturnType<typeof useAuthoredQuery<typeof NexusGraphEvidenceSearch>>;
type Selection = { kind: "hit" | "node" | "edge"; id: string };

const INSPECTOR = "nexus-knowledge-graph.evidence-inspector";
const GRAPH_LAYOUT = { rankdir: "LR" } as const;
const NODE_STYLES = {
  source: graphNodeStyle("var(--brand)", "brand", { background: "var(--brand-soft)" }),
  entity: graphNodeStyle("var(--border-strong)", "neutral"),
};

export function EvidenceGraph(): ReactElement {
  const t = useEvidenceT();
  const [draft, setDraft] = useState("");
  const [query, setQuery] = useState("");
  const read = useAuthoredQuery(NexusGraphEvidenceSearch, { query }, {
    enabled: Boolean(query),
    errorNotification: false,
  });
  return (
    <div className="flex h-full min-h-0 flex-col">
      <FormRoot
        layout="plain"
        role="search"
        aria-label={t("search.label")}
        className="flex shrink-0 gap-2 border-b border-border-subtle p-3"
        onSubmit={(event) => {
          event.preventDefault();
          const next = draft.trim();
          if (!next) return;
          if (next === query) void read.refetch();
          else setQuery(next);
        }}
      >
        <SearchInput
          className="w-full max-w-xl"
          aria-label={t("search.label")}
          placeholder={t("search.placeholder")}
          clearLabel={t("search.clear")}
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          onClear={() => {
            setDraft("");
            setQuery("");
          }}
        />
        <Button type="submit" disabled={!draft.trim()}>{t("search.submit")}</Button>
      </FormRoot>
      {query
        ? <EvidenceResults key={query} read={read} />
        : <EmptyState fill icon="search" title={t("search.start")} />}
    </div>
  );
}

function EvidenceResults({ read }: { read: EvidenceRead }): ReactElement {
  const t = useEvidenceT();
  const evidence = read.error ? undefined : read.data?.graph_search;
  const [selection, setSelection] = useState<Selection | null>(null);
  const { setActiveTab, setCollapsed } = useChatter();
  const inspector = useMemo<ChatterContent | null>(() => evidence ? {
    tabs: [{
      id: INSPECTOR,
      label: t("inspector.label"),
      icon: "info",
      children: <EvidenceInspector evidence={evidence} selection={selection} />,
    }],
  } : null, [evidence, selection, t]);
  useChatterContent(inspector);

  const nodes = useMemo(() => evidence?.nodes.map((node) => {
    const kind = kindLabel(t, node.kind);
    return {
      id: node.id,
      kind: node.citation ? "source" as const : "entity" as const,
      kindLabel: kind,
      title: node.label,
      ariaLabel: `${node.label} (${kind})`,
    };
  }) ?? [], [evidence, t]);
  const edges = useMemo(() => evidence?.edges.map(({ id, source, target, predicate }) => ({
    id, source, target, kind: "evidence", label: predicate, ariaLabel: predicate,
  })) ?? [], [evidence]);

  function select(next: Selection) {
    setSelection(next);
    setCollapsed(false);
    setActiveTab(INSPECTOR);
  }

  if (read.error) return <ErrorBanner
    title={t("search.error")}
    description={read.error.message}
    actions={<Button size="sm" onClick={() => void read.refetch()}>{t("search.retry")}</Button>}
  />;
  if (!evidence) return <LoadingPanel loadingLabel={t("search.loading")} />;

  return (
    <>
      {evidence.failures.length > 0 ? (
        <Alert tone="warning" format="banner" title={t("search.partial")}>
          {t("search.partialDescription")}
        </Alert>
      ) : null}
      {evidence.truncated ? <Alert tone="info" format="banner" title={t("search.truncated")} /> : null}
      {evidence.hits.length === 0 ? <EmptyState fill icon="search" title={t("search.empty")} /> : (
        <div className="grid h-full min-h-0 grid-rows-[minmax(7rem,35%)_minmax(0,1fr)] md:grid-cols-[minmax(15rem,21rem)_minmax(0,1fr)] md:grid-rows-1">
          <div className="min-h-0 overflow-y-auto border-b border-border-subtle p-3 md:border-r md:border-b-0">
            <PaneLabel count={evidence.hits.length}>{t("results.label")}</PaneLabel>
            <PaneRows aria-label={t("results.label")}>
              {evidence.hits.map((hit) => (
                <li key={hit.id}>
                  <PaneRow
                    icon="link"
                    title={hit.citation.title}
                    sub={<>{kindLabel(t, hit.kind)} · {hit.text}</>}
                    meta={t("results.rank", { rank: formatNumber(hit.rank) })}
                    selected={selection?.kind === "hit" && selection.id === hit.id}
                    onOpen={() => select({ kind: "hit", id: hit.id })}
                  />
                </li>
              ))}
            </PaneRows>
          </div>
          {nodes.length ? (
            <GraphView
              className="h-full min-h-0 min-w-0"
              ariaLabel={t("graph.label")}
              nodes={nodes}
              edges={edges}
              nodeStyles={NODE_STYLES}
              layout={GRAPH_LAYOUT}
              onNodesSelect={(selected) => {
                const node = selected.at(-1);
                if (node) select({ kind: "node", id: node.id });
                else setSelection((current) => current?.kind === "node" ? null : current);
              }}
              onEdgeSelect={(edge) => {
                if (edge) select({ kind: "edge", id: edge.id });
                else setSelection((current) => current?.kind === "edge" ? null : current);
              }}
            />
          ) : <EmptyState fill icon="network" title={t("graph.empty")} />}
        </div>
      )}
    </>
  );
}

function EvidenceInspector({ evidence, selection }: { evidence: Evidence; selection: Selection | null }): ReactElement {
  const t = useEvidenceT();
  const hit = selection?.kind === "hit" ? evidence.hits.find(({ id }) => id === selection.id) : undefined;
  const node = selection?.kind === "node" ? evidence.nodes.find(({ id }) => id === selection.id) : undefined;
  const edge = selection?.kind === "edge" ? evidence.edges.find(({ id }) => id === selection.id) : undefined;
  const source = edge && evidence.nodes.find(({ id }) => id === edge.source);
  const target = edge && evidence.nodes.find(({ id }) => id === edge.target);
  const sourceCitation = node?.citation;
  const connectedCitations = node ? evidence.edges
    .filter(({ source, target }) => source === node.id || target === node.id)
    .flatMap(({ citations }) => citations)
    .filter((citation) => !sourceCitation || citation.model !== sourceCitation.model || citation.id !== sourceCitation.id)
    : [];
  return (
    <RailPanel title={t("inspector.label")} empty={t("inspector.empty")}>
      {hit ? (
        <div className="grid gap-2 text-13">
          <CitationLink citation={hit.citation} />
          <div className="flex flex-wrap gap-1.5">
            <Chip>{kindLabel(t, hit.kind)}</Chip>
            <Chip>{t("results.rank", { rank: formatNumber(hit.rank) })}</Chip>
          </div>
          <div className="text-fg-muted">{[hit.field, ...hit.heading_path].filter(Boolean).join(" › ")}</div>
          <p className="whitespace-pre-wrap break-words">{hit.text}</p>
        </div>
      ) : null}
      {node ? (
        <div className="grid gap-2 text-13">
          <div className="font-medium">{node.label}</div>
          <div><Chip>{kindLabel(t, node.kind)}</Chip></div>
          {sourceCitation ? <CitationLink citation={sourceCitation} /> : null}
          <SupportingSources label={t("inspector.connectedCitations")} citations={connectedCitations} />
        </div>
      ) : null}
      {edge ? (
        <div className="grid gap-2 text-13">
          <div className="font-medium [overflow-wrap:anywhere]">
            {source ? <><EdgeEndpoint node={source} />{" → "}</> : null}
            {edge.predicate}
            {target ? <>{" → "}<EdgeEndpoint node={target} /></> : null}
          </div>
          <SupportingSources label={t("inspector.citations")} citations={edge.citations} />
        </div>
      ) : null}
    </RailPanel>
  );
}

function EdgeEndpoint({ node }: { node: Evidence["nodes"][number] }): ReactElement {
  const t = useEvidenceT();
  return node.citation
    ? <RecordReference model={node.citation.model} id={node.citation.id} label={node.label} />
    : <>{node.label}{" "}<Chip>{kindLabel(t, node.kind)}</Chip></>;
}

function SupportingSources({ label, citations }: { label: string; citations: readonly Citation[] }): ReactElement | null {
  if (!citations.length) return null;
  const sources = new Map(citations.map((citation) => [JSON.stringify([citation.model, citation.id]), citation]));
  return (
    <>
      <PaneLabel>{label}</PaneLabel>
      <PaneRows aria-label={label}>
        {[...sources].map(([key, citation]) => (
          <li className="px-2 py-1" key={key}><CitationLink citation={citation} /></li>
        ))}
      </PaneRows>
    </>
  );
}

function CitationLink({ citation }: { citation: Citation }): ReactElement {
  return <RecordReference model={citation.model} id={citation.id} label={citation.title} />;
}

function kindLabel(t: EvidenceT, kind: string): string {
  switch (kind) {
    case "page": return t("kind.page");
    case "message": return t("kind.message");
    case "party": return t("kind.party");
    default: return kind;
  }
}
