import { useAuthoredQuery, type AuthoredVariables } from "@angee/refine";
import {
  Alert, Button, EmptyState, ErrorBanner, FormRoot, PaneLabel, PaneRow, PaneRows, PaneRowsSkeleton,
  SearchInput, SegmentedControl, cn, errorMessage, textRoleVariants, useRouteHref,
} from "@angee/ui";
import { useState } from "react";

import { KnowledgeSearchPassages, PAGE_READ_MODELS } from "../data/documents";
import { useKnowledgeT } from "../i18n";

type SearchScope = "all" | "current";
type SearchVariables = AuthoredVariables<typeof KnowledgeSearchPassages>;
type SearchRead = ReturnType<typeof useAuthoredQuery<typeof KnowledgeSearchPassages>>;

const SEARCH_MODELS = [...PAGE_READ_MODELS, "knowledge.Vault"] as const;

/** The Wiki page owns search state so record navigation can unmount the search view. */
export function useKnowledgeSearch(vaultId: string, enabled: boolean) {
  const [draft, setDraft] = useState("");
  const [scope, setScope] = useState<SearchScope>("all");
  const [submitted, setSubmitted] = useState<SearchVariables | null>(null);
  const hasCurrentVault = Boolean(vaultId);
  if (enabled && !hasCurrentVault && scope === "current") setScope("all");
  const selectedVault = scope === "current" ? vaultId : null;
  const activeSearch = submitted?.vault === selectedVault ? submitted : null;
  // Retire a prior scope only while the collection is visible.
  if (enabled && submitted && !activeSearch) setSubmitted(null);
  const read = useAuthoredQuery(KnowledgeSearchPassages, submitted ?? undefined, {
    enabled: enabled && Boolean(activeSearch), models: SEARCH_MODELS, errorNotification: false,
  });
  const query = draft.trim();
  const canSubmit = Boolean(query) && selectedVault !== "";
  return {
    draft, setDraft, scope, setScope, canSubmit, hasCurrentVault,
    read: activeSearch ? read : null,
    submit() {
      if (!canSubmit) return;
      if (query === activeSearch?.query) {
        if (!read.isFetching) void read.refetch();
      } else setSubmitted({ query, vault: selectedVault });
    },
    clear() {
      setDraft("");
      setSubmitted(null);
    },
  };
}

export function KnowledgeSearch({ search, vaultName }: {
  search: ReturnType<typeof useKnowledgeSearch>;
  vaultName?: string;
}) {
  const t = useKnowledgeT();
  return (
    <div className="flex h-full min-h-0 flex-col">
      <FormRoot layout="plain" role="search" aria-label={t("search.label")}
        className="shrink-0 space-y-3 border-b border-border-subtle p-4"
        onSubmit={(event) => {
          event.preventDefault();
          search.submit();
        }}
      >
        <div className="flex max-w-3xl items-center gap-2">
          <SearchInput className="min-w-0 flex-1" value={search.draft} aria-label={t("search.label")}
            placeholder={t("search.placeholder")}
            onChange={(event) => search.setDraft(event.currentTarget.value)}
            onClear={search.clear} />
          <Button type="submit" variant="primary" disabled={!search.canSubmit}>{t("search.submit")}</Button>
        </div>
        <SegmentedControl<SearchScope> aria-label={t("search.scope")} value={search.scope} onValueChange={search.setScope}
          options={[
            { value: "all", label: t("search.acrossVaults") },
            { value: "current", label: vaultName ? t("search.namedVault", { name: vaultName }) : t("search.currentVault"),
              disabled: !search.hasCurrentVault },
          ]} />
      </FormRoot>
      <div className="min-h-0 flex-1 overflow-y-auto">
        {search.read ? <KnowledgeSearchResults read={search.read} /> : (
          <EmptyState fill icon="search" title={t("search.label")} description={t("search.startDescription")} />
        )}
      </div>
    </div>
  );
}

function KnowledgeSearchResults({ read }: { read: SearchRead }) {
  const t = useKnowledgeT();
  const href = useRouteHref();
  const result = read.data?.search_passages;
  const retry = <Button type="button" size="sm" pending={read.isFetching}
    onClick={() => void read.refetch()}>{t("search.retry")}</Button>;
  if (!result && (read.isFetching || read.isPending)) return <PaneRowsSkeleton
    className="max-w-3xl p-4" loadingLabel={t("search.loading")} />;
  if (!result || (read.error && !read.isFetching)) return <ErrorBanner title={t("search.error")}
    description={errorMessage(read.error, t("search.errorDescription"))} actions={retry} />;

  const failures = [...new Set(result.failures.map(({ message }) => message))];
  return (
    <>
      {failures.length ? <Alert tone="warning" format="banner" title={t("search.partial")} actions={retry}>
        <ul>{failures.map((message) => <li key={message}>{message}</li>)}</ul>
      </Alert> : null}
      {result.hits.length ? (
        <PaneRows aria-label={t("search.results")} className="max-w-3xl p-4">
          <PaneLabel count={result.hits.length}>{t("search.results")}</PaneLabel>
          {result.hits.map(({ page, heading_path, text }) => (
            <li key={page.id} className="border-b border-border-subtle last:border-b-0">
              <PaneRow icon="note" title={page.title || t("record.untitledPage")} href={href("knowledge.page", { id: page.id })}
                sub={[page.vault_label, ...heading_path].filter(Boolean).join(" › ")} />
              {text ? <p className={cn(textRoleVariants({ role: "description" }),
                "px-8 pb-3 leading-relaxed whitespace-pre-wrap [overflow-wrap:anywhere]")}>{text}</p> : null}
            </li>
          ))}
        </PaneRows>
      ) : <EmptyState role="status" icon="search" title={t(failures.length ? "search.partialEmpty" : "search.empty")} />}
    </>
  );
}
