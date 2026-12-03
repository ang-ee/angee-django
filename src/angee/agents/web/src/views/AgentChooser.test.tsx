// @vitest-environment happy-dom

import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, test, vi } from "vitest";

import type { AgentRosterItem } from "../documents";
import { AgentChooser } from "./AgentChooser";

function agent(id: string, name: string, model: string | null): AgentRosterItem {
  return {
    agent_id: id,
    agent_name: name,
    owner_name: id === "a1" ? "Jamie Rivera" : null,
    status: "running",
    model_handle: model ?? "",
  };
}

const AGENTS: readonly AgentRosterItem[] = [
  agent("a1", "Scout", "claude-opus"),
  agent("a2", "Ranger", "claude-haiku"),
];

describe("AgentChooser", () => {
  test("the trigger labels the switcher and shows the selected agent + model handle", () => {
    render(
      <AgentChooser
        agents={AGENTS}
        value="a1"
        onSelect={vi.fn()}
        status="ready"
        statusLabel="Ready"
      />,
    );
    const trigger = screen.getByRole("combobox", { name: "Switch agent" });
    expect(trigger.textContent).toContain("Scout");
    expect(trigger.textContent).toContain("Jamie Rivera");
    expect(trigger.textContent).toContain("claude-opus");
    // The connection-status dot carries a text alternative (never color-only).
    expect(screen.getByRole("img", { name: "Ready" })).toBeDefined();
  });

  test("shows the live model handle when the ACP session supplies it", () => {
    render(
      <AgentChooser
        agents={AGENTS}
        value="a1"
        onSelect={vi.fn()}
        status="connecting"
        statusLabel="Connecting…"
        modelHandle="claude-sonnet"
      />,
    );
    const trigger = screen.getByRole("combobox", { name: "Switch agent" });
    expect(trigger.textContent).toContain("Scout");
    expect(trigger.textContent).toContain("claude-sonnet");
  });

  test("opening lists every callable agent, marks the active one, and selecting calls onSelect", () => {
    const onSelect = vi.fn();
    render(
      <AgentChooser
        agents={AGENTS}
        value="a1"
        onSelect={onSelect}
        status="ready"
        statusLabel="Ready"
      />,
    );
    fireEvent.click(screen.getByRole("combobox", { name: "Switch agent" }));
    const options = screen.getAllByRole("option");
    expect(options).toHaveLength(2);
    const active = options.find((o) => o.textContent?.includes("Scout"));
    expect(active?.getAttribute("aria-selected")).toBe("true");
    // Each row dot has a runtime-status text alternative.
    expect(screen.getAllByRole("img", { name: "Running" }).length).toBe(2);
    const other = options.find((o) => o.textContent?.includes("Ranger"));
    fireEvent.pointerDown(other!);
    fireEvent.pointerUp(other!);
    fireEvent.click(other!);
    expect(onSelect).toHaveBeenCalledWith("a2");
  });
});
