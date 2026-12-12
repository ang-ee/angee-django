import * as React from "react";
import type { ActionFieldName } from "@angee/gql/console/actions";
import { failedWriteOutcome, useAuthoredQuery, type ActionOutcome } from "@angee/refine";
import {
  DropdownMenu, RecordActionBar, actionOutcomeSubmitResult, formSubmitOutcome, parseFormSpec, useActionOutcomeMutation, useActionResultRun, useIdempotencyKeys,
  useAppRuntime, useRecordChromeContext, type ActionDescriptor, type ActionFormContext,
} from "@angee/ui";
import { modelChain } from "@angee/ui/runtime";
import { jsonSchemaActionArgs } from "@angee/ui/views/json-schema";

import { RUN_MODELS, StartableRecordWorkflowsDocument } from "./documents.console";
import { WORKFLOW_MODEL } from "./catalogue/resources";
import { useWorkflowsT } from "./i18n";

const RECORD_START_MODELS = [...RUN_MODELS, "decisions.Decision", "decisions.DecisionRecord"];

type StartOperation = "start_workflow_run" | "start_workflow_run_without_subject";

/**
 * Start one workflow's published version under a draft's request key. A key an earlier attempt used with
 * other input reads as `conflict` (the caller's words), and the input form's fields come back without the
 * mutation's `input.` envelope. The record actions and the Studio's Run share this one start.
 */
export function useStartWorkflow(operation: StartOperation, invalidateModels: readonly string[], conflict: string) {
  const [start] = useActionOutcomeMutation<ActionFieldName>(operation, {
    idArgument: "workflow_id", dataProviderName: "console", invalidateModels: [...invalidateModels],
  });
  return React.useCallback(async (
    workflowId: string, payload: Record<string, unknown>, requestKey: string,
  ): Promise<ActionOutcome | null | undefined> => {
    let outcome;
    try {
      outcome = await start(workflowId, { ...payload, request_key: requestKey });
    } catch (cause) {
      if (failedWriteOutcome(cause) !== "conflict") throw cause;
      return { ok: false, code: "CREATION_KEY_CONFLICT", message: conflict };
    }
    // The dialog's schema fields live inside the mutation's JSON input envelope.
    if (outcome?.validationErrors) return { ...outcome, validationErrors: Object.fromEntries(
      Object.entries(outcome.validationErrors).map(([path, messages]) =>
        [path.startsWith("input.") ? path.slice(6) : path, messages]),
    ) };
    return outcome;
  }, [start, conflict]);
}

/** Every saved record offers the published workflows its actor may start. */
export function RunWorkflowRecordActions(): React.ReactElement | null {
  const chrome = useRecordChromeContext();
  const t = useWorkflowsT();
  const { widgets } = useAppRuntime();
  const models = React.useMemo(() => modelChain(chrome.canonicalResource, chrome.resource),
    [chrome.canonicalResource, chrome.resource]);
  const workflows = useAuthoredQuery(StartableRecordWorkflowsDocument, { models: [...models] }, {
    models: [WORKFLOW_MODEL, "workflows.WorkflowVersion"], enabled: Boolean(chrome.record),
  });
  const start = useStartWorkflow("start_workflow_run", RECORD_START_MODELS, t("action.startedEarlier"));
  const settle = useActionResultRun({ noResultTitle: t("action.startFailed") });
  const keys = useIdempotencyKeys();
  const actions = React.useMemo<readonly ActionDescriptor[]>(() =>
    (workflows.data?.workflow ?? []).flatMap((workflow) => {
      const published = workflow.published;
      // A null contract means the published graph cannot be started (its steps are gone).
      if (!published || published.input_schema == null) return [];
      const schema = parseFormSpec(published.input_schema);
      // Starting one workflow on one record is one draft: every attempt until a run starts carries its key.
      const scope = `workflows.start:${workflow.id}:${chrome.resource}:${chrome.recordId}`;
      const startWith = (values: Record<string, unknown>, requestKey: string) =>
        start(workflow.id, { subject: { model: chrome.resource, id: chrome.recordId }, input: values }, requestKey);
      return [{ id: workflow.id, label: workflow.name,
        ...(Object.keys(schema.properties ?? {}).length ? {
          args: () => jsonSchemaActionArgs(published.input_schema, widgets),
          // The dialog holds the draft's key (`idempotencyScope`); without one there is nothing to send.
          submit: (values: Record<string, unknown>, context: ActionFormContext) => context.idempotencyKey
            ? startWith(values, context.idempotencyKey) : { ok: false, message: t("action.startFailed") },
          idempotencyScope: () => scope,
        } : { run: async () => {
          await settle(() => keys.send(scope, (key) => startWith({}, key), (outcome) => formSubmitOutcome(actionOutcomeSubmitResult(outcome))));
        } }),
      }];
    }), [workflows.data, chrome.resource, chrome.recordId, keys, start, settle, t, widgets]);
  if (!chrome.record || !actions.length) return null;
  return <DropdownMenu.SubmenuRoot>
    <DropdownMenu.SubmenuTrigger disabled={chrome.actionsBlocked}>{t("action.runWorkflow")}</DropdownMenu.SubmenuTrigger>
    <DropdownMenu.Portal keepMounted>
      <DropdownMenu.Positioner side="right" align="start" sideOffset={6}>
        <DropdownMenu.Content>
          <RecordActionBar record={chrome.record} actions={actions} />
        </DropdownMenu.Content>
      </DropdownMenu.Positioner>
    </DropdownMenu.Portal>
  </DropdownMenu.SubmenuRoot>;
}
