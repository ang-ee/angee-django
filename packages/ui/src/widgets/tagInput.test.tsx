// @vitest-environment happy-dom

import { fireEvent, render, screen } from "@testing-library/react";
import { expect, test, vi } from "vitest";

import { tagInputWidget } from "./tagInput";

test("tag input removes a chip or the last tag, and adds typed tags once", () => {
  const Edit = tagInputWidget.edit;
  const onChange = vi.fn();
  render(<Edit value={["triage", " backend ", "triage", ""]} field={{ label: "Labels" }} onChange={onChange} />);
  expect(screen.getAllByRole("button", { name: /^Remove / })).toHaveLength(2);

  fireEvent.click(screen.getByRole("button", { name: "Remove triage" }));
  expect(onChange).toHaveBeenLastCalledWith(["backend"]);
  const input = screen.getByRole("textbox", { name: "Labels" });
  fireEvent.keyDown(input, { key: "Backspace" });
  expect(onChange).toHaveBeenLastCalledWith(["triage"]);
  fireEvent.change(input, { target: { value: "backend, release" } });
  expect(onChange).toHaveBeenLastCalledWith(["triage", "backend", "release"]);
});

test("a read-only tag list shows each distinct tag without remove buttons", () => {
  const Read = tagInputWidget.read;
  render(<Read value={["triage", "triage", "backend"]} />);
  expect(screen.getAllByText("triage")).toHaveLength(1);
  expect(screen.getByText("backend")).toBeTruthy();
  expect(screen.queryByRole("button")).toBeNull();
});

test("with many tags the field grows to fit wrapped rows instead of keeping one row's height", () => {
  const Edit = tagInputWidget.edit;
  const tags = Array.from({ length: 14 }, (_, index) => `column_${index + 1}`);
  const { container } = render(<Edit value={tags} field={{ label: "Columns" }} />);
  const box = container.firstElementChild as HTMLElement;
  const classes = box.className.split(" ");
  expect(classes).toEqual(expect.arrayContaining(["flex-wrap", "h-auto", "min-h-input-h", "gap-1", "py-1"]));
  expect(classes).not.toContain("h-input-h");
  expect(screen.getAllByRole("button", { name: /^Remove / })).toHaveLength(14);
});
