// @vitest-environment happy-dom

import { render, screen } from "@testing-library/react";
import { expect, test } from "vitest";

import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow, tableVariants } from "./table";

const WRAPPED = ["h-auto", "py-1.5", "align-top", "whitespace-normal", "break-words"];

test("wrap gives headings and cells one height and alignment: as tall as their lines, top-aligned", () => {
  render(<Table>
    <TableHeader><TableRow><TableHead wrap>Description</TableHead><TableHead>Quantity</TableHead></TableRow></TableHeader>
    <TableBody><TableRow><TableCell wrap>Piano tuning</TableCell><TableCell>1</TableCell></TableRow></TableBody>
  </Table>);
  const [wrappedHead, head] = screen.getAllByRole("columnheader");
  const [wrappedCell, cell] = screen.getAllByRole("cell");
  for (const wrapped of [wrappedHead!, wrappedCell!]) {
    expect(wrapped.className.split(" ")).toEqual(expect.arrayContaining(WRAPPED));
    expect(wrapped.className.split(" ")).not.toContain("h-10");
    expect(wrapped.hasAttribute("wrap")).toBe(false);
  }
  expect(head!.className.split(" ")).toEqual(expect.arrayContaining(["h-10", "align-middle", "whitespace-nowrap"]));
  expect(cell!.className.split(" ")).toEqual(expect.arrayContaining(["h-10", "align-middle"]));
  expect(head!.getAttribute("scope")).toBe("col");
});

test("wrap is off by default, so every other table keeps its row height", () => {
  const styles = tableVariants();
  expect(styles.head()).not.toContain("h-auto");
  expect(styles.cell()).not.toContain("h-auto");
});
