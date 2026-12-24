// English fallback strings for the notes stream. The host runtime owns the
// active translations; these are the defaults used when a key is missing.

import { createNamespaceT } from "@angee/ui/i18n";

export const enKnowledgeMessagingMessages: Record<string, string> = {
  "notes.heading": "Notes",
  "notes.loading": "Loading notes",
  "notes.empty": "No notes yet.",
  "notes.prompt": "Add note",
  "notes.add": "Add note",
  "notes.added": "Note added.",
  "notes.savedEarlier": "An earlier version of this note was already saved.",
  "notes.saveLost": "No answer came back, so the note may have been saved. Saving again from this page saves it once.",
  "notes.bodyRequired": "Write a note before posting.",
  "notes.createError": "Could not create the note.",
  "notes.loadError": "Could not load the notes.",
  "notes.vaultError": "Could not reach the notes vault.",
};

/** A translator bound to the `knowledge_messaging` namespace, falling back to the bundled English. */
export const useKnowledgeMessagingT = createNamespaceT("knowledge_messaging", enKnowledgeMessagingMessages);
