import type { ComponentType, ReactNode } from "react";

/** Other addons can contribute an independently rooted view on the Nexus graph route. */
export const GRAPH_MODES = "nexus.graph#graph-modes";

export interface GraphModeContribution {
  label: ReactNode;
  component: ComponentType;
}

declare module "@angee/ui/runtime" {
  interface ContainerKinds {
    "graph-modes": GraphModeContribution;
  }
}
