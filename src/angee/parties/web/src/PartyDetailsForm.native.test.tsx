// @vitest-environment happy-dom

import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";
import type { DataResourceFieldMetadata } from "@angee/metadata";
import { testDataResource } from "@angee/metadata/testing";
import { AppRuntimeProvider, FORM_CONTAINERS, Tab, ToastProvider, containersFromChildren, defaultWidgets } from "@angee/ui";
import { createUiTestProviders } from "@angee/ui/testing";

import { PartyDetailsForm } from "./PartyDetailsForm";

const field = (name: string, kind: "scalar" | "list" = "scalar"): DataResourceFieldMetadata => ({
  name, kind, scalar: "String", readable: true, aggregatable: false,
  creatable: false, updatable: kind === "scalar", requiredOnCreate: false,
});
const party = testDataResource("parties.Party", {
  roots: { list: "parties", detail: "parties_by_pk", create: null },
  recordRepresentation: "display_name",
  fields: [field("id"), field("display_name"), field("notes"), field("redacted_fields", "list"), field("permissions", "list")],
});
const { Provider, clearClients } = createUiTestProviders({ resources: [party], router: true });
const containers = containersFromChildren(FORM_CONTAINERS, {
  "parties.Party#sections": {
    "example.network": { content: <Tab id="network" label="Network"><p>Party network extension</p></Tab> },
  },
});
const id = "party-1";
const savedNotes = "Notes for a party without a subtype";

afterEach(() => { cleanup(); clearClients(); });

function renderDetails(notes: string | null, redactedFields: string[] = []) {
  const getOne = vi.fn(async () => ({ data: {
    id, display_name: "Bare party", notes, redacted_fields: redactedFields, permissions: ["read", "write"],
  } }));
  render(
    <Provider dataProvider={{ getOne }}>
      <ToastProvider>
        <AppRuntimeProvider runtime={{ containers, widgets: defaultWidgets }}>
          <PartyDetailsForm id={id} />
        </AppRuntimeProvider>
      </ToastProvider>
    </Provider>,
  );
  return getOne;
}

test("the native Party form loads Notes and the contributed Network section", async () => {
  const getOne = renderDetails(savedNotes);
  expect(await screen.findByDisplayValue(savedNotes)).toBeTruthy();
  expect(getOne).toHaveBeenCalledWith(expect.objectContaining({ resource: "parties", id }));
  fireEvent.click(screen.getByRole("tab", { name: "Network" }));
  expect(await screen.findByText("Party network extension")).toBeTruthy();
});

test("the native Party form keeps field-gated Notes restricted", async () => {
  renderDetails(null, ["notes"]);
  expect(await screen.findByLabelText("Restricted: Notes")).toBeTruthy();
  expect(screen.queryByRole("textbox", { name: "Notes" })).toBeNull();
});
