import * as React from "react";
import type { Meta, StoryObj } from "@storybook/react-vite";
import { LabeledDescriptorField, SchemaFieldRemovalProvider, defaultWidgets, deserializeFormSpec } from "@angee/ui";

// `widgetOptions.valueField` names the sibling that holds one value per field: here, a fallback answer.
const fields = deserializeFormSpec({ type: "object", properties: {
  output: { type: "object", title: "Output", widget: "jsonSchemaFields", widgetOptions: { valueField: "fallback" } },
} }, defaultWidgets);

function JsonSchemaFieldsWithValues({ confirmRemoval }: { confirmRemoval: boolean }): React.ReactElement {
  const [value, setValue] = React.useState<unknown>({
    output: { type: "object", additionalProperties: false, required: ["title", "markdown"], properties: {
      title: { type: "string", minLength: 1, maxLength: 120 }, markdown: { type: "string" } } },
    fallback: { title: "Morning one-pager (not written)", markdown: "The writer gave no answer." },
  });
  const field = <LabeledDescriptorField field={{ name: "config", label: "Settings", widget: "object", objectTemplate: fields }}
    value={value} onChange={setValue} />;
  return <div className="grid w-[36rem] gap-4">
    {confirmRemoval
      ? <SchemaFieldRemovalProvider confirm={(name) => window.confirm(`A later step uses ${name}. Remove it?`)}>{field}</SchemaFieldRemovalProvider>
      : field}
    <pre className="rounded-6 bg-inset p-3 text-12">{JSON.stringify(value, null, 2)}</pre>
  </div>;
}

const meta = {
  title: "Widgets/JsonSchemaFields",
  component: JsonSchemaFieldsWithValues,
  parameters: { layout: "centered" },
  args: { confirmRemoval: false },
} satisfies Meta<typeof JsonSchemaFieldsWithValues>;
export default meta;

export const ValueColumn: StoryObj<typeof meta> = {};
export const ConfirmRemoval: StoryObj<typeof meta> = { args: { confirmRemoval: true } };
