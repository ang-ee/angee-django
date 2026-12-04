// @vitest-environment happy-dom

import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { operationDocuments } from "@angee/gql/console/actions";
import { testDataResource } from "@angee/metadata/testing";
import { OperationDocumentsProvider } from "@angee/refine";
import type { RefineTestDataProvider } from "@angee/refine/testing";
import { ToastProvider } from "@angee/ui";
import { createUiTestProviders } from "@angee/ui/testing";
import { afterEach, expect, test } from "vitest";

import { AgentSessionAccessDocument, type AgentChatView } from "../documents";
import { AgentDataAccessDialog, useCurrentViewAccess } from "./AgentDataAccess";

const note = testDataResource("notes.Note", {
  resourceType: "notes/note", recordRepresentation: "title", grantable: [{
    relation: "reader", label: "Reader", permission: "share",
    subjects: [{ type: "auth/user", relation: null, resource: null }],
  }],
});
const { Provider, clearClients } = createUiTestProviders({ resources: [note], router: true,
  queryClientConfig: { defaultOptions: { queries: { retry: false } } } });
afterEach(() => { cleanup(); clearClients(); });

const record: AgentChatView = { kind: "record", type: "notes/note", sqid: "nte_1" };
const subject = "auth/user:usr_scout";

function OpenDataAccess({ view }: { view: AgentChatView }) {
  const current = useCurrentViewAccess("ase_1", view, false);
  return <AgentDataAccessDialog open onOpenChange={() => undefined} sessionId="ase_1"
    agentLabel="Scout" view={view} current={current} />;
}

test("native Share refreshes the current-view and inventory reads after a fixed-recipient grant and revocation", async () => {
  const grant = { id: "tuple-1", resource: "notes/note:nte_1", target_model: "notes.Note", target_id: "nte_1",
    relation: "reader", source_label: "Scout", direct: true, caveat_name: "" };
  const writes: Record<string, unknown>[] = [];
  let granted = false;
  const provider: RefineTestDataProvider = {
    getList: async () => ({ data: [{ id: "nte_1", title: "Meeting notes" }], total: 1 }),
    custom: async ({ meta }) => {
      const variables = meta?.gqlVariables;
      if (!variables) throw new Error("Expected GraphQL variables in the access request.");
      if (meta?.gqlQuery === AgentSessionAccessDocument) {
        const inventory = variables.includeGrants;
        return { data: { agent_session_access: {
          subject, subject_type: "auth/user", subject_relation: "",
          current_view: inventory ? null : granted ? "READABLE" : "DENIED",
          grants: inventory ? granted ? [grant] : [] : null, next_grant_offset: null,
        } } };
      }
      if (meta?.gqlMutation) {
        writes.push(variables);
        granted = meta.gqlMutation === operationDocuments.actions?.grant_record_access;
        const root = granted ? "grant_record_access" : "revoke_record_access";
        return { data: { [root]: { ok: true, message: "Access updated." } } };
      }
      if (meta?.gqlQuery) {
        return { data: {
          record_access_options: [{ relation: "reader", permission: "share" }],
          record_access: granted ? [{ target_id: "nte_1", relation: "reader", subject, subject_type: "auth/user", label: "Scout" }] : [],
        } };
      }
      throw new Error("Unexpected provider request.");
    },
  };

  render(<Provider dataProvider={provider}>
    <OperationDocumentsProvider documents={{ console: operationDocuments }}>
      <ToastProvider><OpenDataAccess view={record} /></ToastProvider>
    </OperationDocumentsProvider>
  </Provider>);
  const panel = within(await screen.findByRole("dialog", { name: "Data access" }));
  const status = await panel.findByText("The agent cannot read this record.");
  expect(status.closest("[role=status]")).toBeTruthy();
  await panel.findByText("No direct or group grants are visible to you.");
  fireEvent.click(await panel.findByRole("button", { name: "Share this record" }));
  const share = within(await screen.findByRole("dialog", { name: /Share Note/ }));
  await waitFor(() => expect(share.getByRole<HTMLButtonElement>("button", { name: "Add access" }).disabled).toBe(false));
  expect(share.getByText("Manage direct access for Scout.")).toBeTruthy();
  expect(share.queryByRole("combobox", { name: "Recipient type" })).toBeNull();
  fireEvent.click(share.getByRole("button", { name: "Add access" }));
  await waitFor(() => expect(writes).toEqual([{ target_type: "notes/note", target_ids: ["nte_1"], relation: "reader", subject }]));
  await panel.findByText("The agent can read this record.");
  await panel.findByText("Meeting notes");
  expect(panel.getByText("Note")).toBeTruthy();
  // The share dialog is still open, so the outer dialog is aria-hidden.
  await panel.findByRole("button", { name: "Manage access", hidden: true });

  fireEvent.click(await share.findByRole("button", { name: "Remove access" }));
  await panel.findByText("The agent cannot read this record.");
  await panel.findByText("No direct or group grants are visible to you.");
  expect(writes).toHaveLength(2);
  expect(writes[1]).toEqual(writes[0]);
});

test("paging grant evidence preserves the pending grant target and paging focus", async () => {
  const selected = { id: "nte_picked", title: "Chosen notes" };
  let resolveNext!: () => void;
  const nextPage = new Promise<void>((resolve) => { resolveNext = resolve; });
  const provider: RefineTestDataProvider = {
    getList: async () => ({ data: [selected], total: 1 }),
    getOne: async () => ({ data: selected }),
    custom: async ({ meta }) => {
      const variables = meta?.gqlVariables;
      if (meta?.gqlQuery !== AgentSessionAccessDocument || !variables) throw new Error("Expected session access query.");
      const next = variables.grantOffset === 50;
      if (next) await nextPage;
      return { data: { agent_session_access: {
        subject, subject_type: "auth/user", subject_relation: "", current_view: "DENIED",
        grants: [], next_grant_offset: next ? null : 50,
      } } };
    },
  };
  render(<Provider dataProvider={provider}>
    <ToastProvider><OpenDataAccess view={record} /></ToastProvider>
  </Provider>);
  const panel = within(await screen.findByRole("dialog", { name: "Data access" }));

  const choose = (option: HTMLElement) => {
    fireEvent.pointerDown(option, { pointerType: "mouse" });
    fireEvent.click(option);
  };
  fireEvent.click(await panel.findByRole("combobox", { name: "Record type" }));
  choose(await screen.findByRole("option", { name: "Note" }));
  fireEvent.click(await panel.findByRole("combobox", { name: "Record" }));
  expect(panel.getByRole("button", { name: "Grant access" }).getAttribute("aria-disabled")).toBe("true");
  choose(await screen.findByRole("option", { name: selected.title }));
  const manage = await panel.findByRole("button", { name: "Grant access" });
  await waitFor(() => expect(manage.getAttribute("aria-disabled")).not.toBe("true"));

  const next = await panel.findByRole("button", { name: "Next grants" });
  next.focus();
  fireEvent.click(next);
  await waitFor(() => expect(next.getAttribute("aria-disabled")).toBe("true"));
  expect(panel.getByRole("button", { name: "Next grants" })).toBe(next);
  expect(panel.getByRole("button", { name: "Grant access" })).toBe(manage);
  expect(document.activeElement).toBe(next);

  await act(async () => { resolveNext(); await nextPage; });
  await waitFor(() => expect(panel.getByRole("button", { name: "Previous grants" }).getAttribute("aria-disabled")).not.toBe("true"));
  expect(document.activeElement).toBe(next);
  expect(panel.getByRole("button", { name: "Grant access" })).toBe(manage);
  expect(panel.getByRole("combobox", { name: `Record: ${selected.title}` }).textContent).toContain(selected.title);
});
