// Public test helpers for rendered Angee apps. These utilities mount the real
// createApp provider/router stack while keeping network and layout chrome
// assertions hermetic.

import { createElement, useEffect, type ReactElement, type ReactNode } from "react";
import { waitFor } from "@testing-library/react";
import { useBreadcrumb as useRefineBreadcrumb } from "@refinedev/core";
import { useRouter } from "@tanstack/react-router";
import type { Root } from "react-dom/client";
import {
  ChatterProvider,
  PrimaryPaneProvider,
  baseIcons,
  useChatter,
  usePrimaryPaneContent,
} from "@angee/ui";
import { AppShellTestProviders, type AppShellTestProvidersProps } from "@angee/ui/testing/shell";
import type { AppRuntime, ContainerAlteration, ContainerChild } from "@angee/ui/runtime";
import { trailingRouteParamName } from "@angee/ui/runtime/route-href";

import {
  PassthroughChrome,
  createApp,
  type BaseAddon,
  type CreateAppInput,
} from "./create-app";
import {
  ChromeMenuNode,
  type BaseMenuItem,
  type ChromeMenuItem,
} from "@angee/ui/chrome/menu-tree";
import { ChromePlaceProvider, useChromeMenuItems, useChromePlace } from "@angee/ui/chrome/refine-menu";
import { testDataResource } from "@angee/metadata/testing";
import { compileContainers } from "./containers";
import { CORE_CONTAINERS } from "./core-containers";
import type { BaseAddonRoute } from "./define-base-addon";

export interface ShellPageTestProvidersProps extends Pick<AppShellTestProvidersProps, "onRouter"> {
  children: ReactNode;
  runtime?: Partial<AppRuntime>;
  /**
   * The memory router the page renders under, as every shell page renders under the app's router:
   * by default one at `/`, and `{ initialEntries }` places it. Under a router the test or story
   * brings around the providers, the page renders under that one instead.
   */
  router?: AppShellTestProvidersProps["router"];
}

/** The framework's containers with their own children, as a composed app has them before any addon. */
const FRAMEWORK_CONTAINERS = compileContainers([], CORE_CONTAINERS);

/**
 * A shell page's providers for a test: the app shell's (`AppShellTestProviders`: the runtime with
 * the framework's icons and containers, `ModalsHost`, and a memory router unless one is already
 * above), then the primary pane and the chatter a page publishes to. Entries asked for inside a
 * router of the test's own would be a second router, so they are refused.
 */
export function ShellPageTestProviders({
  children,
  runtime = {},
  router = true,
  onRouter,
}: ShellPageTestProvidersProps): ReactElement {
  // The router around these providers, if the test brought one (null outside any).
  const outer: unknown = useRouter({ warn: false });
  if (outer && typeof router === "object") {
    throw new Error("ShellPageTestProviders was given initialEntries inside a router of the test's own: place that router instead.");
  }
  return (
    <AppShellTestProviders
      runtime={{ icons: baseIcons, containers: FRAMEWORK_CONTAINERS, ...runtime }}
      router={outer ? undefined : router}
      onRouter={onRouter}
    >
      <PrimaryPaneProvider>
        <ChatterProvider>{children}</ChatterProvider>
      </PrimaryPaneProvider>
    </AppShellTestProviders>
  );
}

export function PrimaryPaneTestHost({
  testId = "shell-primary",
}: {
  testId?: string;
}): ReactElement {
  const { node } = usePrimaryPaneContent();
  return <div data-testid={testId}>{node}</div>;
}

export function ChatterTabsTestHost({
  testId = "shell-chatter",
  tabTestId = (id) => `tab-${id}`,
}: {
  testId?: string;
  tabTestId?: (id: string) => string;
}): ReactElement {
  const { content } = useChatter();
  const tabs = content?.tabs ?? [];
  return (
    <div data-testid={testId} data-tab-ids={tabs.map((tab) => tab.id).join(",")}>
      {tabs.map((tab) => (
        <div key={tab.id} data-testid={tabTestId(tab.id)}>
          {tab.label}
          {tab.children}
        </div>
      ))}
    </div>
  );
}

interface CapturedBreadcrumbItem {
  label: ReactNode;
  to?: string;
}

/**
 * Assert the invariants a rendered addon can satisfy in isolation. Menu icons
 * follow {@link ChromeMenuNode.iconName}: the runtime resolves `icon ?? id` and
 * renders that value as a glyph. An icon-less menu id must therefore itself be
 * a kebab-case, composition-registered glyph name; global registration is
 * checked by the architecture composition guard because addons may own icons
 * consumed by declared dependants.
 */
export function expectValidBaseAddon(
  addon: BaseAddon,
): void {
  const routes = addon.routes ?? [];
  const routesByName = new Map(routes.map((route) => [route.name, route]));
  const resourceOwners = new Map<string, BaseAddonRoute[]>();
  for (const route of routes) {
    if (route.resource) {
      const owners = resourceOwners.get(route.resource) ?? [];
      const conflicts = owners.some((owner) => !owner.recordMatch || !route.recordMatch
        || (owner.recordMatch.field === route.recordMatch.field
          && owner.recordMatch.equals === route.recordMatch.equals));
      if (conflicts) {
        throw new Error(
          `Addon "${addon.id}" resource "${route.resource}" is claimed by both "${owners[0]?.name}" and "${route.name}".`,
        );
      }
      resourceOwners.set(route.resource, [...owners, route]);
    }
    const standaloneMenu = route.menu && !route.resource && !route.recordModel && !route.recordMatch;
    if (trailingRouteParamName(route.path) && !route.parent && !standaloneMenu) {
      throw new Error(
        `Addon "${addon.id}" parameterized route "${route.name}" has no parent.`,
      );
    }
    if (route.parent && !routesByName.has(route.parent)) {
      throw new Error(
        `Addon "${addon.id}" route "${route.name}" references unknown parent "${route.parent}".`,
      );
    }
    if (route.component !== undefined && typeof route.component !== "function") {
      throw new Error(
        `Addon "${addon.id}" route "${route.name}" component must be a function.`,
      );
    }
    if (route.icon) assertValidIconName(addon.id, `route "${route.name}"`, route.icon);
  }
  // Declared nodes render a glyph (their icon, else their id); alterations only when they set one.
  const menuItems = Object.entries(addon.menus ?? {}).flatMap(([id, { icon, label, route }]) =>
      icon || id === addon.id || id.startsWith(`${addon.id}.`) ? [{ id, icon, label, route }] : []);
  for (const item of menuItems) {
    assertValidMenuItem(addon.id, item);
  }
  for (const iconName of Object.keys(addon.icons ?? {})) {
    if (!isKebabCase(iconName)) {
      throw new Error(`Addon "${addon.id}" icon "${iconName}" must be kebab-case.`);
    }
  }
  // Chatter tabs, docked drawers and view kinds render their declared glyph.
  for (const address of Object.keys(addon.containers ?? {})) {
    const name = address.slice(address.indexOf("#") + 1);
    if (!["aside", "drawers-right", "drawers-bottom", "views"].includes(name)) continue;
    for (const [id, child] of containerChildren(addon, address)) {
      const icon = (child.content as { icon?: unknown } | undefined)?.icon;
      if (typeof icon === "string") assertValidIconName(addon.id, `${name} child "${id}"`, icon);
    }
  }
}

/** The entries an addon declares for one address, conditional alternatives flattened. */
export function containerEntries(addon: Pick<BaseAddon, "containers">, address: string): readonly Readonly<Record<string, unknown>>[] {
  const value = (addon.containers as Readonly<Record<string, unknown>> | undefined)?.[address];
  if (value === undefined) return [];
  return (Array.isArray(value) ? value : [value]) as readonly Readonly<Record<string, unknown>>[];
}

/** The children an addon declares or alters at one address, by id (entry keys such as `only` left out). */
export function containerChildren(addon: Pick<BaseAddon, "containers">, address: string): readonly (readonly [string, ContainerChild & ContainerAlteration])[] {
  return containerEntries(addon, address).flatMap((entry) => Object.entries(entry)
    .filter(([key]) => !["only", "except", "when", "unique", "models"].includes(key))
    .map(([id, child]) => [id, child as ContainerChild & ContainerAlteration] as const));
}

function assertValidMenuItem(
  addonId: string,
  item: BaseMenuItem,
): void {
  const iconName = new ChromeMenuNode(item as ChromeMenuItem).iconName;
  assertValidIconName(addonId, `menu "${item.id}"`, iconName);
  item.children?.forEach((child) =>
    assertValidMenuItem(addonId, child)
  );
}

function assertValidIconName(
  addonId: string,
  owner: string,
  iconName: string,
): void {
  if (!isKebabCase(iconName)) {
    throw new Error(`Addon "${addonId}" ${owner} icon "${iconName}" must be kebab-case.`);
  }
}

function isKebabCase(value: string): boolean {
  return /^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$/.test(value);
}

/** Captured layout chrome plus runtime menus from a mounted route. */
export interface CapturedChromeProps {
  /** The rendered trail from refine's resource/router breadcrumb owner. */
  trail: readonly CapturedBreadcrumbItem[];
  menus: readonly ChromeMenuItem[];
  /** The console's shared place: the matched menu item, its scope and active root. */
  place: CapturedChromePlace;
}

/** Where the chrome puts the page, as `useChromePlace` answers it. */
export interface CapturedChromePlace {
  item: string | null;
  scope: "apps" | "settings";
  root: string | null;
}

/** Serializable chrome assertion shape used by addon chrome pins. */
export interface ChromeSnapshot {
  breadcrumbs: { label: ReactNode; to?: string }[];
}

/** Mounted capture result; callers must cleanup when done. */
export interface CapturedChrome {
  root: Root;
  host: HTMLElement;
  props: () => CapturedChromeProps;
  cleanup: () => void;
}

/** Options for mounting a test app at one route. */
export interface CaptureChromeOptions {
  addons: readonly BaseAddon[];
  path: string;
  /** The app to select, as `?app=` would: a menu root id or an `ANGEE_UI.shell.apps` name. */
  app?: string;
  schemas?: CreateAppInput["schemas"];
  /** Model labels the console schema exposes, for addons whose routes or vocabulary name them. */
  resources?: readonly string[];
}

/** Mount createApp and capture chrome after React commits the active layout. */
export async function captureChrome({
  addons,
  path,
  app,
  schemas = TEST_SCHEMAS,
  resources,
}: CaptureChromeOptions): Promise<CapturedChrome> {
  const captures: CapturedChromeProps[] = [];
  history.replaceState(null, "", path);

  function CaptureChrome(): ReactNode {
    const trail = useRefineBreadcrumb().breadcrumbs.map((item) => ({
      label: item.label,
      ...(item.href ? { to: item.href } : {}),
    }));
    const menus = useChromeMenuItems();
    const { match, railPlace } = useChromePlace();
    useEffect(() => {
      captures.push({
        trail,
        menus,
        place: { item: match?.item.id ?? null, scope: railPlace.scope, root: railPlace.activeRootId },
      });
    }, [match, menus, railPlace, trail]);
    return createElement(
      "div",
      null,
      createElement("span", null, "Captured chrome"),
      createElement(
        "output",
        { "aria-label": "Captured breadcrumb trail" },
        trail.map((item, index) =>
          createElement("span", { key: index }, item.label),
        ),
      ),
    );
  }

  // The console's one place answer, as `ConsoleLayout` provides it.
  function CapturePlace(): ReactNode {
    return createElement(ChromePlaceProvider, { children: createElement(CaptureChrome) });
  }

  // Composition errors throw here, before anything is mounted.
  const created = createApp({
    addons,
    layouts: {
      console: { chrome: CapturePlace, requireAuth: false },
      public: {
        chrome: PassthroughChrome,
        requireAuth: false,
        schema: "public",
      },
    },
    schemas: resources === undefined ? schemas : {
      ...schemas,
      console: {
        ...(schemas.console ?? TEST_SCHEMAS.console),
        metadata: { angee: { resources: resources.map((label) => testDataResource(label)) } },
      },
    },
    defaultSchema: "console",
    subscriptionSchema: "console",
    location: { search: app === undefined ? "" : `?${new URLSearchParams({ app })}` },
  });
  const host = document.createElement("div");
  document.body.append(host);
  const root = created.mount(host);

  try {
    await waitFor(() => {
      if (captures.length === 0) {
        throw new Error("captureChrome: no chrome capture committed yet.");
      }
    });
  } catch (error) {
    root.unmount();
    host.remove();
    throw error;
  }

  return {
    root,
    host,
    props: () => captures.at(-1) ?? { trail: [], menus: [], place: { item: null, scope: "apps", root: null } },
    cleanup: () => {
      root.unmount();
      host.remove();
    },
  };
}

/** Return a serializable chrome snapshot for one route. */
export async function chromeSnapshotForRoute(
  options: CaptureChromeOptions,
): Promise<ChromeSnapshot> {
  const captured = await captureChrome(options);
  try {
    return chromeSnapshot(captured.props());
  } finally {
    captured.cleanup();
  }
}

/** Convert captured chrome into the assertion shape used by tests. */
export function chromeSnapshot(props: CapturedChromeProps): ChromeSnapshot {
  return {
    breadcrumbs: props.trail.map((item) => ({
      label: item.label,
      ...(item.to ? { to: item.to } : {}),
    })),
  };
}

/** Hermetic schemas for tests that do not inspect GraphQL payloads. */
export const TEST_SCHEMAS = {
  public: {
    url: "https://example.test/graphql/public/",
    fetch: testGraphQLFetch,
  },
  console: {
    url: "https://example.test/graphql/console/",
    fetch: testGraphQLFetch,
  },
} satisfies CreateAppInput["schemas"];

/** Minimal GraphQL fetch responder for provider setup in tests. */
export function testGraphQLFetch(): Promise<Response> {
  return Promise.resolve(
    new Response(
      JSON.stringify({
        data: { __typename: "Query", current_user: null },
      }),
      {
        status: 200,
        headers: { "Content-Type": "application/json" },
      },
    ),
  );
}

/**
 * Install a deterministic in-memory `window.localStorage` for happy-dom
 * suites: Vitest's happy-dom global copy does not expose `localStorage`, and
 * the lookup falls through to Node's experimental accessor (undefined).
 * Returns the stub for direct assertions.
 */
export function installTestLocalStorage(): Storage {
  const entries = new Map<string, string>();
  const storage: Storage = {
    get length() {
      return entries.size;
    },
    clear: () => entries.clear(),
    getItem: (key) => entries.get(key) ?? null,
    key: (index) => [...entries.keys()][index] ?? null,
    removeItem: (key) => {
      entries.delete(key);
    },
    setItem: (key, value) => {
      entries.set(key, value);
    },
  };
  Object.defineProperty(window, "localStorage", {
    configurable: true,
    value: storage,
  });
  return storage;
}
