import { defineBaseAddon } from "@angee/app";

import { enKnowledgeMessagingMessages } from "./i18n";

export { RecordNotesStream, recordNotesTab, type RecordNotesStreamProps, type RecordNotesTabOptions } from "./RecordNotesStream";

export default defineBaseAddon({
  id: "knowledge_messaging",
  i18n: { knowledge_messaging: enKnowledgeMessagingMessages },
});
