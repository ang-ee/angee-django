// @vitest-environment happy-dom

import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, test } from "vitest";

import { passwordWidget } from "./scalarText";

const Edit = passwordWidget.edit;
const Read = passwordWidget.read;

describe("password widget", () => {
  test("enters a secret masked, with the hint that keeps the person's saved sign-in out of it", () => {
    render(<Edit value="" field={{ label: "Service key", placeholder: "Paste the key" }} />);
    const input = screen.getByLabelText("Service key") as HTMLInputElement;
    expect(input.type).toBe("password");
    expect(input.getAttribute("autocomplete")).toBe("new-password");
    expect(input.placeholder).toBe("Paste the key");
  });

  test("starts masked, and its labelled toggle shows the value as typed and masks it again", () => {
    render(<Edit value="• pasted-secret" field={{ label: "Client secret" }} />);
    const input = screen.getByLabelText("Client secret") as HTMLInputElement;
    const toggle = screen.getByRole("button", { name: "Show Client secret" });
    expect(input.type).toBe("password");
    expect(toggle.getAttribute("aria-pressed")).toBe("false");

    fireEvent.click(toggle);
    expect(input.type).toBe("text");
    expect(input.value).toBe("• pasted-secret");
    expect(toggle.getAttribute("aria-pressed")).toBe("true");
    expect(input.getAttribute("autocomplete")).toBe("new-password");

    fireEvent.click(toggle);
    expect(input.type).toBe("password");
    expect(toggle.getAttribute("aria-pressed")).toBe("false");
  });

  test("its toggle is a keyboard-reachable button that never submits the form, and keeps the field's autocomplete", () => {
    render(<Edit value="" field={{ label: "Password", autoComplete: "current-password" }} />);
    const toggle = screen.getByRole("button", { name: "Show Password" }) as HTMLButtonElement;
    expect(toggle.type).toBe("button");
    expect(toggle.disabled).toBe(false);
    toggle.focus();
    expect(document.activeElement).toBe(toggle);
    fireEvent.click(toggle);
    expect((screen.getByLabelText("Password") as HTMLInputElement).getAttribute("autocomplete")).toBe("current-password");
  });

  test("reads a value as a mask and no value as nothing", () => {
    const { container, rerender } = render(<Read value="invented-secret" />);
    expect(container.textContent).toBe("••••••••");
    rerender(<Read value="" />);
    expect(container.textContent).toBe("");
    rerender(<Read value={null} />);
    expect(container.textContent).toBe("");
  });
});
