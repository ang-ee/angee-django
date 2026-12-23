// @vitest-environment happy-dom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { testDataResource, testQueryField, testResourceQuery } from "@angee/metadata/testing";
import { AppRuntimeProvider, createRouteHref, defaultWidgets, ModalsHost, ToastProvider } from "@angee/ui";
import { afterEach, expect, test, vi } from "vitest";
import { createUiTestProviders } from "@angee/ui/testing";
import { DecisionCard } from "./DecisionCard";
import { decisionFixture } from "./testing";
import { useState } from "react";
import { RouterContextProvider, createMemoryHistory, createRootRoute, createRouter } from "@tanstack/react-router";

const decide = vi.hoisted(() => vi.fn());
vi.mock("@angee/ui", async (original) => ({ ...await original<typeof import("@angee/ui")>(), useAuthoredResourceMutation: () => [decide] }));
const { Provider, clearClients } = createUiTestProviders();
afterEach(() => { cleanup(); clearClients(); vi.clearAllMocks(); });

test("choices reset with the revision and an external answer leaves focus alone", () => {
  const decision = decisionFixture();
  const view = render(<Provider><button>Elsewhere</button><DecisionCard decision={decision} /></Provider>);
  fireEvent.click(screen.getByRole("radio", { name: /^Accept/ }));
  view.rerender(<Provider><button>Elsewhere</button><DecisionCard decision={{ ...decision, revision: 4 }} /></Provider>);
  expect((screen.getByRole("button", { name: "Answer" }) as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByRole("radio", { name: /^Accept/ }).getAttribute("aria-checked")).toBe("false");
  screen.getByRole("button", { name: "Elsewhere" }).focus();
  view.rerender(<Provider><button>Elsewhere</button><DecisionCard decision={{ ...decision, revision: 4, is_open: false, verdict: ["accept"], verdict_label: "Accept" }} /></Provider>);
  expect(document.activeElement).toBe(screen.getByRole("button", { name: "Elsewhere" }));
});

test.each([{ decision: null }, {}])("a locally accepted answer focuses its summary and locks the submitted revision (%o)", async (answer) => {
  decide.mockResolvedValue({ decide: { ok: true, message: "", ...answer } });
  const decision = decisionFixture();
  const view = render(<Provider><DecisionCard decision={decision} /></Provider>);
  fireEvent.click(screen.getByRole("radio", { name: /^Accept/ }));
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Answer" })); });
  expect((screen.getByRole("button", { name: "Answer" }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Answer" }));
  expect(decide).toHaveBeenCalledOnce();
  view.rerender(<Provider><DecisionCard decision={{ ...decision, revision: 4, is_open: false, verdict: ["accept"], verdict_label: "Accept" }} /></Provider>);
  expect(document.activeElement?.textContent).toContain("Chose: Accept");
});

test("a refusal summary shows overlapping form and field messages once while retaining distinct errors", async () => {
  const duplicate = "Choose only one value for due date.";
  const distinct = "Choose an invoice date before the due date.";
  decide.mockResolvedValue({ decide: { ok: false, message: duplicate,
    validation_errors: { due_date: [duplicate], invoice_date: [distinct] },
  } });
  render(<Provider><DecisionCard decision={decisionFixture()} /></Provider>);
  fireEvent.click(screen.getByRole("radio", { name: /^Accept/ }));
  fireEvent.click(screen.getByRole("button", { name: "Answer" }));
  expect(await screen.findByText(`${duplicate} ${distinct}`)).toBeTruthy();
  expect((screen.getByRole("button", { name: "Answer" }) as HTMLButtonElement).disabled).toBe(false);
});

const contact = testDataResource("contacts.Contact", {
  recordRepresentation: "name", roots: { aggregate: "contacts_aggregate" },
  typeNames: { filter: "contacts_bool_exp", order: "contacts_order_by" },
  fields: [{ name: "name", label: "Name", kind: "scalar", scalar: "String", readable: true,
    creatable: true, updatable: true, requiredOnCreate: true, aggregatable: false }],
  query: testResourceQuery({ fields: { id: testQueryField("id"), name: testQueryField("name", {
    filter: { field: "name", scalar: "String", values: [], operators: ["exact", "iContains"] },
  }) } }),
});
const record = testDataResource("notes.Note", { fields: [
  { name: "contact", label: "Contact", kind: "relation", scalar: null, relationModelLabel: "contacts.Contact",
    readable: true, creatable: true, updatable: true, requiredOnCreate: false, aggregatable: false },
  { name: "title", label: "Title", kind: "scalar", scalar: "String", readable: true,
    creatable: true, updatable: true, requiredOnCreate: false, aggregatable: false },
  { name: "enabled", label: "Enabled", kind: "scalar", scalar: "Boolean", readable: true,
    creatable: true, updatable: true, requiredOnCreate: false, aggregatable: false },
  { name: "contacts", label: "Contacts", kind: "list", scalar: null, relationModelLabel: "contacts.Contact",
    readable: true, creatable: true, updatable: true, requiredOnCreate: false, aggregatable: false },
] });
const where = { name: { _neq: "Hidden" } };
const chooseDecision = (multiple = false) => decisionFixture({ proposal: { multiple, alternatives: [
  { key: "other", label: "Another contact", outcome: "matched", actions: { nte_7: { fields: { contact: { choose: { filter: where } } } } } },
  { key: "rename", label: "Rename", outcome: "done", actions: { nte_7: { fields: { title: { choose: {} }, enabled: { choose: {} } } } } },
] } });
function ChooseHarness({ initial = chooseDecision(), dataProvider = {} }: { initial?: ReturnType<typeof decisionFixture>; dataProvider?: Parameters<typeof Provider>[0]["dataProvider"] }) {
  const [decision, setDecision] = useState(initial);
  const [router] = useState(() => createRouter({ routeTree: createRootRoute(), history: createMemoryHistory() }));
  return <RouterContextProvider router={router}><Provider resources={[record, contact]} dataProvider={dataProvider}>
    <AppRuntimeProvider runtime={{ widgets: defaultWidgets }}><ModalsHost><ToastProvider>
      <button onClick={() => setDecision({ ...decision, revision: (decision.revision ?? 0) + 1 })}>Revise</button>
      <DecisionCard decision={decision} selfId="nte_7" />
    </ToastProvider></ModalsHost></AppRuntimeProvider>
  </Provider></RouterContextProvider>;
}
const confirmDisabled = () => (screen.getByRole("button", { name: "Answer" }) as HTMLButtonElement).disabled;

test("a relation choose uses server search and filters, gates Confirm, sends public ids, and resets values on revision", async () => {
  decide.mockResolvedValue({ decide: { ok: true, message: "" } });
  const selected = { id: "cnt_1", name: "Visible contact" };
  const getList = vi.fn(async (_params: unknown) => ({ data: [selected], total: 1 }));
  const getOne = vi.fn(async () => ({ data: selected }));
  render(<ChooseHarness dataProvider={{ getList, getOne }} />);
  expect(screen.queryByRole("combobox", { name: "Contact" })).toBeNull();
  expect(confirmDisabled()).toBe(true);
  fireEvent.click(screen.getByRole("radio", { name: /^Another contact/ }));
  expect(confirmDisabled()).toBe(true);
  fireEvent.click(screen.getByRole("combobox", { name: "Contact" }));
  fireEvent.change(await screen.findByPlaceholderText("Search…"), { target: { value: "Visible" } });
  await waitFor(() => expect(getList.mock.calls.at(-1)?.[0]).toMatchObject({
    filters: [{ operator: "or", value: [{ field: "name", operator: "contains", value: "Visible" }] }],
    meta: { gqlVariables: { where } },
  }));
  fireEvent.click(await screen.findByRole("option", { name: selected.name }));
  expect(confirmDisabled()).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "Revise" }));
  fireEvent.click(screen.getByRole("radio", { name: /^Another contact/ }));
  expect(confirmDisabled()).toBe(true);
  fireEvent.click(screen.getByRole("combobox", { name: "Contact" }));
  fireEvent.click(await screen.findByRole("option", { name: selected.name }));
  fireEvent.click(screen.getByRole("button", { name: "Answer" }));
  await waitFor(() => expect(decide).toHaveBeenCalledExactlyOnceWith({ id: "dcn_review",
    revision: 4, chosen: ["other"], values: { nte_7: { contact: selected.id } },
  }));
});

test.each([false, true])("a many-to-many choose renders the multi widget and submits a list (clear: %s)", async (clear) => {
  decide.mockResolvedValue({ decide: { ok: true, message: "" } });
  const contacts = [{ id: "cnt_1", name: "First contact" }, { id: "cnt_2", name: "Second contact" }];
  const getList = vi.fn(async (_params: unknown) => ({ data: contacts, total: contacts.length }));
  const initial = decisionFixture({ proposal: { alternatives: [{ key: "select", label: "Select contacts", outcome: "done",
    actions: { nte_7: { fields: { contacts: { choose: { filter: where } } } } },
  }] } });
  render(<ChooseHarness initial={initial} dataProvider={{ getList }} />);
  fireEvent.click(screen.getByRole("radio", { name: /^Select contacts/ }));
  expect(confirmDisabled()).toBe(true);
  await waitFor(() => expect(getList.mock.calls.at(-1)?.[0]).toMatchObject({ meta: { gqlVariables: { where } } }));
  const search = await screen.findByRole("combobox", { name: "Contacts" });
  for (const contact of contacts) {
    // The chips field searches as the reader types and adds the picked option as a chip.
    fireEvent.input(search, { target: { value: contact.name }, inputType: "insertText" });
    fireEvent.click(await screen.findByRole("option", { name: contact.name }));
  }
  if (clear) for (const contact of contacts) fireEvent.click(screen.getByRole("button", { name: `Remove ${contact.name}` }));
  expect(confirmDisabled()).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "Answer" }));
  await waitFor(() => expect(decide).toHaveBeenCalledExactlyOnceWith({ id: initial.id, revision: initial.revision,
    chosen: ["select"], values: { nte_7: { contacts: clear ? [] : contacts.map(({ id }) => id) } },
  }));
});

test("inline create saves immediately and selects the returned record for the answer", async () => {
  decide.mockResolvedValue({ decide: { ok: true, message: "" } });
  const created = { id: "cnt_new", name: "New contact" };
  const getList = vi.fn(async (_params: unknown) => ({ data: [], total: 0 }));
  const create = vi.fn(async (_params: unknown) => ({ data: created }));
  render(<ChooseHarness dataProvider={{ getList, create, getOne: async () => ({ data: created }) }} />);
  fireEvent.click(screen.getByRole("radio", { name: /^Another contact/ }));
  fireEvent.click(screen.getByRole("combobox", { name: "Contact" }));
  fireEvent.change(await screen.findByPlaceholderText("Search…"), { target: { value: created.name } });
  fireEvent.click(await screen.findByText(`Create “${created.name}”`));
  const dialog = await screen.findByRole("dialog");
  expect((within(dialog).getByRole("textbox", { name: "Name" }) as HTMLInputElement).value).toBe(created.name);
  fireEvent.click(within(dialog).getByRole("button", { name: "Create" }));
  await waitFor(() => expect(create).toHaveBeenCalledOnce());
  expect(create.mock.calls[0]?.[0]).toMatchObject({ variables: { name: created.name } });
  await screen.findByRole("combobox", { name: `Contact: ${created.name}` });
  expect(confirmDisabled()).toBe(false);
  expect(decide).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Answer" }));
  await waitFor(() => expect(decide).toHaveBeenCalledWith({ id: "dcn_review",
    revision: 3, chosen: ["other"], values: { nte_7: { contact: created.id } },
  }));
});

test("every chosen field gates Confirm and unchosen values are omitted", async () => {
  decide.mockResolvedValue({ decide: { ok: true, message: "" } });
  const selected = { id: "cnt_1", name: "Visible contact" };
  render(<ChooseHarness initial={chooseDecision(true)} dataProvider={{ getList: async () => ({ data: [selected], total: 1 }),
    getOne: async () => ({ data: selected }) }} />);
  fireEvent.click(screen.getByRole("checkbox", { name: "Rename" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Title" }), { target: { value: "New title" } });
  expect(confirmDisabled()).toBe(true);
  fireEvent.click(screen.getByRole("switch", { name: "Enabled" }));
  fireEvent.click(screen.getByRole("switch", { name: "Enabled" }));
  expect(confirmDisabled()).toBe(false);
  fireEvent.click(screen.getByRole("checkbox", { name: "Another contact" }));
  expect(confirmDisabled()).toBe(true);
  fireEvent.click(screen.getByRole("combobox", { name: "Contact" }));
  fireEvent.click(await screen.findByRole("option", { name: selected.name }));
  expect(confirmDisabled()).toBe(false);
  fireEvent.click(screen.getByRole("checkbox", { name: "Another contact" }));
  expect(confirmDisabled()).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "Answer" }));
  await waitFor(() => expect(decide).toHaveBeenCalledWith({ id: "dcn_review",
    revision: 3, chosen: ["rename"], values: { nte_7: { title: "New title", enabled: false } },
  }));
});

test("a closed card resolves the persisted chosen relation's value label", async () => {
  const selected = { id: "cnt_1", name: "Visible contact" };
  render(<ChooseHarness initial={{ ...chooseDecision(), is_open: false, verdict: ["other"], verdict_label: "Another contact",
    verdict_values: { nte_7: { contact: selected.id } } }} dataProvider={{ getOne: async () => ({ data: selected }) }} />);
  await screen.findByText(selected.name);
  expect(screen.getByText(/^Chose:/).textContent).toBe("Chose: Another contact: Visible contact");
});

/** A typed item, an item the reader may not read (its key alone, as the server shows it) and a record item. */
const itemsDecision = (overrides: Parameters<typeof decisionFixture>[0] = {}) => decisionFixture({ proposal: { alternatives: [
  { key: "apply", label: "Apply the parts", outcome: "applied", items: [
    { key: "review", type: "new_tag", label: "Quarterly review", record: null, evidence: [] },
    { key: "private" },
    { key: "kickoff", type: "note", label: "", record: { model: "notes.Note", id: "nte_9", label: "Kickoff notes" }, evidence: [] },
  ] },
  { key: "reject", label: "Reject", outcome: "rejected" },
] }, ...overrides });
const itemsGroup = () => screen.getByRole("group", { name: "Apply the parts: select the items" });

test("a chosen alternative's offered items are a multi-select whose hidden item cannot be selected", async () => {
  decide.mockResolvedValue({ decide: { ok: true, message: "" } });
  const decision = itemsDecision();
  render(<Provider><DecisionCard decision={decision} /></Provider>);
  expect(screen.queryByRole("group", { name: "Apply the parts: select the items" })).toBeNull();
  expect(screen.getByText("3 items to select from")).toBeTruthy();
  fireEvent.click(screen.getByRole("radio", { name: /^Apply the parts/ }));
  const group = itemsGroup();
  const box = (name: string) => within(group).getByRole("checkbox", { name });
  const hidden = box("An item you cannot see");
  expect(hidden.getAttribute("aria-disabled")).toBe("true");
  expect(document.getElementById(hidden.getAttribute("aria-describedby")!.split(" ").at(-1)!)?.textContent)
    .toBe("You cannot read this item, so you cannot select it.");
  fireEvent.click(hidden);
  expect(hidden.getAttribute("aria-checked")).toBe("false");
  // Select all takes every item the reader reads, and leaving one out makes it partial.
  fireEvent.click(box("Select all"));
  expect(["Quarterly review", "Kickoff notes"].map((name) => box(name).getAttribute("aria-checked"))).toEqual(["true", "true"]);
  expect(hidden.getAttribute("aria-checked")).toBe("false");
  fireEvent.click(box("Quarterly review"));
  expect(box("Select all").getAttribute("aria-checked")).toBe("mixed");
  fireEvent.click(box("Quarterly review"));
  fireEvent.click(screen.getByRole("button", { name: "Answer" }));
  await waitFor(() => expect(decide).toHaveBeenCalledExactlyOnceWith({ id: decision.id, revision: decision.revision,
    chosen: ["apply"], values: {}, items: { apply: ["review", "kickoff"] } }));
});

test("an empty selection is an answer", async () => {
  decide.mockResolvedValue({ decide: { ok: true, message: "" } });
  const decision = itemsDecision();
  render(<Provider><DecisionCard decision={decision} /></Provider>);
  fireEvent.click(screen.getByRole("radio", { name: /^Apply the parts/ }));
  fireEvent.click(within(itemsGroup()).getByRole("checkbox", { name: "Kickoff notes" }));
  fireEvent.click(within(itemsGroup()).getByRole("checkbox", { name: "Kickoff notes" }));
  fireEvent.click(screen.getByRole("button", { name: "Answer" }));
  await waitFor(() => expect(decide).toHaveBeenCalledExactlyOnceWith({ id: decision.id, revision: decision.revision,
    chosen: ["apply"], values: {}, items: { apply: [] } }));
});

test("an alternative without items sends no selection", async () => {
  decide.mockResolvedValue({ decide: { ok: true, message: "" } });
  const decision = itemsDecision();
  render(<Provider><DecisionCard decision={decision} /></Provider>);
  fireEvent.click(screen.getByRole("radio", { name: /^Reject/ }));
  expect(screen.queryByRole("group", { name: "Apply the parts: select the items" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Answer" }));
  await waitFor(() => expect(decide).toHaveBeenCalledOnce());
  expect(decide.mock.calls[0]?.[0]).toStrictEqual({ id: decision.id, revision: decision.revision, chosen: ["reject"], values: {} });
});

test("a new revision clears the selected items", () => {
  const decision = itemsDecision();
  const view = render(<Provider><DecisionCard decision={decision} /></Provider>);
  fireEvent.click(screen.getByRole("radio", { name: /^Apply the parts/ }));
  fireEvent.click(within(itemsGroup()).getByRole("checkbox", { name: "Quarterly review" }));
  view.rerender(<Provider><DecisionCard decision={{ ...decision, revision: 4 }} /></Provider>);
  fireEvent.click(screen.getByRole("radio", { name: /^Apply the parts/ }));
  expect(within(itemsGroup()).getByRole("checkbox", { name: "Quarterly review" }).getAttribute("aria-checked")).toBe("false");
});

test("an answered question names how many items were selected, and its page marks each one", () => {
  const decision = itemsDecision({ is_open: false, permissions: [], verdict: ["apply"], verdict_label: "Apply the parts",
    verdict_items: { apply: ["kickoff"] }, answered_at: "2026-12-20T10:00:00Z", answered_by: { display_name: "Reviewer" } });
  const view = render(<Provider><DecisionCard decision={decision} /></Provider>);
  expect(screen.getByText(/^Chose:/).textContent).toBe("Chose: Apply the parts: 1 item selected");
  view.rerender(<Provider><DecisionCard decision={decision} detail /></Provider>);
  const decided = screen.getByRole("list", { name: "Items, the selected ones marked" });
  expect(within(decided).getAllByRole("listitem").map((item) => [
    within(item).getByRole("img").getAttribute("aria-label"), item.textContent,
  ])).toEqual([["Not selected", "Quarterly review"], ["Not selected", "An item you cannot see"], ["Selected", "Kickoff notes"]]);
  expect(screen.queryByRole("checkbox")).toBeNull();
});

test("multiple placements of a question have distinct checkbox ids", () => {
  const decision = decisionFixture({ proposal: { multiple: true, alternatives: [{ key: "accept", label: "Accept", outcome: "done" }] } });
  render(<Provider><DecisionCard decision={decision} /><DecisionCard decision={decision} /></Provider>);
  const ids = screen.getAllByRole("checkbox").map((input) => input.id);
  expect(new Set(ids).size).toBe(2);
});

test("a record action uses its human alternative label", () => {
  const decision = decisionFixture({ proposal: { alternatives: [{ key: "approve", label: "Approve change", outcome: "done",
    actions: { ent_target: { record: { call: "internal_method_name" } } } }] } });
  render(<Provider><DecisionCard decision={decision} /></Provider>);
  expect(screen.getByRole("radio", { name: "Approve change" })).toBeTruthy();
  expect(screen.queryByText("internal method name")).toBeNull();
});

test("a concerned record carries its evidence tab and page into the canonical link", () => {
  const reference = { model: "storage.File", id: "fil_source", label: "Source file", tab: "preview", search: { previewPage: "fil_source:2" } };
  const decision = decisionFixture({
    records: [{ id: "dcr_source", record_model: reference.model, record_id: reference.id }],
    context: { references: [reference] },
    proposal: { alternatives: [{ key: "accept", label: "Accept", outcome: "done" }] },
  });
  render(<Provider resources={[testDataResource("storage.File")]}><AppRuntimeProvider runtime={{
    routeHref: createRouteHref([{ name: "storage.file", path: "/storage/$id" }]),
    routesByResource: { "storage.File": { collection: "storage.files", record: { name: "storage.file", param: "id" } } },
  }}><DecisionCard decision={decision} /></AppRuntimeProvider></Provider>);
  expect(screen.getByRole("link", { name: "Source file" }).getAttribute("href")).toBe("/storage/fil_source?recordTab=preview&previewPage=fil_source%3A2");
  expect(screen.queryByRole("button", { name: "Source file" })).toBeNull();
});

test("the decision's page shows an answered question's alternatives with the chosen one marked, its context and its records", () => {
  const decision = decisionFixture({
    is_open: false, verdict: ["accept"], verdict_label: "Accept and archive", answered_at: "2026-10-04T10:00:00Z",
    answered_by: { display_name: "Reviewer" },
    context: { reason: "The supplier sent this bill twice.", references: [], facts: [
      { pointer: "/number", label: "Bill number", value: "SYN-9311", authority: "source", evidence: [] },
    ] },
  });
  render(<Provider><DecisionCard decision={decision} detail /></Provider>);
  expect(screen.getByText("Chose: Accept and archive")).toBeTruthy();
  expect(screen.getByText("The supplier sent this bill twice.")).toBeTruthy();
  const alternatives = screen.getByRole("list", { name: "Alternatives, the chosen one marked" });
  expect(within(alternatives).getAllByRole("listitem")).toHaveLength(2);
  expect(within(alternatives).getByText("Accept and archive")).toBeTruthy();
  expect(within(alternatives).getByText("Proposed name")).toBeTruthy();
  expect(screen.getByText("Bill number")).toBeTruthy();
  expect(screen.queryByRole("radio")).toBeNull();
  expect(screen.queryByRole("button", { name: "Answer" })).toBeNull();
});

test.each([{ detail: false, is_open: true }, { detail: true, is_open: false }])(
  "a card whose stored context is invalid says so once (%o)", ({ detail, is_open }) => {
    const decision = decisionFixture({ is_open, context: { facts: [{ label: "Malformed", authority: "source", value: 2 }] } });
    render(<Provider><DecisionCard decision={decision} detail={detail} /></Provider>);
    expect(screen.getAllByRole("alert").map((alert) => alert.textContent)).toEqual(["Context is unavailable."]);
  },
);


test("a decision the reader cannot read renders as hidden, with no choices or records", () => {
  // The identity stub a redacting reference resolves to: its id, and null for every other field.
  const stub = decisionFixture({
    kind: null, kind_label: null, kind_description: null, revision: null, created_at: null, is_open: null, permissions: null, context: null,
    proposal: null, verdict: null, verdict_values: null, verdict_label: null, answered_at: null, records: null,
    requester: null, assignees: null, answered_by: null,
  });
  const { container } = render(<Provider><DecisionCard decision={stub} /></Provider>);
  expect(screen.getByText("You cannot see this question.")).toBeTruthy();
  expect(container.querySelector(`[data-decision="${stub.id}"]`)).toBeTruthy();
  expect(screen.queryByRole("radiogroup")).toBeNull();
  expect(screen.queryByRole("button")).toBeNull();
});

const createDecision = () => decisionFixture({ kind_description: "Name the note before it is made.", proposal: { alternatives: [
  { key: "create", label: "Create a note", outcome: "created", creates: { note: { model: "notes.Note", fields: {
    title: { choose: { initial: "Proposed title" } }, contact: { choose: { initial: null, filter: where } }, enabled: { set: true },
  } } } },
  { key: "reject", label: "Reject", outcome: "rejected" },
] } });

test("a record to create starts from its initial values, which the answer sends, edited or not", async () => {
  decide.mockResolvedValue({ decide: { ok: true, message: "" } });
  render(<ChooseHarness initial={createDecision()} />);
  expect(screen.getByText("Name the note before it is made.")).toBeTruthy();
  expect(screen.getByText("Proposed title")).toBeTruthy();
  expect(screen.getByText(/^New /).textContent).toBe("New Note");
  fireEvent.click(screen.getByRole("radio", { name: /^Create a note/ }));
  const title = screen.getByRole("textbox", { name: "Title" }) as HTMLInputElement;
  expect(title.value).toBe("Proposed title");
  expect(confirmDisabled()).toBe(false);
  fireEvent.change(title, { target: { value: "Edited title" } });
  fireEvent.click(screen.getByRole("button", { name: "Answer" }));
  await waitFor(() => expect(decide).toHaveBeenCalledExactlyOnceWith({ id: "dcn_review", revision: 3, chosen: ["create"],
    values: { note: { title: "Edited title", contact: null } } }));
});

test("a new revision starts a record to create from its initial values again", () => {
  render(<ChooseHarness initial={createDecision()} />);
  fireEvent.click(screen.getByRole("radio", { name: /^Create a note/ }));
  fireEvent.change(screen.getByRole("textbox", { name: "Title" }), { target: { value: "Edited title" } });
  fireEvent.click(screen.getByRole("button", { name: "Revise" }));
  expect(screen.queryByRole("textbox", { name: "Title" })).toBeNull();
  fireEvent.click(screen.getByRole("radio", { name: /^Create a note/ }));
  expect((screen.getByRole("textbox", { name: "Title" }) as HTMLInputElement).value).toBe("Proposed title");
});

test("a closed card names the values its answer gave the record it created", () => {
  render(<ChooseHarness initial={{ ...createDecision(), is_open: false, verdict: ["create"], verdict_label: "Create a note",
    verdict_values: { note: { title: "Edited title", contact: null } } }} />);
  expect(screen.getByText(/^Chose:/).textContent).toContain("Create a note: Edited title");
});
