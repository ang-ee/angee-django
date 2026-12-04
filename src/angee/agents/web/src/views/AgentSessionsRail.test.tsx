// @vitest-environment happy-dom

import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, test, vi } from "vitest";

import type { AcpSessionNavigation } from "../acp-session";
import { AgentSessionsRail } from "./AgentSessionsRail";

const now = new Date();
const yesterday = new Date(now.getTime() - 86_400_000);
const older = new Date(now.getTime() - 10 * 86_400_000);

function navigation(overrides: Partial<AcpSessionNavigation> = {}): AcpSessionNavigation {
  return {
    currentId: "s-1", native: true, available: true, ready: true, canCreate: true,
    items: [
      { sessionId: "s-3", cwd: "/workspace", title: null, updatedAt: older.toISOString() },
      { sessionId: "s-1", cwd: "/workspace", title: "Today's question", updatedAt: now.toISOString() },
      { sessionId: "s-2", cwd: "/workspace", title: "Yesterday's question", updatedAt: yesterday.toISOString() },
    ],
    loading: false, error: null, hasMore: false, fetching: false,
    loadMore: vi.fn(), select: vi.fn(() => true), create: vi.fn(async () => null), refresh: vi.fn(),
    ...overrides,
  };
}

describe("AgentSessionsRail", () => {
  test("groups unsorted rows Today / Yesterday / Older by date, keeps the date accessible and marks the active row", () => {
    render(<AgentSessionsRail sessions={navigation()} />);
    const rows = screen.getAllByRole("button").filter((button) => button.textContent !== "New session");
    expect(rows.map((row) => row.textContent?.split(",")[0])).toEqual(["Today's question", "Yesterday's question", "Untitled session"]);
    expect(screen.getAllByRole("listitem")).toHaveLength(3);
    expect(screen.getByText("Today")).toBeTruthy();
    expect(screen.getByText("Older")).toBeTruthy();
    const active = screen.getByRole("button", { name: /^Today's question/ });
    expect(active.getAttribute("aria-current")).toBe("page");
    expect(active.textContent).toMatch(/\d/);
    expect(screen.getByRole("button", { name: "New session" })).toBeTruthy();
  });

  test("keeps the list while the selected session reconnects", () => {
    const sessions = navigation({ ready: false });
    render(<AgentSessionsRail sessions={sessions} />);
    expect(screen.queryByText("Live session")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Yesterday's question/ }));
    expect(sessions.select).not.toHaveBeenCalled();
  });
});
