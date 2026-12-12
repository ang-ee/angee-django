import {
  ResourceQuery,
  canonicalModelLabel,
  createAngeeAccessControlProvider,
  dataResourcesFromAngeeSchemaMetadata,
  defineAngeeSchemaMetadata,
  modelFieldForPath,
  mergeModelLabelInventory,
  refineResourceIdentifier,
  schemaFieldMetadataFromAngeeSchemaMetadata,
  type AngeeSchemaMetadata,
  type SchemaFieldMetadata,
} from "@angee/metadata";
import {
  type I18nResources,
  OperationDocumentsProvider,
  ServerConnection,
  createAngeeHasuraDataProviders,
  createAngeeHasuraLiveProvider,
  createTanStackRouterProvider,
  retryableQueryError,
  viewAsAuth,
  type AngeeHasuraSchemaConfig,
  type SchemaOperationDocuments,
  type ResourceMutationOperations,
} from "@angee/refine";
import {
  Refine,
  useInvalidateAuthStore,
  type I18nProvider,
  type AuthProvider as RefineAuthProvider,
  type DataProvider as RefineDataProvider,
  type DataProviders,
} from "@refinedev/core";
import {
  QueryClient,
  keepPreviousData,
  useQuery,
  type QueryClientConfig,
} from "@tanstack/react-query";
import {
  type AnyRouter,
  Outlet,
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  redirect,
  retainSearchParams,
  useRouterState,
} from "@tanstack/react-router";
import {
  StrictMode,
  useCallback,
  useEffect,
  useMemo,
  type ReactNode,
} from "react";
import {
  createRoot,
  type Root,
  type RootOptions,
} from "react-dom/client";
import { NuqsAdapter } from "nuqs/adapters/tanstack-router";
import {
  AppRuntimeProvider,
  applyDeveloperModeSearch,
  modelChain,
  useAppRuntime,
  useActiveRoute,
  DEFAULT_LOGIN_PATH,
  aliasRouteHref,
  createRouteHref,
  recordMatchValues,
  sessionPermitted,
  type AppRuntime,
  type ComposedContainers,
  type RuntimeBrand,
  type RuntimeResourceRoutes,
  type RuntimeVocabulary,
} from "@angee/ui/runtime";
import { isBuiltInResourceViewKind, validateResourceViewPreset } from "@angee/ui/views/resource-view-model";
import { validateResourceCard, validateSearchShortcut } from "@angee/ui/views/resource-view-types";
import { useRouteRecordId } from "@angee/ui/views/resource-routing";
import { composeAddons, type HostAppearanceRead, type ShellSettings } from "./define-addon";
import {
  ModalsHost,
  ToastProvider,
  useRefineNotificationProvider,
} from "@angee/ui/feedback/index";
import { InAppLinkProvider, hrefLocation, routerNavigator, routerPreloader } from "@angee/ui/lib";
import { landingTarget } from "@angee/ui/chrome/app-rail-model";
import { baseIcons, getIcon } from "@angee/ui/chrome/icon-registry";
import { ViewAsBanner } from "@angee/ui/chrome/ViewAs";
import { LoadingPanel } from "@angee/ui/fragments/index";
import {
  MenuTree,
  resolveMenuRouteTargets,
  type ChromeMenuItem,
} from "@angee/ui/chrome/menu-tree";
import { enUiBundle } from "@angee/ui/i18n";
import { defaultWidgets } from "@angee/ui/widgets/index";
import type { ThemeContribution } from "@angee/ui/theme";
import {
  APPEARANCE_CACHE_KEY,
  AppearanceProvider,
  appearanceCacheActorId,
  clearAppearanceCache,
  type HostAppearanceDefaults,
} from "@angee/ui/theme";
import { composeAppVocabulary } from "./providers/i18n";
import { feedbackTab, setFeedbackUser } from "./error-reporting";
import {
  type BaseAddon,
  type BaseAddonRoute,
  type BaseLayoutProvider,
  type RefineLayoutConfig,
} from "./define-base-addon";
import {
  AuthStateProvider,
  UserPreferencesProvider,
  createAngeeAuthProvider,
  identityQueryOptions,
  useLogoutAction,
  useRuntimeAuthState,
  useUserPreferences,
  type AuthState,
  type UserPreferences,
} from "./providers/auth";
import { createViewAsProvider, useViewAsState, useViewablePeople, type ViewAsProvider } from "./providers/view-as";
import { ConnectionBoundary, createServerProbe, useConnectionNotifications } from "./providers/connection";
import {
  parseFlatSearch,
  stringifyFlatSearch,
} from "./search-codec";
import {
  refineResourcesForSchemas,
  refineRouteResourceProjection,
  AppRouteProjection,
  menuRouteResourceIdentifier,
  resourceMutationsForSchema,
} from "./resource-projection";
import { presenceRefs, presenceRequirements } from "./presence";
import { chatterRouteIndex } from "./chatter-routes";
import { explainComposition, type CompositionExplanation } from "./explain";
import { developmentMode } from "@angee/ui/lib/development-mode";
import { inheritedRouteFact, resolveRoutePaths } from "./route-paths";
import { mountRoutes } from "./mounts";
import { validateLoginHero } from "./auth/LoginPage";
import {
  compareCodePoint,
  authRouteError,
  createAddonRouteNodes,
  createLayoutRoutes,
  layoutNamesForRoutes,
  layoutAuthGuard,
  loadRouteIdentity,
} from "./route-tree";
import { appSelection, assertShellSettings, selectApp, type SelectableRoot } from "./boot-app";

export {
  dashboardPageRoute,
  defineBaseAddon,
  resourcePageRoutes,
  type BaseAddon,
  type BaseAddonRoute,
  type DashboardPageRouteOptions,
  type BaseLayoutProvider,
  type ResourcePageRoutesOptions,
  type RefineLayoutChromeProps,
  type RefineLayoutConfig,
} from "./define-base-addon";
export {
  parseFlatSearch,
  stringifyFlatSearch,
} from "./search-codec";
export { PassthroughChrome } from "./route-tree";

export interface CreateAppInput {
  addons: readonly BaseAddon[];
  layouts: Record<string, RefineLayoutConfig>;
  /** One client config per named schema (url, ws endpoint, cache). */
  schemas: Record<string, AngeeAppSchemaConfig>;
  /** Schema bound to the app subtree's reads. Defaults to `public`. */
  defaultSchema?: string;
  /** Schema carrying the change subscriptions. Defaults to `console`. */
  subscriptionSchema?: string;
  /**
   * Where the app is served, which selects the app it shows (see `selectApp`):
   * `?app=` in `search`, else the `hostname`'s `ANGEE_UI.shell.hosts` entry.
   * Defaults to `window.location`.
   */
  location?: { search?: string; hostname?: string };
  /** Native router history; workshops and embedded hosts can isolate navigation. */
  history?: AnyRouter["history"];
  /**
   * The build's appearance: its theme, color scheme and options. It takes no `pending`:
   * the session frame alone sets that, from an installed `hostAppearance` source. How it
   * ranks is docs/frontend/appearance.md, "Host and user precedence".
   */
  appearance?: Omit<HostAppearanceDefaults, "pending">;
}

export type AngeeAppSchemaConfig =
  Omit<AngeeHasuraSchemaConfig, "metadata" | "mutations"> & {
    /** Generated schema metadata fetched from its emitted JSON asset. */
    metadata?: unknown;
    /** Generated operation documents imported from emitted project codegen. */
    operationDocuments?: SchemaOperationDocuments;
  };

type NormalizedAngeeAppSchemaConfig =
  Omit<AngeeAppSchemaConfig, "metadata"> & {
    metadata?: AngeeSchemaMetadata;
    mutations: Readonly<Record<string, ResourceMutationOperations>>;
    fieldMetadata: SchemaFieldMetadata;
  };

export interface AngeeApp {
  router: AnyRouter;
  /** Render the app; `options` carries React root error handlers such as error reporting's. */
  mount(target: string | Element, options?: RootOptions): Root;
  /** The selected app and where its facts came from, which layer set each menu node, and why pages are hidden or unavailable. */
  explain: CompositionExplanation;
}

/**
 * Whether the app retries a failed read: TanStack's three retries, for a failure a retry can
 * fix (`retryableQueryError`): a public GraphQL answer (a refusal, a permission, a conflict) is
 * not retried, since a retry repeats it. A surface that builds its own query client, as the
 * workshop's fixture does, passes this so its reads fail as the app's do.
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export function retryAppQuery(failureCount: number, error: unknown): boolean {
  return failureCount < 3 && retryableQueryError(error);
}

/**
 * The app-owned react-query client config. createApp builds ONE `QueryClient`
 * from this and shares it with both `<Refine reactQuery.clientConfig>` and the
 * route gate's `beforeLoad`, so the auth gate and the in-app identity read hit
 * the same cache (one `current_user` fetch). Refine layers its own defaults onto
 * a config *object* but uses a supplied `QueryClient` *instance* as-is, so the
 * two refine defaults are restated here: `refetchOnWindowFocus: false` and
 * `placeholderData: keepPreviousData` (keeps list pagination smooth). A short
 * `staleTime` retires the every-mount refetch churn (react-query refetches on
 * mount over `staleTime: 0`) while freshness keeps riding refine's mutation
 * invalidation and the live provider's `changes()` subscriptions; `gcTime` holds
 * unmounted query data for fast back-navigation. A flat app-wide default is the
 * right shape here — the per-resource "is this model live" fact is owned by the
 * `@angee/metadata` metadata, and any query needing different staleness (e.g.
 * the identity query's `staleTime: Infinity`) overrides it through its own
 * per-hook `queryOptions`.
 */
const APP_QUERY_CLIENT_CONFIG: QueryClientConfig = {
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: false,
      retry: retryAppQuery,
      placeholderData: keepPreviousData,
      staleTime: 30_000,
      gcTime: 600_000,
    },
  },
};

/**
 * `createApp` — the single composition root. It merges the addon manifests into
 * one runtime (routes · route-resolved menus · widgets ·
 * i18n · containers), owns the provider stack (GraphQL clients · runtime · live
 * invalidation · auth), builds the router, and mounts one persistent layout
 * route per refine layout. The host writes one
 * `createApp({...}).mount(...)`.
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export function createApp(input: CreateAppInput): AngeeApp {
  const queryClient = new QueryClient(APP_QUERY_CLIENT_CONFIG);
  const connection = new ServerConnection();
  const viewAs: ViewAsProvider = createViewAsProvider({
    changed: async (userId) => {
      // Stop live delivery before resetting/refetching any actor-bound data.
      refineLiveProvider?.setEnabled(false);
      resetSessionQueries(queryClient);
      if (userId === null && connection.getSnapshot() !== "unavailable") refineLiveProvider?.setEnabled(true);
      const identity = await queryClient.query(identityQueryOptions(refineAuthProvider));
      if (userId !== null && (identity?.id !== userId || !identity.realUser)) {
        throw new Error("Preview identity was not returned.");
      }
    },
  });
  const schemas = normalizeSchemaConfigs(Object.fromEntries(
    Object.entries(input.schemas).map(([name, schema]) => [name, {
      ...schema,
      connection,
      fetch: viewAsAuth(viewAs.getUserId)(schema.fetch ?? globalThis.fetch),
    }]),
  ));
  const modelLabelInventory = mergeModelLabelInventory(
    Object.values(schemas).map((schema) => schema.fieldMetadata),
  );
  // While error reporting runs (`bootApp` starts it before creating the app), the
  // console's right edge offers its feedback form, after the agents' tab.
  const feedback = feedbackTab();
  const composed = composeAddons(
    [
      { id: "base", icons: baseIcons, layoutProviders: layoutNamesForRoutes(input.layouts)
        .filter((layout) => layout !== "console")
        .map((layout) => ({ id: "view-as", layout, component: ViewAsLayoutNotice })),
        ...(feedback ? { containers: { "shell#drawers-right": { "base.feedback": { sequence: 20, content: feedback } } } } : {}),
      },
      ...input.addons,
    ],
    {
      canonicalModelLabel: (spelling) =>
        canonicalModelLabel(modelLabelInventory, spelling),
    },
  );
  // Mounts add their alias routes before any projection reads the routes.
  const mounted = mountRoutes(resolveRoutePaths(composed.routes as readonly BaseAddonRoute[]), composed.menuComposition.mounts);
  const routes = mounted.routes;
  for (const route of routes) {
    if (!route.recordMatch) continue;
    const model = route.recordModel ?? route.resource;
    const { field } = route.recordMatch;
    const values = recordMatchValues(route.recordMatch);
    if (!model || !field || values.length === 0 || values.some((value) => !value) || !modelLabelInventory.some((resource) =>
      resource.modelLabel === model && Object.values(resource.query.fields).some((entry) => entry.row?.paths.includes(field)))) {
      throw new Error(`Route "${route.name}" has an unreadable record match "${field}" on "${model ?? "unknown"}".`);
    }
  }
  const routesByName = new Map(routes.map((route) => [route.name, route]));
  const routeDescriptors = routes.map(({ name, path }) => ({ name, path }));
  const routeHref = createRouteHref(routeDescriptors);
  // The `auth.login` route's declaration is the one spelling of the sign-in URL;
  // an app composing no sign-in route keeps the runtime default.
  const loginPath = routesByName.has("auth.login") ? routeHref("auth.login") : DEFAULT_LOGIN_PATH;
  const menus = resolveMenuRouteTargets(
    composed.menus as readonly ChromeMenuItem[],
    routeHref,
  );
  const menuTree = MenuTree.from(menus);
  const shell: ShellSettings = composed.shell ?? {};
  assertShellSettings(shell);
  const served = input.location ?? (typeof window === "undefined" ? undefined : window.location);
  const selection = selectApp({ search: served?.search, hostname: served?.hostname, shell, roots: menuTree.roots });
  const projection = new AppRouteProjection(routes, menuTree, selection.rail ? {
    rail: selection.rail,
    ...(selection.home !== undefined ? { home: selection.home } : {}),
  } : undefined, {
    navigation: MenuTree.from(resolveMenuRouteTargets(composed.menuComposition.navigation, routeHref)),
    removed: composed.menuComposition.removed,
    owners: composed.routeOwners,
    ancestors: composed.ancestors,
    canonicalModels: Object.fromEntries(modelLabelInventory.flatMap((resource) =>
      resource.canonicalLabel && resource.canonicalLabel !== resource.modelLabel
        ? [[resource.modelLabel, resource.canonicalLabel] as const]
        : [])),
  });
  const unavailable = projection.unavailable;
  const themeDefinitions = new Map(composed.themes.map((theme) => {
    const definition = "definition" in theme ? theme.definition : theme;
    return [definition.id, definition] as const;
  }));
  validateSelections(shell, menuTree.roots, {
    routes: routesByName,
    rootFor: (route) => projection.rootFor(route),
    unavailable,
    icons: composed.icons,
    themes: themeDefinitions,
  });
  // The selected app's theme is the default until the person picks their own; the build's
  // theme options belong to the build's theme. Only the selection can lock it.
  const appearance = selection.theme === undefined || selection.theme === input.appearance?.themeId
    ? input.appearance
    : { ...input.appearance, themeId: selection.theme, options: undefined };
  const themeLocked = selection.themeLocked === true;
  // The host theme the host appearance source is asked about, none when its options decline the source
  // (docs/frontend/appearance.md, "Host and user precedence").
  const hostTheme = appearance?.themeId ? themeDefinitions.get(appearance.themeId) ?? null : null;
  const sourceTheme = hostTheme?.options?.acceptsHostAppearanceSource === false ? null : hostTheme;
  // Asked about no theme, the source gets no build options, and the session frame wears none of its answer.
  const sourceBuild = sourceTheme ? appearance?.options : undefined;
  // Fixed per app, so the session frame calls the same hooks on every render.
  const useHostAppearance = composed.hostAppearance?.useOptions ?? useBuildAppearance;
  // Optional links (`maybe`, record destinations) skip unavailable pages; authored links still build.
  const runtimeRouteHref = unavailable.size
    ? createRouteHref(routeDescriptors, { unavailable: new Set(unavailable.keys()) })
    : routeHref;
  const navigationTree = projection.navigationTree;
  validateContainerConditions(composed.containers, {
    routes: routesByName,
    // The ids a page's app trail can hold: roots and included apps, flattened ones too.
    apps: menuTree.appIds(),
  });
  // Presence: what the menus and container children `requires`; the identity read asks which the session holds.
  const requirements = presenceRequirements(menuTree, composed.containers);
  // A model label's metadata in every schema that projects it.
  const modelsFor = (label: string) => Object.values(schemas).flatMap((schema) => {
    const model = schema.fieldMetadata.labels[label];
    return model ? [{ model, fieldMetadata: schema.fieldMetadata }] : [];
  });
  for (const [address, children] of Object.entries(composed.containers.children)) {
    if (!address.endsWith("#search")) continue;
    const modelLabel = address.slice(0, -"#search".length);
    for (const child of children) {
      validateSearchShortcut(child.content, child.id);
      if (modelLabel === "resource") continue;
      let failure: unknown;
      const valid = modelsFor(modelLabel).some(({ model }) => {
        try { validateSearchShortcut(child.content, child.id, ResourceQuery.from(model)); return true; }
        catch (error) { failure = error; return false; }
      });
      if (!valid) throw failure ?? new Error(`Unknown resource "${modelLabel}" in search shortcut "${child.id}".`);
    }
  }
  // A model's cards (`<app.Model>#card`; the composer allows one per model besides
  // its impl children and variants): content the card owner accepts, and field
  // paths the model's metadata resolves.
  for (const [address, children] of Object.entries(composed.containers.children)) {
    if (!address.endsWith("#card")) continue;
    const modelLabel = address.slice(0, -"#card".length);
    for (const card of children) {
      if (modelLabel === "resource") {
        throw new Error(`Card "${card.id}" is declared on "resource#card"; a card belongs to one model ("<app.Model>#card").`);
      }
      validateResourceCard(card.content, card.id);
      const models = modelsFor(modelLabel);
      if (models.length === 0) throw new Error(`Card "${card.id}" is declared for unknown model "${modelLabel}".`);
      const unknown = (card.requiredFields ?? []).filter((path) => !models.some(({ model, fieldMetadata }) =>
        modelFieldForPath(path, model, fieldMetadata) || model.resource.query.fields[path]));
      if (unknown.length > 0) {
        throw new Error(`Card "${card.id}" of "${modelLabel}" reads unknown fields ${unknown.map((field) => `"${field}"`).join(", ")}.`);
      }
    }
  }
  // The login page's one hero (`auth.login#hero`): content `LoginPage` renders.
  for (const hero of composed.containers.children["auth.login#hero"] ?? []) validateLoginHero(hero.content, hero.id);
  for (const preset of Object.values(composed.resourceViews)) {
    const models = modelsFor(preset.resource).map(({ model }) => model);
    let failure: unknown;
    const valid = models.some((model) => {
      try { validateResourceViewPreset(preset, model); return true; }
      catch (error) { failure = error; return false; }
    });
    if (!valid) throw failure ?? new Error(`Unknown resource "${preset.resource}" in view "${preset.id}".`);
    // A preset may open on a contributed kind only where `resource#views` offers it for that resource.
    if (preset.view && !isBuiltInResourceViewKind(preset.view)) {
      const chain = modelChain(models[0]?.resource.canonicalLabel, preset.resource);
      const offered = ["resource#views", ...chain.map((model) => `${model}#views`)]
        .some((address) => composed.containers.children[address]?.some((child) => child.id === preset.view));
      if (!offered) throw new Error(`Resource view "${preset.id}" opens on view kind "${preset.view}", which no addon contributes to "${preset.resource}#views".`);
    }
  }
  for (const route of routes) {
    if (route.defaultFilter === undefined) continue;
    const resource = inheritedRouteFact(route, routesByName, (item) => item.recordModel ?? item.resource);
    const models = resource ? modelsFor(resource).map(({ model }) => model) : [];
    let failure: unknown;
    const valid = models.some((model) => {
      try { ResourceQuery.from(model).filterFrom(route.defaultFilter); return true; }
      catch (error) { failure = error; return false; }
    });
    if (!valid) throw failure ?? new Error(`Route "${route.name}" declares a default filter without a resource model.`);
  }
  const validateDefaultView = (id: string, route: BaseAddonRoute | undefined, menuId?: string) => {
    const preset = composed.resourceViews[id];
    const model = route ? inheritedRouteFact(route, routesByName, (item) => item.recordModel ?? item.resource) : undefined;
    if (!preset || preset.resource !== model) {
      throw new Error(menuId
        ? `Menu item "${menuId}" selects resource view "${id}" that route "${route?.name}" does not admit.`
        : `Unknown or incompatible default resource view "${id}" on route "${route?.name}".`);
    }
  };
  for (const route of routes) {
    if (route.defaultResourceView) validateDefaultView(route.defaultResourceView, route);
  }
  const menuPresetIdsByRoute = new Map<string, string[]>();
  for (const item of [...menuTree.byId.values()].sort((a, b) => a.id.localeCompare(b.id))) {
    if (!item.defaultResourceView) continue;
    const route = item.route ? routesByName.get(item.route) : undefined;
    if (!route) {
      throw new Error(`Menu item "${item.id}" selects resource view "${item.defaultResourceView}" without a target route.`);
    }
    validateDefaultView(item.defaultResourceView, route, item.id);
    const admitted = menuPresetIdsByRoute.get(route.name) ?? [];
    admitted.push(item.defaultResourceView);
    menuPresetIdsByRoute.set(route.name, admitted);
  }
  const routesByResource = projection.resourceRoutes(projection.homeApp);

  const defaultSchema = input.defaultSchema ?? "public";
  const subscriptionSchema = input.subscriptionSchema ?? "console";
  const vocabularyForRoute = composeAppVocabulary(
    mergeI18n(enUiBundle, composed.i18n), composed.vocabulary,
    modelLabelInventory, menuTree, routes,
  );
  const defaultVocabulary = vocabularyForRoute(projection.homeApp === undefined ? [] : [projection.homeApp]);
  const i18n = defaultVocabulary.i18n;

  // The static composition; the session fields (auth, logoutAction,
  // userPreferences) are layered in by RuntimeSessionProvider inside the frame.
  const runtime: Omit<AppRuntime, "auth" | "logoutAction" | "userPreferences"> = {
    rail: selection.rail,
    brand: selection.brand,
    ...(selection.brandFallback ? { brandFallback: true as const } : {}),
    ...(selection.railExpanded !== undefined ? { railExpanded: selection.railExpanded } : {}),
    ...(shell.remoteImages !== undefined ? { remoteImages: shell.remoteImages } : {}),
    widgets: { ...defaultWidgets, ...composed.widgets },
    statusTones: composed.statusTones,
    i18n: i18n.instance,
    vocabulary: defaultVocabulary.vocabulary,
    resourceViews: composed.resourceViews,
    icons: composed.icons,
    forms: composed.forms,
    chatterRoutes: chatterRouteIndex(routes, modelLabelInventory),
    recordSearchKeys: composed.recordSearchKeys,
    // Built-in renderers are universal (PreviewPane always includes them); the
    // runtime carries only addon-contributed providers.
    previews: composed.previews,
    dashboards: composed.dashboards,
    routesByResource,
    routeHref: runtimeRouteHref,
    loginPath,
    themes: composed.themes as readonly ThemeContribution[],
    containers: composed.containers,
  };
  const routeTrail = (route: BaseAddonRoute | undefined): string[] => {
    const names: string[] = [];
    for (let current = route; current && !names.includes(current.name); current = current.parent ? routesByName.get(current.parent) : undefined) {
      names.push(current.name);
    }
    return names;
  };
  const operationDocuments = operationDocumentsForSchemas(schemas);
  function resourceRegistryFor(
    selected: Readonly<Record<string, RuntimeResourceRoutes>>,
    vocabulary: RuntimeVocabulary,
    navigation: MenuTree = navigationTree,
  ) {
    const paths = Object.fromEntries(Object.entries(selected).flatMap(([resource, { collection }]) =>
      collection ? [[resource, routeHref(collection)] as const] : [],
    ));
    const projected = refineRouteResourceProjection(routes, menuTree, navigation, selected);
    return [...projected.resources, ...refineResourcesForSchemas(schemas, paths, projected.metadataByResource)]
      .map((resource) => {
        const model = resource.meta?.modelLabel;
        const words = typeof model === "string" ? vocabulary.resources[model] : undefined;
        const menuId = resource.meta?.menuId;
        const label = typeof menuId === "string" ? vocabulary.menus[menuId] : words?.pluralLabel ?? words?.label;
        return label === undefined ? resource : { ...resource, meta: { ...resource.meta, label } };
      });
  }
  const refineResourceRegistry = resourceRegistryFor(routesByResource, runtime.vocabulary);
  const refineDataProviders = mergeAddonDataProviders(
    createAngeeHasuraDataProviders(schemas, defaultSchema),
    composed.dataProviders as Readonly<
      Record<string, Required<RefineDataProvider>>
    >,
  );
  // The one QueryClient instance createApp owns (per `@angee/app` `index.ts`):
  // shared by `<Refine>` and the route gate so identity is fetched once.
  const refineLiveProvider = createLiveProviderForSchema(
    schemas,
    subscriptionSchema,
    queryClient,
  );
  const authSchema = authSchemaNameForSchemas(schemas, defaultSchema);
  // Console IAM answers the identity with its real user, and the people one may preview.
  const viewAsSchema = schemas.console ? "console" : undefined;
  const probeServer = createServerProbe(input.schemas[authSchema]!);
  const onConnectionLost = () => { refineLiveProvider?.setEnabled(false); };
  const onConnectionRestored = () => {
    if (viewAs.getUserId() === null) refineLiveProvider?.setEnabled(true);
    // The boundary refreshed the failed reads; reload route gates too.
    void router.invalidate();
  };
  const refineAuthProvider: RefineAuthProvider = createAuthProviderForSchema(
    schemas,
    authSchema,
    viewAsSchema,
    loginPath,
    queryClient,
    () => {
      viewAs.reset();
      if (connection.getSnapshot() !== "unavailable") refineLiveProvider?.setEnabled(true);
    },
    presenceRefs(requirements),
  );
  const refineAccessControlProvider = createAngeeAccessControlProvider(
    refineResourceRegistry,
  );
  // Where a person without preferences lands, and where a selected app always lands: its home,
  // else its rail's first app. An unavailable page sends people here too. A host with routes but
  // no rail (a minimal test host) still lands on its first page.
  const home = landingTarget(navigationTree, {}, selection.home !== undefined ? routeHref(selection.home) : undefined)
    ?? routes.find((route) => route.layout !== "public" && !unavailable.has(route.name))?.path
    ?? "/";
  const homePath = new URL(home, "https://angee.invalid").pathname;
  const homeRoute = selection.home !== undefined
    ? routesByName.get(selection.home) : routes.find((route) => route.path === homePath);

  function RootOutlet(): ReactNode {
    const pathname = useRouterState({ select: (state) => state.location.pathname });
    const searchStr = useRouterState({ select: (state) => state.location.searchStr });
    const activeRoute = useActiveRoute(routes);
    const activeRecordId = useRouteRecordId();
    // The rail, menus and palette show what the session's identity holds; Refine fetches it into the shared entry.
    const identity = useQuery({ ...identityQueryOptions(refineAuthProvider), enabled: false }, queryClient);
    const navigation = projection.navigationFor(sessionPermitted(identity.data));
    const match = projection.activeMenu(pathname, activeRoute?.name, searchStr, navigation);
    const activeMenuId = match?.item.id ?? null;
    const app = projection.activeApp(pathname, activeRoute?.name, searchStr);
    const trail = projection.appTrail(pathname, activeRoute?.name, searchStr);
    // Words compose along the whole app trail, outermost first, as `when: { app }` matches it.
    const words = vocabularyForRoute(trail, activeRoute?.name);
    const publicRoute = activeRoute?.layout === "public"
      || pathname.replace(/\/$/, "") === loginPath.replace(/\/$/, "");
    // Public routes and sign-in sit outside every app, so app-scoped narrowing never reaches them.
    const appTrail = publicRoute ? "" : trail.join("\0");
    const scopedRuntime = useMemo(() => {
      const selected = projection.resourceRoutes(app, activeRoute?.name, activeRecordId);
      const menuResourceViewIds = new Set<string>();
      let route = activeRoute;
      while (route) {
        for (const id of menuPresetIdsByRoute.get(route.name) ?? []) menuResourceViewIds.add(id);
        route = route.parent ? routesByName.get(route.parent) : undefined;
      }
      const routeNames = routeTrail(activeRoute);
      const mountedAliases = projection.mountedRouteAliases(app, activeRoute?.name, mounted.families);
      return {
        ...runtime,
        i18n: words.i18n.instance,
        vocabulary: words.vocabulary,
        defaultResourceView: projection.defaultResourceView(activeRoute?.name),
        defaultResourceFilter: projection.defaultResourceFilter(activeRoute?.name),
        menuResourceViewIds: [...menuResourceViewIds].sort(),
        routesByResource: selected,
        routeHref: mountedAliases.size > 0 ? aliasRouteHref(runtimeRouteHref, mountedAliases) : runtimeRouteHref,
        composition: explain,
        containerScope: {
          apps: appTrail ? appTrail.split("\0") : [],
          routes: routeNames,
        },
        activeRouteName: activeRoute?.name ?? null,
        activeMenuId,
        activeApp: app ?? null,
      };
    }, [app, appTrail, activeRoute, activeRecordId, activeMenuId, words]);
    return (
      <NuqsAdapter>
        <OperationDocumentsProvider documents={operationDocuments}>
          <AppRuntimeProvider runtime={scopedRuntime}>
            <InAppLinkProvider navigate={navigateInApp} preload={preloadInApp}>
              <ModalsHost>
                <ToastProvider>
                  <RefineRoot i18nProvider={words.i18n.provider} navigation={navigation} />
                </ToastProvider>
              </ModalsHost>
            </InAppLinkProvider>
          </AppRuntimeProvider>
        </OperationDocumentsProvider>
      </NuqsAdapter>
    );
  }

  function RefineRoot({ i18nProvider, navigation }: { i18nProvider: I18nProvider; navigation: MenuTree }): ReactNode {
    const { vocabulary, routesByResource: selected, activeMenuId } = useAppRuntime();
    // Refine's resources feed the rail, menus and palette.
    const labeledResources = useMemo(() => resourceRegistryFor(selected, vocabulary, navigation), [navigation, selected, vocabulary]);
    const refineNotificationProvider = useConnectionNotifications(connection, queryClient, useRefineNotificationProvider());
    const routerProvider = useMemo(() => createTanStackRouterProvider(activeMenuId ? menuRouteResourceIdentifier(activeMenuId) : undefined), [activeMenuId]);
    return (
      <Refine
        authProvider={refineAuthProvider}
        accessControlProvider={refineAccessControlProvider}
        dataProvider={refineDataProviders}
        i18nProvider={i18nProvider}
        liveProvider={refineLiveProvider}
        notificationProvider={refineNotificationProvider}
        resources={labeledResources}
        routerProvider={routerProvider}
        options={{
          liveMode: refineLiveProvider ? "auto" : "off",
          syncWithLocation: false,
          reactQuery: { clientConfig: queryClient },
          // Refine otherwise beacons every page load to telemetry.refine.dev.
          disableTelemetry: true,
        }}
      >
        <HostAppearanceFrame>
          <Outlet />
        </HostAppearanceFrame>
      </Refine>
    );
  }

  /** The session frame: the only writer of the host appearance source's answer into the provider's host. */
  function HostAppearanceFrame({ children }: { children: ReactNode }): ReactNode {
    const answer = useHostAppearance(sourceTheme, sourceBuild);
    // No theme asked about, or one that takes no options: no answer can change what it wears, so the
    // build's appearance stands whole and nothing is held, whatever the source answers.
    const read = sourceTheme?.options ? answer : BUILD_APPEARANCE;
    const host = useMemo(() => read.options || read.pending
      ? { ...appearance, ...(read.options ? { options: read.options } : {}), ...(read.pending ? { pending: true } : {}) }
      : appearance, [read.options, read.pending]);
    return (
      <AppFrame
        viewAs={viewAs}
        viewAsSchema={viewAsSchema}
        authSchema={authSchema}
        loginPath={loginPath}
        appearance={host}
        themeLocked={themeLocked}
      >
        {children}
      </AppFrame>
    );
  }

  const rootRoute = createRootRoute({
    component: RootOutlet,
    // `?app=` selects at boot; every link and redirect keeps it, so a reload or a shared link selects the same app.
    validateSearch: (search: Record<string, unknown>): Record<string, unknown> & { app?: string } => search,
    search: { middlewares: [retainSearchParams(["app"])] },
  });

  // A signed-out visit to "/" signs in first only when the page it lands on requires it.
  const homeRequiresSignIn = Object.keys(layoutAuthGuard(homeRoute?.layout ?? "console", input.layouts, refineAuthProvider, queryClient, loginPath)).length > 0;
  const indexRoute = createRoute({
    getParentRoute: () => rootRoute,
    path: "/",
    beforeLoad: async ({ preload }) => {
      const identity = await loadRouteIdentity(refineAuthProvider, queryClient);
      // Signed out: sign in and come back here, so the landing rule runs with this person's preferences.
      // A preload only resolves the landing target; it never sends anyone to sign in.
      if (identity === null && homeRequiresSignIn && !preload) throw redirect({ to: loginPath, search: { next: "/" } });
      // Location options rather than `href`: older routers preload a redirect's
      // target only from them, and would preload `/` again (see `hrefLocation`).
      throw redirect({
        ...hrefLocation(router, homeTarget(home, selection.rail !== null, navigationTree, identity?.preferences ?? {})),
        replace: true,
      });
    },
    errorComponent: authRouteError(queryClient, refineAuthProvider),
  });

  const layoutRoutes = createLayoutRoutes({
    rootRoute,
    layoutNames: layoutNamesForRoutes(input.layouts),
    layouts: input.layouts,
    schemas,
    defaultSchema,
    authProvider: refineAuthProvider,
    queryClient,
    loginPath,
    layoutProviders: composed.layoutProviders as readonly BaseLayoutProvider[],
  });
  createAddonRouteNodes({
    routes,
    routesByName,
    layoutRoutes,
    ...(unavailable.size ? { unavailable: { routes: unavailable, home } } : {}),
  });

  const router = createRouter({
    Wrap: ({ children }) => (
      <AppRuntimeProvider runtime={runtime}>
        <ConnectionBoundary connection={connection} queryClient={queryClient} probe={probeServer}
          onLost={onConnectionLost} onRestored={onConnectionRestored}>
          {children}
        </ConnectionBoundary>
      </AppRuntimeProvider>
    ),
    routeTree: rootRoute.addChildren([
      indexRoute,
      ...[...layoutRoutes.entries()]
        .sort(([left], [right]) => compareCodePoint(left, right))
        .map(([, route]) => route),
    ]),
    history: input.history ?? (typeof window === "undefined" ? createMemoryHistory() : undefined),
    parseSearch: parseFlatSearch,
    stringifySearch: stringifyFlatSearch,
    // Hovering, focusing or touching an in-app link starts loading its route
    // (beforeLoad gates and code-split components; no route declares a loader).
    defaultPreload: "intent",
    // The router owns the route-loading fallback once: every code-split match
    // (and any future loader-bearing route, after `defaultPendingMs`) renders
    // this inside its parent layout's <Outlet/>, so the chrome stays mounted.
    defaultPendingComponent: () => <LoadingPanel shape="page" />,
  });
  // `?debug=1|0` sets developer mode for the session on every load, `/` included.
  // A router event, not a root `beforeLoad`: preloads run the active root's
  // beforeLoad with the current search and must not write session state.
  router.subscribe("onBeforeLoad", ({ toLocation }) => {
    applyDeveloperModeSearch((toLocation.search as Record<string, unknown>).debug);
  });
  // Bound after the router exists; RootOutlet only reads them at render time.
  const navigateInApp = routerNavigator(router);
  const preloadInApp = routerPreloader(router);
  const explain = explainComposition(selection, composed.menuComposition, unavailable, home, composed.containers, requirements);
  if (developmentMode()) {
    for (const diagnostic of selection.diagnostics) console.warn(`[angee] ${diagnostic}`);

  }
  return {
    router,
    explain,
    mount(target: string | Element, options?: RootOptions): Root {
      const element =
        typeof target === "string" ? document.querySelector(target) : target;
      if (!element) {
        throw new Error(`createApp().mount: no element matched ${String(target)}`);
      }
      const root = createRoot(element, options);
      root.render(
        <StrictMode>
          <RouterProvider router={router} />
        </StrictMode>,
      );
      return root;
    },
  };
}

function normalizeSchemaConfigs(
  schemas: Readonly<Record<string, AngeeAppSchemaConfig>>,
): Record<string, NormalizedAngeeAppSchemaConfig> {
  return Object.fromEntries(
    Object.entries(schemas).map(([name, schema]) => [
      name,
      normalizeSchemaConfig(schema),
    ]),
  );
}

function normalizeSchemaConfig(
  schema: AngeeAppSchemaConfig,
): NormalizedAngeeAppSchemaConfig {
  const { metadata, ...config } = schema;
  const normalizedMetadata =
    metadata == null ? undefined : defineAngeeSchemaMetadata(metadata);
  return {
    ...config,
    mutations: resourceMutationsForSchema(normalizedMetadata),
    fieldMetadata: schemaFieldMetadataFromAngeeSchemaMetadata(normalizedMetadata),
    ...(normalizedMetadata == null ? {} : { metadata: normalizedMetadata }),
  };
}

function operationDocumentsForSchemas(
  schemas: Readonly<Record<string, NormalizedAngeeAppSchemaConfig>>,
): Readonly<Record<string, SchemaOperationDocuments | undefined>> {
  return Object.fromEntries(
    Object.entries(schemas).map(([name, schema]) => [
      name,
      schema.operationDocuments,
    ]),
  );
}

/**
 * Register addon-contributed data providers next to the schema-named ones. A
 * schema name (and the reserved `default` key) is owned by `createApp`'s schema
 * config, so an addon claiming one would silently shadow it — that is a
 * build-time error, matching the registry collision discipline elsewhere.
 */
function mergeAddonDataProviders(
  schemaProviders: DataProviders,
  addonProviders: Readonly<Record<string, Required<RefineDataProvider>>>,
): DataProviders {
  const merged: DataProviders = { ...schemaProviders };
  for (const [name, provider] of Object.entries(addonProviders)) {
    if (Object.prototype.hasOwnProperty.call(schemaProviders, name)) {
      throw new Error(
        `Addon data provider "${name}" collides with a schema-named provider; ` +
          "rename the provider so it does not shadow a configured schema.",
      );
    }
    merged[name] = provider;
  }
  return merged;
}

function createLiveProviderForSchema(
  schemas: Readonly<Record<string, NormalizedAngeeAppSchemaConfig>>,
  subscriptionSchema: string,
  queryClient: QueryClient,
) {
  const schema = schemas[subscriptionSchema];
  if (!schema?.live) return undefined;
  const liveOptions = schema.live === true
    ? {
        url: schema.url,
      }
    : schema.live;
  return createAngeeHasuraLiveProvider({
    ...liveOptions,
    queryClient,
    resources: dataResourcesFromAngeeSchemaMetadata(schema.metadata).map((resource) => ({
      ...resource,
      identifier: refineResourceIdentifier(resource),
    })),
  });
}

function authSchemaNameForSchemas(
  schemas: Readonly<Record<string, NormalizedAngeeAppSchemaConfig>>,
  defaultSchema: string,
): string {
  if (schemas.public) return "public";
  if (schemas[defaultSchema]) return defaultSchema;
  const first = Object.keys(schemas).sort(compareCodePoint)[0];
  if (!first) throw new Error("createApp requires at least one schema.");
  return first;
}

function createAuthProviderForSchema(
  schemas: Readonly<Record<string, NormalizedAngeeAppSchemaConfig>>,
  authSchema: string,
  viewAsSchema: string | undefined,
  loginPath: string,
  queryClient: QueryClient,
  onAuthChange: () => void,
  requires: readonly string[],
): RefineAuthProvider {
  const schema = schemas[authSchema];
  if (!schema) {
    throw new Error(`No GraphQL schema config for auth schema "${authSchema}".`);
  }
  return createAngeeAuthProvider({
    ...schema,
    loginPath,
    queryClient,
    requires,
    identityClient: viewAsSchema === undefined ? undefined : schemas[viewAsSchema],
    // Reset observed queries so identity and mounted views see the transition;
    // clearing their entries would strand observers with the previous data.
    onAuthChange: () => {
      onAuthChange();
      resetSessionQueries(queryClient);
    },
  });
}

/** Preserve native observers while discarding data from the previous actor. */
function resetSessionQueries(queryClient: QueryClient): void {
  queryClient.removeQueries({ predicate: (query) => query.getObserversCount() === 0 });
  queryClient.getMutationCache().clear();
  void queryClient.resetQueries();
}

/**
 * The provider frame inside the client pool: resolve the current actor, open the
 * change subscriptions on the subscription schema's client, and expose the
 * runtime and auth state to every route.
 */
function AppFrame({
  viewAs,
  viewAsSchema,
  authSchema,
  loginPath,
  appearance,
  themeLocked,
  children,
}: {
  viewAs: ViewAsProvider;
  /** The schema that answers view-as, absent when the app has no console schema. */
  viewAsSchema: string | undefined;
  authSchema: string;
  loginPath: string;
  appearance?: HostAppearanceDefaults;
  themeLocked: boolean;
  children: ReactNode;
}): ReactNode {
  const { auth: identityAuth, identity } = useRuntimeAuthState();
  const preview = useViewAsState(viewAs);
  const viewablePeople = useViewablePeople(viewAsSchema, identityAuth.status === "authenticated");
  const auth = useMemo<AuthState>(() => ({
    ...identityAuth,
    viewAs: {
      ...preview,
      currentUser: preview.pending ? null : identity,
      realUser: identity?.realUser ?? null,
      viewablePeople,
      enter: (userId) => { void viewAs.enter(userId); },
      exit: () => { void viewAs.exit(); },
    },
  }), [identityAuth, identity, preview, viewAs, viewablePeople]);
  const invalidateAuthStore = useInvalidateAuthStore();
  const sourceLogoutAction = useLogoutAction();
  const actorId = auth.status === "resolving" ? null : auth.user?.id ?? "anonymous";
  // Feedback comes from the person signed in, not the one they preview.
  const reporter = identity?.realUser ?? identity;
  useEffect(() => { setFeedbackUser(reporter); }, [reporter]);
  useEffect(() => {
    if (typeof window === "undefined") return;
    const onStorage = (event: StorageEvent) => {
      if (event.key !== APPEARANCE_CACHE_KEY) return;
      const nextActorId = appearanceCacheActorId(event.newValue);
      if (event.newValue === null || (actorId !== null && nextActorId !== null && nextActorId !== actorId)) {
        void invalidateAuthStore();
      }
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, [actorId, invalidateAuthStore]);
  const logout = useCallback(async () => {
    if (viewAs.getSnapshot().pending) return false;
    await viewAs.exit();
    const success = await sourceLogoutAction.logout();
    if (success) clearAppearanceCache();
    return success;
  }, [sourceLogoutAction.logout, viewAs]);
  const logoutAction = useMemo(() => ({ ...sourceLogoutAction, logout }), [logout, sourceLogoutAction]);
  return (
    <AuthStateProvider auth={auth}>
      <UserPreferencesProvider dataProviderName={authSchema}>
        <RuntimeSessionProvider
          auth={auth}
          logoutAction={logoutAction}
          loginPath={loginPath}
          appearance={appearance}
          themeLocked={themeLocked}
        >
          {children}
        </RuntimeSessionProvider>
      </UserPreferencesProvider>
    </AuthStateProvider>
  );
}

function RuntimeSessionProvider({
  auth,
  logoutAction,
  loginPath,
  appearance,
  themeLocked,
  children,
}: {
  auth: AuthState;
  logoutAction: ReturnType<typeof useLogoutAction>;
  loginPath: string;
  appearance?: HostAppearanceDefaults;
  themeLocked: boolean;
  children: ReactNode;
}): ReactNode {
  const userPreferences = useUserPreferences();
  const runtime = useMemo<Partial<AppRuntime>>(
    () => ({ auth, logoutAction, userPreferences, loginPath }),
    [auth, loginPath, logoutAction, userPreferences],
  );
  return (
    <AppRuntimeProvider runtime={runtime}>
      <AppearanceProvider host={appearance} themeLocked={themeLocked}>{children}</AppearanceProvider>
    </AppRuntimeProvider>
  );
}

const BUILD_APPEARANCE: HostAppearanceRead = { pending: false };

/** No installed host appearance source: the build's appearance stands. */
function useBuildAppearance(): HostAppearanceRead {
  return BUILD_APPEARANCE;
}

/** Public and other layouts retain an exit path when leaving console chrome. */
function ViewAsLayoutNotice({ children }: { children: ReactNode }): ReactNode {
  return <><ViewAsBanner />{children}</>;
}

/** Where `/` lands: a selected app's own home, otherwise `landingTarget`'s order for this person. */
function homeTarget(fallback: string, selected: boolean, menuTree: MenuTree, preferences: UserPreferences): string {
  if (selected) return fallback;
  return landingTarget(menuTree, preferences) ?? fallback;
}

/** Base and addon namespaces have disjoint ownership. */
function mergeI18n(base: I18nResources, addons: I18nResources): I18nResources {
  for (const namespace of Object.keys(addons)) {
    if (Object.prototype.hasOwnProperty.call(base, namespace)) {
      throw new Error(`Addon i18n namespace "${namespace}" is owned by the base bundle.`);
    }
  }
  return { ...base, ...addons };
}

/**
 * A container condition names a route or an app (a root or an included app,
 * flattened ones too: what a page's app trail holds) that exists; a misspelt one
 * would never match, so it fails at boot.
 */
function validateContainerConditions(
  containers: ComposedContainers,
  known: { routes: ReadonlyMap<string, unknown>; apps: ReadonlySet<string> },
): void {
  const listed = (value: string | readonly string[] | undefined): readonly string[] =>
    value === undefined ? [] : typeof value === "string" ? [value] : value;
  for (const [address, rules] of Object.entries(containers.rules)) {
    for (const rule of rules) {
      const where = `Addon "${rule.layer}" narrows "${address}"`;
      for (const route of listed(rule.when?.route)) {
        if (!known.routes.has(route)) throw new Error(`${where} on unknown route "${route}".`);
      }
      for (const app of listed(rule.when?.app)) {
        if (!known.apps.has(app)) throw new Error(`${where} in unknown app "${app}".`);
      }
    }
  }
}

/**
 * Every app the deployment can select, selected or not: each menu root, each
 * `ANGEE_UI.shell.apps` entry, each `hosts` entry and `ANGEE_UI.shell.app`. Its rail lists top-level
 * roots, its home lies inside the rail, its brand mark is a registered glyph,
 * its theme is installed and a theme lock has its theme beside it; a
 * misconfigured app fails at boot, not on its host.
 */
function validateSelections(
  shell: ShellSettings,
  roots: readonly SelectableRoot[],
  known: {
    routes: ReadonlyMap<string, BaseAddonRoute>;
    rootFor: (route: BaseAddonRoute) => string | undefined;
    unavailable: ReadonlyMap<string, string>;
    icons: Readonly<Record<string, unknown>>;
    themes: ReadonlyMap<string, unknown>;
  },
): void {
  const checkFacts = (where: string, declared: { brand?: RuntimeBrand; theme?: string; themeLocked?: boolean }): void => {
    if (declared.brand && !getIcon(known.icons, declared.brand.mark)) {
      throw new Error(`${where} brand mark "${declared.brand.mark}" is not a registered icon.`);
    }
    if (declared.theme !== undefined && !known.themes.has(declared.theme)) {
      throw new Error(`${where} theme "${declared.theme}" is not installed.`);
    }
    if (declared.themeLocked && declared.theme === undefined) {
      throw new Error(`${where} sets themeLocked without a theme beside it.`);
    }
  };
  checkFacts("ANGEE_UI.shell", shell);
  for (const [host, key] of Object.entries(shell.hosts ?? {})) {
    if (!appSelection(key, shell, roots, host)) {
      throw new Error(`ANGEE_UI.shell.hosts["${host}"] selects "${key}", which is neither a menu root id nor an ANGEE_UI.shell.apps name.`);
    }
  }
  if (shell.app !== undefined && !appSelection(shell.app, shell, roots, "ANGEE_UI.shell.app")) {
    throw new Error(`ANGEE_UI.shell.app selects "${shell.app}", which is neither a menu root id nor an ANGEE_UI.shell.apps name.`);
  }
  const declarations = [
    ...roots.map((root) => ({ where: `Menu root "${root.id}"`, key: root.id, declared: root })),
    ...Object.entries(shell.apps ?? {}).map(([name, app]) => ({ where: `ANGEE_UI.shell.apps.${name}`, key: name, declared: app })),
  ];
  for (const { where, key, declared } of declarations) {
    checkFacts(where, declared);
    const selected = appSelection(key, shell, roots, where)!;
    if (selected.home === undefined) continue;
    const route = known.routes.get(selected.home);
    if (!route) throw new Error(`${where} home "${selected.home}" names no route.`);
    const reason = known.unavailable.get(route.name);
    if (reason !== undefined) throw new Error(`${where} home "${selected.home}" is unavailable: ${reason}.`);
    const root = known.rootFor(route);
    if (root === undefined || !selected.rail!.includes(root)) {
      throw new Error(`${where} home "${selected.home}" lies outside its rail (${selected.rail!.join(", ")})`
        + `${root === undefined ? ", in no single menu root; anchor the route with route.menu" : `, in menu root "${root}"`}.`);
    }
  }
}
