// @vitest-environment happy-dom
import * as React from "react";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { SegmentedControl } from "./toggle-group";

afterEach(cleanup);

const OPTIONS = [
  { value: "inherit", label: "Company's" },
  { value: "on", label: "On" },
  { value: "off", label: "Off" },
] as const;

const description = (element: HTMLElement) => (element.getAttribute("aria-describedby") ?? "")
  .split(" ").filter(Boolean).map((id) => document.getElementById(id)?.textContent ?? "").join(" ");

test("the control ref lands on the pressed item, else the first enabled one", () => {
  const pressed = React.createRef<HTMLButtonElement>();
  const first = React.createRef<HTMLButtonElement>();
  render(<>
    <SegmentedControl aria-label="Pressed" options={OPTIONS} value="off" controlRef={pressed} />
    <SegmentedControl aria-label="None" options={[{ value: "a", label: "A", disabled: true }, { value: "b", label: "B" }]}
      controlRef={first} />
  </>);
  expect(pressed.current).toBe(within(screen.getByRole("group", { name: "Pressed" })).getByRole("button", { name: "Off" }));
  expect(first.current).toBe(within(screen.getByRole("group", { name: "None" })).getByRole("button", { name: "B" }));
});

test("a reason describes every item and refuses every choice, by click, Space or Enter, over disabled", () => {
  const change = vi.fn();
  render(<SegmentedControl aria-label="Company" options={OPTIONS} value="inherit" onValueChange={change} disabled
    disabledReason="Always on: other checks depend on it." />);
  const group = screen.getByRole("group", { name: "Company" });
  expect(description(group)).toBe("Always on: other checks depend on it.");
  for (const item of within(group).getAllByRole("button")) {
    // Reachable and explained, though nothing can be chosen.
    expect([item.getAttribute("aria-disabled"), item.hasAttribute("disabled")]).toEqual(["true", false]);
    expect(description(item)).toBe("Always on: other checks depend on it.");
  }
  const off = within(group).getByRole("button", { name: "Off" });
  off.focus();
  fireEvent.keyDown(off, { key: " " });
  fireEvent.keyUp(off, { key: " " });
  fireEvent.keyDown(off, { key: "Enter" });
  fireEvent.click(off);
  expect(change).not.toHaveBeenCalled();
  expect(within(group).getByRole("button", { name: "Company's", pressed: true })).toBeTruthy();
});

test("a focused item keeps its element and focus as the reason comes and goes", () => {
  const { rerender } = render(<SegmentedControl aria-label="Tax" options={OPTIONS} value="on" disabledReason={null} />);
  const on = screen.getByRole("button", { name: "On" });
  on.focus();
  rerender(<SegmentedControl aria-label="Tax" options={OPTIONS} value="on" disabledReason="Locked for now." />);
  expect(screen.getByRole("button", { name: "On" })).toBe(on);
  expect(document.activeElement).toBe(on);
  expect(on.getAttribute("aria-disabled")).toBe("true");
  rerender(<SegmentedControl aria-label="Tax" options={OPTIONS} value="on" disabledReason="" />);
  expect(screen.getByRole("button", { name: "On" })).toBe(on);
  expect(document.activeElement).toBe(on);
  expect(on.hasAttribute("aria-disabled")).toBe(false);
});

test("without a value the control keeps its own choice from its default, and a choice reaches the caller", () => {
  const change = vi.fn();
  render(<SegmentedControl aria-label="Tax" options={OPTIONS} defaultValue="inherit" onValueChange={change} />);
  expect(screen.getByRole("button", { name: "Company's", pressed: true })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "On" }));
  expect(change).toHaveBeenCalledWith("on", expect.anything());
  expect(screen.getByRole("button", { name: "On", pressed: true })).toBeTruthy();
  // Pressing the chosen option again keeps it.
  fireEvent.click(screen.getByRole("button", { name: "On" }));
  expect(change).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("button", { name: "On", pressed: true })).toBeTruthy();
});

test("disabled without a reason disables the items natively", () => {
  render(<SegmentedControl aria-label="Read" options={OPTIONS} value="on" disabled />);
  expect(screen.getAllByRole("button").every((item) => item.hasAttribute("disabled"))).toBe(true);
});
