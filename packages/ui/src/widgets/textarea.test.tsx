// @vitest-environment happy-dom

import { render, screen } from "@testing-library/react";
import { EditorView } from "@codemirror/view";
import { describe, expect, test } from "vitest";

import { templatePlaceholders } from "./template-placeholders";
import { textareaWidget } from "./textarea";

const Edit = textareaWidget.edit;

describe("textarea widget", () => {
  test("shows the field's placeholder, else its label", () => {
    const { rerender } = render(<Edit value="" field={{ label: "Key file", placeholder: "Paste the key file" }} />);
    expect((screen.getByLabelText("Key file") as HTMLTextAreaElement).placeholder).toBe("Paste the key file");
    rerender(<Edit value="" field={{ label: "Notes" }} />);
    expect((screen.getByLabelText("Notes") as HTMLTextAreaElement).placeholder).toBe("Notes");
  });
});

describe("textarea template mode", () => {
  test("marks format fields, skips escaped braces, and flags inputs not declared", () => {
    const text = "Brief {input[focus]} for {subject[sqid]} {{literal}} {input[ghost]}";
    expect(templatePlaceholders(text, ["focus"]).map(({ from, to, unknown }) => [text.slice(from, to), unknown])).toEqual([
      ["{input[focus]}", false], ["{subject[sqid]}", false], ["{input[ghost]}", true],
    ]);
    // Without declared inputs the template reads `data`; no input is unknown.
    expect(templatePlaceholders(text, []).some((field) => field.unknown)).toBe(false);
  });

  test("renders the shared editor with marked fields only when opted in", () => {
    const { container, rerender } = render(<Edit value="Hi {input[focus]} {input[ghost]}" row={{ inputs: ["focus"] }}
      field={{ label: "Prompt", widgetOptions: { template: { inputs: "inputs" } } }} />);
    expect(container.querySelector("textarea")).toBeNull();
    const marks = [...container.querySelectorAll(".cm-template-placeholder")];
    expect(marks.map((mark) => [mark.textContent, mark.hasAttribute("data-unknown")])).toEqual([
      ["{input[focus]}", false], ["{input[ghost]}", true],
    ]);
    rerender(<Edit value="Hi {input[focus]}" field={{ label: "Prompt" }} />);
    expect(container.querySelector("textarea")).not.toBeNull();
    expect(container.querySelector(".cm-template-placeholder")).toBeNull();
  });

  test("a single-line template keeps its marks and turns a pasted newline into a space", () => {
    const changes: string[] = [];
    const { container } = render(<Edit value="https://x.test/{input[id]}" row={{ inputs: ["id"] }} onChange={(value) => changes.push(value)}
      field={{ label: "URL", widgetOptions: { template: { inputs: "inputs", singleLine: true } } }} />);
    expect([...container.querySelectorAll(".cm-template-placeholder")].map((mark) => mark.textContent)).toEqual(["{input[id]}"]);
    const view = EditorView.findFromDOM(container.querySelector(".cm-editor") as HTMLElement)!;
    view.dispatch({ changes: { from: view.state.doc.length, insert: "\n?a=1" } });
    expect(view.state.doc.lines).toBe(1);
    expect(changes.at(-1)).toBe("https://x.test/{input[id]} ?a=1");
  });
});
