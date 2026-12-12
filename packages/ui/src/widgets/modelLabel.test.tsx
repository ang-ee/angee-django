// @vitest-environment happy-dom
import * as React from "react";
import { ModelMetadataProvider, schemaFieldMetadataFromDataResources } from "@angee/metadata";
import { testDataResource } from "@angee/metadata/testing";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, test } from "vitest";

import { modelLabelWidget } from "./modelLabel";

const metadata = schemaFieldMetadataFromDataResources([
  testDataResource("storage.File"),
  testDataResource("messaging.Message"),
  testDataResource("workflows.Workflow"),
]);

function withModels(node: React.ReactNode): React.ReactElement {
  return <ModelMetadataProvider metadata={metadata}>{node}</ModelMetadataProvider>;
}

test("searches the app's models by name or label and stores the canonical label", async () => {
  const Edit = modelLabelWidget.edit!;
  const changes: string[] = [];
  function Harness() {
    const [value, setValue] = React.useState("");
    return <Edit value={value} onChange={(next) => { changes.push(next); setValue(next); }}
      field={{ name: "subject_model", label: "Subject model" }} />;
  }
  render(withModels(<Harness />));
  const combo = screen.getByRole("combobox", { name: "Subject model" });
  fireEvent.click(combo);
  fireEvent.change(screen.getByRole("combobox", { name: "Search options" }), { target: { value: "storage" } });
  expect(screen.queryByRole("option", { name: /Message/ })).toBeNull();
  const file = screen.getByRole("option", { name: /File/ });
  expect(file.textContent).toContain("storage.File");
  fireEvent.pointerDown(file, { pointerType: "mouse" });
  fireEvent.click(file);
  expect(changes).toEqual(["storage.File"]);
  await waitFor(() => expect(combo.textContent).toContain("File"));
  expect(combo.textContent).not.toContain("storage.File");
});

test("a blank column offers None to clear it; a required one does not", () => {
  const Edit = modelLabelWidget.edit!;
  const { unmount } = render(withModels(<Edit value="storage.File" field={{ name: "m", label: "Model" }} />));
  fireEvent.click(screen.getByRole("combobox", { name: "Model" }));
  expect(screen.getByRole("option", { name: "None" })).toBeTruthy();
  unmount();
  render(withModels(<Edit value="storage.File" field={{ name: "m", label: "Model", controlProps: { id: "m", "aria-required": true } }} />));
  fireEvent.click(screen.getByRole("combobox", { name: "Model" }));
  expect(screen.queryByRole("option", { name: "None" })).toBeNull();
});

test("read-only shows the model's readable name; an unknown label shows as stored", () => {
  const Read = modelLabelWidget.read!;
  const { rerender } = render(withModels(<Read value="messaging.Message" />));
  expect(screen.getByText("Message")).toBeTruthy();
  rerender(withModels(<Read value="gone.Model" />));
  expect(screen.getByText("gone.Model")).toBeTruthy();
});
