// @vitest-environment happy-dom
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { RefusedSessionFiles } from "./RefusedSessionFiles";

const mocks = vi.hoisted(() => ({ files: [] as { name: string; message: string }[] }));
vi.mock("@angee/refine", async (original) => ({
  ...await original<typeof import("@angee/refine")>(),
  useAuthoredQuery: () => ({ data: { session_recorders: [{ id: "int-1", refused_files: mocks.files }] } }),
}));

afterEach(cleanup);

test("says nothing while every file was read", () => {
  mocks.files = [];
  expect(render(<RefusedSessionFiles />).container.textContent).toBe("");
});

test("names the first refused files with their reasons and counts the rest", () => {
  mocks.files = [{ name: "", message: "Gone." }, ...Array.from({ length: 6 }, (_, index) => ({
    name: `${index}.jsonl`, message: "Not a transcript.",
  }))];
  render(<RefusedSessionFiles />);
  expect(screen.getAllByRole("listitem").map((item) => item.textContent)).toEqual([
    "A file: Gone.", "0.jsonl: Not a transcript.", "1.jsonl: Not a transcript.", "2.jsonl: Not a transcript.",
    "3.jsonl: Not a transcript.", "And 2 more.",
  ]);
});
