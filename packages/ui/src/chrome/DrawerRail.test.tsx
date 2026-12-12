// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import { DrawerProvider, useDrawerState } from "../layouts/drawer-context";
import { AppRuntimeProvider, containersFromChildren, type ComposedContainers, type ContainerScope } from "../runtime";
import { DrawerRail } from "./DrawerRail";
import { SHELL_CONTAINERS } from "./shell-containers";

afterEach(() => { cleanup(); globalThis.localStorage?.clear(); });

// The operator's logs drawer, which a product hides on its board route.
const containers: ComposedContainers = {
  ...containersFromChildren(SHELL_CONTAINERS, {
    "shell#drawers-bottom": {
      "operator.logs": { content: { title: "Logs", render: () => null }, sequence: 20 },
      "operator.tail": { content: { title: "Tail", render: () => null }, sequence: 10 },
    },
  }),
  rules: { "shell#drawers-bottom": [{ layer: "product", rank: 1, when: { route: "product.board" }, except: ["operator.logs"], exempt: [] }] },
};
const at = (route: string): ContainerScope => ({ apps: [], routes: [route] });

function StateProbe() {
  const { openId } = useDrawerState();
  return <span data-testid="open-drawer">{openId("bottom") ?? "closed"}</span>;
}

function Harness({ scope }: { scope: ContainerScope }) {
  return <AppRuntimeProvider runtime={{ containers, containerScope: scope }}>
    <DrawerProvider>
      <DrawerRail edge="bottom" />
      <DrawerRail edge="right" />
      <StateProbe />
    </DrawerProvider>
  </AppRuntimeProvider>;
}

test("the edge's tabs are the shell#drawers-<edge> children in composed order", () => {
  render(<Harness scope={at("product.list")} />);
  const rails = screen.getAllByRole("toolbar");
  expect(rails).toHaveLength(1);
  expect(rails[0]!.textContent).toBe("TailLogs");
});

test("a drawer closes when the active route no longer admits its tab", async () => {
  const { rerender } = render(<Harness scope={at("product.list")} />);
  fireEvent.click(screen.getByRole("button", { name: "Logs" }));
  expect(screen.getByTestId("open-drawer").textContent).toBe("operator.logs");
  rerender(<Harness scope={at("product.board")} />);
  await waitFor(() => expect(screen.getByTestId("open-drawer").textContent).toBe("closed"));
  expect(screen.queryByRole("button", { name: "Logs" })).toBeNull();
  expect(screen.getByRole("button", { name: "Tail" })).toBeTruthy();
});

function RightProbe() {
  const { openId, open } = useDrawerState();
  return <>
    <span data-testid="open-right">{openId("right") ?? "closed"}</span>
    {/* A stale open id naming an attached tab, as a persisted state can. */}
    <button type="button" onClick={() => open("right", "base.feedback")}>Restore</button>
  </>;
}

test("an attached tab hands its button to attach, opens no drawer and detaches on unmount", async () => {
  const detach = vi.fn();
  const attach = vi.fn((_tab: HTMLButtonElement) => detach);
  const right = containersFromChildren(SHELL_CONTAINERS, {
    "shell#drawers-right": {
      "agents.chat": { content: { title: "Agents", render: () => null }, sequence: 10 },
      "base.feedback": { content: { title: "Feedback", attach }, sequence: 20 },
    },
  });
  const { unmount } = render(<AppRuntimeProvider runtime={{ containers: right }}>
    <DrawerProvider>
      <DrawerRail edge="right" />
      <RightProbe />
    </DrawerProvider>
  </AppRuntimeProvider>);

  expect(screen.getByRole("toolbar").textContent).toBe("AgentsFeedback");
  const feedback = screen.getByRole("button", { name: "Feedback" });
  expect(attach).toHaveBeenCalledExactlyOnceWith(feedback);
  for (const name of ["aria-pressed", "aria-expanded", "aria-controls"]) expect(feedback.hasAttribute(name)).toBe(false);
  fireEvent.click(feedback);
  expect(screen.getByTestId("open-right").textContent).toBe("closed");

  // The drawer beside it still toggles, and the re-render keeps the tab attached once.
  fireEvent.click(screen.getByRole("button", { name: "Agents" }));
  expect(screen.getByTestId("open-right").textContent).toBe("agents.chat");
  fireEvent.click(screen.getByRole("button", { name: "Restore" }));
  await waitFor(() => expect(screen.getByTestId("open-right").textContent).toBe("closed"));
  expect(attach).toHaveBeenCalledOnce();
  expect(detach).not.toHaveBeenCalled();

  unmount();
  expect(detach).toHaveBeenCalledOnce();
});
