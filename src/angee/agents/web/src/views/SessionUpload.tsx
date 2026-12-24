import * as React from "react";
import { useAuthoredMutation } from "@angee/refine";
import { useStorageUpload, type StorageUpload } from "@angee/storage";
import { errorMessage, FilePickerButton, Glyph, useActionOutcomeMutation, useActionResultRun, useEnumOptions, useToast } from "@angee/ui";
import type { ActionFieldName } from "@angee/gql/console/actions";

import { AGENT_SESSION_MODEL, EnsureSessionUploadTarget, SESSION_RECORDER_MODEL } from "../documents";
import { useAgentsT } from "../i18n";

/** Storage's upload ceiling. A larger file is refused only after it was sent, so name it before. */
const UPLOAD_LIMIT_MB = 64;
const UPLOAD_LIMIT_BYTES = UPLOAD_LIMIT_MB * 1024 * 1024;

export interface SessionUpload {
  uploads: StorageUpload;
  upload: (backend: string, files: readonly File[]) => void;
}

/** Upload into the caller's own recorder drive, then import what arrived. */
export function useSessionUpload(): SessionUpload {
  const t = useAgentsT();
  const toast = useToast();
  const [ensureTarget] = useAuthoredMutation(EnsureSessionUploadTarget);
  const settle = useActionResultRun();
  const [importSessions] = useActionOutcomeMutation<ActionFieldName>("import_recorded_sessions", {
    invalidateModels: [AGENT_SESSION_MODEL, SESSION_RECORDER_MODEL], errorNotification: false,
  });
  const uploads = useStorageUpload({
    onUploaded: (files, recorderId) => {
      if (files.length > 0 && typeof recorderId === "string") void settle(() => importSessions(recorderId));
    },
  });
  const start = async (backend: string, files: readonly File[]): Promise<void> => {
    const refused = files.filter((file) => file.size > UPLOAD_LIMIT_BYTES);
    if (refused.length > 0) {
      toast.danger({ title: t("recorded.tooLarge", { names: refused.map((file) => file.name).join(", "), limit: UPLOAD_LIMIT_MB }) });
    }
    const accepted = files.filter((file) => file.size <= UPLOAD_LIMIT_BYTES);
    if (accepted.length === 0) return;
    try {
      const target = (await ensureTarget({ backend_class: backend }))?.ensure_session_upload_target;
      if (target) uploads.upload(accepted, { driveId: target.drive_id }, target.recorder_id);
    } catch (error) {
      toast.danger({ title: errorMessage(error, t("recorded.uploadFailed")) });
    }
  };
  return { uploads, upload: (backend, files) => { void start(backend, files); } };
}

/** One upload verb per installed tool. */
export function SessionUploadButtons({ upload }: Pick<SessionUpload, "upload">): React.ReactElement {
  const t = useAgentsT();
  return <>{useSessionTools().map((tool) => (
    <FilePickerButton key={tool.value} size="sm" accept=".jsonl,.zip" label={t("recorded.upload", { tool: tool.label })}
      onFiles={(files) => upload(tool.value, files)}>
      <Glyph name="upload" />{t("recorded.upload", { tool: tool.label })}
    </FilePickerButton>
  ))}</>;
}

/** The installed recorder backends, without the placeholder that reads nothing. */
export function useSessionTools(): readonly { value: string; label: string }[] {
  const options = useEnumOptions(SESSION_RECORDER_MODEL, "backend_class");
  return React.useMemo(() => options.filter((option) => option.value !== "none")
    .map((option) => ({ value: option.value, label: String(option.label) })), [options]);
}
