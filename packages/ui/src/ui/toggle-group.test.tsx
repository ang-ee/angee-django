// @vitest-environment happy-dom
import * as React from "react";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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

test("a reason locks the group over disabled, describes every item and refuses every choice", () => {
  const change = vi.fn();
  render(<SegmentedControl aria-label="Company" options={OPTIONS} value="inherit" onValueChange={change} disabled
    disabledReason="Always on: other checks depend on it." />);
  const group = screen.getByRole("group", { name: "Company" });
  expect(group.getAttribute("aria-disabled")).toBe("true");
  expect(description(group)).toBe("Always on: other checks depend on it.");
  for (const item of within(group).getAllByRole("button")) {
    // Reachable and explained, though nothing can be chosen.
    expect([item.getAttribute("aria-disabled") === "true", item.hasAttribute("disabled")]).toEqual([false, false]);
    expect(description(item)).toBe("Always on: other checks depend on it.");
  }
  // A browser activates a button on Space or Enter by clicking it; happy-dom synthesizes no click from a
  // key, so the click stands in for both. Unlocked, the same click chooses (the next test), so this one
  // refuses for the reason alone.
  fireEvent.click(within(group).getByRole("button", { name: "Off" }));
  expect(change).not.toHaveBeenCalled();
  expect(within(group).getByRole("button", { name: "Company's", pressed: true })).toBeTruthy();
});

test("the arrow keys move between a locked control's items", async () => {
  render(<SegmentedControl aria-label="Company" options={OPTIONS} value="inherit" disabledReason="Locked." />);
  const [first, second] = screen.getAllByRole("button");
  act(() => first!.focus());
  fireEvent.focus(first!);
  fireEvent.keyDown(first!, { key: "ArrowRight" });
  await waitFor(() => expect(document.activeElement).toBe(second));
});

test("a controlled control with no value has none pressed, and a choice reaches the caller only", () => {
  const change = vi.fn();
  const { rerender } = render(<SegmentedControl aria-label="Bills" options={OPTIONS} value="on" onValueChange={change} />);
  expect(screen.getByRole("button", { name: "On", pressed: true })).toBeTruthy();
  for (const none of [null, undefined]) {
    rerender(<SegmentedControl aria-label="Bills" options={OPTIONS} value={none} onValueChange={change} />);
    expect(screen.queryAllByRole("button", { pressed: true })).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Off" }));
    // The caller decides: until it passes the choice back, none is pressed.
    expect(screen.queryAllByRole("button", { pressed: true })).toEqual([]);
  }
  expect(change).toHaveBeenCalledWith("off", expect.anything());
});

test("an empty option can be chosen", () => {
  render(<SegmentedControl aria-label="Kind" options={[{ value: "", label: "Any" }, { value: "a", label: "A" }]} value="" />);
  expect(screen.getByRole("button", { name: "Any", pressed: true })).toBeTruthy();
});

test("a focused item keeps its element and focus as the reason comes and goes", () => {
  const { rerender } = render(<SegmentedControl aria-label="Tax" options={OPTIONS} value="on" disabledReason={null} />);
  const on = screen.getByRole("button", { name: "On" });
  on.focus();
  rerender(<SegmentedControl aria-label="Tax" options={OPTIONS} value="on" disabledReason="Locked for now." />);
  expect(screen.getByRole("button", { name: "On" })).toBe(on);
  expect(document.activeElement).toBe(on);
  expect(screen.getByRole("group", { name: "Tax" }).getAttribute("aria-disabled")).toBe("true");
  rerender(<SegmentedControl aria-label="Tax" options={OPTIONS} value="on" disabledReason="" />);
  expect(screen.getByRole("button", { name: "On" })).toBe(on);
  expect(document.activeElement).toBe(on);
  expect(screen.getByRole("group", { name: "Tax" }).hasAttribute("aria-disabled")).toBe(false);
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
