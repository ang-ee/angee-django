import {
  snakeCaseIdentifier,
  type DataResourceMetadata,
} from "@angee/metadata";
import type { ChatterRoute } from "@angee/ui/runtime";
import { trailingRouteParamName } from "@angee/ui/runtime/route-href";

import type { BaseAddonRoute } from "./define-base-addon";
import {
  childRoutesByParentName,
  fullRoutePath,
  inheritedRouteFact,
  isRecordRoute,
} from "./route-paths";

interface ResourceFacts {
  resourceType?: string | null;
  canonicalLabel?: string | null;
  recordEdges?: readonly string[];
  history?: boolean;
}

export function chatterRouteIndex(
  routes: readonly BaseAddonRoute[],
  resources: readonly DataResourceMetadata[],
): readonly ChatterRoute[] {
  const resourceFactsByModel = resourceFactsByModelLabel(resources);
  const routesByName = new Map(routes.map((route) => [route.name, route]));
  const childrenByParentName = childRoutesByParentName(routes);
  return routes.map((route) => {
    const parent = route.parent ? routesByName.get(route.parent) : undefined;
    const path = fullRoutePath(route, parent);
    const recordParam = trailingRouteParamName(path);
    const modelLabel = inheritedRouteFact(route, routesByName, (item) => item.recordModel ?? item.resource);
    const facts = modelLabel ? resourceFactsByModel[modelLabel] : undefined;
    const resourceType = facts?.resourceType;
    const canonicalLabel = facts?.canonicalLabel;
    const recordEdges = facts?.recordEdges;
    const history = facts?.history;
    return {
      name: route.name,
      path,
      viewType: routeChatterViewType(
        route,
        routesByName,
        childrenByParentName,
        resourceFactsByModel,
      ),
      ...(resourceType !== undefined ? { resourceType } : {}),
      ...(modelLabel ? { modelLabel } : {}),
      ...(canonicalLabel ? { canonicalLabel } : {}),
      ...(recordEdges ? { recordEdges } : {}),
      ...(history !== undefined ? { history } : {}),
      // Computed sources explicitly have no canonical Django record. Their
      // detail URL still identifies a row, but cannot address record services.
      ...(recordParam && canonicalLabel !== null ? { recordParam } : {}),
    };
  });
}

function routeChatterViewType(
  route: BaseAddonRoute,
  routesByName: ReadonlyMap<string, BaseAddonRoute>,
  childrenByParentName: ReadonlyMap<string, readonly BaseAddonRoute[]>,
  resourceFactsByModel: Readonly<Record<string, ResourceFacts>>,
): string {
  const resource = inheritedRouteFact(route, routesByName, (item) => item.recordModel ?? item.resource);
  if (resource) {
    const facts = resourceFactsByModel[resource];
    if (!facts) {
      throw new Error(
        `Chatter route "${route.name}" references unknown model "${resource}".`,
      );
    }
    return facts.resourceType ?? resourceTypeFromModelLabel(resource);
  }
  if (!trailingRouteParamName(route.path)) {
    const recordChild = childrenByParentName
      .get(route.name)
      ?.find((child) => isRecordRoute(child, route, routesByName));
    if (recordChild) return routeNameViewType(recordChild.name);
  }
  return routeNameViewType(route.name);
}

function resourceFactsByModelLabel(
  resources: readonly DataResourceMetadata[],
): Record<string, ResourceFacts> {
  const byModel: Record<string, ResourceFacts> = {};
  for (const resource of resources) {
    const facts = {
      resourceType: resource.resourceType,
      canonicalLabel: resource.canonicalLabel,
      recordEdges: resource.recordEdges,
      history: resource.history,
    };
    byModel[resource.modelLabel] ??= facts;
  }
  return byModel;
}

function resourceTypeFromModelLabel(modelLabel: string): string {
  const parts = modelLabel.split(".");
  const modelName = parts.pop();
  const appLabel = parts.join(".");
  if (!appLabel || !modelName) return routeNameViewType(modelLabel);
  return `${appLabel}/${snakeCaseIdentifier(modelName)}`;
}

function routeNameViewType(routeName: string): string {
  return routeName.split(".").map(snakeCaseIdentifier).join("/");
}
