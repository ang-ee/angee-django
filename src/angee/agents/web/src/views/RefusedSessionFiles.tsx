import * as React from "react";
import { useAuthoredQuery } from "@angee/refine";
import { Alert } from "@angee/ui";

import { RefusedSessionFilesDocument, SESSION_RECORDER_MODEL } from "../documents";
import { useAgentsT } from "../i18n";

const SHOWN = 5;

/** Name the files an import refused: storage reports them as uploaded, which they are. */
export function RefusedSessionFiles(): React.ReactElement | null {
  const t = useAgentsT();
  const query = useAuthoredQuery(RefusedSessionFilesDocument, {}, {
    models: [SESSION_RECORDER_MODEL], errorNotification: false,
  });
  const files = (query.data?.session_recorders ?? []).flatMap((recorder) =>
    (recorder.refused_files ?? []).map((file, index) => ({ ...file, key: `${recorder.id}:${index}` })));
  if (files.length === 0) return null;
  return (
    <Alert tone="warning" title={t("recorded.refused")}>
      <ul>
        {files.slice(0, SHOWN).map((file) => (
          <li key={file.key}>{t("recorded.refusedFile", { name: file.name || t("recorded.unnamedFile"), message: file.message })}</li>
        ))}
        {files.length > SHOWN ? <li>{t("recorded.refusedMore", { count: files.length - SHOWN })}</li> : null}
      </ul>
    </Alert>
  );
}
