// @vitest-environment happy-dom

import { render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, test, vi } from "vitest";

import { enAgentsMessages } from "../i18n";
import { AgentProvisioning } from "./AgentProvisioning";

const mocks = vi.hoisted(() => ({
  record: {
    id: "agent-1",
    lifecycle: "DRAFT",
    runtime_status: "ERROR",
    last_error: "operator POST workspaces: HTTP 409: workspace demo-agent conflicts: already exists",
    workspace: "",
    service: "",
    workspace_template: { path: "workspaces/agent-default" },
    expects_service: true,
    conflict_kind: "" as string,
    conflict_name: "" as string,
  },
  observeWorkspace: vi.fn(),
  workspaceStatus: null as {
    error?: string | null;
    sources: Array<Record<string, unknown>>;
  } | null,
}));

vi.mock("@angee/operator/runtime", () => ({
  ServiceRow: ({ name }: { name: string }) => (
    <section data-testid="service-row">{name}</section>
  ),
  ServiceLogs: ({ name, title }: { name: string; title?: ReactNode }) => (
    <section data-testid="service-logs" data-name={name}>{title}</section>
  ),
  WorkspaceRow: ({ name }: { name: string }) => (
    <section data-testid="workspace-row">{name}</section>
  ),
  WorkspaceSources: ({
    sources,
    title,
  }: {
    sources: Array<Record<string, unknown>>;
    title?: ReactNode;
  }) => (
    <section data-testid="workspace-sources">
      <h3>{title}</h3>
      {sources.map((source) => (
        <p key={`${source.slot}:${source.source}`}>
          <span>{String(source.source)}</span>
          <span>{`+${source.ahead ?? 0} / -${source.behind ?? 0}`}</span>
        </p>
      ))}
    </section>
  ),
  useWorkspaceStatus: (name: string) => {
    mocks.observeWorkspace(name);
    return { status: mocks.workspaceStatus, error: null, fetching: false };
  },
}));

beforeEach(() => {
  // A failed provision that rolled back: lifecycle reset to DRAFT, run state ERROR.
  mocks.record.lifecycle = "DRAFT";
  mocks.record.runtime_status = "ERROR";
  mocks.record.last_error =
    "operator POST workspaces: HTTP 409: workspace demo-agent conflicts: already exists";
  mocks.record.workspace = "";
  mocks.record.service = "";
  mocks.record.expects_service = true;
  mocks.record.conflict_kind = "";
  mocks.record.conflict_name = "";
  mocks.workspaceStatus = null;
  mocks.observeWorkspace.mockClear();
});

describe("AgentProvisioning", () => {
  test("shows the saved provisioning error even without recorded runtime names", () => {
    const intro = enAgentsMessages["provisioning.intro"] ?? "";

    render(<AgentProvisioning agent={mocks.record} pane="service" />);

    expect(screen.queryByRole("heading", { name: "Service" })).toBeNull();
    expect(screen.getByText(String(mocks.record.last_error))).toBeTruthy();
    expect(screen.getByText(intro)).toBeTruthy();
  });

  test("shows a conflicting workspace read-only, without the operator's destroy controls", () => {
    mocks.record.conflict_kind = "WORKSPACE";
    mocks.record.conflict_name = "ws-taken";
    mocks.workspaceStatus = {
      sources: [{ slot: "main", source: "notes", state: "ready", dirty: true, ahead: 3, behind: 0, path: "/w" }],
    };

    render(<AgentProvisioning agent={mocks.record} pane="workspace" />);

    expect(screen.getByText(/already has a workspace named “ws-taken”/)).toBeTruthy();
    expect(screen.getByText(enAgentsMessages["provisioning.conflictSources"] ?? "")).toBeTruthy();
    expect(screen.getByText("+3 / -0")).toBeTruthy();
    expect(mocks.observeWorkspace).toHaveBeenCalledWith("ws-taken");
    expect(screen.queryByTestId("workspace-row")).toBeNull();
    expect(screen.queryByText(enAgentsMessages["provisioning.intro"] ?? "")).toBeNull();
  });

  test("shows a conflicting service's logs on the service tab", () => {
    mocks.record.lifecycle = "READY";
    mocks.record.workspace = "ws-own";
    mocks.record.conflict_kind = "SERVICE";
    mocks.record.conflict_name = "agent-ws-own";

    render(<AgentProvisioning agent={mocks.record} pane="service" />);

    expect(screen.getByText(/already has a service named “agent-ws-own”/)).toBeTruthy();
    const logs = screen.getByTestId("service-logs");
    expect(logs.getAttribute("data-name")).toBe("agent-ws-own");
    expect(screen.queryByTestId("service-row")).toBeNull();
  });

  test("renders the service row and logs without observing the workspace", () => {
    mocks.record.lifecycle = "READY";
    mocks.record.runtime_status = "RUNNING";
    mocks.record.last_error = "";
    mocks.record.workspace = "agent-demo-workspace";
    mocks.record.service = "agent-demo-agent";
    const logsTitle = enAgentsMessages["provisioning.serviceLogs"] ?? "Service logs";

    render(<AgentProvisioning agent={mocks.record} pane="service" />);

    expect(screen.getByTestId("service-row").textContent).toBe("agent-demo-agent");
    expect(screen.queryByText("Service actions")).toBeNull();
    expect(screen.getByText(logsTitle)).toBeTruthy();
    expect(mocks.observeWorkspace).not.toHaveBeenCalled();
  });

  test("waits for an expected service that has not been recorded", () => {
    mocks.record.lifecycle = "READY";
    mocks.record.runtime_status = "RUNNING";
    mocks.record.last_error = "";
    mocks.record.workspace = "agent-demo-workspace";

    render(<AgentProvisioning agent={mocks.record} pane="service" />);

    expect(screen.getByText(enAgentsMessages["provisioning.activityWaitingService"] ?? "")).toBeTruthy();
    expect(screen.queryByTestId("service-row")).toBeNull();
  });

  test("renders the workspace row and source git status", () => {
    mocks.record.lifecycle = "READY";
    mocks.record.runtime_status = "RUNNING";
    mocks.record.last_error = "";
    mocks.record.workspace = "agent-demo-workspace";
    mocks.workspaceStatus = {
      sources: [
        {
          slot: "main",
          source: "notes",
          state: "ready",
          branch: "workspace/demo",
          dirty: false,
          ahead: 2,
          behind: 1,
          path: "/workspace",
        },
      ],
    };

    render(<AgentProvisioning agent={mocks.record} pane="workspace" />);

    expect(screen.getByTestId("workspace-row").textContent).toBe("agent-demo-workspace");
    expect(screen.getByText(enAgentsMessages["provisioning.workspaceSources"] ?? "Sources")).toBeTruthy();
    expect(screen.getByText("notes")).toBeTruthy();
    expect(screen.getByText("+2 / -1")).toBeTruthy();
    expect(mocks.observeWorkspace).toHaveBeenCalledWith("agent-demo-workspace");
  });
});
