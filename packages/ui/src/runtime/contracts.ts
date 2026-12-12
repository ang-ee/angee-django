// Runtime contribution contracts. The type-only shapes the rendered binding's
// runtime registry (`runtime.ts`) and its render surfaces (menus, slots,
// previews, widgets, forms) consume. The binding OWNS these contracts; the
// addon-composition functions (`defineAddon` / `composeAddons`) in `@angee/app`
// build manifests against them.

import type { ReactNode } from "react";
import type { I18nResources } from "@angee/refine";
import type { ResourceVocabulary } from "@angee/metadata";

import type { DockedDrawerContent } from "./containers";
import type { RouteHrefParams } from "./route-href";

/** Product identity: a menu root's or the deployment's; mark names a registered glyph. */
export interface RuntimeBrand {
  name: string;
  mark: string;
}

/** A field of the selected app; each records where it came from. */
export type RuntimeSelectionField = "app" | "rail" | "brand" | "theme" | "themeLocked" | "home" | "railExpanded";

/**
 * The app the deployment selected, by `?app=`, by hostname or by default: the
 * roots its rail shows, its brand, its default theme and its home. Nothing
 * selected, or a named app without a rail, shows every root.
 */
export interface RuntimeSelection {
  /** The selected menu root id or `ANGEE_UI.shell.apps` name; null when nothing is selected. */
  app: string | null;
  /** The top-level menu roots the rail shows, in order; null shows every root. */
  rail: readonly string[] | null;
  brand: RuntimeBrand | null;
  /** The brand only stands in for an undeclared one: the first rail root's label and icon. */
  brandFallback?: true;
  /** The theme a person who chose none sees; unset keeps the build default. */
  theme?: string;
  /** The selected theme wins over the person's own theme choice; set only beside `theme`. */
  themeLocked?: boolean;
  /** The route name `/` lands on; unset lands on the rail's first app. */
  home?: string;
  /** Desktop rail expansion until the person chooses otherwise; unset defaults to expanded. */
  railExpanded?: boolean;
  /** Where each field came from, named the way a person fixing it finds it. */
  sources: Readonly<Partial<Record<RuntimeSelectionField, string>>>;
  /** Why a requested app was not selected, such as an unknown `?app=`. */
  diagnostics: readonly string[];
}

/** A menu item a layer removed, including the destination and its place in navigation. */
export interface RemovedMenuItem {
  id: string;
  route?: string;
  params?: RouteHrefParams;
  by: string;
  parent?: string;
  label?: string;
  /** It was an included app, which shows in the rail rather than the top bar. */
  app?: boolean;
}

/** A surviving menu item left out of the rail, by a `hide` or by a layer's `only`. */
export interface HiddenMenuItem {
  id: string;
  by: string;
  reason: "hide" | "only";
}

/**
 * How the composition came out, layer by layer: what developer mode shows. It
 * holds composition facts only (ids, addon names, route names), never records.
 */
export interface RuntimeComposition {
  /** The selected app: its rail, brand, theme and home, and where each came from. */
  selection: RuntimeSelection;
  /** Where `/` lands for a person without preferences. */
  home: string;
  menus: {
    /** The layer that set each menu item field, declarations included. */
    provenance: Readonly<Record<string, Readonly<Record<string, string>>>>;
    removed: readonly RemovedMenuItem[];
    hidden: readonly HiddenMenuItem[];
    /** Console routes a removal made unavailable, with the reason. */
    unavailable: Readonly<Record<string, string>>;
  };
  /**
   * Every `requires` the composition declares: menu ids, and container children
   * keyed `address/id`, to their refs. Developer mode lists those the session lacks.
   */
  requires?: {
    menus: Readonly<Record<string, string>>;
    containers: Readonly<Record<string, string>>;
  };
  containers?: {
    /** Children a layer removed from a container. */
    removed: readonly { address: string; id: string; by: string }[];
    /** Each layer's narrowing per address: kept and dropped children, hides, and the condition. */
    rules: readonly { address: string; layer: string; summary: string }[];
    /** The layer behind each child field, keyed `address/id`. */
    provenance: Readonly<Record<string, Readonly<Record<string, string>>>>;
    diagnostics: readonly string[];
  };
}

/** Scoped presentation only; unknown message, resource, field and menu keys fail at boot. */
export interface AppVocabulary {
  /** Menu root owning this vocabulary. */
  app: string;
  /** Optional collection/page route; record children inherit it. */
  route?: string;
  messages?: I18nResources;
  resources?: Readonly<Record<string, ResourceVocabulary>>;
  menus?: Readonly<Record<string, string>>;
}

export interface RuntimeVocabulary {
  resources: Readonly<Record<string, ResourceVocabulary>>;
  menus: Readonly<Record<string, string>>;
}

/** A navigation entry; many menu items may target one route. */
export interface MenuItem {
  /** Stable menu id. Defaults to `route` when omitted. */
  id?: string;
  label?: string;
  children?: readonly MenuItem[];
  /**
   * Route name this item targets. The rendered binding resolves its href from
   * the route and params and may derive route chrome from the item's root
   * ancestor: root title/icon, linked ancestor crumbs, and a plain leaf crumb.
   */
  route?: string;
  /** Route parameters for a parameterized `route`. */
  params?: RouteHrefParams;
  /** Named shipped view selected when following this menu entry. */
  defaultResourceView?: string;
  /** External URL. Internal app destinations use `route` and optional `params`. */
  to?: string;
  icon?: string;
  /**
   * Presence: `<app_label.ModelName>#<permission>` the session's identity must
   * hold (`current_user.permitted`), else the item and its subtree are absent
   * from the rail, menus and palette. Its routes stay reachable.
   */
  requires?: string;
}

/** A composed navigation entry with defaults and its runtime target applied. */
export interface ComposedMenuItem
  extends Omit<MenuItem, "children" | "id" | "to"> {
  id: string;
  /** Resolved internal href or the authored external URL. */
  to?: string;
  children?: readonly ComposedMenuItem[];
}

/** Field-widget registry: widget id -> renderer (opaque to the headless SDK). */
export type WidgetMap = Record<string, unknown>;

/**
 * Per-resource complete form registration interpreted by the rendered binding.
 */
export interface RuntimeFormRegistration {
  resource: string;
  Component: unknown;
}

export type FormOverrideMap = Record<string, RuntimeFormRegistration>;

/** The generic view envelope passed to cross-page chatter surfaces. */
export interface ChatterView {
  kind: "dashboard" | "list" | "record";
  type: string;
  sqid?: string;
  sqids?: string[];
  params?: Record<string, unknown>;
}

/** A composed route's contribution to the active chatter view. */
export interface ChatterRoute {
  name: string;
  path: string;
  viewType: string;
  /** The canonical REBAC resource type, when this route's model declares one. */
  resourceType?: string | null;
  modelLabel?: string;
  canonicalLabel?: string;
  /** The model's resource `recordEdges`: edge model labels (`storage.File`) its records can
   *  carry, plus `<label>:<role>` for each role of a role-bearing edge (`messaging.Thread:chatter`). */
  recordEdges?: readonly string[];
  /** Whether the canonical resource keeps native provenance history. */
  history?: boolean;
  recordParam?: string;
}

/** Runtime context for rendering a chatter tab on the active page. */
export interface ChatterViewContext {
  pathname: string;
  params: Readonly<Record<string, string>>;
  route?: ChatterRoute;
  view: ChatterView;
}

/**
 * A chatter aside tab: a child of `record#aside` (every record view) or
 * `<model>#aside` (that model's pages), ordered by its `sequence`.
 */
export interface ChatterTabContent {
  /** Additional declarative scope evaluated by the shell before counts or rendering. */
  when?: (context: ChatterViewContext) => boolean;
  label?: ReactNode;
  icon?: string;
  count?: number;
  useCount?: (context: ChatterViewContext) => number | undefined;
  panelClassName?: string;
  /** The pane takes the aside's whole height and scrolls inside itself (a document), instead of growing with its content. */
  fill?: boolean;
  /**
   * In the tab strip (the default), or a drill-in: reached from a line with a
   * `target` (the object's public id), shown in the strip's place with a way
   * back, addressable through the URL. Layers admit drill-ins like any child.
   */
  strip?: boolean;
  /**
   * What a drill-in's target names: the model the id belongs to. With `references`
   * the drill-in shows any record of that model, so a `RecordReference` to one
   * opens here, beside the view, instead of leaving it.
   */
  target?: { model: string; references?: boolean };
  /**
   * The share of the window, in percent, a drill-in needs to be read (a document).
   * The drill-in then has a width of its own: the aside takes it when the drill-in
   * opens and returns to the strip's when it closes, and a width the person sets
   * for either is remembered in the browser.
   */
  width?: number;
  render?: (context: ChatterViewContext, selection?: ChatterSelection) => ReactNode;
}

/** What a tab was opened with: a drill-in's object and an optional focus inside it. */
export interface ChatterSelection {
  target?: string;
  focus?: string;
}

/**
 * How a timeline kind presents: a `timeline#kinds` child declared by the addon
 * whose Python source implements the kind, under the kind's id.
 */
export interface TimelineKindContent {
  label: ReactNode;
  icon: string;
  tone?: "info" | "success" | "warning" | "danger" | "muted";
  /** The one verb a line of this kind carries. */
  verb: ReactNode;
  /** Where the verb leads: a drill-in tab (with the line's target and an optional focus kind), or the target's page. */
  target: { tab: string; focus?: string } | { page: true };
}

/**
 * One group of the Links tab: a `related#groups` child (every record view) or
 * `<model>#groups` child (that model's pages), declared by the addon that owns
 * the edge. The group lists rows that link to their records and offers at most
 * one verb (upload, bind); the Links tab shows when any group is eligible.
 */
export interface RelatedGroupContent {
  when?: (context: ChatterViewContext) => boolean;
  /** Eligible only where the record's metadata declares this edge. */
  edge?: { model: string };
  label: ReactNode;
  /**
   * The group's related count for the badge and its label: `related_counts`
   * reads the server group named by this group's container id, which its owner
   * declares beside the row read it counts; `models` are the models whose
   * changes recount it.
   */
  relatedCount?: { models: readonly string[] };
  /**
   * Row-derived count while the Links panel is mounted, from the group's own row
   * read: the count of a group without a related count, or of one whose rows
   * partition another group's related count.
   */
  usePaneCount?: (context: ChatterViewContext) => number | undefined;
  /** Whether the group offers its one verb (upload, bind) on this record; a group with neither rows nor a verb is absent. */
  useVerb?: (context: ChatterViewContext) => boolean;
  /** One component owns the action and rows; label(action?) supplies the counted PaneLabel. */
  render: (context: ChatterViewContext, label: RelatedGroupLabel) => ReactNode;
}

export type RelatedGroupLabel = (action?: ReactNode) => ReactNode;

/**
 * A file-preview renderer contributed at build time; merges by `id` (fail-fast
 * on collision, like widgets). The headless SDK only needs the `id` to detect
 * collisions — the rendered binding owns the mime matcher, component, and
 * priority and reads the rest as its own `PreviewProvider`.
 */
export interface PreviewContribution {
  id: string;
}

/** A drawer edge the console shell anchors a non-modal overlay to. */
export type DrawerEdge = "right" | "bottom";

/**
 * A docked drawer as the shell renders it: a `shell#drawers-<edge>` child's id,
 * sequence and content (`DockedDrawerContent`), with its edge. Drawers are
 * edge stripe-tabs, sticky across navigation and tabbed; the shell renders
 * `render()` into a plain edge-anchored panel, with no scrim and no focus trap.
 * An attached tab (`attach`) opens no panel.
 */
export type DrawerContribution = DockedDrawerContent & {
  id: string;
  edge: DrawerEdge;
  sequence?: number;
};
