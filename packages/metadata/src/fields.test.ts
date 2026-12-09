import { testDataResource, testQueryField, testResourceQuery } from "./testing";
import { canDeleteRecord, resourceLifecycle, archiveFlagField, resourceOrderFieldForPath, trashFlagField } from "./fields";
import { describe, expect, test } from "vitest";

import {
  defaultWidgetForModelField,
  fieldChangeable,
  fieldUpdatable,
  filterFieldType,
  isScalarIdRelation,
} from "./fields";
import type {
  DataResourceFieldMetadata,
  ModelMetadata,
} from "./artifact";
import { schemaFieldMetadataFromDataResources } from "./artifact";

describe("field metadata helpers", () => {
  test("treats Decimal as a number field with the numeric widget", () => {
    const field = resourceField({
      name: "amount",
      kind: "scalar",
      scalar: "Decimal",
    });

    expect(defaultWidgetForModelField(field)).toBe("float");
    expect(filterFieldType("amount", field)).toBe("number");
  });

  test("resolves a money field to the money widget, filtering as a number", () => {
    const field = resourceField({
      name: "amount",
      kind: "scalar",
      scalar: "Decimal",
      widget: "money",
      currencyField: "currency",
    });

    expect(defaultWidgetForModelField(field)).toBe("money");
    expect(filterFieldType("amount", field)).toBe("number");
  });

  test("resolves a model-label column to the shared model picker, filtering as text", () => {
    const field = resourceField({ name: "subject_model", kind: "scalar", scalar: "String", widget: "modelLabel" });

    expect(defaultWidgetForModelField(field)).toBe("modelLabel");
    expect(filterFieldType("subject_model", field)).toBe("text");
  });

  test("resolves status-display metadata to the status widget", () => {
    const field = resourceField({
      name: "runtime_status",
      kind: "enum",
      widget: "select",
      statusDisplay: "dot",
    });

    expect(defaultWidgetForModelField(field)).toBe("statusBadge");
  });

  test("defaults a relation list to the relation multi-select and a value list to the tag input", () => {
    const members = resourceField({ name: "members", kind: "list", relationModelLabel: "iam.User" });
    const keywords = resourceField({ name: "keywords", kind: "list", scalar: "String" });

    expect(defaultWidgetForModelField(members)).toBe("many2many");
    expect(defaultWidgetForModelField(keywords)).toBe("tagInput");
    expect(defaultWidgetForModelField({ ...keywords, widget: "tagInput" })).toBe("tagInput");
    const queried = modelMetadata({
      resource: { query: testResourceQuery({ fields: {
        reviewers: testQueryField("reviewers", { kind: "list", scalar: null, relation: { model: "iam.User" } }),
      } }) },
      fields: { reviewers: resourceField({ name: "reviewers", kind: "list" }) },
    });
    expect(defaultWidgetForModelField(queried.fields.reviewers, queried)).toBe("many2many");
  });

  test("resolves a Time scalar to the time widget and filter, ahead of date-name inference", () => {
    const field = resourceField({ name: "starts_at", kind: "scalar", scalar: "Time" });

    expect(defaultWidgetForModelField(field)).toBe("time");
    expect(filterFieldType("starts_at", field)).toBe("time");
  });

  test("uses date-name inference only when field metadata is absent", () => {
    const stringField = resourceField({
      name: "published_at",
      kind: "scalar",
      scalar: "String",
    });

    expect(filterFieldType("published_at", undefined)).toBe("datetime");
    expect(filterFieldType("published_at", stringField)).toBe("text");
  });

  test("recognizes finalized scalar-ID relation projections", () => {
    expect(isScalarIdRelation(resourceField({
      name: "owner",
      kind: "relation",
      relationModelLabel: "accounts.User",
      relationObject: false,
    }))).toBe(true);
    expect(isScalarIdRelation(resourceField({
      name: "owner",
      kind: "relation",
      relationModelLabel: "accounts.User",
      relationObject: true,
    }))).toBe(false);
  });

  test("answers field update capability from one metadata owner", () => {
    const metadata = modelMetadata({
      resource: { roots: { update: "updateLead" }, updateFields: ["stage"] },
      fields: {
        stage: resourceField({ name: "stage", kind: "relation", updatable: true }),
        name: resourceField({ name: "name", kind: "scalar", updatable: true }),
        code: resourceField({ name: "code", kind: "scalar", updatable: false }),
      },
    });

    expect(fieldUpdatable(metadata, "stage")).toBe(true);
    expect(fieldUpdatable(metadata, "name")).toBe(false);
    expect(fieldUpdatable(metadata, "code")).toBe(false);
    expect(fieldUpdatable(modelMetadata({
      resource: { roots: { update: "updateLead" }, updateFields: ["name"] },
      fields: { name: resourceField({ name: "name", kind: "scalar", updatable: true }) },
    }), "name")).toBe(true);
    expect(fieldUpdatable(modelMetadata({
      resource: { roots: { update: "updateLead" }, updateFields: ["name"] },
      fields: { name: resourceField({ name: "name", kind: "scalar", updatable: true }) },
    }), "name")).toBe(true);
    expect(fieldUpdatable(modelMetadata({
      resource: { roots: { update: "updateLead" } },
      fields: {},
    }), "declaredOnly")).toBe(true);
    expect(fieldUpdatable(modelMetadata({
      resource: { roots: { update: null }, updateFields: ["name"] },
      fields: { name: resourceField({ name: "name", kind: "scalar", updatable: true }) },
    }), "name")).toBe(false);
  });

  test("a create-only selector rides the update input but is not changeable on a stored record", () => {
    const metadata = modelMetadata({
      resource: { roots: { update: "updateBackend" }, updateFields: ["backend_class", "label"] },
      fields: {
        backend_class: resourceField({ name: "backend_class", kind: "enum", updatable: true, createOnly: true }),
        label: resourceField({ name: "label", kind: "scalar", updatable: true }),
      },
    });

    expect(fieldUpdatable(metadata, "backend_class")).toBe(true);
    expect(fieldChangeable(metadata, "backend_class")).toBe(false);
    expect(fieldChangeable(metadata, "label")).toBe(true);
  });
});

function modelMetadata({
  resource,
  fields,
}: {
  resource?: Parameters<typeof testDataResource>[1];
  fields: Record<string, DataResourceFieldMetadata>;
}): ModelMetadata {
  const value = testDataResource("crm.Lead", {
    roots: {},
    ...resource,
    fields: Object.values(fields),
  });
  return schemaFieldMetadataFromDataResources([value]).labels["crm.Lead"]!;
}

function resourceField(
  overrides: Pick<DataResourceFieldMetadata, "name" | "kind">
    & Partial<DataResourceFieldMetadata>,
): DataResourceFieldMetadata {
  return {
    readable: true,
    aggregatable: false,
    creatable: false,
    updatable: false,
    requiredOnCreate: false,
    ...overrides,
  };
}


test("server order fields map display paths only to declared wire keys", () => {
  const resource = testDataResource("messaging.Message", { query: testResourceQuery({ fields: {
    sent_at: { kind: "scalar", scalar: "DateTime", values: [], nullable: true, sort: { field: "sent_at" } },
    "thread.title.text": { kind: "scalar", scalar: "String", values: [], nullable: true, sort: { field: "thread__title__text" } },
  } }) });
  expect(resourceOrderFieldForPath("sent_at", resource)).toBe("sent_at");
  expect(resourceOrderFieldForPath("sentAt", resource)).toBeNull();
  expect(resourceOrderFieldForPath("thread.title.text", resource)).toBe("thread__title__text");
  expect(resourceOrderFieldForPath("sender.party.display_name", resource)).toBeNull();
  expect(resourceOrderFieldForPath("thread.title.unknown", resource)).toBeNull();
  expect(resourceOrderFieldForPath("title", { ...resource, rowModel: "client" })).toBeNull();
  expect(resourceOrderFieldForPath("title", undefined)).toBe("title");
});

test("the trashable facet names a resource's trash flag field", () => {
  const trashable = testDataResource("knowledge.Page", { fields: [
    resourceField({ name: "title", kind: "scalar", scalar: "String" }),
    resourceField({ name: "is_trashed", kind: "scalar", scalar: "Boolean", trashable: true }),
  ] });
  const archivable = testDataResource("tags.Tag", { fields: [
    resourceField({ name: "is_archived", kind: "scalar", scalar: "Boolean" }),
  ] });
  expect(trashFlagField(trashable)).toBe("is_trashed");
  expect(trashFlagField(archivable)).toBeNull();
  expect(trashFlagField(null)).toBeNull();
});

test("the archive facet names the declared flag without guessing from names or trash", () => {
  const resource = testDataResource("example.Record", { fields: [
    resourceField({ name: "is_archived", kind: "scalar", scalar: "Boolean" }),
    resourceField({ name: "is_trashed", kind: "scalar", scalar: "Boolean", trashable: true }),
    resourceField({ name: "retired", kind: "scalar", scalar: "Boolean", archivable: true }),
  ] });
  expect(archiveFlagField(resource)).toBe("retired");
  expect(archiveFlagField({ ...resource, fields: resource.fields?.slice(0, 2) })).toBeNull();
  expect(archiveFlagField(testDataResource("example.Plain"))).toBeNull();
  expect(archiveFlagField(null)).toBeNull();
  expect(archiveFlagField(undefined)).toBeNull();
});


describe("resource lifecycle", () => {
  const resource = testDataResource("test.Record", {
    resourceType: "test/record", roots: { deletePreview: "records_delete" }, updateFields: ["retired"],
    fields: [resourceField({ name: "retired", kind: "scalar", archivable: true, updatable: true }),
      resourceField({ name: "removed", kind: "scalar", trashable: true })],
    query: testResourceQuery({ fields: { retired: testQueryField("archived_wire") } }),
  });

  test("offers actions from their roots and flags and retains the filter wire path", () => {
    expect(resourceLifecycle(resource)).toEqual({ archiveFlag: "retired", trashFlag: "removed", canDelete: true,
      archiveFilter: { flag: "retired", field: "archived_wire" }, flagFields: ["retired", "removed"] });
  });

  test("read-only resources retain flag projections and archive filtering", () => {
    expect(resourceLifecycle({ ...resource, roots: { list: "records" }, resourceType: undefined })).toEqual({
      archiveFlag: null, trashFlag: null, canDelete: false,
      archiveFilter: { flag: "retired", field: "archived_wire" }, flagFields: ["retired", "removed"],
    });
  });

  test("Archive requires both the update input and the model field to accept the flag", () => {
    expect(resourceLifecycle({ ...resource, updateFields: ["title"] }).archiveFlag).toBeNull();
    const model = schemaFieldMetadataFromDataResources([resource]).labels[resource.modelLabel]!;
    expect(resourceLifecycle(resource, { ...model, fields: {
      ...model.fields, retired: { ...model.fields.retired!, updatable: false },
    } }).archiveFlag).toBeNull();
  });

  test("an unfilterable archive flag can still offer Archive", () => {
    expect(resourceLifecycle({ ...resource, query: testResourceQuery() })).toMatchObject({
      archiveFlag: "retired", archiveFilter: null,
    });
  });

  test.each([undefined, null, false, true])("Delete on a trashable resource needs a true flag (%s)", (removed) => {
    expect(canDeleteRecord(resource, { removed })).toBe(removed === true);
    expect(canDeleteRecord({ ...resource, resourceType: undefined }, { removed })).toBe(removed === true);
  });

  test("Delete requires a preview root and leaves non-trashable rows unrestricted", () => {
    expect(canDeleteRecord({ ...resource, fields: [] }, undefined)).toBe(true);
    expect(canDeleteRecord({ ...resource, roots: { delete: "delete_records" } }, { removed: true })).toBe(false);
    expect(canDeleteRecord(undefined, { removed: true })).toBe(false);
    expect(canDeleteRecord({ ...resource, roots: {} }, { removed: true }, true)).toBe(true);
    expect(canDeleteRecord(resource, { removed: false }, true)).toBe(false);
    expect(canDeleteRecord(resource, { removed: true }, false)).toBe(false);
  });
});
