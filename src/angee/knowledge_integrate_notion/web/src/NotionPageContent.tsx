import { PageChildren, pageCollectionVariables, type KnowledgePageContentProps } from "@angee/knowledge";
import { ResourceQuery, useModelMetadata } from "@angee/metadata";
import { useAuthoredQuery } from "@angee/refine";
import {
  NavLink, RowsListView, SectionHeading, collectionQuery,
  type CollectionPageRequest, type CollectionSource, type ListColumn,
} from "@angee/ui";
import { useMemo } from "react";

import { useNotionT } from "./i18n";
import { NotionDatabaseRows, NotionPage, type NotionProperty } from "./documents";

const PAGE_MODEL = "knowledge.Page";
const PAGE_MODELS = [
  PAGE_MODEL, "knowledge_integrate_notion.NotionConnection", "integrate.RecordLink", "integrate.SyncStream",
] as const;
const ROW_PAGE_SIZE = 20;

type DatabaseRow = {
  id: string;
  /** Null for a page the reader cannot read: an identity stub. */
  title: string | null;
  stale: boolean;
  properties: ReadonlyMap<string, NotionProperty>;
};

function PropertyValue({ property }: { property: NotionProperty | undefined }) {
  const t = useNotionT();
  const status = property?.status;
  const values = property?.values ?? [];
  const message = status === "INCOMPLETE" ? t("property.incomplete")
    : status === "UNSUPPORTED" ? t("property.unsupported")
    : values.length === 0 ? t("property.empty") : null;
  return <>
    {values.map(({ text, url }, index) => (
      <span key={index} className="whitespace-pre-wrap break-words">
        {index > 0 ? ", " : null}
        {url ? <NavLink href={url} rel="noopener noreferrer" target="_blank">{text}</NavLink> : text}
      </span>
    ))}
    {message ? <span className="text-fg-muted">{values.length > 0 ? " · " : null}{message}</span> : null}
  </>;
}

function NotionRowProperties({ properties }: { properties: readonly NotionProperty[] }) {
  const t = useNotionT();
  const columns = useMemo<readonly ListColumn<NotionProperty>[]>(() => [
    { field: "name", header: t("property.name"), sortable: false, minWidth: 160,
      render: (property) => property.name.trim() || t("property.untitled") },
    { field: "values", header: t("property.value"), sortable: false, interactive: true, minWidth: 280,
      render: (property) => <PropertyValue property={property} /> },
  ], [t]);
  const rows = useMemo(() => [...properties].sort((left, right) =>
    Number(right.values.length > 0) - Number(left.values.length > 0)), [properties]);
  return <RowsListView rows={rows} columns={columns} pageSize={ROW_PAGE_SIZE}
    presentation="embedded" selectable={false} emptyContent={{ title: t("property.none") }} />;
}

function NotionDatabaseTable({ page, vault, connectionId, dataSourceId, properties }: {
  page: string;
  vault: string;
  connectionId: string;
  dataSourceId: string;
  properties: readonly NotionProperty[];
}) {
  const t = useNotionT();
  const metadata = useModelMetadata(PAGE_MODEL);
  const source = useMemo<CollectionSource<DatabaseRow> | null>(() => {
    if (!metadata) return null;
    const query = ResourceQuery.from(metadata);
    return {
      query,
      rows: collectionQuery({
        document: NotionDatabaseRows,
        models: PAGE_MODELS,
        variables: (request: CollectionPageRequest) => pageCollectionVariables(query, vault, request, { parent: { exact: page } }),
        select: (data) => ({
          rows: data.pages.map((row) => {
            const candidate = row.notion;
            const notion = candidate?.kind === "ROW" && candidate.connection_id === connectionId
              && candidate.data_source_id === dataSourceId ? candidate : null;
            return {
              id: row.id,
              title: row.title,
              stale: notion?.stale ?? false,
              properties: new Map(notion?.properties.map((property) => [property.id, property])),
            };
          }),
          total: data.pages_aggregate.aggregate?.count ?? 0,
        }),
      }),
    };
  }, [connectionId, dataSourceId, metadata, page, vault]);
  const columns = useMemo<readonly ListColumn<DatabaseRow>[]>(() => [
    { field: "title", header: properties.find((property) => property.kind === "title")?.name.trim() || t("database.title"),
      sortable: false, minWidth: 200,
      render: (row) => row.stale ? <>{row.title} <span className="text-fg-muted">· {t("page.stale")}</span></> : row.title },
    ...properties.filter((property) => property.kind !== "title").map((property) => ({
      field: `property:${property.id}`, header: property.name.trim() || t("property.untitled"), sortable: false, interactive: true, minWidth: 160,
      render: (row: DatabaseRow) => <PropertyValue property={row.properties.get(property.id)} />,
    })),
  ], [properties, t]);
  return source ? <PageChildren page={page} vault={vault} projection={{ source, columns }} /> : <PageChildren page={page} vault={vault} />;
}

export function NotionPageContent({ pageId, render }: KnowledgePageContentProps) {
  const t = useNotionT();
  const query = useAuthoredQuery(NotionPage, { id: pageId }, { models: PAGE_MODELS, errorNotification: false });
  const representation = query.data?.pages_by_pk?.notion;
  if (!representation || query.error) return render();
  const database = representation.kind === "DATABASE";
  return render({
    renderChildren: database ? (branch) => <NotionDatabaseTable {...branch}
      connectionId={representation.connection_id} dataSourceId={representation.data_source_id}
      properties={representation.properties} /> : undefined,
    beforeBody: <section className="grid gap-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <SectionHeading as="h2" label={t(database ? "database.heading" : "property.heading")} />
        <NavLink href={representation.source_url} rel="noopener noreferrer" target="_blank">{t("page.source")}</NavLink>
      </div>
      {representation.stale ? <p className="text-fg-muted">{t("page.staleLong")}</p> : null}
      {representation.properties_truncated ? <p className="text-fg-muted">{t("property.truncated")}</p> : null}
      {database ? null : <NotionRowProperties properties={representation.properties} />}
    </section>,
  });
}
