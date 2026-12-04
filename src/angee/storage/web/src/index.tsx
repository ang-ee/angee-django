/// <reference path="./previews/assets.d.ts" />
import type { BaseAddonRoute } from "@angee/app";
import { defineBaseAddon, resourcePageRoutes, type MenuDeclarations } from "@angee/app";
import { Tab, useRecordChromeContext, useRouteSearch } from "@angee/ui";
import { lazyRouteComponent } from "@tanstack/react-router";
import { ArchiveRestore, Download, HardDrive, Image, Pencil, Upload } from "lucide-react";

import { enStorageMessages } from "./i18n";
import { fileAttachedToGroup } from "./FileAttachedToPane";
import { FILE_BESIDE_TAB, fileBesideTab } from "./FileBeside";
import { recordFilesGroup } from "./RecordFilesPane";
import { FILE_PREVIEW_PAGE_PARAM, FileRecordPreview, filePreviewPageFromSearch } from "./views/FilePreview";
import { storagePreviews } from "./previews";
import { ChangeFileVisibilityAction, DownloadFileAction, fileForm } from "./views/file-form";
import { folderForm } from "./views/folder-form";

const STORAGE_ID = "storage";

const storageRoutes: readonly BaseAddonRoute[] = [
  ...resourcePageRoutes("storage.files", "/storage", lazyRouteComponent(() => import("./views/StoragePage"), "StoragePage"), "storage.File", { detailName: "storage.file", menu: STORAGE_ID }),
  {
    // The drives/backends admin. A static `/storage/settings` outranks the
    // `/storage/$id` file route, so it is a sibling, not a file id. Its chrome
    // resolves from the menu child that references it.
    name: "storage.settings",
    path: "/storage/settings",
    component: lazyRouteComponent(() => import("./views/StorageSettingsPage"), "StorageSettingsPage"),
  },
];

const storageMenu: MenuDeclarations = {
  [STORAGE_ID]: { label: "Files", icon: "files", route: "storage.files" },
  "storage.files": { label: "Files", icon: "files", route: "storage.files", parent: STORAGE_ID },
  "storage.settings": { label: "Settings", icon: "drive", route: "storage.settings", parent: STORAGE_ID },
};

// Glyphs the browser reaches for that the base registry doesn't carry; `file`,
// `files`, and `trash` already live there.
const storage = defineBaseAddon({
  id: STORAGE_ID,
  routes: storageRoutes,
  menus: storageMenu,
  forms: { "storage.File": fileForm, "storage.Folder": folderForm },
  containers: {
    "storage.File#actions": {
      "storage.download": {
        requiredFields: ["url", "filename", "is_trashed"],
        content: <DownloadFileAction />,
      },
    },
    "storage.File#actions-menu": {
      "storage.change-visibility": {
        requiredFields: ["permissions", "visibility"],
        content: <ChangeFileVisibilityAction />,
      },
    },
    "storage.File#sections": {
      "storage.file-preview": {
        sequence: 10,
        content: <Tab id="preview" label={{ namespace: "storage", key: "preview.label", fallback: enStorageMessages["preview.label"] }}><FilePreviewSection /></Tab>,
      },
    },
    // One file beside any record: where a link to a file opens, and what a form's own file control opens.
    "record#aside": { [FILE_BESIDE_TAB]: fileBesideTab },
    // The Links tab's Files group, on types whose schema lets a record carry attachments.
    "related#groups": { "storage.files": recordFilesGroup },
    "storage.File#groups": { "storage.attached-to": fileAttachedToGroup },
  },
  i18n: { storage: enStorageMessages },
  // The page a file is open on is that record view's own detail: another record starts without it.
  recordSearchKeys: [FILE_PREVIEW_PAGE_PARAM],
  // Upload-task stages the framework vocabulary does not name; done and failed are framework words.
  statusTones: { hashing: "warning", uploading: "warning", finalizing: "warning", deduped: "success" },
  icons: {
    drive: HardDrive,
    image: Image,
    download: Download,
    restore: ArchiveRestore,
    edit: Pencil,
    upload: Upload,
  },
  // Rich file renderers (PDF, media, HEIC) contributed to `PreviewPane`.
  previews: storagePreviews,
});

export { useStorageUpload } from "./data/use-upload";
export { useDrivePicker } from "./data/use-drive-picker";
export { recordFilesGroup } from "./RecordFilesPane";
export { FileBesideControl } from "./FileBeside";
export { FileRecordPreview } from "./views/FilePreview";
export type { StorageUpload, UploadedFile, UploadTarget, UploadTask } from "./data/use-upload";
export { StorageUploadTasks } from "./views/StorageUploadTasks";
export { useStorageT } from "./i18n";

export default storage;


function FilePreviewSection() {
  const record = useRecordChromeContext();
  const search = useRouteSearch();
  const page = filePreviewPageFromSearch(search, record.recordId);
  return <div className="h-[65vh] min-h-80"><FileRecordPreview id={record.recordId} page={page} /></div>;
}
