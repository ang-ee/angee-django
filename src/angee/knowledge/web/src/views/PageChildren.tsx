import { useModelMetadata, type Row } from "@angee/metadata";
import {
  ListView, PaneRow, ResourceViewProvider, formatDate, useRouteHref,
  type CollectionSource, type ListColumn,
} from "@angee/ui";
import { useMemo } from "react";
import { PAGE_MODEL, type KnowledgePageRow } from "../data/documents";
import { pageSource } from "../data/page-source";
import { useKnowledgeT } from "../i18n";

type ChildPage = Row & { id: string };

interface ChildProjection<TRow extends ChildPage> {
  source: CollectionSource<TRow>;
  columns: readonly ListColumn<TRow>[];
}

/** Child pages use one native pager and the same routes for every projection. */
export function PageChildren<TRow extends ChildPage>({ page, vault, projection }: {
  page: string;
  vault: string;
  projection?: ChildProjection<TRow>;
}) {
  const metadata = useModelMetadata(PAGE_MODEL);
  const source = useMemo(() => !projection && metadata ? pageSource(metadata, vault, { parent: { exact: page } }) : null,
    [metadata, page, projection, vault]);
  if (projection) return <PageChildList key={page} {...projection} />;
  if (!source) return null;
  return <DefaultPageChildren key={page} source={source} />;
}

function DefaultPageChildren({ source }: { source: CollectionSource<KnowledgePageRow> }) {
  const t = useKnowledgeT();
  const href = useRouteHref();
  return <PageChildList source={source} columns={[{ field: "title", header: t("editor.titleLabel") }]}
    renderPaneRow={(child) => <PaneRow icon={child.icon ?? undefined} title={child.title}
      href={href("knowledge.page", { id: child.id })} meta={formatDate(child.updated_at)}
      sub={child.created_by_label ?? undefined} />} />;
}

function PageChildList<TRow extends ChildPage>({ source, columns, renderPaneRow }: ChildProjection<TRow> & {
  renderPaneRow?: (row: TRow) => React.ReactNode;
}) {
  const t = useKnowledgeT();
  const href = useRouteHref();
  return <ResourceViewProvider scope="local" resource={PAGE_MODEL} initialState={{ pageSize: 20 }}>
    <ListView resource={PAGE_MODEL} source={source} presentation="embedded" selectable={false}
      columns={columns} availableViews={["list"]}
      renderPaneRow={renderPaneRow}
      rowHref={renderPaneRow ? undefined : (row) => href("knowledge.page", { id: row.id })}
      chrome={renderPaneRow ? undefined : { search: false, columnChooser: true }}
      emptyContent={{ title: t("folder.emptyTitle"), description: t("folder.emptyDescription") }} />
  </ResourceViewProvider>;
}
