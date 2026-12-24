import type { ReactElement } from "react";

import { useUiT } from "../i18n";
import { Switch } from "../ui/switch";
import { cn } from "../lib/cn";
import { widgetLabel } from "./label";
import type { WidgetDefinition, WidgetRenderProps } from "./types";

function SwitchEdit({
  value,
  onChange,
  onCommit,
  field,
  readOnly,
  controlRef,
}: WidgetRenderProps<boolean>): ReactElement {
  const t = useUiT();
  return (
    <Switch
      {...field?.controlProps}
      ref={controlRef}
      checked={Boolean(value)}
      disabled={readOnly}
      aria-label={widgetLabel(field, t("widget.toggle"))}
      onCheckedChange={(checked) => { onChange?.(checked); onCommit?.(); }}
    />
  );
}

function SwitchRead({
  value,
}: WidgetRenderProps<boolean>): ReactElement {
  const t = useUiT();
  return (
    <span className={cn("text-13", value ? "text-fg" : "text-fg-muted")}>
      {t(value ? "widget.on" : "widget.off")}
    </span>
  );
}

export const switchWidget = {
  edit: SwitchEdit,
  read: SwitchRead,
  cell: SwitchRead,
} satisfies WidgetDefinition<boolean>;

export const booleanToggleWidget = {
  edit: SwitchEdit,
  read: SwitchRead,
  cell: SwitchRead,
} satisfies WidgetDefinition<boolean>;
