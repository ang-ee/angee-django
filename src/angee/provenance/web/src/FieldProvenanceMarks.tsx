import { useCallback, useMemo } from "react";
import { useAuthoredQuery } from "@angee/refine";
import { useModelMetadata } from "@angee/metadata";
import {
  useRecordChromeContext,
  useRecordFieldMarks,
  useChatter,
  type RecordFieldMark,
} from "@angee/ui";

import { FieldProvenanceDocument, type FieldProvenance } from "./documents.console";
import { useProvenanceT, type ProvenanceT } from "./i18n";

/**
 * Only a value a machine read and nobody confirmed warns. A person's, a rule's and a document's value
 * each did their job, and a warning on them would teach people to ignore warnings.
 */
function markTone(provenance: FieldProvenance): RecordFieldMark["tone"] {
  return provenance.source_kind === "EXTRACTION" ? "warning" : "neutral";
}

/** Publish statement-owned provenance into the one shared form-field decoration surface. */
export function FieldProvenanceMarks() {
  const { canonicalResource, dataProviderName, recordId } = useRecordChromeContext();
  const hasHistory = Boolean(useModelMetadata(canonicalResource)?.resource.history);
  const { setActiveTab, setCollapsed } = useChatter();
  const t = useProvenanceT();
  const revealChangeset = useCallback((changeset: string) => {
    setActiveTab("provenance.history", { target: changeset, focus: "changeset" });
    setCollapsed(false);
  }, [setActiveTab, setCollapsed]);
  const query = useAuthoredQuery(
    FieldProvenanceDocument,
    { model: canonicalResource, id: recordId },
    {
      ...(dataProviderName !== undefined ? { dataProviderName } : {}),
      models: [canonicalResource],
      records: [{ model: canonicalResource, id: recordId }],
    },
  );
  const publications = useMemo(() => [{
    model: canonicalResource,
    id: recordId,
    marks: (query.data?.field_provenance ?? []).map((provenance) => provenanceMark(provenance, t, hasHistory ? revealChangeset : undefined)),
  }], [canonicalResource, hasHistory, query.data?.field_provenance, recordId, revealChangeset, t]);
  useRecordFieldMarks(publications);
  return null;
}

function provenanceMark(provenance: FieldProvenance, t: ProvenanceT, revealChangeset?: (id: string) => void): RecordFieldMark {
  const changeset = provenance.changeset_id;
  return {
    field: provenance.field,
    // Who or what set the value, in words: "Set by Anna", "By rule: …", "From the document".
    label: provenance.origin,
    tone: markTone(provenance),
    // What the value rests on, when its statement cites a record the reader may read: the question it was answered in, say.
    ...(provenance.cited ? { origin: t("fieldProvenance.basedOn", { label: provenance.cited.label }) } : {}),
    ...(changeset && revealChangeset ? { onReveal: () => revealChangeset(changeset) } : {}),
  };
}
