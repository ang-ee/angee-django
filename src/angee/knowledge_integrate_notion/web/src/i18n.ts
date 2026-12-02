import { createNamespaceT } from "@angee/ui/i18n";

export const enNotionMessages: Record<string, string> = {
  "action.sync": "Sync now",
  "group.sync": "Sync",
  "group.mappings": "Data mappings",
  "page.source": "Open in Notion",
  "page.stale": "Last imported values",
  "page.staleLong": "Showing the last successfully imported values. A newer Notion version is unavailable here.",
  "database.heading": "Database rows",
  "database.title": "Name",
  "property.heading": "Notion properties",
  "property.name": "Property",
  "property.untitled": "Untitled property",
  "property.value": "Value",
  "property.none": "No properties",
  "property.truncated": "Some Notion properties are unavailable in this view.",
  "property.empty": "—",
  "property.incomplete": "Incomplete in this import",
  "property.unsupported": "Unavailable in this import",
};

export const useNotionT = createNamespaceT("knowledge_integrate_notion", enNotionMessages);
