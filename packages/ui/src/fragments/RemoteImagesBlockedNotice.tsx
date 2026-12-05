import type { ReactElement } from "react";

import { useUiT } from "../i18n";
import { cn } from "../lib/cn";
import { Button } from "../ui/button";

export interface RemoteImagesBlockedNoticeProps {
  className?: string;
  /** Whether this document's one-time reader action has loaded its remote images. */
  loaded: boolean;
  onLoad: () => void;
}

/** One document-level privacy notice and action for rendered content whose
 * cross-origin images are withheld until the reader asks for them.
 * @kind fragment
 */
export function RemoteImagesBlockedNotice({
  className,
  loaded,
  onLoad,
}: RemoteImagesBlockedNoticeProps): ReactElement {
  const t = useUiT();
  const message = loaded ? t("remoteImages.loaded") : t("remoteImages.blocked");
  const action = loaded ? t("remoteImages.loadedAction") : t("remoteImages.load");
  return (
    <div className={cn("flex flex-wrap items-center gap-2 px-3 py-1.5 text-12", className)}>
      <span className="min-w-0 flex-1" role="status" aria-live="polite" aria-atomic="true">
        {message}
      </span>
      <Button
        type="button"
        size="sm"
        variant="secondary"
        aria-disabled={loaded || undefined}
        onClick={loaded ? undefined : onLoad}
      >
        {action}
      </Button>
    </div>
  );
}
