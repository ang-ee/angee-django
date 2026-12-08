import { expect, test } from "vitest";

import { schemaFieldRows, schemaFromFieldRows } from "./jsonSchemaFields";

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
  const next = schemaFromFieldRows(schema, [{ ...rows[0]!, type: "integer", required: false }, { name: " ", type: "text", required: true }]);
  expect(next).toEqual({ type: "object", additionalProperties: false, required: [],
    properties: { title: { type: "integer", description: "Headline." } } });
  expect(schemaFromFieldRows(null, [{ name: "ok", type: "boolean", required: true }])).toEqual(
    { additionalProperties: false, type: "object", properties: { ok: { type: "boolean" } }, required: ["ok"] });
});
