import { useModelMetadata, type DataResourceMetadata } from "@angee/metadata";
import { runActionResult } from "@angee/refine";
import { useActionOutcomeMutation, useBusyRun, useTrashRecord } from "@angee/ui";


export interface FileActions {
  busy: boolean;
  /** Confirm and move a file into the Trash; resolves whether it was trashed. */
  trash: (id: string, name?: string) => Promise<boolean>;
  /** Pull a file back out of the Trash; resolves whether it was restored. */
  restore: (id: string) => Promise<boolean>;
  /** Move a file into a folder by public id, or `null` for the root; resolves whether it moved. */
  move: (id: string, folder: string | null) => Promise<boolean>;
}

/**
 * The single-file lifecycle verbs (trash, restore, move) over the shared record
 * soft-delete verbs. Every verb resolves whether it completed and settles its
 * failures through `useBusyRun`'s `settle`, the verbs' one error surface. Renames
 * go through the record form's own update. Resource caches invalidate in the
 * owners; `onChanged` lets a caller refresh a separate authored view.
 */
export function useFileActions(
  options: { onChanged?: () => void } = {},
): FileActions {
  const { onChanged } = options;
  const metadata = useModelMetadata(FILE_MODEL);
  const resource = metadata?.resource ?? null;
  const trashRecord = useTrashRecord(resource);
  const [moveFile] = useActionOutcomeMutation("move_file", {
    dataProviderName: resource?.schemaName,
    invalidateModels: [FILE_MODEL],
    errorNotification: false,
  });
  const { busy, settle } = useBusyRun(onChanged);

  return {
    busy,
    trash: (id, name) =>
      settle(async () => {
        requireFileResource(resource);
        return trashRecord.trash(id, name);
      }, false),
    restore: (id) =>
      settle(async () => {
        requireFileResource(resource);
        return trashRecord.restore(id);
      }, false),
    move: (id, folder) =>
      settle(async () => {
        requireFileResource(resource);
        const outcome = await moveFile(id, { folder });
        if (!outcome) return false;
        runActionResult(outcome);
        return true;
      }, false),
  };
}

const FILE_MODEL = "storage.File";

function requireFileResource(
  resource: DataResourceMetadata | null,
): asserts resource is DataResourceMetadata {
  if (!resource) {
    throw new Error(`Resource metadata for "${FILE_MODEL}" is not available.`);
  }
}
