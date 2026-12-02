import { lazy } from "react";
import { DASHBOARD_SCHEMA_VERSION, type DashboardDefinition } from "@angee/ui";

const key = "agents.home";
const title = "Angee";
const widgetId = "angee";

export const angeeDashboard: DashboardDefinition = {
  key,
  title,
  revision: "1",
  editable: false,
  presentation: "page",
  widgets: [{
    schemaVersion: DASHBOARD_SCHEMA_VERSION,
    id: widgetId,
    title,
    kind: "authored",
    kindVersion: 1,
    data: { shape: "none", binding: { dashboardKey: key, widgetId } },
    options: {},
    x: 0, y: 0, w: 12, h: 8,
    isArchived: false,
  }],
  authored: { [widgetId]: lazy(() => import("./widgets/AngeeWidget")) },
};
