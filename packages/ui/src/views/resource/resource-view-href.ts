import { Filter, QueryParseError, ResourceQuery, useModelMetadata } from "@angee/metadata";

import { useResourceRoutes, useRouteHref } from "../../runtime/runtime";
import { createResourceViewState, resourceViewStateToSearch, type ResourceViewInitialState } from "./resource-view-model";

type ResourceViewHrefTarget = { route?: string } & (
  Pick<ResourceViewInitialState, "filter" | "preset"> | { queryFilter: unknown }
);

/**
 * Resolve a collection link using its native resource-view search state.
 * A queryFilter arriving from a tool or other data source must name a canonical
 * resource, a declared collection route for it, and a nonempty supported filter.
 * @kind null
 * @reason Codec and transport infrastructure: translates runtime data and addresses.
 */
export function useResourceViewHref(resource: string, target: ResourceViewHrefTarget): string | undefined {
  const routes = useResourceRoutes(resource);
  const routeHref = useRouteHref();
  const query = "queryFilter" in target;
  const metadata = useModelMetadata(query ? resource : "");
  const route = target.route ?? routes?.collection;
  if (!route) return undefined;
  let state: Pick<ResourceViewInitialState, "filter" | "preset">;
  if (query) {
    if (metadata?.resource.modelLabel !== resource) return undefined;
    if (!routes?.queryCollections?.includes(route)) return undefined;
    try {
      const filter = ResourceQuery.from(metadata.resource).filterFrom(target.queryFilter);
      if (!Filter.from(filter).isSubstantive()) return undefined;
      // The search control owns the top-level iContains term. A tool's
      // compares stay scoped to their fields through the native Boolean filter.
      state = { filter: { AND: [filter] } };
    } catch (error) {
      if (error instanceof QueryParseError) return undefined;
      throw error;
    }
  } else {
    state = target;
  }
  return routeHref.maybe(route, undefined, resourceViewStateToSearch(createResourceViewState(state)));
}
