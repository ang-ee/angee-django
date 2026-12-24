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

test("the focus ref lands on the pressed item, else the first enabled one", () => {
  const pressed = React.createRef<HTMLButtonElement>();
  const first = React.createRef<HTMLButtonElement>();
  render(<>
    <SegmentedControl aria-label="Pressed" options={OPTIONS} value="off" focusRef={pressed} />
    <SegmentedControl aria-label="None" options={[{ value: "a", label: "A", disabled: true }, { value: "b", label: "B" }]}
      focusRef={first} />
  </>);
  expect(pressed.current).toBe(within(screen.getByRole("group", { name: "Pressed" })).getByRole("button", { name: "Off" }));
  expect(first.current).toBe(within(screen.getByRole("group", { name: "None" })).getByRole("button", { name: "B" }));
});

test("a reason describes the control and refuses every choice, its items staying in the tab order", () => {
  const change = vi.fn();
  render(<SegmentedControl aria-label="Company" options={OPTIONS} value="inherit" onValueChange={change}
    disabledReason="Always on: other checks depend on it." />);
  const group = screen.getByRole("group", { name: "Company" });
  const ids = (group.getAttribute("aria-describedby") ?? "").split(" ").filter(Boolean);
  expect(ids.map((id) => document.getElementById(id)?.textContent)).toEqual(["Always on: other checks depend on it."]);
  const off = within(group).getByRole("button", { name: "Off" });
  expect(off.getAttribute("aria-disabled")).toBe("true");
  expect(off.hasAttribute("disabled")).toBe(false);
  fireEvent.click(off);
  expect(change).not.toHaveBeenCalled();
});

test("without a reason a choice reaches the caller", () => {
  const change = vi.fn();
  render(<SegmentedControl aria-label="Tax" options={OPTIONS} value="inherit" onValueChange={change} disabledReason={null} />);
  fireEvent.click(screen.getByRole("button", { name: "On" }));
  expect(change).toHaveBeenCalledWith("on", expect.anything());
  expect(screen.getByRole("button", { name: "On" }).hasAttribute("aria-disabled")).toBe(false);
});
