import * as React from "react";
import type { Meta, StoryObj } from "@storybook/react-vite";
import { AppRuntimeProvider, LabeledDescriptorField, SchemaFieldRemovalProvider, defaultWidgets, deserializeFormSpec } from "@angee/ui";
import { jsonSchemaFieldsWidget } from "@angee/ui/views/json-schema";

// `widgetOptions.valueField` names the sibling that holds one value per field: here, a fallback answer.
const widgets = { ...defaultWidgets, jsonSchemaFields: jsonSchemaFieldsWidget };
const fields = deserializeFormSpec({ type: "object", properties: {
  output: { type: "object", title: "Output", widget: "jsonSchemaFields", widgetOptions: { valueField: "fallback" } },
} }, widgets);

// An object row and a list of objects each edit their own fields in a nested table, three tables deep at most.
const nestedOutput = { type: "object", additionalProperties: false, required: ["items"], properties: {
  items: { type: "array", items: { type: "object", additionalProperties: false, required: ["title", "url"], properties: {
    title: { type: "string" }, url: { type: "string" }, published_at: { type: "string" },
    source: { type: "object", additionalProperties: false, required: ["name"], properties: { name: { type: "string" } } },
  } } },
  sources_failed: { type: "integer" },
} };

function JsonSchemaFieldsWithValues({ confirmRemoval, nested }: { confirmRemoval: boolean; nested: boolean }): React.ReactElement {
  const [value, setValue] = React.useState<unknown>(nested ? { output: nestedOutput, fallback: {} } : {
    output: { type: "object", additionalProperties: false, required: ["title", "markdown"], properties: {
      title: { type: "string", minLength: 1, maxLength: 120 }, markdown: { type: "string" } } },
    fallback: { title: "Morning one-pager (not written)", markdown: "The writer gave no answer." },
  });
  const field = <LabeledDescriptorField field={{ name: "config", label: "Settings", widget: "object", objectTemplate: fields }}
    value={value} onChange={setValue} />;
  return <AppRuntimeProvider runtime={{ widgets }}><div className="grid w-[36rem] gap-4">
    {confirmRemoval
      ? <SchemaFieldRemovalProvider confirm={(name) => window.confirm(`A later step uses ${name}. Remove it?`)}>{field}</SchemaFieldRemovalProvider>
      : field}
    <pre className="rounded-6 bg-inset p-3 text-12">{JSON.stringify(value, null, 2)}</pre>
  </div></AppRuntimeProvider>;
}

const meta = {
  title: "Widgets/JsonSchemaFields",
  component: JsonSchemaFieldsWithValues,
  parameters: { layout: "centered" },
  args: { confirmRemoval: false, nested: false },
} satisfies Meta<typeof JsonSchemaFieldsWithValues>;
export default meta;

export const ValueColumn: StoryObj<typeof meta> = {};
export const ConfirmRemoval: StoryObj<typeof meta> = { args: { confirmRemoval: true } };
export const NestedObjects: StoryObj<typeof meta> = { args: { nested: true } };
