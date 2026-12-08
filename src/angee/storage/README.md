# Record files

Storage contributes a **Files** group to records that declare a canonical
`storage/file.parent` relation in their policy. `record_files` checks record read,
then lists readable files at that parent. Its `can_upload` projection requires a
declared File parent and record write.

`File.parent` is a binding key. New files use their folder, drive, or canonical
record/message parent. Place files retain their owner; record and message files
are ownerless, with `created_by` retained as attribution. Storage drives disclose
through `visibility` (`private`, `workspace`, `signed_in`), gated by drive manage.
The image drive uses `signed_in` and writes no wildcard grants.

`file.occurrence(record)` requires file read and record
write. It creates or reuses an occurrence under that record. Another record
gets another File row sharing the same verified `Blob`, so adding an attachment
never extends the original file's audience. A draft upload supplies `record`;
there is no independent per-file visibility setting. `File.move(folder)` moves
a place occurrence with source manage and destination write; record occurrences
stay bound to their record. Ordinary saves and collection writers cannot reparent
files. Purging an occurrence retains shared bytes until their last reference.

Server ingestion also takes `record=...` on `File.objects.ingest_bytes` and
`ingest_stream`. It checks that record's write permission before entering storage's
named persistence scope and stores the record as the ownerless file's parent.
`File.objects.with_same_content(readable_files)` selects readable occurrences by
verified blob content hash, including across drives. A drive owns its physical
blob; matching bytes do not transfer permission between occurrences.

Upload lives on the group label through `render(context, label)` and
`PaneLabelPopover`. The group component owns one `useStorageUpload` instance
shared with the row drop target. The picker shows a drive select only when there
is a choice, plus the labelled Choose files input. Progress and retries stay below
the rows when the popover closes. `useVerb` includes the actor's upload permission
and view-as restrictions. A file row opens the file beside the record, in the File
drill-in, with the way back to Links; its link names the file's record page, which a
modified click follows.

The file page contributes `storage.File#groups/storage.attached-to`. Forward and
reverse reads share `FileType`; `file_occurrences` lists readable files sharing the Blob and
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
drive. Files and folders retain changeset history.
Ready files keep their verified content identity through ordinary model and
collection writes. Filename and metadata can continue to change. External
indexing is the native exception for storage that owns a mutable source key.
It emits `file_content_replacing` under the File row lock before replacing
bytes, so dependent owners can invalidate evidence in the same transaction.
