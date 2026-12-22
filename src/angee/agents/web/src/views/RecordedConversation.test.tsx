// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { RecordedConversation } from "./RecordedConversation";

const mocks = vi.hoisted(() => ({ variables: [] as unknown[], kind: "EXCHANGE", total: 45 }));
vi.mock("@angee/refine", async (original) => ({
  ...await original<typeof import("@angee/refine")>(),
  useAuthoredQuery: (_document: unknown, variables: { offset: number }) => {
    mocks.variables.push(variables);
    return {
      data: {
        agent_turns: [{
          id: `turn-${variables.offset}`, kind: mocks.kind, prompt: `Question ${variables.offset}`,
          updates: mocks.kind === "PROMPT" ? [] : [{ sessionUpdate: "agent_message_chunk", content: { type: "text", text: "Stored answer" } }],
        }],
        agent_turns_aggregate: { aggregate: { count: mocks.total } },
      },
      isFetching: false, error: null,
    };
  },
}));
afterEach(() => { cleanup(); mocks.variables.length = 0; mocks.kind = "EXCHANGE"; mocks.total = 45; });

test("reads one page of turns and offers no way to answer", async () => {
  render(<RecordedConversation sessionId="ase-1" />);
  expect(await screen.findByText("Question 0")).toBeTruthy();
  expect(await screen.findByText("Stored answer")).toBeTruthy();
  expect(screen.queryByRole("textbox")).toBeNull();
  fireEvent.click(screen.getAllByRole("button", { name: /next/i })[0]!);
  expect(await screen.findByText("Question 20")).toBeTruthy();
  expect(mocks.variables.at(-1)).toEqual({ sessionId: "ase-1", limit: 20, offset: 20 });
});

test("says when only the prompts are known", async () => {
  mocks.kind = "PROMPT";
  mocks.total = 1;
  render(<RecordedConversation sessionId="ase-1" />);
  expect(await screen.findByText(/Only the prompts/)).toBeTruthy();
  expect(screen.queryByRole("button", { name: /next/i })).toBeNull();
});
