# Record files

Storage contributes a **Files** group in Related on the record routes of types that
accept attachments: those whose resource metadata lists `storage.FileAttachment`
in `recordEdges`. `record_files` returns attachments only when the actor can read
the record and each file. The file keeps its own permissions; attaching it never
grants file access.

The interim policy gives each file a stored `home` and the closed permission
ladder. A bridge that depends on storage and the home type contributes that
home's read, comment, write and manage arrows in `permissions.extends.zed`.
`delete` and `share` remain derived from `manage` and sealed by `storage.E001`.
Direct file sharing uses `viewer`, `commenter`, `editor` and `manager`.

Attachment edges retain record references but no longer lend access through
reverse attachment queries. Record upload and binding behavior must be adapted
by the storage area package to populate the authored home; the framework wiring
does not restore the former attachment authorization scheme.

Upload lives on the group label through `render(context, label)` and
`PaneLabelPopover`. The group component owns one `useStorageUpload` instance
shared with the row drop target. The picker shows a drive select only when there
is a choice, plus the labelled Choose files input. Progress and retries stay below
the rows when the popover closes. `useVerb` includes the actor's upload permission
and view-as restrictions. A file row opens the file beside the record, in the File
drill-in, with the way back to Links; its link names the file's record page, which a
modified click follows.

The file page contributes `storage.File#groups/storage.attached-to`. Forward and
reverse reads share `FileAttachmentType`; the reverse read checks file access and
uses the shared record-reference projection to redact
unreadable targets. `RecordReferenceRow` resolves metadata-owned labels in one
bounded cached query per model and follows registered record routes; targets
without a route remain non-interactive.

Every record view has a File drill-in in its context aside
(`record#aside/storage.file`): one file, named by the address, in the storage
preview on the page `previewPage=<file>:<page>` names for it, with a link to the
file's own page. It takes references, so a `RecordReference` to a file (evidence
on a check, a fact on a question, a line in History) opens beside the view it
was pressed in. A form whose record has a file to read beside it declares the
header control under its model's `#chrome`:

```tsx
"<app>.<Model>#chrome": { "<app>.source-file": {
  requiredFields: ["source_file.id"], content: <FileBesideControl field="source_file" label="Document" />,
} },
```

The control opens the file, and on a first visit to a record opens it by itself
unless the address already names an aside tab. The choice is in the address, so
it holds across the form's tabs and ends when the person picks another aside
tab. `previewPage` is a record search key: another record starts without it.

`StoragePage` owns URL navigation and composes `StorageExplorer` (the shared
`ScopedExplorerPane` and lazy folder reads), `StorageListContent` (list scope,
uploads and bulk actions), and `FilePreviewFrame` (preview, inline Details and
the shell's Download/Trash control band, reading its own file). Upload state survives list/record
navigation, and the shared explorer keeps its mounted tree and selection.

A file's removal is the trash. The `files` resource declares `delete=False`;
clients use the shared `trash_record` and `restore_record` verbs, both gated by
the file's `delete` permission. Trashing keeps the row and backend bytes.
For model callers, `File.delete()` moves the file to the trash and `File.purge()`
permanently removes it. Folders retain their resource delete surface.

Folders compose the native hierarchy and transferable ownership, scoped to their
drive. Files, folders and FileAttachment edges retain changeset history; a merge
can restore an attachment's former target without moving the file's bytes.
Ready files keep their verified content identity through ordinary model and
collection writes. Filename and metadata can continue to change. External
indexing is the native exception for storage that owns a mutable source key.
It emits `file_content_replacing` under the File row lock before replacing
bytes, so dependent owners can invalidate evidence in the same transaction.
