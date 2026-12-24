// Addon composition. Each addon describes itself once with `defineAddon`; an
// app folds the manifests into a single runtime with `composeAddons`. Every
// contribution is keyed, and the key decides what a second claim on it means:
//
// - Registry facts (routes, menu ids, widgets, status tones, icons, i18n keys,
//   forms, previews, data providers, layout providers) are unique: a second
//   addon claiming one is a composition-time error (app boot; `pnpm run test`
//   composes the full addon set, `typecheck`/`build` do not).
// - Menus and containers are layered: an addon declares in its own namespace
//   and alters what the addons it depends on declared; unrelated layers setting
//   one field collide (`menus.ts`, `containers.ts`).
// - Install-one contributions (the dashboard store, the host appearance) are sets
//   of hooks at most one installed addon provides: a second provider is a
//   composition-time error.
//
// The ordered lists sort by sequence and contribution key, never by addon order.

import type { ResourceViewPreset } from "@angee/ui/views/resource-view-model";
export type { ResourceViewPreset } from "@angee/ui/views/resource-view-model";
import type { I18nResources } from "@angee/refine";
import type { QueryFilter } from "@angee/metadata";
// The contribution contracts moved down into the binding (`@angee/ui` owns the
// runtime registry that consumes them); composition here builds manifests
// against them. Re-exported here so addon manifests import one composition seam.
import type {
  AppVocabulary,
  ComposedMenuItem,
  DrawerEdge,
  FormOverrideMap,
  MenuItem,
  PreviewContribution,
  RuntimeFormRegistration,
  RuntimeBrand,
  ComposedContainers,
  ContainersDeclaration,
  DockedDrawerContent,
  WidgetMap,
} from "@angee/ui/runtime";
import { RECORD_SEARCH_KEYS, type RecordMatch } from "@angee/ui/runtime";
import { STATUS_TONES, type StatusToneMap } from "@angee/ui/widgets/status-tones";
import { optionToken } from "@angee/ui/widgets/types";
import { compileMenus, type CompiledMenus, type MenuDeclarations } from "./menus";
import { DEPLOYMENT_LAYER_ID, layerAncestry, routeOwners } from "./layers";
import { compileContainers } from "./containers";
import { CORE_CONTAINERS } from "./core-containers";
import {
  dashboardDefinitionSnapshot,
  type DashboardDefinition,
  type DashboardRegistry,
  type DashboardStore,
  type DashboardWidgetKind,
} from "@angee/ui/dashboard/headless";
import { BUILTIN_DASHBOARD_WIDGET_KINDS } from "@angee/ui/dashboard/kinds";
import {
  assertThemeDefinition,
  type HostAppearanceDefaults,
  type ThemeDefinition,
  type ThemeOptionsEnvelope,
} from "@angee/ui/theme";

export type {
  AppVocabulary,
  ComposedMenuItem,
  DockedDrawerContent,
  DrawerEdge,
  FormOverrideMap,
  MenuItem,
  PreviewContribution,
  RuntimeFormRegistration,
  RuntimeBrand,
  WidgetMap,
};

/** A route an addon contributes; the chrome is the refine layout named by `layout`. */
export interface AddonRoute {
  /** Stable, addon-namespaced name (e.g. `notes.detail`); unique across addons. */
  name: string;
  /** Router path pattern (e.g. `/notes`, `/notes/$id`). */
  path: string;
  /** Optional route name this route nests under in the rendered route tree. */
  parent?: string;
  /** Which refine layout renders this route's chrome (`console`, `public`, ...). */
  layout?: string;
  /**
   * Resource whose collection this route lists, e.g. `"integrate.OAuthClient"`.
   * Set it on
   * a routed collection action (not its `$id` child) to make the resource
   * followable: a relation field targeting it resolves this route as the detail
   * destination. Canonical claims are unique; explicit app roots may project it.
   */
  resource?: string;
  /**
   * Model displayed by a projection of an existing resource, never claimed canonically.
   * On a parameterized child, a model other than its parent's makes the child show that
   * model's record inside the parent's page (Knowledge's vault inside its wiki): the chatter
   * reads it as that record, and it is not the parent's record route (`isRecordRoute`).
   */
  recordModel?: string;
  /** This collection reads routed query filters for its declared resource or recordModel. */
  acceptsQueryFilter?: true;
  /** Named shipped view selected by this collection route. */
  defaultResourceView?: string;
  /** Initial editable filter for this collection route. */
  defaultFilter?: QueryFilter;
  /** This collection's record route owns records whose field equals the value, or one of the values. */
  recordMatch?: RecordMatch;
}

/** A provider mounted once around one layout's chrome and routed content. */
export interface LayoutProviderContribution {
  id: string;
  layout: string;
  sequence?: number;
  /** The rendered binding supplies the native React component type. */
  component: unknown;
}

/**
 * A named app the deployment declares: a rail of top-level menu roots, with the
 * brand, theme and home it shows when selected. Each unset one comes from its
 * first rail root. Without a rail it shows every root, with its own brand and
 * theme else the shell's: the full console a host that selects another app
 * still reaches by `?app=<name>`.
 */
export interface AppDeclaration {
  /** Top-level menu root ids, in rail order; unset shows every root. */
  rail?: readonly string[];
  brand?: RuntimeBrand;
  /** An installed theme id. */
  theme?: string;
  /** This app's `theme` wins over the person's own theme choice while it is selected; needs `theme` beside it. */
  themeLocked?: boolean;
  /** A route name inside the rail; an app without a rail lands where nothing selected does. */
  home?: string;
  /** Desktop rail expansion until the person chooses otherwise; inherits the first root's default. */
  railExpanded?: boolean;
}

/**
 * The deployment's `ANGEE_UI.shell`. `?app=` or the hostname's `hosts` entry
 * selects an app (a menu root id or an `apps` name), else `app`; with nothing
 * selected the rail shows every root, with this `brand` and `theme`.
 */
export interface ShellSettings {
  brand?: RuntimeBrand;
  /**
   * The deployment's static HTML head, shared by every ingress alias. The runtime
   * never reads it: it travels in the deployment layer, boot validates it, and only
   * the web build writes it. Every value is a non-empty string; `icon` (.svg, .png
   * or .ico), `touchIcon` (.png) and `image` (.png, .jpg or .jpeg) name an
   * `angee.assets` entry an addon declares in its `web/package.json`.
   */
  site?: {
    /** Defaults to `shell.brand.name`; required without a shell brand. */
    title?: string;
    description?: string;
    icon?: string;
    touchIcon?: string;
    image?: string;
  };
  /** An installed theme id; it also backs a selected app that names none. */
  theme?: string;
  /** Whether cross-origin images in rendered Markdown and mail load before the reader asks. */
  remoteImages?: boolean;
  /** Named rails; a name must not be a menu root id. */
  apps?: Readonly<Record<string, AppDeclaration>>;
  /** Lower-case hostname to the app it selects: a menu root id or an `apps` name. */
  hosts?: Readonly<Record<string, string>>;
  /** The app selected when neither `?app=` nor the hostname's `hosts` entry names one: a menu root id or an `apps` name. */
  app?: string;
}

/** What a host appearance source answers: the host theme's options, undefined keeping the build's, and `HostAppearanceDefaults.pending`. */
export type HostAppearanceRead = Pick<HostAppearanceDefaults, "options"> & { pending: boolean };

/**
 * The deployment's appearance at run time: an install-one set of hooks, like
 * `dashboardStore`. Where its options rank is docs/frontend/appearance.md, "Host and
 * user precedence".
 */
export interface HostAppearanceSource {
  /**
   * A React hook `createApp` calls once per render of its session frame, above every
   * layout, the same way on every render. `theme` is the host theme `createApp` asks
   * about, or null: there is none, or its options decline the source
   * (`acceptsHostAppearanceSource: false`). For null, or a theme without options, `createApp`
   * wears none of the answer, options or `pending`; a source should send no read. `build` is
   * the build's options for that theme, or undefined.
   */
  useOptions(theme: ThemeDefinition<unknown> | null, build: ThemeOptionsEnvelope | undefined): HostAppearanceRead;
}

/** One addon's self-describing manifest. */
export interface AddonManifest {
  id: string;
  /**
   * Ids of the manifests this one depends on, transitively. The composed runtime
   * supplies them from installed distribution requirements; menus and containers layer along them.
   */
  dependsOn?: readonly string[];
  /**
   * The deployment layer's `ANGEE_UI.shell`; no addon declares it. An addon puts
   * its app's home, brand and theme on its menu root.
   */
  shell?: ShellSettings;
  routes?: readonly AddonRoute[];
  /**
   * Menu nodes keyed by id: own-namespace keys declare, other keys alter a node of
   * an addon this one depends on.
   */
  menus?: MenuDeclarations;
  widgets?: WidgetMap;
  /** Product status vocabulary; normalized keys cannot claim framework defaults or another addon's value. */
  statusTones?: StatusToneMap;
  i18n?: I18nResources;
  vocabulary?: readonly AppVocabulary[];
  resourceViews?: readonly ResourceViewPreset[];
  icons?: Readonly<Record<string, unknown>>;
  forms?: FormOverrideMap;
  /**
   * Children of named containers, keyed by address (`node#name`): own-namespace
   * keys declare children, other keys alter a dependency's; `only`, `except` and
   * `when` narrow what renders. An address on the addon's own node declares the container.
   */
  containers?: ContainersDeclaration;
  previews?: readonly PreviewContribution[];
  /** Addon-owned search keys that expire when the active record changes. */
  recordSearchKeys?: readonly string[];
  /**
   * Refine data providers an addon contributes, keyed by provider name. The SDK
   * manifest keeps the value opaque (only the name matters for collision
   * detection); the rendered binding owns the live `DataProvider` and overrides
   * the value type. `createApp` merges these into the schema-named providers it
   * passes to `<Refine dataProvider>`, so an addon can serve its own GraphQL
   * endpoint (e.g. the operator daemon) under its own provider name.
   */
  dataProviders?: Readonly<Record<string, unknown>>;
  layoutProviders?: readonly LayoutProviderContribution[];
  /** Code-owned dashboard defaults composed before persisted customizations. */
  dashboards?: readonly DashboardDefinition[];
  /** Namespaced widget kinds or explicit compatible replacements. */
  dashboardWidgetKinds?: readonly DashboardWidgetKind[];
  /** The persistence behind saved dashboards; at most one installed addon provides it. */
  dashboardStore?: DashboardStore;
  /** The deployment's appearance at run time; at most one installed addon provides it. */
  hostAppearance?: HostAppearanceSource;
  /** Installed visual implementations. Theme ids are globally unique. */
  themes?: readonly ThemeManifestContribution[];
}

export type ThemeManifestContribution =
  | ThemeDefinition<unknown>
  | { definition: ThemeDefinition<unknown> };

/** The merged runtime an app composes from its addon manifests. */
export interface ComposedAddons {
  /** The deployment's `ANGEE_UI.shell`, which selects the app; see `selectApp`. */
  shell?: ShellSettings;
  routes: readonly AddonRoute[];
  /** Each route's declaring addon, by route name; with `ancestors` it decides a resource's canonical claim. */
  routeOwners: Readonly<Record<string, string>>;
  /** Each addon's transitive dependencies. */
  ancestors: ReadonlyMap<string, ReadonlySet<string>>;
  /** The logical menu tree: owns routes, trails and the active app. */
  menus: readonly ComposedMenuItem[];
  /** The compiled menu layers: navigation projection, removals, hidden nodes, provenance. */
  menuComposition: CompiledMenus;
  widgets: WidgetMap;
  statusTones: StatusToneMap;
  i18n: I18nResources;
  vocabulary: readonly AppVocabulary[];
  resourceViews: Readonly<Record<string, ResourceViewPreset>>;
  icons: Readonly<Record<string, unknown>>;
  forms: FormOverrideMap;
  /** The compiled containers: children per address, render-time narrowing, removals, provenance. */
  containers: ComposedContainers;
  previews: readonly PreviewContribution[];
  recordSearchKeys: readonly string[];
  dataProviders: Readonly<Record<string, unknown>>;
  layoutProviders: readonly LayoutProviderContribution[];
  dashboards: DashboardRegistry;
  /** The one installed host appearance source, or null: the build's appearance stands. */
  hostAppearance: HostAppearanceSource | null;
  themes: readonly ThemeManifestContribution[];
}

export interface ComposeAddonsOptions {
  /** Required composition-root model normalizer. */
  canonicalModelLabel: (spelling: string) => string;
}

/** Brand an object as an addon manifest, giving one greppable declaration site.
 * @kind contribution
 */
export function defineAddon(manifest: Omit<AddonManifest, "menus"> & { menus: MenuDeclarations }):
  Omit<AddonManifest, "menus"> & { menus: MenuDeclarations };
export function defineAddon(manifest: AddonManifest): AddonManifest;
export function defineAddon(manifest: AddonManifest): AddonManifest {
  return manifest;
}

/**
 * Merge sequence-ordered contributions: dedupe by `keyOf` and sort by
 * `sequence`, then the contribution key. By default later groups win (an addon
 * overrides a default); pass `uniqueKind` to instead fail fast on a duplicate
 * key (two addons claiming one key is a collision, like widgets/previews).
 */
function mergeByKey<T extends { sequence?: number }>(
  groups: readonly (readonly T[])[],
  keyOf: (item: T) => string,
  uniqueKind?: string,
): T[] {
  const byKey = new Map<string, T>();
  for (const group of groups) {
    for (const item of group) {
      const key = keyOf(item);
      if (uniqueKind && byKey.has(key)) {
        throw new Error(
          `Two addons contribute ${uniqueKind} "${key}"; ${uniqueKind} keys must be unique.`,
        );
      }
      byKey.set(key, item);
    }
  }
  return [...byKey.values()].sort((a, b) => {
    const sequence = (a.sequence ?? 0) - (b.sequence ?? 0);
    if (sequence !== 0) return sequence;
    const left = keyOf(a);
    const right = keyOf(b);
    return left < right ? -1 : left > right ? 1 : 0;
  });
}

/** Assert a registry key is still unclaimed for one addon. */
function assertUnclaimed(
  registry: Record<string, unknown>,
  key: string,
  addonId: string,
  kind: string,
): void {
  if (Object.prototype.hasOwnProperty.call(registry, key)) {
    throw new Error(
      `Addon "${addonId}" redefines ${kind} "${key}" already contributed by another addon.`,
    );
  }
}

/**
 * Fold addon manifests into one runtime. Registry facts must be unique; ordered
 * contribution lists are merged by key and sorted by sequence.
 * @kind null
 * @reason Runtime infrastructure: composition, state, validation or lifecycle support without rendered anatomy.
 */
export function composeAddons(
  addons: readonly AddonManifest[],
  options: ComposeAddonsOptions,
): ComposedAddons {
  const canonicalizeModel = options.canonicalModelLabel;
  const ancestors = layerAncestry(addons);
  for (const addon of addons) {
    if (addon.shell !== undefined && addon.id !== DEPLOYMENT_LAYER_ID) {
      throw new Error(`Addon "${addon.id}" declares shell, which only the deployment's ANGEE_UI does; declare home, brand and theme on the addon's menu root.`);
    }
  }
  const shell = addons.find((addon) => addon.id === DEPLOYMENT_LAYER_ID)?.shell;
  const routes: AddonRoute[] = [];
  const compiledMenus = compileMenus(addons, ancestors);
  const containers = compileContainers(addons, CORE_CONTAINERS, { ancestors, canonicalizeModel });
  const widgets: WidgetMap = {};
  const statusTones: Record<string, StatusToneMap[string]> = Object.create(null);
  const i18n: Record<string, Record<string, string>> = {};
  const icons: Record<string, unknown> = {};
  const forms: FormOverrideMap = {};
  const dataProviders: Record<string, unknown> = {};
  const previews: PreviewContribution[] = [];
  const routeNames: Record<string, true> = {};
  const resourceViews: Record<string, ResourceViewPreset> = {};
  const previewIds: Record<string, true> = {};
  const recordSearchKeys: Record<string, true> = {};
  const themes: ThemeManifestContribution[] = [];
  const themeIds: Record<string, true> = {};

  for (const addon of addons) {
    for (const contribution of addon.themes ?? []) {
      const definition = "definition" in contribution
        ? contribution.definition
        : contribution;
      assertThemeDefinition(definition);
      assertUnclaimed(themeIds, definition.id, addon.id, "theme id");
      themeIds[definition.id] = true;
      themes.push(contribution);
    }
    for (const key of addon.recordSearchKeys ?? []) {
      if (!key || RECORD_SEARCH_KEYS.includes(key)) {
        throw new Error(`Addon "${addon.id}" declares reserved or empty record search key "${key}".`);
      }
      assertUnclaimed(recordSearchKeys, key, addon.id, "record search key");
      recordSearchKeys[key] = true;
    }
    for (const preset of addon.resourceViews ?? []) {
      if (!preset.id.startsWith(`${addon.id}.`)) throw new Error(`Resource view "${preset.id}" must use addon namespace "${addon.id}".`);
      assertUnclaimed(resourceViews, preset.id, addon.id, "resource view");
      resourceViews[preset.id] = { ...preset, resource: canonicalizeModel(preset.resource), preset: preset.id };
    }
    if (addon.routes) {
      for (const route of addon.routes) {
        assertUnclaimed(routeNames, route.name, addon.id, "route name");
        routeNames[route.name] = true;
        routes.push(
          {
            ...route,
            ...(route.resource ? { resource: canonicalizeModel(route.resource) } : {}),
            ...(route.recordModel ? { recordModel: canonicalizeModel(route.recordModel) } : {}),
          },
        );
      }
    }
    if (addon.widgets) {
      for (const [key, widget] of Object.entries(addon.widgets)) {
        assertUnclaimed(widgets, key, addon.id, "widget");
        widgets[key] = widget;
      }
    }
    if (addon.icons) {
      for (const [name, icon] of Object.entries(addon.icons)) {
        assertUnclaimed(icons, name, addon.id, "icon");
        icons[name] = icon;
      }
    }
    for (const [value, tone] of Object.entries(addon.statusTones ?? {})) {
      const key = optionToken(value);
      if (!key) throw new Error(`Addon "${addon.id}" declares an empty status tone key.`);
      if (Object.values(STATUS_TONES).some((values) => values.includes(key))) {
        throw new Error(`Addon "${addon.id}" redefines framework status tone "${key}".`);
      }
      assertUnclaimed(statusTones, key, addon.id, "status tone");
      statusTones[key] = tone;
    }
    if (addon.forms) {
      for (const [model, form] of Object.entries(addon.forms)) {
        const canonicalModel = canonicalizeModel(model);
        assertUnclaimed(forms, canonicalModel, addon.id, "form override");
        if (!isRuntimeFormRegistration(form)) {
          throw new Error(`Addon "${addon.id}" form "${canonicalModel}" must be a complete form registration.`);
        }
        const registeredModel = canonicalizeModel(form.resource);
        if (registeredModel !== canonicalModel) {
          throw new Error(
            `Addon "${addon.id}" registers form key "${canonicalModel}" for component resource "${registeredModel}".`,
          );
        }
        forms[canonicalModel] = { ...form, resource: canonicalModel };
      }
    }
    if (addon.dataProviders) {
      for (const [name, provider] of Object.entries(addon.dataProviders)) {
        assertUnclaimed(dataProviders, name, addon.id, "data provider");
        dataProviders[name] = provider;
      }
    }
    if (addon.i18n) {
      for (const [namespace, messages] of Object.entries(addon.i18n)) {
        if (namespace === "ui") {
          throw new Error(`Addon "${addon.id}" declares the reserved "ui" i18n namespace.`);
        }
        const target = (i18n[namespace] ??= {});
        for (const [key, value] of Object.entries(messages)) {
          assertUnclaimed(target, key, addon.id, `i18n key "${namespace}.${key}"`);
          target[key] = value;
        }
      }
    }
    if (addon.previews) {
      for (const preview of addon.previews) {
        assertUnclaimed(previewIds, preview.id, addon.id, "preview");
        previews.push(preview);
      }
    }
  }

  return {
    ...(shell ? { shell } : {}),
    routes,
    routeOwners: routeOwners(addons),
    ancestors,
    menus: compiledMenus.logical,
    menuComposition: compiledMenus,
    widgets,
    statusTones,
    i18n,
    vocabulary: addons.flatMap((addon) => addon.vocabulary ?? []),
    resourceViews,
    icons,
    forms,
    dataProviders,
    layoutProviders: mergeByKey(
      addons.map((addon) => addon.layoutProviders ?? []),
      (provider) => `${provider.layout}\0${provider.id}`,
      "layout provider",
    ),
    containers,
    previews,
    recordSearchKeys: Object.keys(recordSearchKeys).sort(),
    dashboards: composeDashboardRegistry(addons, canonicalizeModel),
    hostAppearance: soleProvider(addons, "hostAppearance", "host appearance"),
    themes: themes.sort((left, right) => {
      const leftId = "definition" in left ? left.definition.id : left.id;
      const rightId = "definition" in right ? right.definition.id : right.id;
      return leftId.localeCompare(rightId);
    }),
  };
}

function composeDashboardRegistry(
  addons: readonly AddonManifest[],
  canonicalizeModel: (spelling: string) => string,
): DashboardRegistry {
  const definitions: Record<string, DashboardDefinition> = {};
  const resourceDefaults: Record<string, string> = {};
  for (const addon of addons) {
    for (const definition of addon.dashboards ?? []) {
      if (!definition.key.startsWith(`${addon.id}.`)) {
        throw new Error(`Addon "${addon.id}" dashboard key "${definition.key}" must use the addon namespace.`);
      }
      assertUnclaimed(definitions, definition.key, addon.id, "dashboard");
      const resource = definition.resource ? canonicalizeModel(definition.resource) : undefined;
      const snapshot = dashboardDefinitionSnapshot(definition);
      definitions[definition.key] = { ...definition, ...snapshot, ...(resource ? { resource } : {}) };
      if (resource) {
        assertUnclaimed(resourceDefaults, resource, addon.id, "resource dashboard default");
        resourceDefaults[resource] = definition.key;
      }
    }
  }

  const byContribution = new Set<string>();
  const widgetKinds = Object.fromEntries(
    BUILTIN_DASHBOARD_WIDGET_KINDS.map((kind) => [kind.id, kind]),
  ) as Record<string, DashboardWidgetKind>;
  const replacements = new Map<string, DashboardWidgetKind>();
  for (const addon of addons) {
    for (const kind of addon.dashboardWidgetKinds ?? []) {
      if (byContribution.has(kind.contributionId)) {
        throw new Error(`Dashboard widget contribution "${kind.contributionId}" is duplicated.`);
      }
      byContribution.add(kind.contributionId);
      if (kind.replaces) {
        const existing = widgetKinds[kind.replaces];
        if (!existing) throw new Error(`Dashboard widget replacement targets unknown kind "${kind.replaces}".`);
        if (replacements.has(kind.replaces)) throw new Error(`Dashboard widget kind "${kind.replaces}" has competing replacements.`);
        if (kind.shape !== existing.shape || kind.version !== existing.version) {
          throw new Error(`Dashboard widget replacement "${kind.contributionId}" is incompatible with "${kind.replaces}".`);
        }
        replacements.set(kind.replaces, { ...kind, id: kind.replaces });
      } else {
        assertUnclaimed(widgetKinds, kind.id, addon.id, "dashboard widget kind");
        widgetKinds[kind.id] = kind;
      }
    }
  }
  for (const [id, replacement] of replacements) widgetKinds[id] = replacement;

  return { definitions, resourceDefaults, widgetKinds, store: soleProvider(addons, "dashboardStore", "dashboard store") };
}

/** The contribution of the one addon that provides an install-one key, or null; a second provider fails composition. */
function soleProvider<K extends "dashboardStore" | "hostAppearance">(
  addons: readonly AddonManifest[],
  key: K,
  label: string,
): NonNullable<AddonManifest[K]> | null {
  const providers = addons.filter((addon) => addon[key]);
  if (providers.length > 1) {
    throw new Error(`Addons ${providers.map((addon) => `"${addon.id}"`).join(", ")} each provide the ${label}; install one.`);
  }
  return providers[0]?.[key] ?? null;
}

function isRuntimeFormRegistration(value: unknown): value is RuntimeFormRegistration {
  return Boolean(
    value && typeof value === "object" && "resource" in value && "Component" in value,
  );
}
