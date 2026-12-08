import { lazy } from "react";
import { DASHBOARD_SCHEMA_VERSION, type DashboardDefinition, type DashboardWidgetKind } from "@angee/ui";

export const angeeWidget = {
  id: "agents.angee",
  contributionId: "agents.angee",
  label: "Angee",
  version: 1,
  shape: "none",
  defaultSize: { w: 6, h: 8 },
  // Leave room for the chat controls and a readable transcript in the grid.
  minSize: { w: 4, h: 6 },
  pickerSection: "Assistants",
  Component: lazy(() => import("./widgets/AngeeWidget")),
} satisfies DashboardWidgetKind;

export const angeeDashboard: DashboardDefinition = {
  key: "agents.home",
  title: angeeWidget.label,
  revision: "1",
  editable: false,
  presentation: "page",
  widgets: [{
    schemaVersion: DASHBOARD_SCHEMA_VERSION,
    id: "angee",
    title: angeeWidget.label,
    kind: angeeWidget.id,
    kindVersion: angeeWidget.version,
    data: { shape: angeeWidget.shape },
    options: {},
    x: 0, y: 0, ...angeeWidget.defaultSize,
    isArchived: false,
  }],
};
