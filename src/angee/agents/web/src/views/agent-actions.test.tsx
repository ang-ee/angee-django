// @vitest-environment happy-dom

import * as React from "react";
import { cleanup, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, test, vi } from "vitest";
import type { Row } from "@angee/metadata";
import { testDataResource } from "@angee/metadata/testing";
import type { DataProvider } from "@angee/refine";
import { AppRuntimeProvider, ModalsHost, RecordActionBar, ToastProvider, createRouteHref, jsonObjectFromUnknown, parsePageActions } from "@angee/ui";
import { createUiTestProviders } from "@angee/ui/testing";

import { CreateAgentFromTemplate } from "../documents";
import { AGENT_MODEL, useAgentInstantiateAction, useAgentLifecycleActions } from "./agent-actions";

// Keep the real action bar, confirmation dialogs and parsers; only the verb transport
// is replaced, so each test sees exactly which verb ran with which options.
const mocks = vi.hoisted(() => ({
  runs: new Map<string, ReturnType<typeof vi.fn>>(),
  options: new Map<string, unknown>(),
}));

vi.mock("@angee/ui", async () => {
  const actual = await vi.importActual<typeof import("@angee/ui")>("@angee/ui");
  return {
    ...actual,
    useRecordActionMutation: (field: string, options: unknown) => {
      const run = mocks.runs.get(field) ?? vi.fn(async () => undefined);
      mocks.runs.set(field, run);
      mocks.options.set(field, options);
      return [run, { fetching: false, error: null }];
    },
  };
});

const { Provider } = createUiTestProviders({
  queryClientConfig: { defaultOptions: { mutations: { retry: false }, queries: { retry: false } } },
});

afterEach(() => {
  cleanup();
  mocks.runs.clear();
  mocks.options.clear();
});

const VERBS = ["provision_agent", "adopt_agent", "replace_agent", "reprovision_agent", "deprovision_agent"];

const draft: Row = { id: "agt_1", can_provision: true, can_deprovision: false, permissions: ["provision"] };
const conflicted = (kind: "WORKSPACE" | "SERVICE"): Row => ({
  id: "agt_1",
  can_provision: false,
  can_adopt: true,
  can_replace: true,
  can_reprovision: false,
  can_deprovision: true,
  conflict_kind: kind,
  conflict_name: kind === "WORKSPACE" ? "ws-taken" : "agent-ws-taken",
});

function AgentToolbar({ record }: { record: Row }): React.ReactElement {
  const actions = parsePageActions(useAgentLifecycleActions());
  return <RecordActionBar record={record} actions={actions} reload={vi.fn()} />;
}

function TemplateToolbar({ permissions }: { permissions: readonly string[] }) {
  const action = useAgentInstantiateAction();
  return <RecordActionBar record={{ id: "agt_template", permissions }} actions={parsePageActions([action])} />;
}

function renderToolbar(record: Row): void {
  render(
    <Provider>
      <ModalsHost>
        <ToastProvider>
          <AgentToolbar record={record} />
        </ToastProvider>
      </ModalsHost>
    </Provider>,
  );
}

test("template creation reuses a lost response's key, rotates on a confirmed conflict, and opens each principal's instance", async () => {
  const navigate = vi.fn();
  const keys: unknown[] = [];
  const route = { name: "agents.agent", path: "/agents/$id" };
  function mount(person: string, permissions: string[]) {
    const providers = createUiTestProviders({
      navigate, resources: [testDataResource(AGENT_MODEL)], router: true,
      dataProvider: {
        custom: async ({ meta, payload }: Parameters<NonNullable<DataProvider["custom"]>>[0]) => {
          if (meta?.gqlMutation !== CreateAgentFromTemplate) throw new Error("Unexpected operation");
          const variables = jsonObjectFromUnknown(payload);
          expect(variables).toMatchObject({ id: "agt_template" });
          keys.push(variables?.idempotency_key);
          if (keys.length === 1) throw new Error("Response lost");
          if (keys.length === 2) return { data: { create_agent_from_template: {
            ok: false, message: "Creation key already spent", code: "CREATION_KEY_CONFLICT",
          } } };
          return { data: { create_agent_from_template: { ok: true, message: "Agent created", id: `agt_${person}` } } };
        },
      },
    });
    const mounted = render(<providers.Provider><AppRuntimeProvider runtime={{
      routeHref: createRouteHref([route]),
      routesByResource: { [AGENT_MODEL]: { collection: "agents.agents", record: { name: route.name, param: "id" } } },
    }}><ToastProvider><TemplateToolbar permissions={permissions} /></ToastProvider></AppRuntimeProvider></providers.Provider>);
    return () => { mounted.unmount(); providers.clearClients(); };
  }
  const label = "Create my agent";
  const dismissOutsider = mount("outsider", []);
  expect(screen.queryByRole("button", { name: label })).toBeNull();
  dismissOutsider();

  const dismissAda = mount("ada", ["instantiate"]);
  const create = await screen.findByRole<HTMLButtonElement>("button", { name: label });
  const notifications = within(screen.getByRole("region", { name: "Notifications" }));
  fireEvent.click(create);
  expect(await notifications.findByText("Response lost")).toBeTruthy();
  await waitFor(() => expect(create.hasAttribute("aria-busy")).toBe(false));
  fireEvent.click(create);
  expect(await notifications.findByText("Creation key already spent")).toBeTruthy();
  await waitFor(() => expect(create.hasAttribute("aria-busy")).toBe(false));
  fireEvent.click(create);
  await waitFor(() => expect(navigate).toHaveBeenCalledWith("/agents/agt_ada"));
  dismissAda();

  const dismissGrace = mount("grace", ["instantiate"]);
  fireEvent.click(screen.getByRole("button", { name: label }));
  await waitFor(() => expect(navigate).toHaveBeenCalledWith("/agents/agt_grace"));
  expect(keys).toEqual([expect.any(String), keys[0], expect.any(String), expect.any(String)]);
  expect(keys[2]).not.toBe(keys[0]);
  expect(keys[3]).not.toBe(keys[2]);
  dismissGrace();
});

describe("agent lifecycle toolbar", () => {
  test("offers Provision until a conflict, then Adopt with Replace in the menu", async () => {
    renderToolbar(draft);
    expect(screen.getByRole("button", { name: "Provision" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Adopt existing" })).toBeNull();
    cleanup();

    renderToolbar(conflicted("WORKSPACE"));
    expect(screen.queryByRole("button", { name: "Provision" })).toBeNull();
    expect(screen.getByRole("button", { name: "Adopt existing" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Replace existing" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Actions" }));
    expect(await screen.findByRole("menuitem", { name: "Replace existing" })).toBeTruthy();
  });

  test("Adopt says the container is kept as it is, and runs only once confirmed", async () => {
    renderToolbar(conflicted("WORKSPACE"));

    fireEvent.click(screen.getByRole("button", { name: "Adopt existing" }));
    const dialog = await screen.findByRole("alertdialog", { name: "Adopt the existing workspace?" });
    expect(dialog.textContent).toContain("operator workspace “ws-taken”");
    expect(dialog.textContent).toContain("kept as it is, with the configuration and credentials it was created with");
    expect(dialog.textContent).toContain("Reprovision afterwards");
    expect(mocks.runs.get("adopt_agent")).not.toHaveBeenCalled();

    fireEvent.click(within(dialog).getByRole("button", { name: "Adopt existing" }));
    await waitFor(() => expect(mocks.runs.get("adopt_agent")).toHaveBeenCalledOnce());
  });

  test("words Replace and Deprovision for the conflicting instance's kind", async () => {
    renderToolbar(conflicted("SERVICE"));

    fireEvent.click(screen.getByRole("button", { name: "Actions" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Replace existing" }));
    const replace = await screen.findByRole("alertdialog", { name: "Replace the existing service?" });
    expect(replace.textContent).toContain("operator service “agent-ws-taken” and this agent's workspace");
    fireEvent.click(within(replace).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());

    fireEvent.click(screen.getByRole("button", { name: "Actions" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Deprovision" }));
    const deprovision = await screen.findByRole("alertdialog", { name: "Deprovision agent?" });
    expect(deprovision.textContent).toContain("operator service “agent-ws-taken” with it if the service mounts");
  });

  test("offers Reprovision on the toolbar when its owner admits it", () => {
    renderToolbar({ id: "agt_1", can_reprovision: true, can_deprovision: true });
    expect(screen.getByRole("button", { name: "Reprovision" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Deprovision" })).toBeNull();
  });

  test("every lifecycle verb refreshes the agent after a failure, which it records", () => {
    renderHook(() => useAgentLifecycleActions());

    expect([...mocks.options.keys()].sort()).toEqual([...VERBS].sort());
    for (const verb of VERBS) {
      expect(mocks.options.get(verb)).toMatchObject({ invalidateModels: [AGENT_MODEL], invalidateOnFailure: true });
    }
  });
});
