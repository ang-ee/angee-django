// @vitest-environment happy-dom

import { render, screen } from "@testing-library/react";
import { expect, test } from "vitest";

import { ScrollArea, scrollAreaVariants } from "./scroll-area";

test("viewportProps reach the viewport, the element that scrolls, and the owner keeps its classes", () => {
  render(<>
    <h3 id="lines">Order lines</h3>
    <ScrollArea scrollbars="horizontal" viewportClassName="caller-viewport"
      viewportProps={{ role: "group", "aria-labelledby": "lines" }}>
      <p>Piano tuning</p>
    </ScrollArea>
  </>);
  const viewport = screen.getByRole("group", { name: "Order lines" });
  expect(viewport.contains(screen.getByText("Piano tuning"))).toBe(true);
  expect(viewport.className.split(" ")).toEqual(expect.arrayContaining(["outline-none", "caller-viewport"]));
});

test("the root rings while its own child, the viewport, has keyboard focus; the viewport draws no outline", () => {
  const styles = scrollAreaVariants();
  expect(styles.root().split(" ")).toContain("has-[>:focus-visible]:focus-ring");
  expect(styles.viewport().split(" ")).toContain("outline-none");
  const { container } = render(<ScrollArea><p>Piano tuning</p></ScrollArea>);
  const root = container.firstElementChild as HTMLElement;
  expect(root.className.split(" ")).toContain("has-[>:focus-visible]:focus-ring");
  expect(root.firstElementChild?.contains(screen.getByText("Piano tuning"))).toBe(true);
});
