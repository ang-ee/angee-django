// @vitest-environment happy-dom

import { act, cleanup, fireEvent, render as testingRender, screen, waitFor, type RenderOptions } from "@testing-library/react";
import { beforeEach, describe, expect, test, vi } from "vitest";
import { AppRuntimeProvider, ModalsHost, ToastProvider } from "@angee/ui";
import { recordFocusCalls } from "@angee/ui/testing";
import type { ActionOutcome } from "@angee/refine";
import type { ReactElement, ReactNode } from "react";

/** Under an app runtime, as a page is: it holds the chatter box's idempotency key. */
const AppRuntime = ({ children }: { children?: ReactNode }) => <AppRuntimeProvider runtime={{}}>{children}</AppRuntimeProvider>;
const render = (ui: ReactElement, options?: RenderOptions) => testingRender(ui, { wrapper: AppRuntime, ...options });

import type { RecordMessageRow, RecordThreadPayload } from "./documents";
import type { RecordThreadConversationChrome } from "./RecordThreadConversation";

const mocks = vi.hoisted(() => ({
  threadData: undefined as unknown,
  threadError: null as unknown,
  threadRefetch: vi.fn(),
  recipientData: { colleagues: [] as unknown[] } as unknown,
  mutateCalls: [] as Array<{ op: string; vars: Record<string, unknown> }>,
  failOps: new Set<string>(),
  /** Result data a mutation answers with, by operation; `{}` when none is queued. */
  answers: {} as Record<string, unknown[]>,
  useAuthoredQuery: vi.fn(),
  upload: vi.fn(),
  uploadTasks: [] as Array<{ id: string; name: string; status: "uploading" | "failed" | "done" }>,
  onUploaded: null as null | ((files: readonly { id: string; filename: string }[]) => void),
}));

function operationName(document: unknown): string {
  const definitions = (document as { definitions?: Array<{ name?: { value?: string } }> })
    .definitions;
  return definitions?.[0]?.name?.value ?? "";
}

vi.mock("@angee/ui", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@angee/ui")>();
  return {
    ...actual,
  };
});

vi.mock("@angee/refine", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@angee/refine")>();
  return {
    ...actual,
    useAuthoredQuery: mocks.useAuthoredQuery,
    useAuthoredMutation: (document: unknown, options?: { errorFrom?: (data: unknown, vars: unknown) => unknown }) => {
      const op = operationName(document);
      const mutate = vi.fn(async (vars: Record<string, unknown>) => {
        mocks.mutateCalls.push({ op, vars });
        if (mocks.failOps.has(op)) throw new Error("Network down");
        const data = mocks.answers[op]?.shift() ?? {};
        // The hook's own envelope check, as the caller declared it.
        const refusal = actual.errorFromAuthoredEnvelope(options?.errorFrom?.(data, vars) as never);
        if (refusal) throw refusal;
        return data;
      });
      return [mutate, { fetching: false }];
    },
  };
});

vi.mock("@angee/storage", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@angee/storage")>()),
  useStorageUpload: ({ onUploaded }: { onUploaded: typeof mocks.onUploaded }) => {
    mocks.onUploaded = onUploaded;
    return { tasks: mocks.uploadTasks, upload: mocks.upload, clearFinished: vi.fn(), retry: vi.fn() };
  },
  StorageUploadTasks: ({ uploads }: { uploads: { tasks: typeof mocks.uploadTasks } }) => (
    <div data-testid="storage-upload-tasks">{uploads.tasks.map((task) => <span key={task.id}>{task.name}</span>)}</div>
  ),
}));

import { RecordThreadConversation } from "./RecordThreadConversation";
import { RecordThreadStream } from "./RecordThreadStream";

function part(id: string, text: string): RecordMessageRow["parts"][number] {
  return { id, name: "body", type: "text/plain", position: 0, role: "BODY", disposition: "INLINE", cid: "",
    parent_part: null, fragment: { id: `frag-${id}`, text }, file: null };
}

function message(overrides: Partial<RecordMessageRow> = {}): RecordMessageRow {
  return {
    id: "msg_1",
    title: "",
    preview: "Ping the room",
    direction: "INTERNAL",
    status: "SENT",
    starred: false,
    needaction: false,
    message_type: "COMMENT",
    can_edit: false,
    can_delete: false,
    author_label: "Grace Hopper",
    is_self: false,
    is_reply: false,
    edited_at: null,
    sender: { id: "hdl_1", display_name: "Grace Hopper", value: "grace@example.com" },
    reply_to: null,
    subtype: null,
    sent_at: "2026-07-06T00:00:00Z",
    created_at: "2026-07-06T00:00:00Z",
    reaction_groups: [],
    parts: [part("part-1", "Ping the room")],
    ...overrides,
  } as unknown as RecordMessageRow;
}

function threadPayload(
  messages: RecordMessageRow[],
  access: Pick<RecordThreadPayload, "permissions" | "thread_post_access"> = {
    permissions: ["write"], thread_post_access: "write",
  },
) {
  return {
    record_thread: {
      ...access,
      error: null,
      error_code: null,
      thread: { id: "thr_1", title: { text: "Room" }, message_count: messages.length, last_message_at: null },
      message_result_count: messages.length,
      audience_label: "People with access to this record" as string | null,
      post_kinds: ["COMMENT", "NOTE"],
      messages,
      follower_count: 2,
      is_following: true,
      self_follower: null,
      suggested_recipients: [],
      subtypes: [],
      unread_count: 1,
      needaction_count: 0,
      attachment_count: 0,
      notifications: [],
      followers: [],
    },
  };
}

function conversationPreview(active: boolean, pending = false) {
  const user = { id: "usr_preview", name: "Preview viewer" };
  return (
    <AppRuntimeProvider runtime={{
      auth: {
        user, status: "authenticated", hasRole: () => false,
        viewAs: {
          viewAs: active ? { userId: user.id } : null,
          currentUser: user,
          realUser: { id: "usr_admin", name: "Administrator" },
          viewablePeople: [user], enter: vi.fn(), exit: vi.fn(), pending,
        },
      },
    }}>
      <RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" />
    </AppRuntimeProvider>
  );
}

beforeEach(() => {
  mocks.upload.mockReset();
  mocks.uploadTasks = [];
  mocks.onUploaded = null;
  mocks.mutateCalls = [];
  mocks.failOps = new Set();
  mocks.answers = {};
  mocks.recipientData = { colleagues: [] };
  mocks.threadData = threadPayload([message()]);
  mocks.threadError = null;
  mocks.threadRefetch.mockReset();
  mocks.useAuthoredQuery.mockReset();
  mocks.useAuthoredQuery.mockImplementation((document: unknown) => {
    const op = operationName(document);
    if (op === "MessagingRecordThread") {
      return { data: mocks.threadData, fetching: false, error: mocks.threadError, refetch: mocks.threadRefetch };
    }
    if (op === "MessagingRecipientUsers") {
      return { data: mocks.recipientData, fetching: false, error: null, refetch: vi.fn() };
    }
    throw new Error(`Unexpected authored query: ${op}`);
  });
});

describe("RecordThreadConversation", () => {
  test("stream shows You, a server-supplied withheld author, and the latest edit time", () => {
    mocks.threadData = threadPayload([
      message({ id: "own", is_self: true, author_label: "Account name", edited_at: "2026-07-07T12:00:00Z" }),
      message({ id: "hidden", is_self: false, is_reply: true, author_label: "A contributor", sender: null,
        preview: "Second entry", parts: [part("part-2", "Second entry")] }),
    ]);
    render(<RecordThreadConversation modelLabel="projects.Task" recordId="task_1"
      stream={{ audience: "Team readers", verbs: { root: "answered", reply: "replied" } }} />);

    expect(screen.getByText("You")).toBeTruthy();
    expect(screen.getByText("A contributor")).toBeTruthy();
    expect(screen.getAllByText("Team readers").length).toBeGreaterThan(0);
    expect(screen.getByText("answered")).toBeTruthy();
    expect(screen.getByText("replied")).toBeTruthy();
    expect(screen.getByText(/edited/)).toBeTruthy();
    expect(screen.queryByRole("searchbox")).toBeNull();
    expect(screen.queryByRole("combobox", { name: "Add recipient" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Note" })).toBeNull();
  });

  test("a late reply retains its reply_to quote after another entry", () => {
    mocks.threadData = threadPayload([
      message({ id: "a", preview: "First entry", parts: [part("part-3", "First entry")] }),
      message({ id: "b", preview: "Second entry", parts: [part("part-4", "Second entry")] }),
      message({ id: "reply", is_reply: true, reply_to: { id: "a", preview: "First entry", message_type: "COMMENT", subtype: null } as never,
        preview: "A late reply", parts: [part("part-5", "A late reply")] }),
    ]);
    render(<RecordThreadConversation modelLabel="projects.Task" recordId="task_1" stream={{}} />);
    const feed = screen.getByRole("list", { name: "Comments" }).textContent ?? "";
    expect(feed.indexOf("Second entry")).toBeLessThan(feed.indexOf("A late reply"));
    expect(screen.getByText("Replying to message")).toBeTruthy();
    expect(screen.getAllByText("First entry")).toHaveLength(2);
  });

  test("the plain comment has no kind pill and an edited aside row has no leading separator", () => {
    mocks.threadData = threadPayload([message({ status: "EDITED", edited_at: null,
      subtype: { key: "comment", name: "Comment", description: "Comment", hidden: false } as never })]);
    const { rerender } = render(<RecordThreadConversation modelLabel="projects.Task" recordId="task_1" stream={{}} />);
    expect(screen.queryByText("Comment")).toBeNull();
    rerender(<RecordThreadConversation modelLabel="projects.Task" recordId="task_1" />);
    expect(screen.getByText("edited").textContent).toBe("edited");
  });

  test("only a declaration-named subtype gets a stream kind pill", () => {
    mocks.threadData = threadPayload([message({ subtype: {
      key: "notice", name: "Notice", description: "Notice", hidden: false,
    } as never })]);
    const { rerender } = render(<RecordThreadConversation modelLabel="projects.Task" recordId="task_1" stream={{}} />);
    expect(screen.queryByText("Notice")).toBeNull();
    mocks.threadData = threadPayload([message({ subtype: {
      key: "notice", name: "Notice", description: "Notice", hidden: true,
    } as never })]);
    rerender(<RecordThreadConversation modelLabel="projects.Task" recordId="task_1" stream={{}} />);
    expect(screen.queryByText("Notice")).toBeNull();
    rerender(<RecordThreadConversation modelLabel="projects.Task" recordId="task_1"
      stream={{ kindLabels: { notice: "Announcement" } }} />);
    expect(screen.getByText("Announcement")).toBeTruthy();
  });

  test("web vocabulary supplies withheld author and default audience", () => {
    const payload = threadPayload([message({ author_label: null, sender: null })]);
    payload.record_thread.audience_label = null;
    mocks.threadData = payload;
    render(<RecordThreadConversation modelLabel="projects.Task" recordId="task_1" stream={{}} />);
    expect(screen.getByText("Someone")).toBeTruthy();
    expect(screen.getAllByText("Visible to people with access to this record.").length).toBeGreaterThan(0);
  });

  test("stream composer keeps the reader line, prompt, named verb, and submit key", () => {
    render(<RecordThreadConversation modelLabel="projects.Task" recordId="task_1"
      submitKey="mod-enter" stream={{ prompt: "Add a reply", readerLine: "The same readers see this reply.",
        submitLabel: "Reply" }} />);
    expect(screen.getByPlaceholderText("Add a reply")).toBeTruthy();
    expect(screen.getByText("The same readers see this reply.")).toBeTruthy();
    const button = screen.getByRole<HTMLButtonElement>("button", { name: "Reply" });
    expect(button.disabled).toBe(true);
    const input = screen.getByLabelText("Message");
    fireEvent.change(input, { target: { value: "A reply" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(mocks.mutateCalls).toHaveLength(0);
    fireEvent.keyDown(input, { key: "Enter", ctrlKey: true });
    expect(mocks.mutateCalls).toEqual([expect.objectContaining({
      op: "MessagingPostRecordMessage",
      vars: expect.objectContaining({ body: "A reply", modelLabel: "projects.Task" }),
    })]);
  });

  test("uses only the post kind offered by the record payload", () => {
    const payload = threadPayload([message()]);
    payload.record_thread.post_kinds = ["NOTE"];
    mocks.threadData = payload;
    render(<RecordThreadConversation modelLabel="projects.Project" recordId="project_1"
      stream={{ prompt: "Add a note", submitLabel: "Add note", postKind: "NOTE" }} />);
    expect(screen.queryByRole("button", { name: "Comment" })).toBeNull();
    fireEvent.change(screen.getByLabelText("Message"), { target: { value: "Private thought" } });
    fireEvent.click(screen.getByRole("button", { name: "Add note" }));
    expect(mocks.mutateCalls).toEqual([expect.objectContaining({
      op: "MessagingPostRecordMessage", vars: expect.objectContaining({ kind: "NOTE" }),
    })]);
  });

  test("omits a stream composer when the server offers no post kind", () => {
    const payload = threadPayload([message()]);
    payload.record_thread.post_kinds = [];
    mocks.threadData = payload;
    render(<RecordThreadConversation modelLabel="projects.Task" recordId="task_1" stream={{}} />);
    expect(screen.getByText("Ping the room")).toBeTruthy();
    expect(screen.queryByLabelText("Message")).toBeNull();
  });

  test.each([
    { permissions: [], thread_post_access: "write" },
    { permissions: ["write"], thread_post_access: "comment" },
    { permissions: ["write"], thread_post_access: null },
  ])("keeps the transcript without a composer or reply when post access is absent: %j", (access) => {
    mocks.threadData = threadPayload([message()], access);
    render(<RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" />);

    expect(screen.getByText("Ping the room")).toBeTruthy();
    expect(screen.queryByLabelText("Message")).toBeNull();
    expect(screen.queryByRole("button", { name: "Send" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Reply to message" })).toBeNull();
    expect(mocks.mutateCalls).toEqual([]);
    expect(mocks.useAuthoredQuery.mock.calls.find(
      ([document]) => operationName(document) === "MessagingRecipientUsers",
    )?.[2]).toMatchObject({ enabled: false });
  });

  test("does not show a composer before permissions have loaded", () => {
    mocks.threadData = undefined;
    render(<RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" />);
    expect(screen.queryByLabelText("Message")).toBeNull();
  });

  test("uses the record's post permission even when it is not write", () => {
    mocks.threadData = threadPayload([message()], {
      thread_post_access: "comment", permissions: ["comment"],
    });
    render(<RecordThreadConversation modelLabel="projects.Task" recordId="task_1" />);
    fireEvent.change(screen.getByLabelText("Message"), { target: { value: "A comment" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    expect(mocks.mutateCalls).toEqual([expect.objectContaining({
      op: "MessagingPostRecordMessage",
      vars: expect.objectContaining({ body: "A comment", modelLabel: "projects.Task" }),
    })]);
  });

  test("removes a drafted composer when posting permission is revoked", () => {
    const view = <RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" />;
    const { rerender } = render(view);
    fireEvent.change(screen.getByLabelText("Message"), { target: { value: "Draft" } });
    mocks.threadData = threadPayload([message()], {
      thread_post_access: "write", permissions: [],
    });
    rerender(<RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" />);
    expect(screen.queryByLabelText("Message")).toBeNull();
    expect(screen.getByText("Ping the room")).toBeTruthy();
    expect(mocks.mutateCalls).toEqual([]);
  });

  test.each(["COMMENT", "NOTE"])("freezes a permitted %s draft in preview and blocks every submission path", (kind) => {
    const { rerender, container } = render(conversationPreview(false));
    if (kind === "NOTE") fireEvent.click(screen.getByRole("button", { name: "Note" }));
    fireEvent.change(screen.getByLabelText("Message"), { target: { value: "Keep this draft" } });

    rerender(conversationPreview(true));
    const input = screen.getByLabelText<HTMLTextAreaElement>("Message");
    const send = screen.getByRole<HTMLButtonElement>("button", { name: kind === "NOTE" ? "Log" : "Send" });
    expect(input.readOnly).toBe(true);
    expect(input.value).toBe("Keep this draft");
    expect(send.disabled).toBe(true);
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "Attach files" }).disabled).toBe(true);
    expect(screen.getByRole<HTMLButtonElement>("button", { name: "Reply to message" }).disabled).toBe(true);
    expect(screen.getByRole("status").textContent).toContain("This preview is read-only.");
    expect(screen.getByText("Ping the room")).toBeTruthy();
    fireEvent.click(send);
    fireEvent.keyDown(input, { key: "Enter" });
    fireEvent.submit(input.closest("form")!);
    const files = [new File(["attachment"], "note.txt", { type: "text/plain" })];
    fireEvent.change(container.querySelector('input[type="file"]')!, { target: { files } });
    fireEvent.drop(input, { dataTransfer: { files, types: ["Files"] } });
    expect(mocks.mutateCalls).toEqual([]);
    expect(mocks.upload).not.toHaveBeenCalled();

    rerender(conversationPreview(false));
    expect(screen.getByLabelText<HTMLTextAreaElement>("Message").readOnly).toBe(false);
    fireEvent.keyDown(screen.getByLabelText("Message"), { key: "Enter" });
    expect(mocks.mutateCalls).toEqual([expect.objectContaining({
      op: "MessagingPostRecordMessage",
      vars: expect.objectContaining({ body: "Keep this draft", kind }),
    })]);
  });

  test("keeps posting disabled while the preview identity is changing", () => {
    render(conversationPreview(false, true));
    expect(screen.getByLabelText<HTMLTextAreaElement>("Message").readOnly).toBe(true);
  });

  test("does not show a disabled composer for a preview viewer without permission", () => {
    mocks.threadData = threadPayload([message()], {
      thread_post_access: "write", permissions: [],
    });
    render(conversationPreview(true));
    expect(screen.getByText("Ping the room")).toBeTruthy();
    expect(screen.queryByLabelText("Message")).toBeNull();
    expect(screen.queryByText("This preview is read-only.")).toBeNull();
  });

  test("defaults composer copy and accepts independently translated consumer overrides", () => {
    const { rerender } = render(<RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" />);
    expect(screen.getByText("Visible to people with access to this record.")).toBeTruthy();
    expect(screen.getByText("Use comments for discussion and notes for internal updates.")).toBeTruthy();

    rerender(<RecordThreadConversation modelLabel="discuss/room" recordId="rom_1"
      composerCopy={{ audience: "For the project team" }} />);
    expect(screen.getByText("For the project team")).toBeTruthy();
    expect(screen.getByText("Use comments for discussion and notes for internal updates.")).toBeTruthy();

    rerender(<RecordThreadConversation modelLabel="discuss/room" recordId="rom_1"
      composerCopy={{ audience: "For the project team", help: "Share the next step" }} />);
    expect(screen.getByText("Share the next step")).toBeTruthy();
    expect(screen.queryByText("Use comments for discussion and notes for internal updates.")).toBeNull();
    expect(screen.getAllByRole("list", { name: "Comments" })).toHaveLength(1);
  });

  test("renders the record-thread transcript for the given record", () => {
    mocks.threadData = threadPayload([message()]);
    render(<RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" />);

    // The record-attached chatter — not the .inbox()-scoped generic messages.
    expect(screen.getByText("Ping the room")).toBeTruthy();
    expect(screen.getByText("Grace Hopper")).toBeTruthy();
  });

  test("posts a message through the composer keyed by the record", () => {
    render(<RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" />);

    fireEvent.change(screen.getByLabelText("Message"), {
      target: { value: "Hello room" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    const post = mocks.mutateCalls.find((call) => call.op === "MessagingPostRecordMessage");
    expect(post).toBeTruthy();
    expect(post?.vars.modelLabel).toBe("discuss/room");
    expect(post?.vars.recordId).toBe("rom_1");
    expect(post?.vars.body).toBe("Hello room");
    expect(post?.vars.idempotencyKey).toEqual(expect.any(String));
  });

  test("defaults to Enter to submit and keeps Shift+Enter for a newline", () => {
    render(<RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" />);
    const input = screen.getByLabelText("Message");
    fireEvent.change(input, { target: { value: "Hello room" } });
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(mocks.mutateCalls).toHaveLength(0);
    fireEvent.keyDown(input, { key: "Enter" });
    expect(mocks.mutateCalls).toHaveLength(1);
  });

  test("mod-enter keeps plain Enter for a newline and sends with Ctrl or Cmd", () => {
    render(<RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" submitKey="mod-enter" />);
    const input = screen.getByLabelText("Message");
    fireEvent.change(input, { target: { value: "Hello room" } });
    fireEvent.keyDown(input, { key: "Enter" });
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true, ctrlKey: true });
    expect(mocks.mutateCalls).toHaveLength(0);
    fireEvent.keyDown(input, { key: "Enter", ctrlKey: true });
    expect(mocks.mutateCalls).toHaveLength(1);
  });

  test("mod-enter also sends with Cmd", () => {
    render(<RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" submitKey="mod-enter" />);
    const input = screen.getByLabelText("Message");
    fireEvent.change(input, { target: { value: "Hello room" } });
    fireEvent.keyDown(input, { key: "Enter", metaKey: true });
    expect(mocks.mutateCalls).toHaveLength(1);
  });

  test("renders storage upload tasks beside removable send-draft attachments", () => {
    mocks.uploadTasks = [{ id: "upload-1", name: "pending.txt", status: "uploading" }];
    const { rerender } = render(<RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" />);
    expect(screen.getByTestId("storage-upload-tasks").textContent).toBe("pending.txt");
    act(() => mocks.onUploaded?.([{ id: "file-1", filename: "ready.txt" }]));
    expect(screen.getByText("ready.txt")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Remove ready.txt" })).toBeTruthy();
    mocks.uploadTasks = [{ id: "upload-1", name: "pending.txt", status: "done" }];
    rerender(<RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" />);
    expect(screen.queryByTestId("storage-upload-tasks")).toBeNull();
    expect(screen.getByText("ready.txt")).toBeTruthy();
  });

  test("offers visible people from IAM colleagues as message recipients", async () => {
    mocks.recipientData = {
      colleagues: [
        {
          id: "usr_ada",
          username: "ada",
          display_name: "Ada Lovelace",
          email: "ada@example.com",
          is_active: true,
        },
      ],
    };

    render(<RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" />);

    fireEvent.click(screen.getByRole("combobox", { name: "Add recipient" }));

    expect(await screen.findByText("Ada Lovelace · ada@example.com")).toBeTruthy();
  });

  test("wires mark-read through the header seam", () => {
    // A room composes its own chrome via `header`; here a minimal header surfaces the
    // shared mark-read owner so the extracted wiring is exercised standalone.
    const header = (chrome: RecordThreadConversationChrome) => (
      <button type="button" onClick={() => void chrome.markRead()}>
        mark read
      </button>
    );
    render(
      <RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" header={header} />,
    );

    fireEvent.click(screen.getByRole("button", { name: "mark read" }));

    const markRead = mocks.mutateCalls.find(
      (call) => call.op === "MessagingMarkRecordThreadRead",
    );
    expect(markRead).toBeTruthy();
    expect(markRead?.vars.modelLabel).toBe("discuss/room");
    expect(markRead?.vars.recordId).toBe("rom_1");
  });

  test("passes the resolved payload to the header chrome", () => {
    render(
      <RecordThreadConversation
        modelLabel="discuss/room"
        recordId="rom_1"
        header={(chrome) => <span>followers:{chrome.payload?.follower_count ?? 0}</span>}
      />,
    );

    expect(screen.getByText("followers:2")).toBeTruthy();
  });

  test("renders a no-access surface with NO composer for a NOT_FOUND record", () => {
    const base = (threadPayload([]) as { record_thread: Record<string, unknown> }).record_thread;
    mocks.threadData = {
      record_thread: { ...base, error: "record not found", error_code: "NOT_FOUND" },
    };
    render(<RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" />);

    // A NOT_FOUND record must never render a phantom room a non-member could post into.
    expect(screen.getByText("Record unavailable")).toBeTruthy();
    expect(screen.queryByLabelText("Message")).toBeNull();
    expect(screen.queryByRole("button", { name: "Send" })).toBeNull();
  });

  test("keeps the chatter-disabled copy for a BAD_RECORD, with no composer", () => {
    const base = (threadPayload([]) as { record_thread: Record<string, unknown> }).record_thread;
    mocks.threadData = {
      record_thread: { ...base, error: "bad record", error_code: "BAD_RECORD" },
    };
    render(<RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" />);

    expect(screen.getByText("Comments are not enabled")).toBeTruthy();
    expect(screen.queryByLabelText("Message")).toBeNull();
  });

  test("announces a post whose answer was lost through an alert banner: it may have been posted, and sending again posts it once", async () => {
    mocks.failOps = new Set(["MessagingPostRecordMessage"]);
    render(<RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" />);

    fireEvent.change(screen.getByLabelText("Message"), { target: { value: "Hello room" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("No answer came back, so the message may have been posted. Sending again from this page posts it once.");
    const first = mocks.mutateCalls.find((call) => call.op === "MessagingPostRecordMessage");
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
    await screen.findByRole("alert");
    const posts = mocks.mutateCalls.filter((call) => call.op === "MessagingPostRecordMessage");
    expect(posts).toHaveLength(2);
    expect(posts[1]?.vars.idempotencyKey).toBe(first?.vars.idempotencyKey);
  });

  test("the box is one draft: a refused post, edited and sent again, carries the same key; an earlier version already posted starts a new draft", async () => {
    mocks.answers = { MessagingPostRecordMessage: [
      { post_record_message: { error: "The thread is closed.", error_code: "BAD_MESSAGE" } },
      { post_record_message: { error: "Already posted.", error_code: "CREATION_KEY_CONFLICT" } },
      { post_record_message: { error: "You may not post here.", error_code: "PERMISSION_DENIED" } },
    ] };
    render(<RecordThreadConversation modelLabel="discuss/room" recordId="rom_1" />);
    const send = async (message: string) => {
      fireEvent.click(screen.getByRole("button", { name: "Send" }));
      await waitFor(() => expect(screen.getByRole("alert").textContent).toContain(message));
    };
    fireEvent.change(screen.getByLabelText("Message"), { target: { value: "Refused hello" } });
    await send("The thread is closed.");
    fireEvent.change(screen.getByLabelText("Message"), { target: { value: "Refused hello, edited" } });
    expect(mocks.threadRefetch).not.toHaveBeenCalled();
    await send("An earlier version of this message was already posted.");
    // The earlier version is shown: the thread is read again.
    expect(mocks.threadRefetch).toHaveBeenCalled();
    await send("You may not post here.");
    const keys = mocks.mutateCalls.filter((call) => call.op === "MessagingPostRecordMessage").map((call) => call.vars.idempotencyKey);
    expect(keys).toHaveLength(3);
    expect(keys[1]).toBe(keys[0]);
    expect(keys[2]).not.toBe(keys[1]);
  });

  test("only a moderator's comment carries the remove control", () => {
    mocks.threadData = threadPayload([
      message({ id: "own", preview: "Mine", can_delete: true, can_trash: false } as Partial<RecordMessageRow>),
      message({ id: "theirs", preview: "Theirs", can_trash: true } as Partial<RecordMessageRow>),
    ]);
    render(<ModalsHost><RecordThreadConversation modelLabel="projects.Task" recordId="task_1" /></ModalsHost>);

    expect(screen.getAllByRole("button", { name: "Remove comment" })).toHaveLength(1);
    expect(screen.getAllByRole("button", { name: "Delete message" })).toHaveLength(1);
  });

  test("a moderator removes a comment with an optional reason", async () => {
    mocks.threadData = threadPayload([message({ id: "msg_spam", can_trash: true } as Partial<RecordMessageRow>)]);
    render(<ModalsHost><RecordThreadConversation modelLabel="projects.Task" recordId="task_1" /></ModalsHost>);

    fireEvent.click(screen.getByRole("button", { name: "Remove comment" }));
    const reason = await screen.findByRole("textbox", { name: "Reason (optional)" });
    fireEvent.change(reason, { target: { value: "Off topic" } });
    fireEvent.click(screen.getByRole("button", { name: "Move to trash" }));

    await waitFor(() => expect(mocks.mutateCalls).toEqual([expect.objectContaining({
      op: "MessagingTrashRecordMessage",
      vars: { modelLabel: "projects.Task", recordId: "task_1", messageId: "msg_spam", reason: "Off topic" },
    })]));
  });

  test("moderators restore from the Removed list; readers never see it", async () => {
    const payload = threadPayload([message()]);
    mocks.threadData = { record_thread: { ...payload.record_thread, removed_message_count: 1 } };
    mocks.useAuthoredQuery.mockImplementation((document: unknown) => {
      const op = operationName(document);
      if (op === "MessagingRecordThread") return { data: mocks.threadData, fetching: false, error: null };
      if (op === "MessagingRecipientUsers") return { data: mocks.recipientData, fetching: false, error: null };
      if (op === "MessagingRecordRemovedMessages") {
        return { data: { record_removed_messages: {
          error: null, error_code: null, message_result_count: 1,
          messages: [{ id: "msg_gone", preview: "Removed remark", author_label: "Grace Hopper",
            trashed_at: "2026-07-07T00:00:00Z", trash_reason: "Off topic", trashed_by_label: "Ada" }],
        } }, fetching: false, error: null };
      }
      throw new Error(`Unexpected authored query: ${op}`);
    });
    const { rerender } = render(<RecordThreadConversation modelLabel="projects.Task" recordId="task_1" />);

    fireEvent.click(screen.getByRole("button", { name: "Removed (1)" }));
    expect(screen.getByText("Removed remark")).toBeTruthy();
    expect(screen.getByText("Reason: Off topic")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(mocks.mutateCalls).toEqual([expect.objectContaining({
      op: "MessagingRestoreRecordMessage",
      vars: { modelLabel: "projects.Task", recordId: "task_1", messageId: "msg_gone" },
    })]));

    mocks.threadData = { record_thread: { ...payload.record_thread, removed_message_count: null } };
    rerender(<RecordThreadConversation modelLabel="projects.Task" recordId="task_2" />);
    expect(screen.queryByRole("button", { name: /Removed/ })).toBeNull();
  });
});

describe("RecordThreadStream", () => {
  test("uses one thread presentation for a record source", () => {
    render(<RecordThreadStream heading={{ label: "Conversation", counts: "8 entries" }}
      source={{ kind: "record", modelLabel: "projects.Project", recordId: "project_1",
        conversation: { prompt: "What was said?", submitLabel: "Record exchange" } }} />);
    expect(screen.getByText("Conversation")).toBeTruthy();
    expect(screen.getByText("8 entries")).toBeTruthy();
    expect(screen.getByText("Ping the room")).toBeTruthy();
    expect(screen.getByPlaceholderText("What was said?")).toBeTruthy();
  });

  test("accepts a consumer-translated count node", () => {
    render(<RecordThreadStream heading={{ label: "Conversation",
      counts: <strong>1 reply</strong> }}
      source={{ kind: "record", modelLabel: "projects.Project", recordId: "project_1" }} />);
    expect(screen.getByText("1 reply")).toBeTruthy();
  });

  test("a loading stream shows item shapes without search chrome", () => {
    mocks.useAuthoredQuery.mockImplementation((document: unknown) => {
      if (operationName(document) === "MessagingRecordThread") {
        return { data: undefined, isFetching: true, error: null, refetch: vi.fn() };
      }
      return { data: mocks.recipientData, isFetching: false, error: null, refetch: vi.fn() };
    });
    render(<RecordThreadStream heading={{ label: "Conversation" }}
      source={{ kind: "record", modelLabel: "projects.Project", recordId: "project_1" }} />);
    // The shared loading panel, not a skeleton geometry chosen here.
    const loading = screen.getByRole("status");
    expect(loading.textContent).toContain("Loading comments");
    expect(screen.queryByRole("searchbox")).toBeNull();
  });

  test("renders child title and body over its thread and preserves server count annotations", () => {
    render(<RecordThreadStream heading={{ label: "Questions", counts: "3 answered · 4 replies" }}
      source={{ kind: "children", modelLabel: "projects.Task", items: [{
      id: "task_1", title: "What happens next?", body: "Please describe the next step.",
      authorLabel: "A contributor", isSelf: false, audienceLabel: "Team readers",
      createdAt: "2026-07-06T00:00:00Z", verbs: { root: "answered", reply: "replied" },
      prompt: "Add a reply", submitLabel: "Reply", readerLine: "The same readers see this reply.",
    }] }} />);
    expect(screen.getByText("3 answered · 4 replies")).toBeTruthy();
    expect(screen.getByText("What happens next?")).toBeTruthy();
    expect(screen.getByText("Please describe the next step.")).toBeTruthy();
    expect(mocks.useAuthoredQuery.mock.calls.filter(([doc]) => operationName(doc) === "MessagingRecordThread")).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: "Conversation" }));
    expect(mocks.useAuthoredQuery.mock.calls.filter(([doc]) => operationName(doc) === "MessagingRecordThread")).toHaveLength(1);
    expect(screen.getByText("Ping the room")).toBeTruthy();
    expect(screen.getByPlaceholderText("Add a reply")).toBeTruthy();
  });

  test("standalone child items omit conversation controls and can name the empty state", () => {
    render(<RecordThreadStream heading={{ label: "Entries" }} source={{
      kind: "children", modelLabel: "knowledge.Page", items: [{
        id: "pg_1", title: "A note", body: "Details", authorLabel: "Alex",
        isSelf: false, audienceLabel: "Editors", createdAt: "2026-09-30T10:00:00Z", thread: false,
      }],
    }} />);
    expect(screen.getByText("A note")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Show conversation" })).toBeNull();
    cleanup();
    render(<RecordThreadStream heading={{ label: "Entries" }} source={{
      kind: "children", modelLabel: "knowledge.Page", items: [],
      empty: { title: "No entries yet.", description: "Start here." },
    }} />);
    expect(screen.getByText("No entries yet.")).toBeTruthy();
    expect(screen.getByText("Start here.")).toBeTruthy();
  });

  test("a complex create action uses the shared dialog instead of throwing", () => {
    render(<RecordThreadStream heading={{ label: "Updates" }} source={{
      kind: "children", modelLabel: "projects.Task", items: [],
      createAction: { id: "create-update", label: "Post update", args: [{ name: "body" }, { name: "audience" }],
        submit: vi.fn(async () => ({ ok: true, message: "Created" })) },
      createComposer: { bodyArg: "body", prompt: "What moved?" },
    }} />);
    expect(screen.getByRole("button", { name: "Post update" })).toBeTruthy();
    expect(screen.queryByPlaceholderText("What moved?")).toBeNull();
  });

  test("runs the declared create verb from an always-open foot composer", async () => {
    const submit = vi.fn(async () => ({ ok: true, message: "Created" }));
    render(<ToastProvider><RecordThreadStream heading={{ label: "Updates" }} source={{
      kind: "children", modelLabel: "projects.Task", items: [],
      createAction: { id: "create-update", label: "Post update", permission: "write",
        record: { id: "prj_1", permissions: ["write"] }, args: [{ name: "body" }], submit },
      createComposer: { bodyArg: "body", prompt: "What moved?", audience: "Team readers" },
    }} /></ToastProvider>);
    const input = screen.getByPlaceholderText("What moved?");
    const button = screen.getByRole<HTMLButtonElement>("button", { name: "Post update" });
    expect(button.disabled).toBe(true);
    expect(screen.getByText("Posting to Team readers")).toBeTruthy();
    fireEvent.change(input, { target: { value: "A new milestone" } });
    fireEvent.click(button);
    await waitFor(() => expect(submit).toHaveBeenCalledWith(
      { body: "A new milestone" }, { record: { id: "prj_1", permissions: ["write"] }, selectedIds: [] },
      { errorNotification: false },
    ));
  });

  test.each<[string, ActionOutcome, string]>([
    ["for the whole of it", { ok: false, message: "This thread is closed to new updates." }, "This thread is closed to new updates."],
    // The composer claims its body argument: the body's reason is said once, by the banner that holds the editor's reasons.
    ["for its body", { ok: false, message: "The update is too long.", validationErrors: { body: ["The update is too long."] } }, "The update is too long."],
  ])("a create the verb refuses %s says its reason once and brings focus from the composer to the banner that says it", async (_name, outcome, reason) => {
    const submit = vi.fn(async () => outcome);
    render(<ToastProvider><RecordThreadStream heading={{ label: "Updates" }} source={{
      kind: "children", modelLabel: "projects.Task", items: [],
      createAction: { id: "create-update", label: "Post update", permission: "write",
        record: { id: "prj_1", permissions: ["write"] }, args: [{ name: "body" }], submit },
      createComposer: { bodyArg: "body", prompt: "What moved?" },
    }} /></ToastProvider>);
    fireEvent.change(screen.getByPlaceholderText("What moved?"), { target: { value: "A new milestone" } });
    const button = screen.getByRole<HTMLButtonElement>("button", { name: "Post update" });
    await waitFor(() => expect(button.disabled).toBe(false));
    // A click moves no focus in the test DOM: the button holds it first, as a person's press leaves it.
    button.focus();
    const recorder = recordFocusCalls();
    try {
      fireEvent.click(button);
      const banner = (await screen.findByText(reason)).closest<HTMLElement>("[role='alert']");
      expect(banner).not.toBeNull();
      expect((document.body.textContent ?? "").split(reason).length - 1).toBe(1);
      await waitFor(() => expect(document.activeElement).toBe(banner));
      // The banner is what was asked to take focus, and the test DOM shows it can.
      expect(recorder.calls.map((call) => ({ banner: call.target === banner, takesFocus: call.takesFocus })))
        .toEqual([{ banner: true, takesFocus: true }]);
    } finally {
      recorder.restore();
    }
  });
});


test("record conversation pages by returned edge IDs and resets to latest", () => {
  mocks.threadData = { record_thread: { ...threadPayload([message({ id: "msg_latest" })]).record_thread,
    has_older_messages: true, has_newer_messages: false } };
  const { rerender } = render(<RecordThreadConversation modelLabel="projects.Task" recordId="task_1" />);
  fireEvent.click(screen.getByRole("button", { name: "Load older messages" }));
  expect(mocks.useAuthoredQuery.mock.calls.filter(([document]) => operationName(document) === "MessagingRecordThread")
    .at(-1)?.[1]).toMatchObject({ before: "msg_latest", after: undefined, around: undefined });
  mocks.threadData = { record_thread: { ...threadPayload([message({ id: "msg_old" })]).record_thread,
    has_older_messages: false, has_newer_messages: true } };
  rerender(<RecordThreadConversation modelLabel="projects.Task" recordId="task_1" />);
  fireEvent.click(screen.getByRole("button", { name: "Load newer messages" }));
  expect(mocks.useAuthoredQuery.mock.calls.filter(([document]) => operationName(document) === "MessagingRecordThread")
    .at(-1)?.[1]).toMatchObject({ after: "msg_old", before: undefined });
  fireEvent.click(screen.getByRole("button", { name: "Latest messages" }));
  expect(mocks.useAuthoredQuery.mock.calls.filter(([document]) => operationName(document) === "MessagingRecordThread")
    .at(-1)?.[1]).toMatchObject({ before: undefined, after: undefined, around: undefined });
});
