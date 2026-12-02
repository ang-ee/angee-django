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
import { AgentsPage, TemplatesPage } from "./AgentsPage";

// Keep the real declarations and parsers; only the page mount and transports are replaced.
const mocks = vi.hoisted(() => ({ props: null as ResourceListProps | null, record: null as Row | null }));

vi.mock("@angee/ui", async () => {
  const actual = await vi.importActual<typeof import("@angee/ui")>("@angee/ui");
  return {
    ...actual,
    ResourceList: (props: ResourceListProps) => {
      mocks.props = props;
      return mocks.record ? <actual.RecordActionBar record={mocks.record} actions={formActions(props)} /> : null;
    },
    useRecordActionMutation: () => [vi.fn(async () => undefined), { fetching: false, error: null }],
  };
});

vi.mock("@angee/iam", () => ({
  usePrincipalAccessRecordTab: () => ({ id: "access", label: "Access", render: () => null }),
}));
vi.mock("./AgentChat", () => ({ AgentChat: () => null }));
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
    const embedded = { can_chat: true, runs_in_process: true, expects_service: false, permissions: ["call"] };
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
    expect(defaultTab({ ...embedded, permissions: [] })).toBeUndefined();
    expect(defaultTab({ ...embedded, can_chat: false })).toBeUndefined();
  });

  test("shows configured status for a private model and preserves the ordinary field for other states", () => {
    render(<Provider><ToastProvider><AgentsPage /></ToastProvider></Provider>);
    const fields = parsePageFields(formChildren());
    const model = fields.find((field) => field.name === "model");
    const configured = fields.find((field) => field.name === "model_configured");
    expect(configured).toMatchObject({ readOnly: true, options: [{ value: "true", label: "Configured (details restricted)" }] });
    const privateModel = { model: null, model_configured: true };
    const readableModel = { model: { id: "mdl_example" }, model_configured: true };
    const unsetModel = { model: null, model_configured: false };
    expect([privateModel, readableModel, unsetModel].map((row) => model?.showWhen?.(row))).toEqual([false, true, true]);
    expect([privateModel, readableModel, unsetModel].map((row) => configured?.showWhen?.(row))).toEqual([true, false, false]);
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
