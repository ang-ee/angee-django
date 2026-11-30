// @vitest-environment happy-dom

import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, test, vi } from "vitest";

import { passwordWidget } from "./scalarText";

const Edit = passwordWidget.edit;
const Read = passwordWidget.read;

describe("password widget", () => {
  test("enters a secret masked, with the hint that keeps the person's saved sign-in out of it", () => {
    render(<Edit value="" field={{ label: "Service key", placeholder: "Paste the key" }} />);
    const input = screen.getByLabelText<HTMLInputElement>("Service key");
    expect(input.type).toBe("password");
    expect(input.getAttribute("autocomplete")).toBe("new-password");
    expect(input.placeholder).toBe("Paste the key");
  });

  test("starts masked, and its labelled toggle shows the value as typed and masks it again", () => {
    render(<Edit value="• pasted-secret" field={{ label: "Client secret" }} />);
    const input = screen.getByLabelText<HTMLInputElement>("Client secret");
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

  test("a shown secret is never spell-checked, autocorrected or capitalised", () => {
    render(<Edit value="synthetic secret" field={{ label: "Client secret" }} />);
    const input = screen.getByLabelText<HTMLInputElement>("Client secret");
    fireEvent.click(screen.getByRole("button", { name: "Show Client secret" }));

    expect(input.type).toBe("text");
    expect(input.getAttribute("spellcheck")).toBe("false");
    expect(input.getAttribute("autocapitalize")).toBe("none");
    expect(input.getAttribute("autocorrect")).toBe("off");
  });

  test("its toggle is a keyboard-reachable button that never submits the form, and keeps the field's autocomplete", () => {
    render(<Edit value="" field={{ label: "Password", autoComplete: "current-password" }} />);
    const toggle = screen.getByRole<HTMLButtonElement>("button", { name: "Show Password" });
    expect(toggle.type).toBe("button");
    expect(toggle.disabled).toBe(false);
    toggle.focus();
    expect(document.activeElement).toBe(toggle);
    fireEvent.click(toggle);
    expect(screen.getByLabelText<HTMLInputElement>("Password").getAttribute("autocomplete")).toBe("current-password");
  });

  test("pressing the toggle keeps focus in the field, so the field is not committed", () => {
    const onCommit = vi.fn();
    render(<Edit value="half-typed" onCommit={onCommit} field={{ label: "Password" }} />);
    const input = screen.getByLabelText<HTMLInputElement>("Password");
    input.focus();
    const toggle = screen.getByRole("button", { name: "Show Password" });

    // The press's default action (moving focus) is cancelled; the click still toggles.
    expect(fireEvent.mouseDown(toggle)).toBe(false);
    fireEvent.click(toggle);

    expect(document.activeElement).toBe(input);
    expect(onCommit).not.toHaveBeenCalled();
    expect(input.type).toBe("text");
  });

  test("a shown secret is masked again before its form submits", () => {
    let typeAtSubmit = "";
    render(
      <form onSubmit={(event) => {
        event.preventDefault();
        typeAtSubmit = screen.getByLabelText<HTMLInputElement>("Password").type;
      }}>
        <Edit value="synthetic" field={{ label: "Password" }} />
      </form>,
    );
    const input = screen.getByLabelText<HTMLInputElement>("Password");
    fireEvent.click(screen.getByRole("button", { name: "Show Password" }));
    expect(input.type).toBe("text");

    fireEvent.submit(input.form as HTMLFormElement);

    expect(typeAtSubmit).toBe("password");
    expect(input.type).toBe("password");
  });

  test("a read-only secret can still be shown", () => {
    render(<Edit value="synthetic" readOnly field={{ label: "Password" }} />);
    const input = screen.getByLabelText<HTMLInputElement>("Password");
    fireEvent.click(screen.getByRole("button", { name: "Show Password" }));
    expect(input.readOnly).toBe(true);
    expect(input.type).toBe("text");
  });

  test("without a label, the field and its toggle are named in the interface language", () => {
    render(<Edit value="" />);
    expect(screen.getByLabelText<HTMLInputElement>("Password").type).toBe("password");
    expect(screen.getByRole("button", { name: "Show Password" })).toBeTruthy();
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
