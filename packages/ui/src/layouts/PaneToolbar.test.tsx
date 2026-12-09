// @vitest-environment happy-dom

import { render, screen } from "@testing-library/react";
import { expect, test } from "vitest";

import { PaneToolbar, PaneToolbarHost } from "./PaneToolbar";

test("multiple pane toolbars remain intrinsic rows when they fall back inline above a tree", () => {
  render(
    <PaneToolbarHost>
      <div data-testid="navigator" className="flex min-h-0 flex-1 flex-col">
        <PaneToolbar selector={<span>Assets</span>} />
        <span>All files</span>
        <PaneToolbar overflow />
        <div className="min-h-0 flex-1">Folders</div>
      </div>
    </PaneToolbarHost>,
  );

  const navigator = screen.getByTestId("navigator");
  const toolbars = screen.getAllByRole("toolbar");
  expect(toolbars).toHaveLength(2);
  expect(toolbars[0]?.contains(screen.getByText("Assets"))).toBe(true);
  expect(toolbars[1]?.contains(screen.getByRole("button", { name: "More" }))).toBe(true);
  for (const toolbar of toolbars) {
    expect(toolbar.parentElement).toBe(navigator);
    // Width fills the pane; main-axis growth would take height away from the tree.
    expect(toolbar.classList.contains("w-full")).toBe(true);
    expect(toolbar.classList.contains("flex-1")).toBe(false);
    expect(toolbar.classList.contains("shrink-0")).toBe(true);
  }
});

test("an action is ghost by default and primary only when it opts in", () => {
  render(<PaneToolbar actions={[
    { icon: "plus", label: "Add step", text: true, tone: "primary" },
    { icon: "check", label: "Save draft", text: true },
  ]} />);
  expect(screen.getByRole("button", { name: "Add step" }).className).toContain("bg-brand");
  expect(screen.getByRole("button", { name: "Save draft" }).className).not.toContain("bg-brand");
});

test("a record row keeps the pane row's height and stands off the tab strip above it", () => {
  const { container } = render(<PaneToolbarHost align="record"><span>content</span></PaneToolbarHost>);
  const row = container.firstElementChild?.firstElementChild as HTMLElement;
  expect(row.className.split(" ")).toEqual(expect.arrayContaining(["h-8", "mt-2", "border-b"]));
  const pane = render(<PaneToolbarHost><span>content</span></PaneToolbarHost>).container.firstElementChild?.firstElementChild as HTMLElement;
  expect(pane.className.split(" ")).toEqual(expect.arrayContaining(["h-8"]));
  expect(pane.className.split(" ")).not.toContain("mt-2");
});
