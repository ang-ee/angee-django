import type { ComponentType, ReactNode } from "react";
import { useAuthoredQuery } from "@angee/refine";
import {
  Button, EmptyState, ErrorBanner, Field, Form, NavLink, RecordPager, Skeleton, SkeletonStatus, SkeletonText,
  WikilinkProvider, errorMessage, useRouteHref, useUiT, type RecordNavigation,
} from "@angee/ui";
import { useContainer } from "@angee/ui/runtime";
import { useLocation } from "@tanstack/react-router";

import { KnowledgePage, PAGE_MODEL, PAGE_READ_MODELS } from "./data/documents";
import { usePageSubmit } from "./data/use-page-submit";
import { useKnowledgeT } from "./i18n";
import { PageChildren } from "./views/PageChildren";

export interface KnowledgePageViewProps {
  pageId: string;
  navigation?: RecordNavigation | null;
}

export interface KnowledgePageContentProps {
  pageId: string;
  render: (presentation?: {
    beforeBody?: ReactNode;
    renderChildren?: (branch: { page: string; vault: string }) => ReactNode;
  }) => ReactNode;
}

declare module "@angee/ui/runtime" {
  interface ContainerKinds {
    "page-content": ComponentType<KnowledgePageContentProps>;
  }
}

/** A Knowledge page declares fields; Form owns its toolbar and edit lifecycle. */
export function KnowledgePageView({ pageId, navigation }: KnowledgePageViewProps) {
  const t = useKnowledgeT();
  const uiT = useUiT();
  const href = useRouteHref();
  const currentFragment = useLocation({ select: (location) => location.hash });
  const query = useAuthoredQuery(KnowledgePage, { id: pageId }, { models: PAGE_READ_MODELS });
  const submit = usePageSubmit();
  const content = useContainer<ComponentType<KnowledgePageContentProps>>("knowledge#page-content", { models: [PAGE_MODEL] });
  const readError = query.error ? <ErrorBanner
    description={errorMessage(query.error, t("page.loadError"))}
    actions={<Button variant="secondary" size="sm" disabled={query.isFetching}
      onClick={() => { void query.refetch(); }}>{uiT("app.retry")}</Button>}
  /> : null;
  const detail = query.data?.pages_by_pk;
  if (!detail) {
    if (query.isPending) return <SkeletonStatus loadingLabel={t("page.loading")} className="space-y-3 p-4">
      <Skeleton size="lg" className="w-2/3" /><SkeletonText lines={2} />
    </SkeletonStatus>;
    if (readError) return readError;
    return <EmptyState fill icon="note" title={t("page.notFoundTitle")} description={t("page.notFoundDescription")} />;
  }
  if (content.length > 1) throw new Error("Multiple Knowledge page content presentations.");
  const Content = !detail.is_trashed ? content[0]?.content : undefined;
  const copiedFrom = detail.copied_from;
  const render: KnowledgePageContentProps["render"] = (presentation) => <WikilinkProvider documentId={detail.id} fragment={currentFragment} resolve={(title, fragment) => {
    const target = (detail.wikilinks ?? []).find((link) => link.title === title)?.page;
    if (!target) return { broken: true };
    const pageHref = href("knowledge.page", { id: target });
    const anchor = fragment ? `#${encodeURIComponent(fragment)}` : "";
    return { broken: false, href: pageHref + anchor };
  }}>
    {readError}
    <Form key={pageId} resource={PAGE_MODEL} id={pageId} headerDensity="compact"
      acknowledgedSource={{ record: detail,
        values: { title: detail.title, body: detail.markdown?.body ?? "" },
        reload: async () => (await query.refetch()).data?.pages_by_pk ?? null }}
      submit={detail.markdown ? submit : undefined}
      eyebrow={[detail.vault_label, ...(detail.ancestors ?? []).map((page) => page.title)].filter(Boolean).join(" / ")}
      contextLine={copiedFrom ? () => <>
        {detail.created_by_label ? <>{uiT("form.createdBy")} {detail.created_by_label} · </> : null}
        {t("page.copiedFrom")} <NavLink
          href={href("knowledge.page", { id: copiedFrom.id })}
          variant="inline"
        >{copiedFrom.title}</NavLink>
      </> : undefined}
      toolbar={navigation ? <RecordPager navigation={navigation} /> : undefined}
      beforeBody={presentation?.beforeBody}
      recordExtras={() => {
        const vault = detail.vault;
        if (detail.is_trashed || vault === null || (detail.kind !== "folder" && !detail.has_children)) return null;
        const branch = { page: detail.id, vault };
        return presentation?.renderChildren ? presentation.renderChildren(branch) : <PageChildren {...branch} />;
      }}>
      <Field name="title" title label={t("editor.titleLabel")} />
      {detail.markdown ? <Field name="body" body="document" widget="markdown.editor" /> : null}
    </Form>
  </WikilinkProvider>;
  return Content ? <Content key={pageId} pageId={pageId} render={render} /> : render();
}
