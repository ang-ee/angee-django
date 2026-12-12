import { useMemo, type ReactElement } from "react";

import { useSchemaFieldMetadata } from "@angee/metadata";

import { useUiT } from "../i18n";
import { modelDisplayLabel } from "../lib/labels";
import { Code } from "../ui/code";
import { Combobox } from "../ui/combobox";
import { widgetControlPresentationProps } from "../ui/widget-control";
import { widgetLabel } from "./label";
import type { WidgetControlProps, WidgetDefinition, WidgetRenderProps } from "./types";

/** One model a model-label column can name: its readable name and its canonical `app.Model` label. */
interface ModelChoice {
  value: string;
  name: string;
}

const NONE = "";

/** Every model the app's metadata knows, by readable name; the stored value is the canonical label. */
function useModelChoices(): readonly ModelChoice[] {
  const metadata = useSchemaFieldMetadata();
  return useMemo(
    () =>
      Object.entries(metadata.labels)
        .map(([value, model]) => ({ value, name: modelDisplayLabel(model, value) }))
        .sort((a, b) => a.name.localeCompare(b.name) || a.value.localeCompare(b.value)),
    [metadata],
  );
}

function matches(choice: ModelChoice | undefined, query: string): boolean {
  const normalized = query.trim().toLowerCase();
  if (!normalized) return true;
  return choice ? `${choice.name} ${choice.value}`.toLowerCase().includes(normalized) : false;
}

/**
 * The shared model picker: a searchable list of the app's models by readable name, with
 * `app.Model` beside each, storing the canonical label. Backend `ModelLabelField` columns
 * classify to this widget, so owners place `<Field name="subject_model" />` and never pick it.
 * A blank column offers "None" to clear it.
 */
function ModelLabelEdit({
  value,
  onChange,
  onCommit,
  field,
  readOnly,
  controlRef,
}: WidgetRenderProps<string>): ReactElement {
  const t = useUiT();
  const choices = useModelChoices();
  const { presentation, ...controlProps } = field?.controlProps ?? ({} as Partial<WidgetControlProps>);
  const sizing = widgetControlPresentationProps(presentation);
  const required = controlProps["aria-required"] === true;
  const byValue = useMemo(() => new Map(choices.map((choice) => [choice.value, choice])), [choices]);
  const items = useMemo(
    () => [...(required ? [] : [NONE]), ...choices.map((choice) => choice.value)],
    [choices, required],
  );
  const selected = value ? value : required ? null : NONE;

  return (
    <Combobox.Root
      items={items}
      value={selected}
      readOnly={readOnly}
      onValueChange={(next) => {
        onChange?.(next ?? NONE);
        onCommit?.();
      }}
      filter={(item, query) => (item === NONE ? !query.trim() : matches(byValue.get(item), query))}
    >
      <Combobox.Trigger
        ref={controlRef}
        {...controlProps}
        aria-label={widgetLabel(field, t("modelLabel.label"))}
        presentation={presentation}
        invalid={controlProps["aria-invalid"] === true}
        readOnly={readOnly}
      >
        <Combobox.Value>
          {(current) => {
            const key = String(current ?? NONE);
            if (!key) return widgetLabel(field, t("modelLabel.select"));
            return byValue.get(key)?.name ?? key;
          }}
        </Combobox.Value>
        <Combobox.Icon />
      </Combobox.Trigger>
      <Combobox.Popup size={sizing.size}>
        <Combobox.Search />
        <Combobox.List>
          {(item: string) => {
            if (item === NONE) {
              return (
                <Combobox.Item key=":none" value={NONE} size={sizing.size}>
                  <Combobox.ItemText>{t("modelLabel.none")}</Combobox.ItemText>
                  <Combobox.ItemIndicator />
                </Combobox.Item>
              );
            }
            const choice = byValue.get(item);
            if (!choice) return null;
            return (
              <Combobox.Item key={choice.value} value={choice.value} size={sizing.size}>
                <Combobox.ItemText>
                  {choice.name} <Code tone="muted">{choice.value}</Code>
                </Combobox.ItemText>
                <Combobox.ItemIndicator />
              </Combobox.Item>
            );
          }}
        </Combobox.List>
        <Combobox.Empty />
      </Combobox.Popup>
    </Combobox.Root>
  );
}

/** Read-only: the model's readable name, looked up once per value; a label the app does not know shows as stored. */
function ModelLabelRead({ value }: WidgetRenderProps<string>): ReactElement {
  const metadata = useSchemaFieldMetadata();
  const model = value ? metadata.labels[value] : undefined;
  return <span className="text-13 text-fg">{value ? (model ? modelDisplayLabel(model, value) : value) : ""}</span>;
}

export const modelLabelWidget = {
  edit: ModelLabelEdit,
  read: ModelLabelRead,
  cell: ModelLabelRead,
} satisfies WidgetDefinition<string>;
