import { defineBaseAddon, resourcePageRoutes } from "@angee/app";
import { connectIntegrationAction } from "@angee/integrate";
import { lazyRouteComponent } from "@tanstack/react-router";

import { NOTION_CONNECTION_MODEL, notionConnectionForm } from "./NotionConnectionForm";
import { NotionPageContent } from "./NotionPageContent";
import { enNotionMessages } from "./i18n";

export default defineBaseAddon({
  id: "knowledge_integrate_notion",
  i18n: { knowledge_integrate_notion: enNotionMessages },
  routes: resourcePageRoutes(
    "knowledge_integrate_notion.connections",
    "/integrate/notion",
    lazyRouteComponent(() => import("./NotionConnectionsPage"), "NotionConnectionsPage"),
    NOTION_CONNECTION_MODEL,
  ),
  menus: {
    "knowledge_integrate_notion.connections": { label: "Notion", icon: "integration", route: "knowledge_integrate_notion.connections", parent: "integrate" },
  },
  forms: { [NOTION_CONNECTION_MODEL]: notionConnectionForm },
  containers: {
    "knowledge.Page#page-content": {
      "knowledge_integrate_notion.page": { content: NotionPageContent },
    },
    [`${NOTION_CONNECTION_MODEL}#actions`]: {
      "knowledge_integrate_notion.connect": connectIntegrationAction(),
    },
  },
});
