// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { Switch, SwitchRow } from "./switch";

afterEach(cleanup);

const description = (control: HTMLElement) => (control.getAttribute("aria-describedby") ?? "")
  .split(" ").filter(Boolean).map((id) => document.getElementById(id)?.textContent ?? "").join(" ");

test("a reason disables the switch, describes it and keeps it focusable; a click, Space or Enter changes nothing", () => {
  const change = vi.fn();
  render(<>
    <Switch aria-label="Plain" disabled />
    <Switch aria-label="Explained" checked disabledReason="Other checks depend on it." onCheckedChange={change} />
  </>);
  expect(screen.getByRole("switch", { name: "Plain" }).tabIndex).toBe(-1);
  const control = screen.getByRole("switch", { name: "Explained" });
  expect(control.getAttribute("aria-disabled")).toBe("true");
  expect(control.tabIndex).toBe(0);
  expect(description(control)).toBe("Other checks depend on it.");
  fireEvent.keyDown(control, { key: " " });
  fireEvent.keyUp(control, { key: " " });
  fireEvent.keyDown(control, { key: "Enter" });
  fireEvent.click(control);
  expect(change).not.toHaveBeenCalled();
  expect(control.getAttribute("aria-checked")).toBe("true");
});

test("a focused switch keeps its element and focus as its reason comes and goes", () => {
  const { rerender } = render(<Switch aria-label="Check" disabledReason={null} />);
  const control = screen.getByRole("switch", { name: "Check" });
  control.focus();
  rerender(<Switch aria-label="Check" disabledReason="Other checks depend on it." />);
  expect(screen.getByRole("switch", { name: "Check" })).toBe(control);
  expect(document.activeElement).toBe(control);
  rerender(<Switch aria-label="Check" disabledReason="" />);
  expect(screen.getByRole("switch", { name: "Check" })).toBe(control);
  expect(control.getAttribute("aria-disabled") ?? "false").toBe("false");
  expect(description(control)).toBe("");
});

test("a row's description describes its switch, before a reason and after the caller's own description", () => {
  render(<>
    <span id="own">Runs on every bill.</span>
    <SwitchRow aria-label="Company" aria-describedby="own" label="Company" description="What it does"
      disabledReason="Other checks depend on it." checked />
    <SwitchRow aria-label="Tax" label="Tax" />
  </>);
  expect(description(screen.getByRole("switch", { name: "Company" })))
    .toBe("Runs on every bill. What it does Other checks depend on it.");
  expect(screen.getByRole("switch", { name: "Tax" }).hasAttribute("aria-describedby")).toBe(false);
});

test("a row names its switch by its label, so the description is announced once, as the description", () => {
  render(<SwitchRow label="Duplicate" description="Looks for the same number." />);
  const control = screen.getByRole("switch", { name: "Duplicate" });
  expect(control.getAttribute("aria-labelledby")).toBeTruthy();
  expect(description(control)).toBe("Looks for the same number.");
});
