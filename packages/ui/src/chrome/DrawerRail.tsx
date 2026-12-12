import { useEffect, type ReactElement } from "react";

import { useUiT } from "../i18n";
import { tv } from "../lib/variants";
import { drawerPanelId, useDrawerState } from "../layouts/drawer-context";
import { useDrawers, type DrawerEdge } from "../runtime";
import { Glyph } from "./Glyph";

const drawerRailVariants = tv({
  slots: {
    // A thin stripe of tabs pinned to one edge, above the content (z-drawer).
    rail: "fixed z-drawer flex gap-1 p-1",
    tab: "flex items-center gap-1.5 rounded-6 border border-border-subtle bg-sheet px-2 py-1.5 text-2xs text-fg-muted shadow-sm outline-none transition-colors hover:bg-sheet-2 focus-visible:focus-ring aria-pressed:bg-sheet-2 aria-pressed:text-fg",
  },
  variants: {
    edge: {
      // Right: a vertical column centered on the right edge; tabs read bottom-up
      // (the "Feedback tab" look).
      right: {
        rail: "right-0 top-1/2 -translate-y-1/2 flex-col rounded-l-8",
        tab: "[writing-mode:vertical-rl] rotate-180",
      },
      // Bottom: a horizontal row centered on the bottom edge.
      bottom: {
        rail: "bottom-0 left-1/2 -translate-x-1/2 flex-row rounded-t-8",
        tab: "",
      },
    },
  },
});

/**
 * The edge stripe-tabs, one per `shell#drawers-<edge>` child (`useDrawers(edge)`).
 * A drawer's tab toggles its panel in the shared `DrawerProvider` state; an
 * attached tab hands its button to the child's `attach`, whose widget opens from
 * it, and opens no panel. Renders nothing when the edge has no children.
 * JetBrains-style: every drawer toggle lives on the edge stripe (panes toggle
 * from the TopBar). Route admission closes a drawer whose tab is no longer
 * present; an attached tab never holds the edge open.
 * @kind region
 * @region drawer-rail
 */
export function DrawerRail({ edge }: { edge: DrawerEdge }): ReactElement | null {
  const drawers = useDrawers(edge);
  const { openId, close, toggle } = useDrawerState();
  const t = useUiT();
  const styles = drawerRailVariants({ edge });

  useEffect(() => {
    const active = openId(edge);
    if (active && !drawers.some((drawer) => drawer.id === active && drawer.render)) close(edge);
  }, [close, drawers, edge, openId]);

  if (drawers.length === 0) return null;

  const active = openId(edge);
  return (
    <div
      role="toolbar"
      aria-label={t(`drawer.rail.${edge}`)}
      className={styles.rail()}
    >
      {drawers.map((drawer) => {
        const isOpen = active === drawer.id;
        // React runs the ref's returned detach when the tab unmounts.
        const behaviour = drawer.attach ? { ref: drawer.attach } : {
          "aria-pressed": isOpen,
          "aria-expanded": isOpen,
          "aria-controls": drawerPanelId(edge),
          onClick: () => toggle(edge, drawer.id),
        };
        return (
          <button
            key={drawer.id}
            type="button"
            className={styles.tab()}
            {...behaviour}
          >
            {drawer.icon ? <Glyph decorative name={drawer.icon} /> : null}
            <span>{drawer.title}</span>
          </button>
        );
      })}
    </div>
  );
}
