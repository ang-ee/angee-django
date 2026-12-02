// @vitest-environment happy-dom

import * as React from "react";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, test, vi } from "vitest";
import type { Row } from "@angee/metadata";
import { testDataResource } from "@angee/metadata/testing";
import type { DataProvider } from "@angee/refine";
import { Form, ToastProvider, parsePageActions, parsePageFields, type FormProps, type ResourceListProps } from "@angee/ui";
import { createUiTestProviders } from "@angee/ui/testing";

import { AgentCataloguePermissions } from "../documents";
import { AGENT_LIFECYCLE_FIELDS, AGENT_MODEL } from "./agent-actions";
import type { AgentChatProps } from "./AgentChat";
import { AgentsPage, TemplatesPage } from "./AgentsPage";

// Keep the real declarations and form selection while substituting the collection and transports.
const mocks = vi.hoisted(() => ({
  props: null as ResourceListProps | null,
  record: null as Row | null,
  formRecord: null as Row | null,
  requestedTab: undefined as string | undefined,
}));

vi.mock("@angee/ui", async () => {
  const actual = await vi.importActual<typeof import("@angee/ui")>("@angee/ui");
  return {
    ...actual,
    ResourceList: (props: ResourceListProps) => {
      mocks.props = props;
      if (mocks.formRecord) return <actual.AppRuntimeProvider runtime={{ widgets: actual.defaultWidgets }}>
        <actual.FormView resource={props.resource} id="agt_test" returning={props.returning}
          acknowledgedSource={{ record: mocks.formRecord, values: mocks.formRecord }}
          recordTabs={props.recordTabs} defaultRecordTab={props.defaultRecordTab} recordTab={mocks.requestedTab}>
          {formChildren(props)}
        </actual.FormView>
      </actual.AppRuntimeProvider>;
      return mocks.record ? <actual.RecordActionBar record={mocks.record} actions={formActions(props)} /> : null;
    },
    useRecordActionMutation: () => [vi.fn(async () => undefined), { fetching: false, error: null }],
  };
});

vi.mock("@angee/iam", () => ({
  usePrincipalAccessRecordTab: () => ({ id: "access", label: "Access", render: () => <p>Access details</p> }),
}));
vi.mock("./AgentChat", () => ({ AgentChat: ({ agentName }: AgentChatProps) => <p>{agentName} conversation</p> }));
vi.mock("./AgentProvisioning", () => ({ AgentProvisioning: () => null }));

const { Provider, clearClients } = createUiTestProviders({
  resources: [testDataResource(AGENT_MODEL)], router: true,
  dataProvider: { custom: async () => ({ data: { current_user: { permitted: [] } } }) },
});

afterEach(() => {
  cleanup();
  clearClients();
  mocks.props = null;
  mocks.record = null;
  mocks.formRecord = null;
  mocks.requestedTab = undefined;
});

function formChildren(props = mocks.props) {
  const form = React.Children.toArray(props?.children).find(
    (child) => React.isValidElement(child) && child.type === Form,
  );
  if (!React.isValidElement<FormProps>(form)) throw new Error("Expected a Form declaration");
  return form.props.children;
}

function formActions(props = mocks.props) {
  return parsePageActions(formChildren(props));
}

function renderToolsRecord({ canConfigureTools = true, nativeReadToolsOnly = false } = {}) {
  const readable = { readable: true, aggregatable: false, requiredOnCreate: false };
  const writable = { ...readable, creatable: true, updatable: true };
  const projected = { ...readable, creatable: false, updatable: false };
  const resources = [
    testDataResource(AGENT_MODEL, { fields: [
      { ...writable, name: "mcp_tools", kind: "list", relationModelLabel: "agents.MCPTool" },
      { ...writable, name: "mcp_servers", kind: "list", relationModelLabel: "agents.MCPServer" },
      { ...writable, name: "resource_reader", kind: "scalar", scalar: "Boolean" },
      { ...projected, name: "permissions", kind: "list", scalar: "String" },
      { ...projected, name: "native_read_tools_only", kind: "scalar", scalar: "Boolean" },
      { ...projected, name: "runs_in_process", kind: "scalar", scalar: "Boolean" },
    ] }),
    testDataResource("agents.MCPTool", { modelName: "mcp_tool" }),
    testDataResource("agents.MCPServer"),
  ];
  mocks.formRecord = {
    id: "agt_test", name: "Test agent", can_chat: true, runs_in_process: true, expects_service: false,
    permissions: canConfigureTools ? ["connect", "write", "configure_tools"] : ["connect", "write"],
    native_read_tools_only: nativeReadToolsOnly, mcp_tools: [], mcp_servers: [], resource_reader: false,
  };
  mocks.requestedTab = "tools";
  const getList = vi.fn(async (_params: Parameters<DataProvider["getList"]>[0]) => ({ data: [], total: 0 }));
  render(<Provider resources={resources} dataProvider={{ getList }}><ToastProvider><AgentsPage /></ToastProvider></Provider>);
  return getList;
}

describe("agent record page", () => {
  test("declares every lifecycle verb and selects the facts they read", () => {
    render(<Provider><ToastProvider><AgentsPage /></ToastProvider></Provider>);

    expect(formActions().map(({ id }) => id)).toEqual(["provision", "adopt", "replace", "reprovision", "deprovision"]);
    expect(mocks.props?.returning).toEqual(expect.arrayContaining([...AGENT_LIFECYCLE_FIELDS]));
  });

  test("templates offer personal agent creation in place of provisioning actions", () => {
    render(<Provider><ToastProvider><TemplatesPage /></ToastProvider></Provider>);

    expect(formActions().map(({ id }) => id)).toEqual(["create-from-template"]);
    expect(mocks.props?.returning).toContain("permissions");
  });

  test("a callable embedded agent opens in Chat without operator panels", () => {
    render(<Provider><ToastProvider><AgentsPage /></ToastProvider></Provider>);
    const embedded = { can_chat: true, runs_in_process: true, expects_service: false, permissions: ["call", "connect"] };
    const external = { runs_in_process: false, expects_service: true };
    const tabs = mocks.props?.recordTabs ?? [];
    for (const id of ["service", "workspace"]) {
      const tab = tabs.find((entry) => entry.id === id);
      expect(tab?.visibleWhen?.(embedded, null)).toBe(false);
      expect(tab?.visibleWhen?.(external, null)).toBe(true);
    }
    const defaultTab = mocks.props?.defaultRecordTab;
    if (typeof defaultTab !== "function") throw new Error("Expected the agent's default tab rule");
    expect(defaultTab(embedded)).toBe("chat");
    expect(defaultTab({ ...embedded, permissions: ["connect"] })).toBe("chat");
    expect(defaultTab({ ...embedded, permissions: [] })).toBeUndefined();
    expect(defaultTab({ ...embedded, can_chat: false })).toBeUndefined();
  });

  test.each([
    { permissions: [], requestedTab: undefined, selected: "Access details" },
    { permissions: [], requestedTab: "chat", selected: "Access details" },
    { permissions: ["connect"], requestedTab: undefined, selected: "Test agent conversation" },
  ])("selects an authorized native panel for $permissions with requested tab $requestedTab", async ({ permissions, requestedTab, selected }) => {
    mocks.formRecord = { id: "agt_test", name: "Test agent", can_chat: true, runs_in_process: true, expects_service: false, permissions };
    mocks.requestedTab = requestedTab;
    render(<Provider><ToastProvider><AgentsPage /></ToastProvider></Provider>);
    expect(await screen.findByText(selected)).toBeTruthy();
    if (permissions.length === 0) {
      expect(screen.queryByRole("tab", { name: "Chat" })).toBeNull();
      expect(screen.queryByText("Test agent conversation")).toBeNull();
    }
  });

  test("the routed Tools pane shows editable native controls for a compatible runtime", async () => {
    renderToolsRecord();

    await screen.findByRole("tab", { name: "Tools", selected: true });
    expect(screen.getByRole("combobox", { name: /mcp tools/i })).toBeTruthy();
    expect(screen.getByRole("combobox", { name: /mcp servers/i })).toBeTruthy();
    expect(screen.getByRole("switch", { name: /resource reader/i })).toBeTruthy();
    expect(screen.queryByText("Test agent conversation")).toBeNull();
  });

  test("an agent editor needs the tool configuration permission to edit Tools", async () => {
    renderToolsRecord({ canConfigureTools: false });

    await screen.findByText(/angee data access follows the agent’s permissions/i);
    expect(screen.queryByRole("combobox", { name: /mcp tools/i })).toBeNull();
    expect(screen.queryByRole("combobox", { name: /mcp servers/i })).toBeNull();
    expect(screen.queryByRole("switch", { name: /resource reader/i })).toBeNull();
  });

  test("a native read-only runtime loads eligible tool choices and omits unsupported settings", async () => {
    const getList = renderToolsRecord({ nativeReadToolsOnly: true });

    await screen.findByText(/this runtime accepts only selected native read tools/i);
    expect(screen.getByRole("combobox", { name: /mcp tools/i })).toBeTruthy();
    await waitFor(() => expect(getList).toHaveBeenCalledWith(expect.objectContaining({
      resource: "mcp_tools",
      filters: [{ field: "native_read_eligible", operator: "eq", value: true }],
    })));
    expect(screen.queryByText("Connect MCP servers to the agent.")).toBeNull();
    expect(screen.queryByText("Enable the generated resource readers.")).toBeNull();
  });

  test("explains a saved private model without making the picker depend on draft values", async () => {
    mocks.formRecord = { id: "agt_test", name: "Test agent", model: null, model_configured: true };
    render(<Provider><ToastProvider><AgentsPage /></ToastProvider></Provider>);
    expect(await screen.findByText("Model configured (details restricted)")).toBeTruthy();
    const model = parsePageFields(formChildren()).find((field) => field.name === "model");
    expect(model).toMatchObject({ name: "model" });
    expect(model?.showWhen).toBeUndefined();
  });

  test.each([true, false])("raw creation follows the server permission while the template factory stays available (permitted: %s)", async (allowed) => {
    const permission = `${AGENT_MODEL}#create`;
    const custom = vi.fn(async ({ meta }: Parameters<NonNullable<DataProvider["custom"]>>[0]) => {
      if (meta?.gqlQuery !== AgentCataloguePermissions) throw new Error("Unexpected catalogue query");
      return { data: { current_user: { permitted: allowed ? [permission] : [] } } };
    });
    mocks.record = { id: "agt_template", permissions: ["instantiate"] };
    render(<Provider dataProvider={{ custom }}><ToastProvider><TemplatesPage /></ToastProvider></Provider>);

    expect(mocks.props?.hideCreate).toBe(true);
    await waitFor(() => expect(custom).toHaveBeenCalledWith(expect.objectContaining({ meta: expect.objectContaining({
      gqlVariables: { refs: [permission] },
    }) })));
    await waitFor(() => expect(mocks.props?.hideCreate).toBe(!allowed));
    expect(screen.getByRole("button", { name: "Create my agent" })).toBeTruthy();
  });
});
