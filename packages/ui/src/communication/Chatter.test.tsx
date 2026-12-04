// @vitest-environment happy-dom

import * as React from "react";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import {
  Outlet,
  RouterContextProvider,
  RouterProvider,
  createMemoryHistory,
  createRootRoute,
  createRoute,
  createRouter,
  useNavigate,
  useRouterState,
} from "@tanstack/react-router";
import { Storage as TestStorage } from "happy-dom";
import { describe, expect, test, vi } from "vitest";

import { baseIcons } from "../chrome/icon-registry";
import {
  AppRuntimeProvider,
  containersFromChildren,
  type AppRuntime,
  type ChatterRoute,
  type ChatterTabContent,
  type ChatterViewContext,
  type ComposedContainers,
  type ContainerChild,
  type ContainerRule,
  type RelatedGroupContent,
} from "../runtime";
import { Chatter, useChatterPresentation } from "./Chatter";
import { CHATTER_CONTAINERS } from "./chatter-containers";
import {
  ChatterProvider, useBesideOpener, useChatter, useChatterContent, useOpenBeside, type ChatterContent,
} from "./chatter-context";

const NOTE_RECORD: ChatterRoute = { name: "notes.record", path: "/records/$id", viewType: "notes/note", modelLabel: "notes.Note", recordParam: "id" };
const NOTE_LIST: ChatterRoute = { name: "notes.all", path: "/records", viewType: "notes/note", modelLabel: "notes.Note" };

type Tabs = Readonly<Record<string, ContainerChild<ChatterTabContent | RelatedGroupContent>>>;

/**
 * Addon-owned example tabs plus extra children and per-layer narrowing rules.
 */
function aside(
  children: Readonly<Record<string, Tabs>> = {},
  { rules = [], examples = true }: { rules?: (Omit<ContainerRule, "exempt" | "rank"> & { rank?: number })[]; examples?: boolean } = {},
): ComposedContainers {
  const base = containersFromChildren(CHATTER_CONTAINERS, examples ? {
    "record#aside": {
      "notes.comments": { sequence: 10, content: { label: "Comments", render: () => <span>Comments content</span> } },
      "notes.history": { sequence: 20, content: { label: "History", render: () => <span>History content</span> } },
    },
  } : {});
  const added = containersFromChildren([], children);
  return {
    ...base,
    children: Object.fromEntries([...new Set([...Object.keys(base.children), ...Object.keys(added.children)])]
      .map((address) => [address, [...(base.children[address] ?? []), ...(added.children[address] ?? [])]])),
    // Rules rank in the order given unless a test ranks them.
    rules: rules.length ? { "record#aside": rules.map((rule, index) => ({ rank: index, ...rule, exempt: [] })) } : {},
  };
}

const tab = (content: ChatterTabContent, sequence?: number): ContainerChild<ChatterTabContent> =>
  ({ content, ...(sequence !== undefined ? { sequence } : {}) });
const group = (content: RelatedGroupContent): ContainerChild<RelatedGroupContent> => ({ content });

const onRoute = (...routes: string[]) => ({ apps: [], routes });

describe("Chatter", () => {
  test("a create route has no persisted record capabilities", async () => {
    const useCount = vi.fn(() => 1);
    renderChatter({ containers: aside({ "record#aside": {
      tasks: tab({ label: "Tasks", useCount, render: () => <span>Tasks</span> }),
    } }) }, { recordId: "new" });
    expect(await screen.findByText("Aside hidden")).toBeTruthy();
    expect(screen.queryByRole("complementary")).toBeNull();
    expect(useCount).not.toHaveBeenCalled();
  });

  test("a layer's only on the route narrows the tabs before they render or count", async () => {
    const excludedRender = vi.fn(() => <span>Excluded content</span>);
    const excludedCount = vi.fn(() => 9);
    renderChatter({
      containers: aside(
        { "record#aside": { "agents.chat": tab({ label: "Agents", useCount: excludedCount, render: excludedRender }) } },
        { rules: [{ layer: "notes", when: { route: "notes.record" }, only: ["notes.comments"] }] },
      ),
      containerScope: onRoute("notes.record"),
    });
    expect(await screen.findByRole("tab", { name: "Comments" })).toBeTruthy();
    expect(screen.queryByRole("tab", { name: "History" })).toBeNull();
    expect(screen.queryByRole("tab", { name: "Agents" })).toBeNull();
    expect(excludedRender).not.toHaveBeenCalled();
    expect(excludedCount).not.toHaveBeenCalled();
  });

  test("narrowing keeps a tab whose own when still decides", async () => {
    const hiddenRender = vi.fn(() => <span>Not yet visible</span>);
    renderChatter({
      containers: aside(
        { "record#aside": { "notes.conditional": tab({ label: "Conditional", when: () => false, render: hiddenRender }) } },
        { rules: [{ layer: "notes", only: ["notes.history", "notes.conditional"] }] },
      ),
    });
    expect(await screen.findByRole("tab", { name: "History" })).toBeTruthy();
    expect(screen.queryByRole("tab", { name: "Comments" })).toBeNull();
    expect(screen.queryByRole("tab", { name: "Conditional" })).toBeNull();
    expect(hiddenRender).not.toHaveBeenCalled();
  });

  test("a narrowing applies only where its condition holds", async () => {
    const rules = [{ layer: "notes", when: { route: "notes.board" }, only: [] }];
    renderChatter({ containers: aside({}, { rules }), containerScope: onRoute("notes.record") });
    expect(await screen.findByText("Aside available")).toBeTruthy();
    cleanup();
    renderChatter({ containers: aside({}, { rules }), containerScope: onRoute("notes.board.card", "notes.board") });
    expect(await screen.findByText("Aside hidden")).toBeTruthy();
  });

  test("an empty only removes the record aside", async () => {
    renderChatter({ containers: aside({}, { rules: [{ layer: "notes", only: [] }] }) });
    expect(await screen.findByText("Aside hidden")).toBeTruthy();
    expect(screen.queryByRole("complementary")).toBeNull();
  });

  test("an aside whose every tab a layer excepts is absent", async () => {
    renderChatter({ containers: aside({}, { rules: [{ layer: "notes", except: ["activity", "notes.comments", "notes.history"] }] }) });
    expect(await screen.findByText("Aside hidden")).toBeTruthy();
    expect(screen.queryByRole("complementary")).toBeNull();
  });

  test("a hidden tab leaves its siblings; a later layer shows it again", async () => {
    renderChatter({ containers: aside({}, { rules: [{ layer: "notes", hide: ["notes.history"] }] }) });
    expect(await screen.findByRole("tab", { name: "Comments" })).toBeTruthy();
    expect(screen.queryByRole("tab", { name: "History" })).toBeNull();
    cleanup();
    renderChatter({ containers: aside({}, { rules: [{ layer: "notes", hide: ["notes.history"] }, { layer: "product", show: ["notes.history"] }] }) });
    expect(await screen.findByRole("tab", { name: "History" })).toBeTruthy();
  });

  test("page-published tabs show the aside on their own and take the same narrowing", async () => {
    const published = <PublishedContent content={{ tabs: [{ id: "local", label: "Local", children: <span>Local content</span> }] }} />;
    render(chatterContentView(published, "local", { containers: aside() }));
    expect(await screen.findByRole("tab", { name: "Local" })).toBeTruthy();
    expect(screen.getByText("Local content")).toBeTruthy();
    // Not a record view: the examples's record-level tabs stay off.
    expect(screen.queryByRole("tab", { name: "Comments" })).toBeNull();
    cleanup();
    const rules = [{ layer: "notes", when: { route: "notes.home" }, only: [] }];
    render(chatterContentView(published, "local", { containers: aside({}, { rules }), containerScope: onRoute("notes.home") }));
    expect(screen.queryByRole("complementary")).toBeNull();
    cleanup();
    render(chatterContentView(published, "local", { containers: aside({}, { rules: [{ layer: "notes", hide: ["local"] }] }) }));
    expect(screen.queryByRole("complementary")).toBeNull();
  });

  test("a chatterTab link names a tab by its id", async () => {
    renderChatter({ containers: aside() }, { search: "?chatterTab=notes.history" });
    const selected = await screen.findByRole("tab", { name: "History" });
    await waitFor(() => expect(selected.getAttribute("aria-selected")).toBe("true"));
  });

  test("only renders the agents tab when an addon contributes it", async () => {
    renderChatter({ containers: aside() });

    expect(await screen.findByRole("tab", { name: "Comments" })).toBeTruthy();
    expect(screen.queryByRole("tab", { name: "Agents" })).toBeNull();

    cleanup();
    renderChatter({
      containers: aside({ "record#aside": { "agents.chat": tab({
        label: "Agents",
        icon: "agent",
        render: () => <span>Agents-owned empty state</span>,
      }) } }),
    });

    fireEvent.click(await screen.findByRole("tab", { name: "Agents" }));
    expect(await screen.findByText("Agents-owned empty state")).toBeTruthy();
  });

  test("prefers reactive contribution counts while preserving static counts", async () => {
    renderChatter({
      containers: aside({ "record#aside": {
        "messaging.comments": tab({
          label: "Comments",
          icon: "comments",
          count: 2,
          useCount: useCommentsCount,
          render: (context) => <span>{context.view.sqid}</span>,
        }, 10),
        "messaging.history": tab({
          label: "History",
          icon: "activity",
          count: 5,
          render: () => <span>History panel</span>,
        }, 20),
      } }, { examples: false }),
    });

    expect(await screen.findByRole("tab", { name: /History\s*5/ })).toBeTruthy();
    const commentsTab = await screen.findByRole("tab", {
      name: /Comments\s*7/,
    });
    expect(commentsTab.textContent).not.toContain("2");
  });

  test("collapsed chatter mounts no count probe until the badge is visible", async () => {
    const count = vi.fn(() => 4);
    function Expand() {
      const { setCollapsed } = useChatter();
      return <button onClick={() => setCollapsed(false)}>Expand aside</button>;
    }
    renderChatter({ containers: aside({ "record#aside": {
      "notes.counted": tab({ label: "Counted", useCount: count, render: () => <span>Counted rows</span> }),
    } }, { examples: false }) }, { defaultCollapsed: true, defaultTab: "notes.counted", children: <Expand /> });
    expect(await screen.findByRole("tab", { name: "Counted" })).toBeTruthy();
    expect(count).not.toHaveBeenCalled();
    expect(screen.queryByText("Counted rows")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Expand aside" }));
    await waitFor(() => expect(screen.getByRole("tab", { name: /Counted\s*4/ })).toBeTruthy());
  });

  test("a collapsed Links tab does not mount its related group probe", async () => {
    const count = vi.fn(() => 2);
    function Expand() {
      const { setCollapsed } = useChatter();
      return <button onClick={() => setCollapsed(false)}>Expand links</button>;
    }
    renderChatter({ containers: aside({ "related#groups": {
      files: group({ label: "Files", usePaneCount: count, render: () => null }),
    } }, { examples: false }) }, { defaultCollapsed: true, defaultTab: "related", children: <Expand /> });
    expect(await screen.findByRole("tab", { name: "Links" })).toBeTruthy();
    expect(count).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Expand links" }));
    await waitFor(() => expect(screen.getByRole("tab", { name: /Links\s*2/ })).toBeTruthy());
  });

  test("a visited Links panel keeps its row-counted badge after switching tabs", async () => {
    const rows = vi.fn(() => 2);
    renderChatter({ containers: aside({ "related#groups": {
      counted: group({ label: "Counted", usePaneCount: rows,
        render: (_, label) => <>{label()}<li>Counted rows</li></> }),
      lazy: group({ label: "Lazy", usePaneCount: () => 3,
        render: (_, label) => <>{label()}<li>Lazy rows</li></> }),
    } }) }, { defaultTab: "notes.comments" });
    expect(await screen.findByRole("tab", { name: "Links" })).toBeTruthy();
    expect(rows).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("tab", { name: "Links" }));
    await waitFor(() => expect(screen.getByRole("tab", { name: /Links\s*5/ })).toBeTruthy());
    expect(rows).toHaveBeenCalled();
    fireEvent.click(screen.getByRole("tab", { name: "Comments" }));
    expect(screen.getByRole("tab", { name: /Links\s*5/ })).toBeTruthy();
  });

  test("a visited panel keeps its draft through collapse and expansion", async () => {
    function Draft() {
      const [body, setBody] = React.useState("");
      return <input aria-label="Draft" value={body} onChange={(event) => setBody(event.target.value)} />;
    }
    function Toggle() {
      const { collapsed, setCollapsed } = useChatter();
      return <button onClick={() => setCollapsed(!collapsed)}>{collapsed ? "Expand aside" : "Collapse aside"}</button>;
    }
    renderChatter({ containers: aside({ "record#aside": {
      "notes.draft": tab({ label: "Draft", render: () => <Draft /> }),
    } }, { examples: false }) }, { defaultTab: "notes.draft", children: <Toggle /> });
    const input = await screen.findByRole("textbox", { name: "Draft" }) as HTMLInputElement;
    fireEvent.change(input, { target: { value: "Unsent comment" } });
    fireEvent.click(screen.getByRole("button", { name: "Collapse aside" }));
    expect(input.isConnected).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Expand aside" }));
    expect((screen.getByRole("textbox", { name: "Draft" }) as HTMLInputElement).value).toBe("Unsent comment");
  });

  test("a declared Related count overrides the framework's group aggregation", async () => {
    renderChatter({ containers: aside({
      "record#aside": { related: tab({ label: "Related", useCount: () => 9, render: () => <span>Related content</span> }) },
      "related#groups": { files: tab({ label: "Files", useCount: () => 2, render: () => null }) },
    }) });
    expect(await screen.findByRole("tab", { name: /Related\s*9/ })).toBeTruthy();
  });

  test("model tabs follow the record's canonical and concrete models, scoped before rendering", async () => {
    const hiddenCount = vi.fn(() => 9);
    const hiddenRender = vi.fn(() => <span>Wrong model</span>);
    const blockedRender = vi.fn(() => <span>Blocked</span>);
    renderChatter({
      chatterRoutes: [{ name: "crm.vip", path: "/records/$id", viewType: "crm/vip", modelLabel: "crm.Vip", canonicalLabel: "parties.Party", recordParam: "id" }],
      containers: aside({
        "notes.Note#aside": { "notes.wrong": tab({ label: "Wrong model", useCount: hiddenCount, render: hiddenRender }) },
        "parties.Party#aside": {
          "parties.blocked": tab({ label: "Blocked", when: () => false, render: blockedRender }),
          "parties.history": tab({
            label: "History",
            when: (context) => context.view.kind === "record",
            render: (context) => <span>History for {context.view.sqid}</span>,
          }),
        },
        "crm.Vip#aside": { "crm.perks": tab({ label: "Perks", render: () => <span>Perks</span> }) },
      }, { examples: false }),
    });

    const historyTab = await screen.findByRole("tab", { name: "History" });
    // Unsequenced siblings across the model addresses resolve in id order.
    expect(screen.getAllByRole("tab")).toEqual([
      screen.getByRole("tab", { name: "Perks" }),
      screen.getByRole("tab", { name: "History" }),
    ]);
    fireEvent.click(historyTab);
    expect(screen.getByText("History for rec_1")).toBeTruthy();
    expect(screen.queryByRole("tab", { name: "Wrong model" })).toBeNull();
    expect(screen.queryByRole("tab", { name: "Blocked" })).toBeNull();
    expect(hiddenCount).not.toHaveBeenCalled();
    expect(hiddenRender).not.toHaveBeenCalled();
    expect(blockedRender).not.toHaveBeenCalled();
  });

  test("lets active panel content shrink to the chatter viewport", async () => {
    renderChatterContent(
      <PublishedContent content={{
        tabs: [{ id: "workflow", label: "Workflow", children: <span>Compact decision</span> }],
      }} />,
      "workflow",
    );

    const panelContent = (await screen.findByText("Compact decision"))
      .closest<HTMLElement>('[role="presentation"]');
    expect(panelContent).not.toBeNull();
    expect(panelContent?.style.minWidth).toBe("0");
    expect(panelContent?.className).toContain("w-full");
  });

});

/** A drill-in that shows any file, takes references to files, fills the pane and asks for room. */
const FILE_DRILL_IN: Readonly<Record<string, Tabs>> = { "record#aside": { "files.file": tab({
  label: "File", strip: false, fill: true, width: 45, target: { model: "files.File", references: true },
  render: (_context, selection) => selection?.target ? <span>File {selection.target}</span> : null,
}) } };

/** What a record link does with a reference: the click the aside gives it, when the view offers one. */
function FileReference({ search }: { search?: Readonly<Record<string, string | null>> }): React.ReactElement {
  const openBeside = useOpenBeside("files.file", "fil_1", search);
  return openBeside ? <button type="button" onClick={openBeside}>Evidence</button> : <span>Leaves the page</span>;
}

/** A host that opens a file on its own gesture (an attachment chip), and shows it itself when the view cannot. */
function AttachmentChip(): React.ReactElement {
  const openBeside = useBesideOpener();
  const [inline, setInline] = React.useState(false);
  return <>
    <button type="button" onClick={() => { if (!openBeside("files.file", "fil_1")) setInline(true); }}>invoice.pdf</button>
    {inline ? <span>Shown inline</span> : null}
  </>;
}

describe("a drill-in that takes references", () => {
  test("a host opens a referenced record beside the view on its own gesture, or learns it cannot", async () => {
    const router = renderChatter({ containers: aside(FILE_DRILL_IN) }, { children: <AttachmentChip /> });
    fireEvent.click(await screen.findByRole("button", { name: "invoice.pdf" }));
    expect(await screen.findByText("File fil_1")).toBeTruthy();
    expect(router.state.location.search).toMatchObject({ chatterTab: "files.file", chatterTarget: "fil_1" });
    expect(screen.queryByText("Shown inline")).toBeNull();
    cleanup();

    renderChatter({ containers: aside() }, { children: <AttachmentChip /> });
    fireEvent.click(await screen.findByRole("button", { name: "invoice.pdf" }));
    expect(await screen.findByText("Shown inline")).toBeTruthy();
  });

  test("a reference to its model opens beside the view, with the reference's own detail keys", async () => {
    const router = renderChatter({ containers: aside(FILE_DRILL_IN) }, { children: <FileReference search={{ filePage: "fil_1:2" }} /> });
    fireEvent.click(await screen.findByRole("button", { name: "Evidence" }));
    expect(await screen.findByText("File fil_1")).toBeTruthy();
    expect(router.state.location.pathname).toBe("/records/rec_1");
    expect(router.state.location.search).toMatchObject({ chatterTab: "files.file", chatterTarget: "fil_1", filePage: "fil_1:2" });
    // A person's step: Back returns to the view as it was.
    expect(router.history.length).toBe(2);
  });

  test("a modified click, and a reference inside a dialog, are left to the link", async () => {
    const router = renderChatter({ containers: aside(FILE_DRILL_IN) }, { children: <>
      <FileReference />
      <div role="dialog" aria-label="Peek"><FileReference /></div>
    </> });
    const [inView, inDialog] = await screen.findAllByRole("button", { name: "Evidence" });
    expect(fireEvent.click(inView!, { ctrlKey: true })).toBe(true);
    // The aside is behind a dialog, so opening it there would show the person nothing.
    expect(fireEvent.click(inDialog!)).toBe(true);
    expect(router.state.location.search).toEqual({});
    expect(screen.queryByText("File fil_1")).toBeNull();
  });

  test("a view whose aside has no such drill-in leaves the reference a link to the record's page", async () => {
    renderChatter({ containers: aside() }, { children: <FileReference /> });
    expect(await screen.findByText("Leaves the page")).toBeTruthy();
  });

  test("the drill-in fills the pane and has a width of its own beside the strip's", async () => {
    // Pin the DOM storage instead of falling through to Node's global accessor.
    Object.defineProperty(window, "localStorage", { configurable: true, value: new TestStorage() });
    const state = { width: 26 };
    const resize = vi.fn((percent: number) => { state.width = percent; });
    function Pane(): null {
      const { registerSecondaryController } = useChatter();
      React.useEffect(() => {
        registerSecondaryController({ collapsed: false, ready: true, collapse: vi.fn(), expand: vi.fn(), toggle: vi.fn(), size: () => state.width, resize });
        return () => registerSecondaryController(null);
      }, [registerSecondaryController]);
      return null;
    }
    renderChatter({ containers: aside(FILE_DRILL_IN) }, { search: "?chatterTab=files.file&chatterTarget=fil_1", children: <Pane /> });
    const content = (await screen.findByText("File fil_1")).closest<HTMLElement>('[role="presentation"]');
    expect(content?.className).toContain("h-full");
    // The address names the drill-in, so the pane is fitted to it once, never to the strip first.
    await waitFor(() => expect(resize).toHaveBeenCalledExactlyOnceWith(45));
    // A strip tab returns the pane to the strip's width.
    fireEvent.click(screen.getByRole("tab", { name: "Comments" }));
    expect(await screen.findByText("Comments content")).toBeTruthy();
    await waitFor(() => expect(resize).toHaveBeenLastCalledWith(26));
  });

  test("a page's own default replaces the history entry", async () => {
    function Default(): React.ReactElement {
      const { setActiveTab } = useChatter();
      return <button type="button" onClick={() => setActiveTab("files.file", { target: "fil_1", replace: true })}>Default</button>;
    }
    const router = renderChatter({ containers: aside(FILE_DRILL_IN) }, { children: <Default /> });
    fireEvent.click(await screen.findByRole("button", { name: "Default" }));
    expect(await screen.findByText("File fil_1")).toBeTruthy();
    expect(router.history.length).toBe(1);
  });
});

test("a change beside the aside's own keys does not reopen a pane the person closed", async () => {
  function Beside(): React.ReactElement {
    const { collapsed, setCollapsed } = useChatter();
    const navigate = useNavigate();
    const recordTab = useRouterState({ select: (state) => (state.location.search as Record<string, unknown>).recordTab });
    return <>
      <span>{collapsed ? "Pane closed" : "Pane open"}</span>
      <span>Form tab {String(recordTab)}</span>
      <button type="button" onClick={() => setCollapsed(true)}>Close pane</button>
      <button type="button" onClick={() => { void navigate({ to: ".", search: (previous: Record<string, unknown>) => ({ ...previous, recordTab: "lines" }) } as never); }}>Other form tab</button>
    </>;
  }
  renderChatter({ containers: aside() }, { search: "?chatterTab=notes.history", defaultCollapsed: true, children: <Beside /> });
  // The address names a tab, so the aside opens on it.
  expect(await screen.findByText("Pane open")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Close pane" }));
  expect(await screen.findByText("Pane closed")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Other form tab" }));
  expect(await screen.findByText("Form tab lines")).toBeTruthy();
  expect(screen.getByText("Pane closed")).toBeTruthy();
});

function PublishedContent({ content }: { content: ChatterContent }): null {
  useChatterContent(content);
  return null;
}

function useCommentsCount(
  context: ChatterViewContext,
): number | undefined {
  if (context.route?.modelLabel !== "notes.Note") return undefined;
  if (context.view.kind !== "record") return undefined;
  return context.view.sqid === "rec_1" ? 7 : undefined;
}

type TestRuntime = Partial<AppRuntime>;

function renderChatter(
  runtime: TestRuntime,
  { record = true, recordId = "rec_1", search = "", defaultTab = "agents", defaultCollapsed = false, children }: { record?: boolean; recordId?: string; search?: string; defaultTab?: string; defaultCollapsed?: boolean; children?: React.ReactNode } = {},
) {
  function VisibilityProbe() { return <span>{useChatterPresentation().visible ? "Aside available" : "Aside hidden"}</span>; }
  const rootRoute = createRootRoute({ component: () => <Outlet /> });
  const recordRoute = createRoute({
    getParentRoute: () => rootRoute,
    path: record ? "/records/$id" : "/records",
    component: () => (
      <AppRuntimeProvider runtime={{ icons: baseIcons, chatterRoutes: [record ? NOTE_RECORD : NOTE_LIST], ...runtime }}>
        <ChatterProvider defaultTab={defaultTab} defaultCollapsed={defaultCollapsed}>
          <VisibilityProbe />
          {children}
          <Chatter />
        </ChatterProvider>
      </AppRuntimeProvider>
    ),
  });
  const router = createRouter({
    routeTree: rootRoute.addChildren([recordRoute]),
    history: createMemoryHistory({ initialEntries: [`${record ? `/records/${recordId}` : "/records"}${search}`] }),
  });

  render(<RouterProvider router={router} />);
  return router;
}

function chatterContentView(children: React.ReactNode, defaultTab: string, runtime: TestRuntime = {}): React.ReactElement {
  return (
    <RouterContextProvider router={createRouter({ routeTree: createRootRoute(), history: createMemoryHistory({ initialEntries: ["/"] }) })}>
      <AppRuntimeProvider runtime={{ icons: baseIcons, containers: aside(), ...runtime }}>
        <ChatterProvider defaultTab={defaultTab}>
          {children}
          <Chatter />
        </ChatterProvider>
      </AppRuntimeProvider>
    </RouterContextProvider>
  );
}

function renderChatterContent(children: React.ReactNode, defaultTab: string) {
  return render(chatterContentView(children, defaultTab));
}

test("record-level tabs stay off pages without a record", async () => {
  renderChatter({ containers: aside() }, { record: false });
  expect(await screen.findByText("Aside hidden")).toBeTruthy();
  expect(screen.queryByRole("tab", { name: "Comments" })).toBeNull();
  expect(screen.queryByRole("tab", { name: "History" })).toBeNull();
  cleanup();
  renderChatter({ containers: aside({ "record#aside": { "inbox.inbox": tab({ label: "Inbox", render: () => <span>Inbox content</span> }) } }) }, { record: false });
  expect(await screen.findByText("Aside hidden")).toBeTruthy();
  expect(screen.queryByRole("tab", { name: "Inbox" })).toBeNull();
  expect(screen.queryByRole("tab", { name: "Comments" })).toBeNull();
});

test("a route hiding the aside suppresses it before contributions execute", async () => {
  const renderTab = vi.fn(() => <span>Private panel</span>);
  renderChatter({
    containers: aside(
      { "record#aside": { "notes.extra": tab({ render: renderTab }) } },
      { rules: [{ layer: "notes", when: { route: "notes.record" }, only: [] }] },
    ),
    containerScope: onRoute("notes.record"),
  });
  expect(await screen.findByText("Aside hidden")).toBeTruthy();
  expect(screen.queryByRole("tab")).toBeNull();
  expect(renderTab).not.toHaveBeenCalled();
});

test("a model's own tabs show on its collection page", async () => {
  renderChatter({ containers: aside({ "notes.Note#aside": { "notes.digest": tab({ label: "Digest", render: () => <span>Digest</span> }) } }) }, { record: false });
  expect(await screen.findByText("Aside available")).toBeTruthy();
  expect(screen.getByRole("tab", { name: "Digest" })).toBeTruthy();
  expect(screen.queryByRole("tab", { name: "Comments" })).toBeNull();
});

test("record and non-record defaults follow the route", async () => {
  renderChatter({ containers: aside() }, { record: false });
  expect(await screen.findByText("Aside hidden")).toBeTruthy();
  cleanup();
  renderChatter({ containers: aside() });
  expect(await screen.findByText("Aside available")).toBeTruthy();
  expect(screen.getByRole("tab", { name: "Comments" })).toBeTruthy();
});
