import * as React from "react";
import { useAuthoredQuery } from "@angee/refine";
import { Alert, Column, List, PaneLabel, PrimaryPanePublisher, ResourceList, TreeView, useRouteSearch, updateRouteSearch, type StringIdRow } from "@angee/ui";
import { useNavigate } from "@tanstack/react-router";
import { PEOPLE_WORKBENCH_MODELS, PeopleWorkbench } from "./documents";
import { usePartiesT } from "./i18n";
import { peopleMergeSelectionActions } from "./merge-selection";
import { personForm } from "./PersonForm";

const MODEL = "parties.Person";

/**
 * People (the person-kind contacts): a smart-view workbench around the shared
 * create/edit/list/detail surface. The primary pane owns scope selection; the
 * list keeps its generated facets and generic record behavior, and its
 * selection merges (`merge-selection.tsx`); the registered Person form carries
 * the record tabs and verbs.
 */
export function PeoplePage(): React.ReactElement {
  const t = usePartiesT();
  const navigate = useNavigate();
  const search = useRouteSearch();
  const scope = React.useMemo(() => peopleScopeFromSearch(search), [search.peopleScope]);
  const variables = React.useMemo(() => ({ scope }), [scope]);
  const workbench = useAuthoredQuery(PeopleWorkbench, variables, {
    models: PEOPLE_WORKBENCH_MODELS,
  });
  const smartViews = React.useMemo<readonly SmartViewRow[]>(
    () => [
      {
        id: "ALL",
        name: t("people.smart.all"),
        count: workbench.data?.people_workbench.all_count ?? 0,
      },
      {
        id: "TO_REVIEW",
        name: t("people.smart.toReview"),
        count: workbench.data?.people_workbench.to_review_count ?? 0,
      },
    ],
    [t, workbench.data?.people_workbench],
  );
  const selectSmartView = React.useCallback(
    (row: SmartViewRow) => {
      void navigate({
        to: ".",
        search: updateRouteSearch({ peopleScope: row.id === "ALL" ? undefined : row.id }),
      });
    },
    [navigate],
  );
  const primaryPane = React.useMemo(
    () => (
      <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-auto p-2">
        <section>
          <PaneLabel>{t("people.smart.heading")}</PaneLabel>
          <TreeView<SmartViewRow>
            rows={smartViews}
            label="name"
            badge="count"
            selectedId={scope}
            onSelect={selectSmartView}
          />
        </section>
        {workbench.data?.people_workbench.truncated ? (
          <Alert tone="warning">{t("people.smart.truncated")}</Alert>
        ) : null}
      </div>
    ),
    [scope, selectSmartView, smartViews, t, workbench.data?.people_workbench.truncated],
  );
  const filteredIds = workbench.data?.people_workbench.filtered_ids;
  const baseFilter =
    scope === "ALL"
      ? undefined
      : { id: { inList: workbench.isFetching ? [] : (filteredIds ?? []) } };
  return (
    <>
      <PrimaryPanePublisher node={primaryPane} />
      <ResourceList<PersonRow>
        resource={MODEL}
        form={personForm}
        placement="inline"
        routed
        baseFilter={baseFilter}
      >
        <List resource={MODEL} bulkActions={peopleMergeSelectionActions} selectAllMatching>
          <Column field="display_name" />
          <Column field="given_name" />
          <Column field="family_name" />
          <Column field="created_at" />
          <Column field="tags" hiddenByDefault />
        </List>
      </ResourceList>
    </>
  );
}

type PeopleScope = "ALL" | "TO_REVIEW";

function peopleScopeFromSearch(search: Readonly<Record<string, unknown>>): PeopleScope {
  return search.peopleScope === "TO_REVIEW" ? "TO_REVIEW" : "ALL";
}

interface PersonRow extends StringIdRow {
  display_name?: string;
}

interface SmartViewRow extends Record<string, unknown> {
  id: PeopleScope;
  name: string;
  count: number;
}
