import type { ActionFieldName } from "@angee/gql/console/actions";
import { optionToken, useRecordActionMutation, type ActionDescriptor } from "@angee/ui";
import { RUN_MODELS } from "./documents.console";
import { useWorkflowsT } from "./i18n";

/** One confirmed cancellation for both execution surfaces; a record surface also refreshes its record, whose gates read the run.
 *  A running run is stopped to finish by hand; a failed run's open error hold is closed as handled. Both call `cancel_workflow_run`. */
export function useRunCancelActions(recordModels: readonly string[] = []): readonly ActionDescriptor[] {
  const t = useWorkflowsT();
  const [cancel] = useRecordActionMutation<ActionFieldName>("cancel_workflow_run", {
    dataProviderName: "console", invalidateModels: [...RUN_MODELS, "decisions.Decision", "decisions.DecisionRecord", ...recordModels],
  });
  const failed = (record: Record<string, unknown>) => optionToken(record.status) === "failed";
  return [{ id: "cancel", label: t("timeline.stop"), placement: "toolbar", danger: true,
    visibleWhen: (record) => record.can_cancel === true && !failed(record), run: cancel,
    confirm: { title: t("timeline.stop"), body: t("action.cancelDescription"), danger: true } },
  { id: "close", label: t("timeline.closeHandled"), placement: "toolbar",
    visibleWhen: (record) => record.can_cancel === true && failed(record), run: cancel,
    confirm: { title: t("timeline.closeHandled"), body: t("action.closeHandledDescription") } }];
}
