// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { SessionUploadButtons, useSessionUpload } from "./SessionUpload";

const mocks = vi.hoisted(() => ({
  ensure: vi.fn(), start: vi.fn(), upload: vi.fn(), danger: vi.fn(),
  onUploaded: undefined as ((files: readonly { id: string }[], context?: unknown) => void) | undefined,
}));
vi.mock("@angee/refine", async (original) => ({
  ...await original<typeof import("@angee/refine")>(), useAuthoredMutation: () => [mocks.ensure, { fetching: false }],
}));
vi.mock("@angee/storage", () => ({
  useStorageUpload: (options: { onUploaded: typeof mocks.onUploaded }) => {
    mocks.onUploaded = options.onUploaded;
    return { tasks: [], upload: mocks.upload };
  },
}));
vi.mock("@angee/ui", async (original) => ({
  ...await original<typeof import("@angee/ui")>(),
  useToast: () => ({ danger: mocks.danger }),
  useActionOutcomeMutation: () => [mocks.start, { fetching: false }],
  useActionResultRun: () => (run: () => unknown) => run(),
  useEnumOptions: () => [{ value: "none", label: "None" }, { value: "claude_code", label: "Claude Code" }],
}));

function Page() {
  return <SessionUploadButtons upload={useSessionUpload().upload} />;
}
const file = (name: string, size: number) => {
  const value = new File(["x"], name);
  Object.defineProperty(value, "size", { value: size });
  return value;
};

beforeEach(() => {
  mocks.ensure.mockResolvedValue({ ensure_session_upload_target: { recorder_id: "int-1", drive_id: "drv-1" } });
});
afterEach(() => { cleanup(); vi.clearAllMocks(); });

test("uploads to the caller's own drive, then imports from it", async () => {
  render(<Page />);
  expect(screen.getAllByRole("button")).toHaveLength(1);
  const accepted = file("a.jsonl", 10);
  fireEvent.change(screen.getByLabelText("Upload Claude Code sessions", { selector: "input" }), { target: { files: [accepted] } });
  await waitFor(() => expect(mocks.upload).toHaveBeenCalledWith([accepted], { driveId: "drv-1" }, "int-1"));
  expect(mocks.ensure).toHaveBeenCalledWith({ backend_class: "claude_code" });
  mocks.onUploaded?.([], "int-1");
  expect(mocks.start).not.toHaveBeenCalled();
  mocks.onUploaded?.([{ id: "fil-1" }], "int-1");
  expect(mocks.start).toHaveBeenCalledWith("int-1");
});

test("a file over the upload limit is refused with a way forward, and the rest continue", async () => {
  render(<Page />);
  const small = file("small.zip", 64 * 1024 * 1024);
  fireEvent.change(screen.getByLabelText("Upload Claude Code sessions", { selector: "input" }), {
    target: { files: [file("large.jsonl", 64 * 1024 * 1024 + 1), small] },
  });
  await waitFor(() => expect(mocks.upload).toHaveBeenCalledWith([small], { driveId: "drv-1" }, "int-1"));
  expect(mocks.danger.mock.calls[0]![0].title).toMatch(/large\.jsonl.*64 MB.*Zip.*mounted folder/);
});
