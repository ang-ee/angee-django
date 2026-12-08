// @vitest-environment happy-dom

import { useState } from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { expect, test, vi } from "vitest";

import { jsonSchemaFieldsWidget, newFieldName, schemaFieldRows, schemaFromFieldRows } from "./jsonSchemaFields";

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

test("the read view lists each field with its type and whether it is required; another shape reads as JSON", () => {
  const Read = jsonSchemaFieldsWidget.read;
  const { unmount } = render(<Read value={{ type: "object", required: ["title"],
    properties: { title: { type: "string" }, tags: { type: "array", items: { type: "string" } }, data: { type: "object" } } }} readOnly />);
  const items = screen.getAllByRole("listitem").map((item) => item.textContent);
  expect(items).toEqual(["titleTextRequired", "tagsList of text", "dataCustom"]);
  unmount();
  render(<Read value={["not", "a", "schema"]} readOnly />);
  expect(screen.queryByRole("listitem")).toBeNull();
  expect(screen.getByText(/"not"/)).toBeTruthy();
});
