// @vitest-environment happy-dom

import { useState } from "react";
import { ModelMetadataProvider, schemaFieldMetadataFromDataResources } from "@angee/metadata";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, test, vi } from "vitest";

import { AppRuntimeProvider } from "../runtime";
import { LabeledDescriptorField } from "../views/form/DescriptorFieldList";
import { deserializeFormSpec } from "../views/form/form-spec";
import { jsonSchemaFieldsWidget } from "../views/form/json-schema";
import { defaultWidgets } from ".";
import { newFieldName, schemaFieldRows, schemaFromFieldRows, withNestedFieldRows } from "./jsonSchemaFields";
import { SchemaFieldRemovalProvider, type ConfirmSchemaFieldRemoval } from "./schema-field-removal";

const schema = {
  type: "object", additionalProperties: false, required: ["title"],
  properties: {
    title: { type: "string", minLength: 1, description: "Headline." },
    tags: { type: "array", items: { type: "string" } },
    meta: { type: "object" },
  },
};

test("an object schema reads as rows by each property's type", () => {
  expect(schemaFieldRows(schema)?.map(({ name, type, required }) => ({ name, type, required }))).toEqual([
    { name: "title", type: "text", required: true },
    { name: "tags", type: "textList", required: false },
    { name: "meta", type: "custom", required: false },
  ]);
  expect(schemaFieldRows(null)).toEqual([]);
  expect(schemaFieldRows({ type: "array" })).toBeNull();
});

test("rows write back unchanged, and a changed type drops the old constraints but keeps the description", () => {
  const rows = schemaFieldRows(schema)!;
  expect(schemaFromFieldRows(schema, rows)).toEqual(schema);
  const next = schemaFromFieldRows(schema, [{ ...rows[0]!, type: "integer", required: false }]);
  expect(next).toEqual({ type: "object", additionalProperties: false, required: [],
    properties: { title: { type: "integer", description: "Headline." } } });
  expect(schemaFromFieldRows(null, [{ name: "ok", type: "boolean", required: true }])).toEqual(
    { additionalProperties: false, type: "object", properties: { ok: { type: "boolean" } }, required: ["ok"] });
});

const nestedSchema = {
  type: "object", additionalProperties: false, required: ["items"],
  properties: {
    source: { type: "object", description: "Where it came from.", properties: { name: { type: "string" } }, required: ["name"] },
    items: { type: "array", minItems: 1, items: { type: "object", additionalProperties: false, required: ["title"], properties: {
      title: { type: "string" },
      author: { type: "object", properties: { name: { type: "string" },
        address: { type: "object", properties: { city: { type: "string" } } } } },
    } } },
  },
};

test("an object and a list of objects read as nested rows, and write back without loss", () => {
  const rows = schemaFieldRows(nestedSchema)!;
  expect(rows.map(({ name, type }) => [name, type])).toEqual([["source", "object"], ["items", "objectList"]]);
  expect(schemaFromFieldRows(nestedSchema, rows)).toEqual(nestedSchema);
  const items = schemaFieldRows(nestedSchema.properties.items.items, 2)!;
  expect(items.map(({ name, type }) => [name, type])).toEqual([["title", "text"], ["author", "object"]]);
  const author = schemaFieldRows(nestedSchema.properties.items.items.properties.author, 3)!;
  // The third table is the deepest: an object inside it stays custom and keeps its schema.
  expect(author.map(({ name, type }) => [name, type])).toEqual([["name", "text"], ["address", "custom"]]);
  expect(schemaFromFieldRows(nestedSchema.properties.items.items.properties.author, author))
    .toEqual({ ...nestedSchema.properties.items.items.properties.author, required: [] });
  // An object with no named properties stays custom: rows would close it.
  expect(schemaFieldRows({ type: "object", properties: { any: { type: "object" } } })![0]!.type).toBe("custom");
});

test("a nested row writes its table back into the object or the list's item, keeping its keywords", () => {
  const [source, items] = schemaFieldRows(nestedSchema)!;
  const added = withNestedFieldRows(source!, [...schemaFieldRows(source!.schema, 2)!, { name: "url", type: "text", required: false }]);
  expect(added.schema).toEqual({ ...nestedSchema.properties.source, properties: { name: { type: "string" }, url: { type: "string" } } });
  const emptied = withNestedFieldRows(items!, []);
  expect(emptied.schema).toEqual({ type: "array", minItems: 1,
    items: { type: "object", additionalProperties: false, required: [], properties: {} } });
});

test("a new field's name is one no field uses", () => {
  expect(newFieldName([{ name: "field_2", type: "text", required: true }])).toBe("field_3");
  expect(newFieldName([])).toBe("field_1");
});

function Harness({ onCommit }: { onCommit: () => void }) {
  const [value, setValue] = useState<unknown>(null);
  const Edit = jsonSchemaFieldsWidget.edit;
  return <><Edit value={value} onChange={setValue} onCommit={onCommit} field={{ label: "Output" }} />
    <output data-testid="value">{JSON.stringify(value)}</output></>;
}

test("adding a text field writes a required string property; a name commits once on blur and a repeated name is refused", () => {
  const commit = vi.fn();
  render(<Harness onCommit={commit} />);
  fireEvent.click(screen.getByRole("button", { name: "Add field" }));
  fireEvent.click(screen.getByRole("button", { name: "Add field" }));
  const [first, second] = screen.getAllByRole("textbox", { name: "Field name" }) as HTMLInputElement[];
  commit.mockClear();
  fireEvent.change(first!, { target: { value: "t" } });
  fireEvent.change(first!, { target: { value: "title" } });
  expect(commit).not.toHaveBeenCalled();
  fireEvent.blur(first!);
  expect(commit).toHaveBeenCalledTimes(1);
  expect(JSON.parse(screen.getByTestId("value").textContent!)).toEqual({ additionalProperties: false, type: "object",
    properties: { title: { type: "string" }, field_2: { type: "string" } }, required: ["title", "field_2"] });
  fireEvent.change(second!, { target: { value: "title" } });
  fireEvent.blur(second!);
  expect(second!.value).toBe("field_2");
  expect(commit).toHaveBeenCalledTimes(1);
});

test("the read view tables each field with its type and whether it is required; another shape reads as JSON", () => {
  const Read = jsonSchemaFieldsWidget.read;
  const { unmount } = render(<Read value={{ type: "object", required: ["title"],
    properties: { title: { type: "string" }, tags: { type: "array", items: { type: "string" } }, data: { type: "object" } } }} readOnly />);
  const rows = screen.getAllByRole("row").slice(1).map((row) => row.textContent);
  expect(rows).toEqual(["titleText, required", "tagsList of text", "dataCustom"]);
  unmount();
  render(<Read value={["not", "a", "schema"]} readOnly />);
  expect(screen.queryByRole("table")).toBeNull();
  expect(screen.getByText(/"not"/)).toBeTruthy();
});

test("the read view's value column is headed by widgetOptions.valueLabel and reads text plainly", () => {
  const Read = jsonSchemaFieldsWidget.read;
  render(<Read value={{ type: "object", properties: { title: { type: "string" } } }} row={{ fallback: { title: "None yet" } }}
    field={{ widgetOptions: { valueField: "fallback", valueLabel: "If no answer" } }} readOnly />);
  expect(screen.getByRole("columnheader", { name: "If no answer" })).toBeTruthy();
  expect(screen.getByRole("cell", { name: "None yet" })).toBeTruthy();
});

const configSpec = { type: "object", properties: {
  output: { type: "object", widget: "jsonSchemaFields", widgetOptions: { valueField: "fallback" } },
  fallback: { type: "object", widget: "json" },
} };
const schemaWidgets = { ...defaultWidgets, jsonSchemaFields: jsonSchemaFieldsWidget };

function ObjectHarness({ confirm }: { confirm?: ConfirmSchemaFieldRemoval }) {
  const [value, setValue] = useState<unknown>({
    output: { type: "object", additionalProperties: false, required: ["title"], properties: { title: { type: "string" } } },
    fallback: { title: "Untitled" },
  });
  const fields = deserializeFormSpec(configSpec, schemaWidgets);
  const object = <LabeledDescriptorField field={{ name: "config", label: "Config", widget: "object",
    objectTemplate: fields.filter((field) => field.name === "output") }} value={value} onChange={setValue} />;
  return <ModelMetadataProvider metadata={schemaFieldMetadataFromDataResources([])}>
    <AppRuntimeProvider runtime={{ widgets: schemaWidgets }}>
      {confirm ? <SchemaFieldRemovalProvider confirm={confirm}>{object}</SchemaFieldRemovalProvider> : object}
      <output data-testid="config">{JSON.stringify(value)}</output>
    </AppRuntimeProvider>
  </ModelMetadataProvider>;
}

const config = () => JSON.parse(screen.getByTestId("config").textContent!) as {
  output: { properties: Record<string, unknown>; required: string[] }; fallback: Record<string, unknown> };

test("a value field from widgetOptions shows as a column; rename and edits write the schema and the sibling together", async () => {
  render(<ObjectHarness />);
  const value = await screen.findByRole("textbox", { name: "Value of title" }) as HTMLInputElement;
  expect(value.value).toBe("Untitled");
  expect(screen.getByText("The values match the fields.")).toBeTruthy();
  fireEvent.change(value, { target: { value: "Morning one-pager" } });
  expect(config().fallback).toEqual({ title: "Morning one-pager" });
  const name = screen.getByRole("textbox", { name: "Field name" });
  fireEvent.change(name, { target: { value: "headline" } });
  fireEvent.blur(name);
  expect(Object.keys(config().output.properties)).toEqual(["headline"]);
  expect(config().fallback).toEqual({ headline: "Morning one-pager" });
  fireEvent.change(screen.getByRole("textbox", { name: "Value of headline" }), { target: { value: "" } });
  fireEvent.click(screen.getByRole("button", { name: "Add field" }));
  expect(screen.getByText(/^The values do not match the fields/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Edit as JSON" }));
  expect(screen.getByLabelText("Values")).toBeTruthy();
});

test("a host confirms a removal; declining keeps the field and its value", async () => {
  const confirm = vi.fn<ConfirmSchemaFieldRemoval>().mockResolvedValueOnce(false).mockResolvedValueOnce(true);
  render(<ObjectHarness confirm={confirm} />);
  const remove = await screen.findByRole("button", { name: "Remove title" });
  fireEvent.click(remove);
  await waitFor(() => expect(confirm).toHaveBeenCalledWith("title", "config.output"));
  expect(config().fallback).toEqual({ title: "Untitled" });
  fireEvent.click(remove);
  await waitFor(() => expect(config().output.properties).toEqual({}));
  expect(config().fallback).toEqual({});
});

function NestedHarness() {
  const [value, setValue] = useState<unknown>(nestedSchema);
  const Edit = jsonSchemaFieldsWidget.edit;
  return <><Edit value={value} onChange={setValue} field={{ label: "Output" }} />
    <output data-testid="nested">{JSON.stringify(value)}</output></>;
}

test("an object row edits its own fields in a nested table, three tables deep at most", () => {
  render(<NestedHarness />);
  const items = screen.getByRole("group", { name: "Fields of items" });
  expect(screen.getByRole("group", { name: "Fields of author" })).toBeTruthy();
  expect(screen.queryByRole("group", { name: "Fields of address" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Add field to items" }));
  const written = JSON.parse(screen.getByTestId("nested").textContent!) as typeof nestedSchema;
  expect(Object.keys(written.properties.items.items.properties)).toEqual(["title", "author", "field_3"]);
  expect(written.properties.items.minItems).toBe(1);
  expect(items).toBeTruthy();
});

test("the read view shows an object's fields beneath its type", () => {
  const Read = jsonSchemaFieldsWidget.read;
  render(<Read value={nestedSchema} readOnly />);
  expect(screen.getAllByRole("table")).toHaveLength(4);
  expect(screen.getByText("List of objects, required")).toBeTruthy();
});
