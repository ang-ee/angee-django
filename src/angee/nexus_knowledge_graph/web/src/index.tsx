import { defineBaseAddon } from "@angee/app";
import { GRAPH_MODES } from "@angee/nexus";

import { EvidenceGraph } from "./EvidenceGraph";
import { enEvidenceMessages, useEvidenceT } from "./i18n";

function EvidenceLabel() {
  const t = useEvidenceT();
  return <>{t("mode")}</>;
}

export default defineBaseAddon({
  id: "nexus-knowledge-graph",
  i18n: { "nexus-knowledge-graph": enEvidenceMessages },
  containers: {
    [GRAPH_MODES]: {
      "nexus-knowledge-graph.evidence": {
        content: { label: <EvidenceLabel />, component: EvidenceGraph },
      },
    },
  },
});
