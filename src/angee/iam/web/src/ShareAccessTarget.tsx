import * as React from "react";
import { modelLabelSegment, useModelMetadata } from "@angee/metadata";
import {
  Button, RelationPicker, SectionHeading, Select,
  relationFieldInfoForResource, titleCase, useRelationPickerOptions,
} from "@angee/ui";

import { ShareAccessDialog, useShareTargets, type FixedAccessRecipient } from "./ShareAccess";
import { useIamT } from "./i18n";

interface ShareTarget {
  model: string;
  id: string;
  label?: string;
}

/** Discover declared roles through metadata and use the native relation search for readable records. */
export function ShareAccessTarget({ recipient, current }: {
  recipient: FixedAccessRecipient;
  current?: { type: string; id: string };
}): React.ReactElement | null {
  const t = useIamT();
  const shareable = useShareTargets(recipient);
  const currentModel = shareable.find((resource) => resource.resourceType === current?.type);
  const options = shareable.filter((resource) => resource.roots.list)
    .map((resource) => ({ value: resource.modelLabel, label: titleCase(modelLabelSegment(resource.modelLabel)) }))
    .sort((left, right) => left.label.localeCompare(right.label) || left.value.localeCompare(right.value));
  const currentId = current?.id;
  const [model, setModel] = React.useState("");
  if (!currentModel && options.length === 0) return null;
  return <section className="grid gap-2">
    <SectionHeading label={t("shareTarget.chooseTarget")} />
    {currentModel && currentId ? <div>
      <ShareTargetButton key={currentId} target={{ model: currentModel.modelLabel, id: currentId }}
        recipient={recipient}>{t("shareTarget.shareCurrent")}</ShareTargetButton>
    </div> : null}
    {options.length > 0 ? <div className="grid min-w-0 gap-2 sm:grid-cols-2">
      <Select aria-label={t("shareTarget.targetType")} placeholder={t("shareTarget.targetType")}
        options={options} value={model} onValueChange={(value) => setModel(value ?? "")} />
      {model ? <GrantRecordPicker key={model} model={model} recipient={recipient} /> : null}
    </div> : null}
  </section>;
}

function GrantRecordPicker({ model, recipient }: { model: string; recipient: FixedAccessRecipient }): React.ReactElement {
  const t = useIamT();
  const metadata = useModelMetadata(model);
  const relation = React.useMemo(() => relationFieldInfoForResource(model, metadata), [model, metadata]);
  const [id, setId] = React.useState("");
  const picker = useRelationPickerOptions(relation, { value: id, includeArchived: true });
  const selected = picker.options.find((option) => option.value === id);
  return <div className="grid gap-2">
    <RelationPicker aria-label={t("shareTarget.targetRecord")} placeholder={t("shareTarget.chooseRecord")}
      value={id} options={picker.options} onChange={setId} onOpenChange={picker.onOpenChange}
      onSearchChange={picker.onSearchChange} searchState={picker.searchState} />
    {id ? <ShareTargetButton key={id} target={{ model, id, label: selected?.label }} recipient={recipient}>
      {t("shareTarget.manageRecord")}
    </ShareTargetButton> : null}
  </div>;
}
function ShareTargetButton({ target, recipient, children }: {
  target: ShareTarget;
  recipient: FixedAccessRecipient;
  children: React.ReactNode;
}): React.ReactElement {
  const [open, setOpen] = React.useState(false);
  return <ShareAccessDialog open={open} onOpenChange={setOpen}
    trigger={<Button type="button" size="sm" variant="secondary">{children}</Button>}
    resource={target.model} targetIds={[target.id]} label={target.label} recipient={recipient} />;
}
