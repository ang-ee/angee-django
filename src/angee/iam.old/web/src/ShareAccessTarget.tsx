import * as React from "react";
import { modelLabelSegment, useModelMetadata } from "@angee/metadata";
import {
  Button, RelationPicker, SectionHeading, Select,
  appLabelTitle, relationFieldInfoForResource, titleCase, useRelationPickerOptions,
} from "@angee/ui";

import { ShareAccessDialog, useShareTargets, type FixedAccessRecipient } from "./ShareAccess";
import { useIamT } from "./i18n";

/** Discover declared roles through metadata and use the native relation search for readable records.
 * The form reads in one row: record type, record, then the primary grant action. */
export function ShareAccessTarget({ recipient }: { recipient: FixedAccessRecipient }): React.ReactElement | null {
  const t = useIamT();
  const { shareable } = useShareTargets(recipient);
  const options = shareable.filter((resource) => resource.roots.list)
    .map((resource) => ({
      value: resource.modelLabel,
      label: titleCase(modelLabelSegment(resource.modelLabel)),
      group: appLabelTitle(resource.appLabel),
    }))
    .sort((left, right) => left.group.localeCompare(right.group)
      || left.label.localeCompare(right.label) || left.value.localeCompare(right.value));
  const [model, setModel] = React.useState("");
  if (options.length === 0) return null;
  return <section className="grid gap-2">
    <SectionHeading presentation="title" label={t("shareTarget.chooseTarget")} />
    <div className="grid min-w-0 items-start gap-2 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto]">
      <Select aria-label={t("shareTarget.targetType")} placeholder={t("shareTarget.targetType")}
        options={options} value={model} onValueChange={(value) => setModel(value ?? "")} />
      {model ? <GrantRecordPicker key={model} model={model} recipient={recipient} /> : <>
        <Select disabled aria-label={t("shareTarget.targetRecord")} placeholder={t("shareTarget.chooseRecord")} options={[]} />
        <GrantPending reason={t("shareTarget.chooseTypeFirst")} />
      </>}
    </div>
  </section>;
}

function GrantRecordPicker({ model, recipient }: { model: string; recipient: FixedAccessRecipient }): React.ReactElement {
  const t = useIamT();
  const metadata = useModelMetadata(model);
  const relation = React.useMemo(() => relationFieldInfoForResource(model, metadata), [model, metadata]);
  const [id, setId] = React.useState("");
  const picker = useRelationPickerOptions(relation, { value: id, includeArchived: true });
  const selected = picker.options.find((option) => option.value === id);
  return <>
    <RelationPicker aria-label={t("shareTarget.targetRecord")} placeholder={t("shareTarget.chooseRecord")}
      value={id} options={picker.options} onChange={setId} onOpenChange={picker.onOpenChange}
      onSearchChange={picker.onSearchChange} searchState={picker.searchState} />
    {id ? <ShareRecordButton key={id} model={model} id={id} label={selected?.label} recipient={recipient}
      variant="primary" size="md">{t("shareTarget.grant")}</ShareRecordButton>
      : <GrantPending reason={t("shareTarget.chooseRecordFirst")} />}
  </>;
}

/** The grant action before its target is complete: disabled, focusable, and saying why. */
function GrantPending({ reason }: { reason: string }): React.ReactElement {
  const t = useIamT();
  return <Button type="button" variant="primary" disabled focusableWhenDisabled disabledReason={reason}>
    {t("shareTarget.grant")}
  </Button>;
}

/** Open the canonical share dialog for one record with a fixed recipient. */
export function ShareRecordButton({ model, id, label, recipient, variant = "secondary", size = "sm", children }: {
  model: string;
  id: string;
  label?: string;
  recipient: FixedAccessRecipient;
  variant?: "primary" | "secondary";
  size?: "sm" | "md";
  children: React.ReactNode;
}): React.ReactElement {
  const [open, setOpen] = React.useState(false);
  return <ShareAccessDialog open={open} onOpenChange={setOpen}
    trigger={<Button type="button" size={size} variant={variant}>{children}</Button>}
    resource={model} targetIds={[id]} label={label} recipient={recipient} />;
}
