// @vitest-environment happy-dom

import {
  schemaFieldMetadataFromDataResources,
  type Row,
  type SchemaFieldMetadata,
} from "@angee/metadata";
import { testDataResource } from "@angee/metadata/testing";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import type { ReactElement } from "react";
import { afterEach, describe, expect, test, vi } from "vitest";

import { AppRuntimeProvider } from "../../runtime";
import { createUiTestProviders } from "../../testing";
import { defaultWidgets } from "../../widgets";
import { deserializeFormSpec, type FormSpecFieldDescriptor } from "./form-spec";
import { LabeledDescriptorField } from "./DescriptorFieldList";
import { RowsField, type RowsValue } from "./RowsField";

const channelRows: Row[] = [
  { id: "chn-general", name: "General" },
];

const metadata: SchemaFieldMetadata = schemaFieldMetadataFromDataResources([
  testDataResource("Channel", {
    schemaName: "console",
    appLabel: "",
    modelName: "Channel",
    recordRepresentation: "name",
    roots: { list: "channels", create: "insert_channels_one" },
    typeNames: { node: "ChannelType" },
    capabilities: ["list", "create"],
    fields: [
      { name: "id", kind: "scalar", scalar: "ID", readable: true, filterable: false, sortable: false, aggregatable: false, groupable: false, creatable: false, updatable: false, requiredOnCreate: false },
      { name: "name", kind: "scalar", scalar: "String", readable: true, filterable: false, sortable: false, aggregatable: false, groupable: false, creatable: true, updatable: false, requiredOnCreate: false },
    ],
  }),
]);

describe("rows widget", () => {
  afterEach(() => {
    cleanup();
    clearClients();
  });

  test("renders a deserialized array-of-objects schema through the real registry", async () => {
    const [field] = deserializeFormSpec(
      {
        type: "object",
        properties: {
          rows: {
            type: "array",
            label: "Mappings",
            items: {
              type: "object",
              properties: {
                source: { type: "string", label: "Source" },
                target: { type: "string", label: "Target" },
              },
            },
          },
        },
      },
      defaultWidgets,
    );
    if (!field) throw new Error("Expected a rows descriptor.");

    renderRows(
      <LabeledDescriptorField
        field={field}
        value={[{ source: "Archive A", target: "Channel A" }]}
        onChange={vi.fn()}
      />,
    );

    const table = await screen.findByRole("table", { name: "Mappings" });
    expect(table).toBeTruthy();
    expect(screen.getByRole("columnheader", { name: "Source" })).toBeTruthy();
    expect(screen.getByRole("columnheader", { name: "Target" })).toBeTruthy();
    expect(screen.getByRole("textbox", { name: "Source" })).toHaveProperty(
      "value",
      "Archive A",
    );
    expect(
      screen.getByText("Mappings").closest("label")?.getAttribute("for"),
    ).toBeNull();
  });

  test("propagates a cell edit as an immutable array update", async () => {
    const value: RowsValue = [
      { source: "Archive A", target: "Channel A" },
      { source: "Archive B", target: "Channel B" },
    ];
    const onChange = vi.fn();
    renderRows(
      <LabeledDescriptorField
        field={rowsField([
          { name: "source", label: "Source", widget: "text" },
          { name: "target", label: "Target", widget: "text" },
        ])}
        value={value}
        onChange={onChange}
      />,
    );

    const targets = await screen.findAllByRole("textbox", { name: "Target" });
    fireEvent.change(targets[1]!, {
      target: { value: "Channel C" },
    });

    const next = onChange.mock.calls[0]?.[0] as RowsValue;
    expect(next).toEqual([
      { source: "Archive A", target: "Channel A" },
      { source: "Archive B", target: "Channel C" },
    ]);
    expect(next).not.toBe(value);
    expect(next[0]).toBe(value[0]);
    expect(next[1]).not.toBe(value[1]);
    expect(value[1]?.target).toBe("Channel B");
  });

  test("loads a prefilled relation label before opening, then wires filters and inline create", async () => {
    const filters = [
      { field: "status", operator: "eq" as const, value: "active" },
    ];
    const { getOne, getList } = renderRows(
      <LabeledDescriptorField
        field={rowsField([
          {
            name: "target",
            label: "Target",
            widget: "many2one",
            relation: {
              resource: "Channel",
              labelField: "name",
              filters,
              create: { resource: "Channel" },
            },
          },
        ])}
        value={[{ target: "chn-general" }]}
        onChange={vi.fn()}
      />,
    );

    const trigger = await screen.findByRole("combobox", {
      name: "Target: General",
    });
    expect(screen.queryByPlaceholderText("Search…")).toBeNull();
    expect(getOne).toHaveBeenCalledWith(
      expect.objectContaining({ resource: "channels", id: "chn-general" }),
    );
    expect(getList).not.toHaveBeenCalled();

    fireEvent.click(trigger);
    await waitFor(() =>
      expect(getList).toHaveBeenCalledWith(
        expect.objectContaining({ resource: "channels", filters }),
      ),
    );
    const search = await screen.findByPlaceholderText("Search…");
    fireEvent.change(search, { target: { value: "New target" } });
    await waitFor(() =>
      expect(screen.getByText("Create “New target”")).toBeTruthy(),
    );
  });

  test("binds dotted validation and required state to only the matching cell", async () => {
    renderRows(
      <LabeledDescriptorField
        field={rowsField([
          {
            name: "target",
            label: "Target",
            widget: "text",
            required: true,
          },
        ])}
        value={[{ target: "Channel A" }, { target: "" }]}
        messages={["rows.1.target: Choose a target."]}
        onChange={vi.fn()}
      />,
    );

    const inputs = await screen.findAllByRole("textbox", { name: "Target" });
    const message = screen.getByText("Choose a target.");
    expect(message.closest("td")).toBe(inputs[1]?.closest("td"));
    expect(inputs[0]?.getAttribute("aria-describedby")).toBeNull();
    expect(inputs[1]?.getAttribute("aria-describedby")?.split(" ")).toContain(
      message.id,
    );
    expect(inputs[1]?.getAttribute("aria-required")).toBe("true");
    expect(screen.getByText("Mappings").closest('[data-invalid=""]')).toBeNull();
    expect(message.closest('[data-invalid=""]')).not.toBeNull();
  });

  test("adds and removes rows only when widgetOptions.addRemove opts in", async () => {
    const template: FormSpecFieldDescriptor[] = [
      { name: "name", label: "Name", widget: "text" },
      { name: "value", label: "Value", widget: "text", defaultValue: "" },
    ];
    const value: RowsValue = [{ name: "a", value: "1" }, { name: "b", value: "2" }];
    const onChange = vi.fn();
    const { unmount } = renderRows(
      <LabeledDescriptorField field={rowsField(template)} value={value} onChange={onChange} />,
    );
    await screen.findByRole("table", { name: "Mappings" });
    expect(screen.queryByRole("button", { name: "Add line" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Remove line" })).toBeNull();
    unmount();

    renderRows(
      <LabeledDescriptorField
        field={{ ...rowsField(template), widgetOptions: { addRemove: true } }}
        value={value}
        onChange={onChange}
      />,
    );
    fireEvent.click((await screen.findAllByRole("button", { name: "Remove line" }))[0]!);
    expect(onChange).toHaveBeenLastCalledWith([{ name: "b", value: "2" }]);
    fireEvent.click(screen.getByRole("button", { name: "Add line" }));
    expect(onChange).toHaveBeenLastCalledWith([...value, { value: "" }]);
  });

  test("renders a compact read-only table", async () => {
    renderRows(
      <LabeledDescriptorField
        field={rowsField([
          { name: "source", label: "Source", widget: "text" },
          { name: "approved", label: "Approved", widget: "switch" },
        ])}
        value={[
          { source: "Archive A", approved: true },
          { source: "Archive B", approved: false },
        ]}
        readOnly
        onChange={vi.fn()}
      />,
    );

    expect(await screen.findByRole("table")).toBeTruthy();
    expect(
      screen.getByRole("columnheader", { name: "Approved" }).className,
    ).toContain("h-8");
    expect(screen.getByText("Archive A").closest("td")?.className).toContain(
      "px-2",
    );
    expect(screen.getByText("On").closest("td")).not.toBeNull();
    expect(screen.getByText("Off").closest("td")).not.toBeNull();
    expect(screen.queryByRole("textbox")).toBeNull();
  });

  test.each([false, true])("applies row visibility in both layouts (sections: %s)", async (sections) => {
    const controlRef = vi.fn();
    renderRows(
      <RowsField
        field={rowsField([
          { name: "target", label: "Target", widget: "text", showWhen: (row) => row.editable === true },
          { name: "source", label: "Source", widget: "text" },
          { name: "unused", label: "Unused", widget: "text", showWhen: () => false },
        ])}
        value={[
          { source: "Archive A", target: "Hidden target", editable: false },
          { source: "Archive B", target: "Visible target", editable: true },
        ]}
        rowTitle={sections ? (_row, index) => `Row ${index + 1}` : undefined}
        controlRef={controlRef}
        onChange={vi.fn()}
      />,
    );

    const targets = await screen.findAllByRole("textbox", { name: "Target" });
    expect(targets).toHaveLength(1);
    expect(targets[0]).toHaveProperty("value", "Visible target");
    expect(screen.queryByDisplayValue("Hidden target")).toBeNull();
    expect(screen.queryByRole("textbox", { name: "Unused" })).toBeNull();
    expect(controlRef).toHaveBeenCalledWith(screen.getAllByRole("textbox", { name: "Source" })[0]);
    if (!sections) {
      expect(screen.queryByRole("columnheader", { name: "Unused" })).toBeNull();
      const rows = screen.getAllByRole("row").slice(1);
      expect(rows.map((row) => row.querySelectorAll("td").length)).toEqual([2, 2]);
      expect(rows[0]?.querySelector("td")?.textContent).toBe("");
    }
  });
});

function rowsField(
  rowTemplate: readonly FormSpecFieldDescriptor[],
): FormSpecFieldDescriptor {
  return {
    name: "rows",
    label: "Mappings",
    kind: "array",
    widget: "rows",
    rowTemplate,
  };
}

const { Provider, clearClients } = createUiTestProviders({
  apiUrl: "test://channels",
  metadata,
  queryClientConfig: { defaultOptions: { queries: { retry: false } } },
});

function renderRows(children: ReactElement) {
  const getOne = vi.fn(async ({ id }: { id: string }) => ({
    data: channelRows.find((row) => row.id === id),
  }));
  const getList = vi.fn(async () => ({ data: channelRows, total: channelRows.length }));
  const view = render(
    <Provider dataProvider={{ getOne, getList }}>
      <AppRuntimeProvider runtime={{ widgets: defaultWidgets }}>
        {children}
      </AppRuntimeProvider>
    </Provider>,
  );
  return { ...view, getOne, getList };
}
