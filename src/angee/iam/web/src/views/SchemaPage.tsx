import { useAuthoredQuery, type MessageVars } from "@angee/refine";
import { Code, ErrorBanner, GraphView, InlineEmpty, LoadingPanel, OverflowChipList, PaneLabel, PaneRow, PaneRows, PaneToolbar, PaneToolbarHost, PrimaryPanePublisher, RecordHeader, SearchInput, TreeView, routeSearchParam, titleCase, updateRouteSearch, useChatterContent, useRouteSearch, type ChatterTab, type GraphViewEdge, type GraphViewEdgeStyle, type GraphViewNode, type GraphViewNodeStyle } from "@angee/ui";
import { useNavigate } from "@tanstack/react-router";
import { type ReactElement, useCallback, useEffect, useMemo, useState } from "react";

import { IamRebacSchema, type IAMResourceSchema } from "../documents";
import { resourceLabel } from "../identity-labels";
import { useIamT } from "../i18n";

/**
 * The selected type, the types its relations point at, and its permissions.
 * A relation is not a node: it is the labelled edge from the type to what it
 * points at (`Order Line —parent→ Order`), like SpiceDB's own schema graphs.
 */
type SchemaNodeKind = "resource" | "target" | "permission";
type SchemaEdgeKind = "relation" | "computed";

type SchemaGraphNode = GraphViewNode<SchemaNodeKind>;
type SchemaGraphEdge = GraphViewEdge<SchemaEdgeKind>;

interface SchemaGraph {
  nodes: SchemaGraphNode[];
  edges: SchemaGraphEdge[];
}

/** A resource type as a navigator row: its schema plus the member count the tree shows. */
type ResourceTypeRow = IAMResourceSchema & { label: string; count: number };

const SCHEMA_NODE_STYLES: Record<SchemaNodeKind, GraphViewNodeStyle> = {
  resource: {
    width: 230,
    height: 78,
    type: "input",
    borderColor: "var(--brand)",
    badgeTone: "brand",
  },
  target: {
    width: 210,
    height: 76,
    borderColor: "var(--border-strong)",
    badgeTone: "info",
  },
  permission: {
    width: 230,
    height: 86,
    type: "output",
    borderColor: "var(--accent)",
    badgeTone: "accent",
  },
};

const SCHEMA_EDGE_STYLES: Record<SchemaEdgeKind, GraphViewEdgeStyle> = {
  relation: {
    stroke: "var(--border-strong)",
    labelColor: "var(--text-primary)",
  },
  computed: {
    stroke: "var(--brand)",
    labelColor: "var(--brand)",
  },
};

/** A translator bound to the `iam` namespace, threaded into non-component helpers. */
type Translate = (key: string, vars?: MessageVars) => string;

/**
 * The REBAC schema explorer: the resource-type navigator in the primary pane,
 * the selected type's permission graph as the subject, and its relations and
 * permissions as the aside's Inspector tab.
 */
export function SchemaPage(): ReactElement {
  const t = useIamT();
  const query = useAuthoredQuery(IamRebacSchema);
  const routeSearch = useRouteSearch();
  const navigate = useNavigate();
  const [search, setSearch] = useState("");
  const resources = useMemo(
    () => normalizeResources(query.data?.rebac_schema ?? []),
    [query.data],
  );
  const visibleResources = useMemo(
    () => resources.filter((resource) => resourceMatches(resource, search)),
    [resources, search],
  );
  const selectedResourceType = routeSearchParam(routeSearch, "resource") ?? "";
  const selectResource = useCallback(
    (resourceType: string, replace = false) => {
      void navigate({
        to: ".",
        search: updateRouteSearch({ resource: resourceType }),
        replace,
      });
    },
    [navigate],
  );

  useEffect(() => {
    if (visibleResources.length === 0) return;
    if (!visibleResources.some((resource) => resource.resource_type === selectedResourceType)) {
      selectResource(visibleResources[0]?.resource_type ?? "", true);
    }
  }, [selectResource, selectedResourceType, visibleResources]);

  const selectedResource =
    visibleResources.find((resource) => resource.resource_type === selectedResourceType)
    ?? visibleResources[0]
    ?? null;

  // The query has no data yet (error or first load): the page renders only its
  // own state surface and publishes nothing, so the shell falls back to its own
  // primary/secondary content.
  const ready = !query.error && !(query.isFetching && resources.length === 0);

  const explorer = useMemo(
    () => ready ? (
      <ResourceTypeNavigator
        resources={visibleResources}
        search={search}
        selectedResource={selectedResource}
        onSearchChange={setSearch}
        onSelect={selectResource}
      />
    ) : null,
    [ready, visibleResources, search, selectedResource, selectResource],
  );
  // The Inspector: an additive aside tab beside the shell defaults.
  const inspectorTab = useMemo<readonly ChatterTab[]>(
    () => [{
      id: "inspector",
      label: t("schema.inspector"),
      icon: "info",
      children: selectedResource
        ? <SchemaInspector resource={selectedResource} />
        : <InlineEmpty label={t("schema.noMatches")} />,
    }],
    [t, selectedResource],
  );
  const chatter = useMemo(() => (ready ? { tabs: inspectorTab } : null), [ready, inspectorTab]);
  useChatterContent(chatter);

  if (query.error) {
    return (
      <>
        <PrimaryPanePublisher node={explorer} />
        <ErrorBanner title={t("schema.unavailable")} description={query.error.message} />
      </>
    );
  }

  if (query.isFetching && resources.length === 0) {
    return (
      <>
        <PrimaryPanePublisher node={explorer} />
        <LoadingPanel density="inline" loadingLabel={t("schema.loading")} />
      </>
    );
  }

  return (
    <>
      <PrimaryPanePublisher node={explorer} />
      <SchemaSubject resource={selectedResource} />
    </>
  );
}

/** The navigator pane: a filter in the pane toolbar over the resource-type tree. */
function ResourceTypeNavigator({
  resources,
  search,
  selectedResource,
  onSearchChange,
  onSelect,
}: {
  resources: readonly IAMResourceSchema[];
  search: string;
  selectedResource: IAMResourceSchema | null;
  onSearchChange: (value: string) => void;
  onSelect: (resource_type: string) => void;
}): ReactElement {
  const t = useIamT();
  const rows = useMemo<readonly ResourceTypeRow[]>(
    () => resources.map((resource) => ({
      ...resource,
      label: resourceLabel(resource.resource_type),
      count: resource.relations.length + resource.permissions.length,
    })),
    [resources],
  );
  return (
    <PaneToolbarHost role="navigation" aria-label={t("schema.resourceTypesLabel")}>
      <PaneToolbar
        search={
          <SearchInput
            value={search}
            placeholder={t("schema.searchPlaceholder")}
            onChange={(event) => onSearchChange(event.currentTarget.value)}
            onClear={() => onSearchChange("")}
          />
        }
      />
      <TreeView<ResourceTypeRow>
        rows={rows}
        rowKey="resource_type"
        label="label"
        badge="count"
        selectedId={selectedResource?.resource_type}
        onSelect={(resource) => onSelect(resource.resource_type)}
        emptyContent={t("schema.noMatches")}
        className="min-h-0 flex-1 overflow-auto p-2"
      />
    </PaneToolbarHost>
  );
}

/**
 * The subject: the selected resource type's permission graph under its record
 * header. Every schema edge stays inside one resource type, so each type is its
 * own graph; the navigator chooses which one to lay out.
 */
function SchemaSubject({ resource }: { resource: IAMResourceSchema | null }): ReactElement {
  const t = useIamT();
  const graph = useMemo(() => (resource ? buildSchemaGraph(resource, t) : null), [resource, t]);

  if (!resource || !graph) {
    return <InlineEmpty label={t("schema.noMatches")} className="p-6" />;
  }

  return (
    <div className="flex h-full min-h-0 min-w-0 flex-col overflow-hidden">
      <RecordHeader
        density="compact"
        crumbs={t("schema.permissionGraph")}
        title={resourceLabel(resource.resource_type)}
        meta={<><Code truncate tone="muted">{resource.resource_type}</Code><span>{t("schema.nodeCount", { count: graph.nodes.length })}</span></>}
      />
      <GraphView
        nodes={graph.nodes}
        edges={graph.edges}
        nodeStyles={SCHEMA_NODE_STYLES}
        edgeStyles={SCHEMA_EDGE_STYLES}
        className="min-h-0 flex-1"
      />
    </div>
  );
}

/** The Inspector pane: the selected type's relations and permissions as pane rows. */
function SchemaInspector({ resource }: { resource: IAMResourceSchema }): ReactElement {
  const t = useIamT();
  return (
    <div className="min-h-0 flex-1 overflow-y-auto px-2 py-1">
      <PaneRows>
        <PaneLabel>{resourceLabel(resource.resource_type)}</PaneLabel>
        <PaneLabel count={resource.relations.length}>{t("schema.relations")}</PaneLabel>
        {resource.relations.length > 0 ? resource.relations.map((relation) => (
          <PaneRow
            key={relation.name}
            icon="link"
            title={titleCase(relation.name)}
            detail={<Code truncate tone="muted">{relation.name}</Code>}
            sub={<SchemaChips values={relation.allowed_subject_types} empty={t("schema.noSubjects")} />}
          />
        )) : <InlineEmpty label={t("schema.noRelations")} />}
        <PaneLabel count={resource.permissions.length}>{t("schema.permissions")}</PaneLabel>
        {resource.permissions.length > 0 ? resource.permissions.map((permission) => (
          <PaneRow
            key={permission.name}
            icon="auth"
            title={titleCase(permission.name)}
            detail={<Code truncate tone="muted">{permission.name}</Code>}
            sub={<SchemaChips values={permission.conditions.map((condition) => condition.name)} empty={t("schema.noConditions")} />}
          />
        )) : <InlineEmpty label={t("schema.noPermissions")} />}
      </PaneRows>
    </div>
  );
}

function SchemaChips({ values, empty }: { values: readonly string[]; empty: string }): ReactElement {
  if (values.length === 0) return <>{empty}</>;
  return <OverflowChipList items={values.map((value) => ({ id: value, label: value }))} />;
}

/** A per-type parent relation (`parent__accounting_entry`) and its arrow prefix. */
const PARENT_PER_TYPE = /^parent__/;
const PARENT_PER_TYPE_ARROW = /^parent__[a-z0-9_]+->/;
const PARENT_PER_TYPE_BARE = /^parent__[a-z0-9_]+$/;

/** An edge under construction: one per (source, target) pair, its labels merged. */
interface PendingEdge {
  id: string;
  source: string;
  target: string;
  kind: SchemaEdgeKind;
  labels: string[];
}

export function buildSchemaGraph(
  resource: IAMResourceSchema,
  t: Translate,
): SchemaGraph {
  const resourceId = resourceNodeId(resource.resource_type);
  const nodes: SchemaGraphNode[] = [{
    id: resourceId,
    kind: "resource",
    title: resourceLabel(resource.resource_type),
    code: resource.resource_type,
    detail: t("schema.resourceDetail", {
      relations: resource.relations.length,
      permissions: resource.permissions.length,
    }),
  }];
  const pending = new Map<string, PendingEdge>();
  const addEdge = (kind: SchemaEdgeKind, source: string, target: string, label: string): void => {
    const key = `${kind}\u0000${source}\u0000${target}`;
    const edge = pending.get(key);
    if (edge) {
      edge.labels.push(label);
      return;
    }
    pending.set(key, { id: `${kind}:${source}:${target}`, source, target, kind, labels: [label] });
  };

  // What each relation points at: one node per allowed subject type, shared by
  // every relation that points there. A relation with no declared subject keeps
  // its own node, so its permissions still have a source. Several
  // `parent__<type>` relations are one link with several possible types (one
  // relation per type until the engine takes a multi-type relation): they share
  // one Parent node, and their arrows read `parent->…`.
  const parentRelations = resource.relations.filter((relation) => PARENT_PER_TYPE.test(relation.name));
  const groupParents = parentRelations.length > 1;
  const parentGroupId = targetNodeId(resource.resource_type, "parent__*");
  const parentTypes = [...new Set(parentRelations.flatMap((relation) => relation.allowed_subject_types))];
  const targetsOf = new Map<string, string[]>();
  const relationsOf = new Map<string, string[]>();
  for (const relation of resource.relations) {
    if (groupParents && PARENT_PER_TYPE.test(relation.name)) {
      if (!relationsOf.has(parentGroupId)) {
        relationsOf.set(parentGroupId, []);
        nodes.push({
          id: parentGroupId,
          kind: "target",
          kindLabel: t("schema.targetKind"),
          title: t("schema.parentTitle"),
          code: t("schema.parentTypes", { count: parentTypes.length }),
          detail: parentTypes.map((subject) => subjectLabel(subject, t)).join(", "),
        });
        addEdge("relation", resourceId, parentGroupId, "parent");
      }
      targetsOf.set(relation.name, [parentGroupId]);
      continue;
    }
    if (relation.allowed_subject_types.length === 0) {
      // Nothing declared to point at: the relation keeps a node of its own.
      const id = `relation:${resource.resource_type}:${relation.name}`;
      nodes.push({ id, kind: "target", kindLabel: t("schema.relationKind"), title: titleCase(relation.name), code: relation.name });
      addEdge("relation", resourceId, id, relation.name);
      targetsOf.set(relation.name, [id]);
      continue;
    }
    const ids = relation.allowed_subject_types.map((subject) => {
      const id = targetNodeId(resource.resource_type, subject);
      if (!relationsOf.has(id)) {
        relationsOf.set(id, []);
        nodes.push({ id, kind: "target", kindLabel: t("schema.targetKind"), title: subjectLabel(subject, t), code: subject });
      }
      relationsOf.get(id)!.push(relation.name);
      addEdge("relation", resourceId, id, relation.name);
      return id;
    });
    targetsOf.set(relation.name, ids);
  }
  for (const node of nodes) {
    const names = relationsOf.get(node.id);
    if (names?.length) node.detail = t("schema.targetDetail", { relations: mergedConditionLabel(names) });
  }

  for (const permission of resource.permissions) {
    const permissionId = permissionNodeId(resource.resource_type, permission.name);
    nodes.push({
      id: permissionId,
      kind: "permission",
      title: titleCase(permission.name),
      code: permission.name,
      detail: t("schema.conditionCount", { count: permission.conditions.length }),
    });
    for (const condition of permission.conditions) {
      const relationName = conditionRelationName(condition.name, targetsOf);
      const label = groupParents
        ? condition.name.replace(PARENT_PER_TYPE_ARROW, "parent->").replace(PARENT_PER_TYPE_BARE, "parent")
        : condition.name;
      for (const targetId of relationName ? targetsOf.get(relationName) ?? [] : []) {
        addEdge("computed", targetId, permissionId, label);
      }
    }
  }

  const edges: SchemaGraphEdge[] = [...pending.values()].map((edge) => ({
    id: edge.id,
    source: edge.source,
    target: edge.target,
    kind: edge.kind,
    label: mergedConditionLabel(edge.labels),
  }));
  return { nodes, edges };
}

function conditionRelationName(
  conditionName: string,
  relations: ReadonlyMap<string, unknown>,
): string | null {
  if (relations.has(conditionName)) return conditionName;
  const arrowIndex = conditionName.indexOf("->");
  if (arrowIndex < 0) return null;
  const viaRelation = conditionName.slice(0, arrowIndex);
  return relations.has(viaRelation) ? viaRelation : null;
}

/**
 * A subject as the backend renders it (`type[:id][#relation][ with caveat]`):
 * `purchase/order` → "Order", `auth/group#member` → "Group · member",
 * `auth/user:*` → "Any user", `angee/role:admin#member` → "Role admin · member".
 */
function subjectLabel(subject: string, t: Translate): string {
  const [reference = subject, caveat] = subject.split(" with ");
  const hash = reference.indexOf("#");
  const typed = hash < 0 ? reference : reference.slice(0, hash);
  const colon = typed.indexOf(":");
  const type = colon < 0 ? typed : typed.slice(0, colon);
  const id = colon < 0 ? "" : typed.slice(colon + 1);
  let label = id === "*" ? t("schema.anySubject", { label: resourceLabel(type) }) : resourceLabel(type);
  if (id && id !== "*") label = `${label} ${id}`;
  if (hash >= 0) label = `${label} · ${reference.slice(hash + 1)}`;
  return caveat ? t("schema.caveatedSubject", { label, caveat }) : label;
}

function mergedConditionLabel(labels: readonly string[]): string {
  return [...new Set(labels)].join(", ");
}

function normalizeResources(
  resources: readonly IAMResourceSchema[],
): IAMResourceSchema[] {
  return [...resources]
    .sort((left, right) => left.resource_type.localeCompare(right.resource_type))
    .map((resource) => ({
      ...resource,
      relations: [...resource.relations].sort((left, right) =>
        left.name.localeCompare(right.name),
      ),
      permissions: [...resource.permissions]
        .sort((left, right) => left.name.localeCompare(right.name))
        .map((permission) => ({
          ...permission,
          conditions: [...permission.conditions].sort((left, right) =>
            left.name.localeCompare(right.name),
          ),
        })),
    }));
}

function resourceMatches(resource: IAMResourceSchema, search: string): boolean {
  const term = search.trim().toLowerCase();
  if (!term) return true;
  return [
    resource.resource_type,
    resourceLabel(resource.resource_type),
    ...resource.relations.flatMap((relation) => [
      relation.name,
      ...relation.allowed_subject_types,
    ]),
    ...resource.permissions.flatMap((permission) => [
      permission.name,
      ...permission.conditions.map((condition) => condition.name),
    ]),
  ].some((value) => value.toLowerCase().includes(term));
}

function resourceNodeId(resource_type: string): string {
  return `resource:${resource_type}`;
}

function targetNodeId(resource_type: string, subject: string): string {
  return `target:${resource_type}:${subject}`;
}

function permissionNodeId(resource_type: string, permission: string): string {
  return `permission:${resource_type}:${permission}`;
}
