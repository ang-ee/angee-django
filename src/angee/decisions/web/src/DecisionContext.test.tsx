// @vitest-environment happy-dom
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, test, vi } from "vitest";
import { ShellPageTestProviders } from "@angee/app/testing";
import { createRouteHref, defaultWidgets } from "@angee/ui";
import { createUiTestProviders } from "@angee/ui/testing";
import { testDataResource } from "@angee/metadata/testing";

import { DecisionContext as DecisionContextView, FactValue, parseDecisionContext } from "./DecisionContext";

/** The card checks a stored context once and passes the result; these tests check each one as it renders. */
function DecisionContext({ context, ...props }: { context: unknown; reasonOnly?: boolean; representedRecords?: readonly string[] }) {
  return <DecisionContextView context={parseDecisionContext(context)} {...props} />;
}

const { Provider, clearClients } = createUiTestProviders({
  resources: [testDataResource("notes.Note"), testDataResource("storage.File"), testDataResource("knowledge.Page")],
});
const runtime = {
  routeHref: createRouteHref([
    { name: "notes.record", path: "/notes/$id" },
    { name: "storage.file", path: "/storage/$id" },
    { name: "knowledge.page", path: "/knowledge/$id" },
  ]),
  routesByResource: {
    "notes.Note": { collection: "notes", record: { name: "notes.record", param: "id" } },
    "storage.File": { collection: "storage.files", record: { name: "storage.file", param: "id" } },
    "knowledge.Page": { collection: "knowledge", record: { name: "knowledge.page", param: "id" } },
  },
};
afterEach(() => { cleanup(); clearClients(); });

describe("decision context", () => {
  test("a proposed relation retains its readable reference label", () => {
    render(<Provider><ShellPageTestProviders runtime={runtime}><FactValue value="nte_related" relationModel="notes.Note"
      label="Related note" tab="details" search={{ query: "passage" }} /></ShellPageTestProviders></Provider>);
    expect(screen.getByRole("link", { name: "Related note" }).getAttribute("href")).toBe("/notes/nte_related?recordTab=details&query=passage");
    expect(screen.queryByText("nte_related")).toBeNull();
  });

  test("shows attributed facts and links evidence to its record tab and preview page", async () => {
    const evidence = { model: "storage.File", id: "fil_source", pointer: "/count", label: "Evidence file", tab: "preview", search: { previewPage: "fil_source:2", stale: null } };
    render(<Provider><ShellPageTestProviders runtime={runtime}><DecisionContext context={{
      facts: [{ pointer: "/count", label: "Count", value: 7, authority: "source", evidence: [evidence] }],
      references: [{ model: "notes.Note", id: "nte_related", pointer: "", label: "Related note" }],
    }} /></ShellPageTestProviders></Provider>);
    expect(await screen.findByText("7")).toBeTruthy();
    expect(screen.getByText("Count")).toBeTruthy();
    expect(screen.queryByText("(correction)")).toBeNull();
    expect(screen.getByRole("heading", { name: "Facts", level: 2 })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Evidence for Count", level: 3 })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "References", level: 2 })).toBeTruthy();
    expect(within(screen.getByRole("region", { name: "References" })).getByRole("link", { name: "Related note" }).getAttribute("href")).toBe("/notes/nte_related");
    expect(screen.getByRole("link", { name: "Evidence file" }).getAttribute("href")).toBe("/storage/fil_source?recordTab=preview&previewPage=fil_source%3A2");
    expect(screen.queryByRole("button", { name: "Evidence file" })).toBeNull();
  });

  test("uses a retained reference label when no model preview is composed", async () => {
    const getOne = vi.fn();
    render(<Provider dataProvider={{ getOne }}><ShellPageTestProviders runtime={runtime}>
      <DecisionContext context={{ references: [{
        model: "knowledge.Page", id: "knp_policy", pointer: "", label: "Retained page label",
      }] }} />
    </ShellPageTestProviders></Provider>);
    expect(screen.getByRole("link", { name: "Retained page label" }).getAttribute("href")).toBe("/knowledge/knp_policy");
    expect(getOne).not.toHaveBeenCalled();
  });

  test("renders nothing for empty context", () => {
    const { container } = render(<ShellPageTestProviders><DecisionContext context={{}} /></ShellPageTestProviders>);
    expect(container.textContent).toBe("");
  });

  test("omits empty fact sections while preserving independent references", () => {
    const facts = [
      { pointer: "/missing", label: "Missing", value: null, authority: "unverified" },
      { pointer: "/blank", label: "Blank", value: "", authority: "source" },
    ];
    const { container, rerender } = render(<Provider><ShellPageTestProviders runtime={runtime}>
      <DecisionContext context={{ facts }} />
    </ShellPageTestProviders></Provider>);
    expect(container.textContent).toBe("");
    expect(screen.queryByRole("region", { name: "Facts" })).toBeNull();
    rerender(<Provider><ShellPageTestProviders runtime={runtime}><DecisionContext context={{ facts,
      references: [{ model: "notes.Note", id: "nte_related", label: "Related note" }],
    }} /></ShellPageTestProviders></Provider>);
    expect(screen.getByRole("link", { name: "Related note" })).toBeTruthy();
    expect(screen.queryByRole("heading", { name: "Facts" })).toBeNull();
    expect(screen.queryByText("Missing")).toBeNull();
  });

  test("retains meaningful zero and false facts", () => {
    render(<ShellPageTestProviders><DecisionContext context={{ facts: [
      { pointer: "/count", label: "Count", value: 0, authority: "source" },
      { pointer: "/paid", label: "Paid", value: false, authority: "source" },
    ] }} /></ShellPageTestProviders>);
    expect(screen.getByRole("heading", { name: "Facts" })).toBeTruthy();
    expect(screen.getByText("0")).toBeTruthy();
    expect(screen.getByText("No")).toBeTruthy();
  });

  test("omits empty address components and reads formatted facts through registered widgets", () => {
    render(<ShellPageTestProviders runtime={{ widgets: defaultWidgets }}><DecisionContext context={{ facts: [
      { pointer: "/address", label: "Address", authority: "source", value: { street: "Oak Street", po_box: null, city: "" } },
      { pointer: "/date", label: "Date", authority: "source", value: "2026-10-04", widget: "date" },
    ] }} /></ShellPageTestProviders>);
    expect(screen.getByText("Oak Street")).toBeTruthy();
    expect(screen.queryByText("Po Box")).toBeNull();
    expect(screen.queryByText("City")).toBeNull();
    expect(screen.queryByText("2026-10-04")).toBeNull();
  });

  test("a percentage fact uses the native display widget while retaining its exact value", () => {
    const fact = Object.freeze({ pointer: "/variance", label: "Amount variance percent", authority: "source",
      value: "65.68738656987295825771324864", widget: "percent" });
    render(<ShellPageTestProviders runtime={{ widgets: defaultWidgets }}><DecisionContext context={{ facts: [fact] }} /></ShellPageTestProviders>);
    expect(screen.getByText("65.69%")).toBeTruthy();
    expect(screen.queryByText(fact.value)).toBeNull();
    expect(fact.value).toBe("65.68738656987295825771324864");
  });

  test("shows structured facts as readable fields without a JSON code block", () => {
    const { container } = render(<ShellPageTestProviders><DecisionContext context={{ facts: [{
      pointer: "/review", label: "Review", authority: "source", value: {
        source_name: "Draft", reviewed: true, lines: [{ line_number: 1, text: "Ready" }],
      },
    }] }} /></ShellPageTestProviders>);
    expect(screen.getByText("Source Name")).toBeTruthy();
    expect(screen.getByText("Draft")).toBeTruthy();
    expect(screen.getByText("Line Number")).toBeTruthy();
    expect(screen.getByText("Ready")).toBeTruthy();
    expect(container.querySelector("pre, code")).toBeNull();
  });

  test("draws a table fact as a table under its label, with its headings and cells", () => {
    render(<ShellPageTestProviders><DecisionContext context={{ facts: [{
      pointer: "/lines", label: "Lines", authority: "correction", columns: ["Description", "Quantity", "Paid"],
      value: [["Piano tuning", 1, true], ["Travel", null, false]], widget: null, row: {},
    }] }} /></ShellPageTestProviders>);
    const table = screen.getByRole("table", { name: "Lines (correction)" });
    expect(screen.getByRole("heading", { name: "Lines (correction)", level: 3 })).toBeTruthy();
    expect(screen.getByRole("group", { name: "Lines (correction)" }).contains(table)).toBe(true);
    expect(within(table).getAllByRole("columnheader").map((head) => head.textContent)).toEqual(["Description", "Quantity", "Paid"]);
    expect(within(table).getAllByRole("columnheader").every((head) => head.getAttribute("scope") === "col")).toBe(true);
    expect(within(table).getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["Piano tuning", "1", "Yes", "Travel", "—", "No"]);
  });

  test("keeps the facts in order: each run of plain facts is one grid and a table stands between them", () => {
    const { container } = render(<ShellPageTestProviders><DecisionContext context={{ facts: [
      { pointer: "/supplier", label: "Supplier", authority: "source", value: "Acme Ltd" },
      { pointer: "/number", label: "Number", authority: "source", value: "INV-7" },
      { pointer: "/lines", label: "Lines", authority: "source", columns: ["Description"], value: [["Tuning"]] },
      { pointer: "/checks", label: "Checks", authority: "source", columns: ["Check", "Status"], value: [["Total", "Passed"]] },
      { pointer: "/total", label: "Total", authority: "source", value: "120.00" },
    ] }} /></ShellPageTestProviders>);
    const drawn = [...container.querySelectorAll("dl, table")].map((element) => element.tagName === "TABLE"
      ? element.getAttribute("aria-labelledby") && document.getElementById(element.getAttribute("aria-labelledby")!)?.textContent
      : [...element.querySelectorAll("dt")].map((term) => term.textContent).join(", "));
    expect(drawn).toEqual(["Supplier, Number", "Lines", "Checks", "Total"]);
  });

  test("links a table fact's evidence below its table", () => {
    render(<Provider><ShellPageTestProviders runtime={runtime}><DecisionContext context={{ facts: [{
      pointer: "/lines", label: "Lines", authority: "source", columns: ["Description"], value: [["Tuning"]],
      evidence: [{ model: "storage.File", id: "fil_bill", label: "Bill" }],
    }] }} /></ShellPageTestProviders></Provider>);
    expect(screen.getByRole("heading", { name: "Evidence for Lines", level: 4 })).toBeTruthy();
    const link = screen.getByRole("link", { name: "Bill" });
    expect(link.getAttribute("href")).toBe("/storage/fil_bill");
    expect(screen.getByRole("table", { name: "Lines" }).compareDocumentPosition(link) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  test("leaves out a table's evidence the card already shows as a concerned record", () => {
    render(<Provider><ShellPageTestProviders runtime={runtime}><DecisionContext representedRecords={["fil_bill"]} context={{ facts: [{
      pointer: "/lines", label: "Lines", authority: "source", columns: ["Description"], value: [["Tuning"]],
      evidence: [{ model: "storage.File", id: "fil_bill", label: "Bill" }],
    }] }} /></ShellPageTestProviders></Provider>);
    expect(screen.getByRole("table", { name: "Lines" })).toBeTruthy();
    expect(screen.queryByRole("link", { name: "Bill" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Evidence for Lines" })).toBeNull();
  });

  test("a table with no rows shows the empty placeholder under its headings", () => {
    render(<ShellPageTestProviders><DecisionContext context={{ facts: [{
      pointer: "/checks", label: "Checks", authority: "source", columns: ["Check", "Status"], value: [],
    }] }} /></ShellPageTestProviders>);
    const table = screen.getByRole("table", { name: "Checks" });
    expect(within(table).getAllByRole("columnheader").map((head) => head.textContent)).toEqual(["Check", "Status"]);
    const [empty] = within(table).getAllByRole("cell");
    expect(empty?.textContent).toBe("—");
    expect(empty?.getAttribute("colspan")).toBe("2");
  });

  test("a plain fact that is not the source's says so in words", () => {
    render(<ShellPageTestProviders><DecisionContext context={{ facts: [
      { pointer: "/amount", label: "Amount", authority: "correction", value: "120.00" },
      { pointer: "/paid", label: "Paid", authority: "unverified", value: false },
    ] }} /></ShellPageTestProviders>);
    expect(screen.getByText("(correction)")).toBeTruthy();
    expect(screen.getByText("(unverified)")).toBeTruthy();
  });

  test.each([
    { facts: [{ label: "Malformed", authority: "source", value: 2 }] },
    { references: [{ model: "notes.Note", id: "nte_bad", page: "two" }] },
    { facts: [], references: [], evidence: [] },
    { facts: [{ pointer: "/t", label: "Short row", authority: "source", columns: ["A", "B"], value: [["only one"]] }] },
    { facts: [{ pointer: "/t", label: "Nested cell", authority: "source", columns: ["A"], value: [[["x"]]] }] },
    { facts: [{ pointer: "/t", label: "Not rows", authority: "source", columns: ["A"], value: "x" }] },
    { facts: [{ pointer: "/t", label: "Widget", authority: "source", columns: ["A"], value: [["1"]], widget: "money" }] },
    { facts: [{ pointer: "/t", label: "No headings", authority: "source", columns: [], value: [] }] },
    { facts: [{ pointer: "/t", label: "Long row", authority: "source", columns: ["A", "B"], value: [["1", "2", "3"]] }] },
    { facts: [{ pointer: "/t", label: "Object cell", authority: "source", columns: ["A"], value: [[{}]] }] },
    { facts: [{ pointer: "/t", label: "Row", authority: "source", columns: ["A"], value: [["1"]], row: { currency: "EUR" } }] },
  ])("shows a readable error for unsupported retained context", (context) => {
    render(<ShellPageTestProviders><DecisionContext context={context} /></ShellPageTestProviders>);
    expect(screen.getByRole("alert").textContent).toContain("Context is unavailable.");
  });
});
