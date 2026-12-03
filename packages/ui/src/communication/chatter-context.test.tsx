// @vitest-environment happy-dom

import { act, render, screen } from "@testing-library/react";
import { Storage as TestStorage } from "happy-dom";
import { beforeEach, describe, expect, test, vi } from "vitest";
import { useEffect, useRef } from "react";

import {
  CHATTER_STRIP_WIDTH,
  ChatterProvider,
  useChatter,
  useChatterContent,
  type ChatterContent,
  type ChatterPaneController,
} from "./chatter-context";

describe("ChatterProvider", () => {
  test("rejects two publishers of the same tab id", () => {
    let bridge: ReturnType<typeof useChatter> | null = null;
    render(<ChatterProvider><CaptureBridge onRender={(value) => { bridge = value; }} /></ChatterProvider>);
    const tab = { id: "timeline", label: "Timeline", children: null };
    act(() => bridge!.setContent(Symbol("first"), { tabs: [tab] }));
    expect(() => act(() => bridge!.setContent(Symbol("second"), { tabs: [tab] }))).toThrow("Two chatter owners");
  });
  test("treats an empty tab contribution as no published content", () => {
    render(
      <ChatterProvider>
        <Publisher content={{ tabs: [] }} />
        <Host />
      </ChatterProvider>,
    );

    expect(screen.getByTestId("content").textContent).toBe("none");
  });

  test("publishes non-empty tab contributions", () => {
    render(
      <ChatterProvider>
        <Publisher
          content={{
            tabs: [{ id: "details", label: "Details", children: "Panel" }],
          }}
        />
        <Host />
      </ChatterProvider>,
    );

    expect(screen.getByTestId("content").textContent).toBe("details");
  });

  test("does not republish when the same owner sends the same content", () => {
    const content = {
      tabs: [{ id: "details", label: "Details", children: "Panel" }],
    } satisfies ChatterContent;
    const renders: number[] = [];

    render(
      <ChatterProvider>
        <ManualPublisher content={content} />
        <Host renders={renders} />
      </ChatterProvider>,
    );

    expect(screen.getByTestId("content").textContent).toBe("details");
    expect(renders).toEqual([1, 2]);
  });

  test("honors an open request made before the pane controller registers", () => {
    const expand = vi.fn();
    render(<ChatterProvider defaultCollapsed>
      <PendingOpen controller={{ collapsed: true, collapse: vi.fn(), expand, toggle: vi.fn() }} />
    </ChatterProvider>);

    expect(expand).toHaveBeenCalledOnce();
  });

  test("expands a replacement pane when its native handle becomes ready", () => {
    let bridge: ReturnType<typeof useChatter> | null = null;
    const expand = vi.fn();
    render(<ChatterProvider defaultCollapsed>
      <CaptureBridge onRender={(value) => { bridge = value; }} />
    </ChatterProvider>);

    act(() => bridge!.registerSecondaryController({
      collapsed: true, ready: true, collapse: vi.fn(), expand: vi.fn(), toggle: vi.fn(),
    }));
    act(() => {
      bridge!.registerSecondaryController(null);
      bridge!.setCollapsed(false);
      bridge!.registerSecondaryController({
        collapsed: true, ready: false, collapse: vi.fn(), expand, toggle: vi.fn(),
      });
    });
    expect(expand).not.toHaveBeenCalled();

    act(() => bridge!.registerSecondaryController({
      collapsed: true, ready: true, collapse: vi.fn(), expand, toggle: vi.fn(),
    }));
    expect(expand).toHaveBeenCalledOnce();

    // A later user collapse is a new state, not the pending open request.
    act(() => bridge!.registerSecondaryController({
      collapsed: true, ready: true, collapse: vi.fn(), expand, toggle: vi.fn(),
    }));
    expect(expand).toHaveBeenCalledOnce();
  });

  describe("the pane's width", () => {
    /** A pane whose handle reads and sets its own size. */
    function pane(initial: number, overrides: Partial<ChatterPaneController> = {}) {
      const state = { width: initial, collapsed: false };
      const resize = vi.fn((percent: number) => { state.width = percent; });
      const controller = (): ChatterPaneController => ({
        collapsed: state.collapsed, ready: true, expand: vi.fn(), toggle: vi.fn(),
        collapse: vi.fn(() => { state.collapsed = true; }),
        size: () => state.collapsed ? null : state.width, resize, ...overrides,
      });
      return { state, resize, controller };
    }
    function mount() {
      let bridge: ReturnType<typeof useChatter> | null = null;
      const view = render(<ChatterProvider><CaptureBridge onRender={(value) => { bridge = value; }} /></ChatterProvider>);
      return { bridge: () => bridge!, unmount: view.unmount };
    }
    /** Pin the DOM storage (or its absence) instead of falling through to Node's global accessor. */
    const browserStorage = (value: TestStorage | undefined) => Object.defineProperty(window, "localStorage", { configurable: true, value });
    beforeEach(() => browserStorage(new TestStorage()));

    test("a drill-in with a width of its own takes it, and each view returns with the width it was left at", () => {
      const { bridge } = mount();
      const { state, resize, controller } = pane(26);
      act(() => bridge().registerSecondaryController(controller()));
      act(() => bridge().fitPane(CHATTER_STRIP_WIDTH));
      expect(resize).not.toHaveBeenCalled();

      act(() => bridge().fitPane("files.file", 45));
      expect(resize).toHaveBeenLastCalledWith(45);
      // The person drags the document wider, then goes back to the strip.
      state.width = 55;
      act(() => bridge().fitPane(CHATTER_STRIP_WIDTH));
      expect(resize).toHaveBeenLastCalledWith(26);
      // And narrows the strip: the document keeps its own width.
      state.width = 22;
      act(() => bridge().fitPane("files.file", 45));
      expect(resize).toHaveBeenLastCalledWith(55);
      act(() => bridge().fitPane(CHATTER_STRIP_WIDTH));
      expect(resize).toHaveBeenLastCalledWith(22);
    });

    test("closing the pane remembers the width, and reopening it returns there past the shell's default", () => {
      const { bridge } = mount();
      const { state, resize, controller } = pane(26);
      act(() => bridge().registerSecondaryController(controller()));
      act(() => bridge().fitPane("files.file", 45));
      state.width = 60;
      act(() => bridge().setCollapsed(true));
      act(() => { bridge().registerSecondaryController(controller()); bridge().fitPane(undefined); });
      // The person presses the pane's button; the shell reopens a pane at its default size.
      act(() => bridge().setCollapsed(false));
      state.collapsed = false;
      state.width = 26;
      act(() => { bridge().registerSecondaryController(controller()); bridge().fitPane("files.file", 45); });
      expect(resize).toHaveBeenLastCalledWith(60);
    });

    test("a pane the person drags open keeps the width they dragged to", () => {
      const { bridge } = mount();
      const { state, resize, controller } = pane(26);
      act(() => bridge().registerSecondaryController(controller()));
      act(() => bridge().fitPane("files.file", 45));
      // Dragged shut, then dragged open to a third of the window: no button, no link.
      state.collapsed = true;
      act(() => { bridge().registerSecondaryController(controller()); bridge().fitPane(undefined); });
      state.collapsed = false;
      state.width = 33;
      resize.mockClear();
      act(() => { bridge().registerSecondaryController(controller()); bridge().fitPane("files.file", 45); });
      expect(resize).not.toHaveBeenCalled();
      // And that width is the document's from then on.
      act(() => bridge().fitPane(CHATTER_STRIP_WIDTH));
      act(() => bridge().fitPane("files.file", 45));
      expect(resize).toHaveBeenLastCalledWith(33);
    });

    test("after a reload the restored width belongs to what the pane last showed", () => {
      const first = mount();
      const before = pane(26);
      act(() => first.bridge().registerSecondaryController(before.controller()));
      act(() => first.bridge().fitPane("files.file", 45));
      first.unmount();

      // The shell restores the document's width; the page now shows the strip.
      const { bridge } = mount();
      const { resize, controller } = pane(45);
      act(() => bridge().registerSecondaryController(controller()));
      act(() => bridge().fitPane(CHATTER_STRIP_WIDTH));
      expect(resize).toHaveBeenLastCalledWith(26);
      // Showing the document again changes nothing it was not asked to.
      act(() => bridge().fitPane("files.file", 45));
      expect(resize).toHaveBeenLastCalledWith(45);
    });

    test("without browser storage the widths hold for the visit and nothing throws", () => {
      browserStorage(undefined);
      const { bridge } = mount();
      const { state, resize, controller } = pane(26);
      act(() => bridge().registerSecondaryController(controller()));
      act(() => bridge().fitPane(CHATTER_STRIP_WIDTH));
      act(() => bridge().fitPane("files.file", 45));
      expect(resize).toHaveBeenLastCalledWith(45);
      state.width = 55;
      act(() => bridge().fitPane(CHATTER_STRIP_WIDTH));
      expect(resize).toHaveBeenLastCalledWith(26);
      act(() => bridge().fitPane("files.file", 45));
      expect(resize).toHaveBeenLastCalledWith(55);
      expect(() => act(() => bridge().setCollapsed(true))).not.toThrow();
    });

    test("a pane that is not ready is fitted when it registers, and a drawer ignores the request", () => {
      const { bridge } = mount();
      const { resize, controller } = pane(26);
      act(() => bridge().fitPane("files.file", 45));
      act(() => bridge().registerSecondaryController({ ...controller(), ready: false }));
      expect(resize).not.toHaveBeenCalled();
      act(() => bridge().registerSecondaryController(controller()));
      expect(resize).toHaveBeenCalledExactlyOnceWith(45);
      act(() => bridge().registerSecondaryController(controller()));
      expect(resize).toHaveBeenCalledOnce();

      // A pane with no width of its own, such as a drawer.
      act(() => bridge().registerSecondaryController({ collapsed: false, collapse: vi.fn(), expand: vi.fn(), toggle: vi.fn() }));
      expect(() => act(() => bridge().fitPane(CHATTER_STRIP_WIDTH))).not.toThrow();
      expect(resize).toHaveBeenCalledOnce();
    });
  });

  test("keeps the local collapsed default until a controller is ready", () => {
    let bridge: ReturnType<typeof useChatter> | null = null;
    function State() {
      return <span data-testid="collapsed">{useChatter().collapsed ? "collapsed" : "open"}</span>;
    }
    render(<ChatterProvider defaultCollapsed>
      <CaptureBridge onRender={(value) => { bridge = value; }} />
      <State />
    </ChatterProvider>);
    act(() => bridge!.registerSecondaryController({
      collapsed: false, ready: false, collapse: vi.fn(), expand: vi.fn(), toggle: vi.fn(),
    }));
    expect(screen.getByTestId("collapsed").textContent).toBe("collapsed");
    act(() => bridge!.registerSecondaryController({
      collapsed: true, ready: true, collapse: vi.fn(), expand: vi.fn(), toggle: vi.fn(),
    }));
    expect(screen.getByTestId("collapsed").textContent).toBe("collapsed");
  });

  test("a restored collapsed pane stays collapsed when its provider remounts", () => {
    const expand = vi.fn();
    function RestoredPane() {
      const { collapsed, registerSecondaryController } = useChatter();
      useEffect(() => {
        registerSecondaryController({ collapsed: true, ready: true, collapse: vi.fn(), expand, toggle: vi.fn() });
        return () => registerSecondaryController(null);
      }, [registerSecondaryController]);
      return <span data-testid="restored">{collapsed ? "collapsed" : "open"}</span>;
    }
    const first = render(<ChatterProvider defaultCollapsed><RestoredPane /></ChatterProvider>);
    expect(screen.getByTestId("restored").textContent).toBe("collapsed");
    first.unmount();
    render(<ChatterProvider defaultCollapsed><RestoredPane /></ChatterProvider>);
    expect(screen.getByTestId("restored").textContent).toBe("collapsed");
    expect(expand).not.toHaveBeenCalled();
  });
});

function Publisher({
  content,
}: {
  content: ChatterContent | null;
}): null {
  useChatterContent(content);
  return null;
}

function PendingOpen({ controller }: {
  controller: { collapsed: boolean; collapse: () => void; expand: () => void; toggle: () => void };
}): null {
  const { registerSecondaryController, setCollapsed } = useChatter();
  useEffect(() => {
    setCollapsed(false);
    registerSecondaryController(controller);
    return () => registerSecondaryController(null);
  }, [controller, registerSecondaryController, setCollapsed]);
  return null;
}

function CaptureBridge({ onRender }: {
  onRender: (value: ReturnType<typeof useChatter>) => void;
}): null {
  onRender(useChatter());
  return null;
}

function Host({ renders }: { renders?: number[] }) {
  return <HostContent renders={renders} />;
}

function ManualPublisher({
  content,
}: {
  content: ChatterContent | null;
}): null {
  const ownerRef = useRef(Symbol("test-chatter-content"));
  const { setContent } = useChatter();

  useEffect(() => {
    setContent(ownerRef.current, content);
    setContent(ownerRef.current, content);
  }, [content, setContent]);

  return null;
}

function HostContent({ renders }: { renders?: number[] }) {
  const { content } = useChatter();
  renders?.push(renders.length + 1);
  return (
    <div data-testid="content">
      {content?.tabs?.map((tab) => tab.id).join(",") ?? "none"}
    </div>
  );
}
