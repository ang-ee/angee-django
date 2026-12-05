import type { ReactElement } from "react";

import { useUiT } from "../i18n";
import { cn } from "../lib/cn";
import { Button } from "../ui/button";

export interface RemoteImagesBlockedNoticeProps {
  className?: string;
  onLoad: () => void;
}

/** One document-level privacy notice and action for rendered content whose
 * cross-origin images are withheld until the reader asks for them.
 * @kind fragment
 */
export function RemoteImagesBlockedNotice({
  className,
  onLoad,
}: RemoteImagesBlockedNoticeProps): ReactElement {
  const t = useUiT();
  return (
    <div className={cn("flex flex-wrap items-center gap-2 px-3 py-1.5 text-12", className)}>
      <span className="min-w-0 flex-1">{t("message.html.remoteImagesBlocked")}</span>
      <Button type="button" size="sm" variant="secondary" onClick={onLoad}>
        {t("message.html.loadRemoteImages")}
      </Button>
    </div>
  );
}
