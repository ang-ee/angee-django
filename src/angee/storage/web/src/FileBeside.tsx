import {
  Button, CHATTER_TAB_SEARCH_KEY, Glyph, NavLink, PaneToolbar, relationValueId, routeSearchParam, useChatter,
  useRecordChromeContext, useResourceRecordHrefLookup, useRouteSearch, type ChatterTabContent, type ContainerChild,
} from "@angee/ui";
import { useCallback, useEffect, useRef, type ReactElement } from "react";

import { useStorageT } from "./i18n";
import { FileRecordPreview, filePreviewPageFromSearch } from "./views/FilePreview";

const FILE_MODEL = "storage.File";

/** The File drill-in's id in `record#aside`. */
export const FILE_BESIDE_TAB = "storage.file";

/**
 * The File drill-in: one file beside any record view, in the storage preview, on
 * the page the address names for it. It takes references, so a link to a file
 * opens here and the view it was pressed in stays.
 */
export const fileBesideTab: ContainerChild<ChatterTabContent> = {
  sequence: 45,
  content: {
    label: "File", icon: "file", panelClassName: "p-0", strip: false, fill: true, width: 45,
    target: { model: FILE_MODEL, references: true },
    render: (_context, selection) => selection?.target ? <FileBesidePane key={selection.target} id={selection.target} /> : null,
  },
};

function FileBesidePane({ id }: { id: string }): ReactElement {
  const t = useStorageT();
  const page = filePreviewPageFromSearch(useRouteSearch(), id);
  const href = useResourceRecordHrefLookup()(FILE_MODEL, id);
  return <>
    {href ? <PaneToolbar actions={
      <NavLink href={href} variant="inline" affordance="forward" className="text-12">{t("beside.openPage")}</NavLink>
    } /> : null}
    <div className="h-full min-h-80"><FileRecordPreview id={id} page={page} /></div>
  </>;
}

/**
 * A record-header control for a form whose record has a file to read beside it
 * (a scanned original, a signed copy). Declare it under the model's `#chrome`
 * with the relation's id in `requiredFields`:
 *
 *     "<app>.<Model>#chrome": { "<app>.source-file": {
 *       requiredFields: ["source_file.id"], content: <FileBesideControl field="source_file" /> } }
 *
 * Pressing it opens the file in the File drill-in. On a first visit to a record
 * it opens the file itself, unless the address already names a side-panel tab.
 * The choice is in the address, so it holds while the person moves between the
 * form's tabs and ends when they pick another side-panel tab.
 */
export function FileBesideControl({ field, label }: {
  /** The record's relation to its file. */
  field: string;
  /** The control's name for the person; "Show file" when omitted. */
  label?: string;
}): ReactElement | null {
  const t = useStorageT();
  const { record, recordId } = useRecordChromeContext();
  const { setActiveTab, setCollapsed } = useChatter();
  const fileId = relationValueId(record?.[field]);
  const named = Boolean(routeSearchParam(useRouteSearch(), CHATTER_TAB_SEARCH_KEY));
  const open = useCallback((replace: boolean) => {
    setActiveTab(FILE_BESIDE_TAB, { target: fileId, replace });
    setCollapsed(false);
  }, [fileId, setActiveTab, setCollapsed]);
  // The form's own default, once for each record and file.
  const offered = useRef("");
  useEffect(() => {
    const visit = `${recordId}:${fileId}`;
    if (!fileId || offered.current === visit) return;
    offered.current = visit;
    if (!named) open(true);
  }, [fileId, named, open, recordId]);
  if (!fileId) return null;
  const name = label ?? t("beside.show");
  return (
    <Button type="button" variant="ghost" size="iconSm" aria-label={name} title={name} onClick={() => open(false)}>
      <Glyph name="file" />
    </Button>
  );
}
