import { graphql } from "@angee/gql/console";

export const RUN_MODEL = "workflows.WorkflowRun";
export const STEP_RUN_MODEL = "workflows.StepRun";
export const STEP_EVIDENCE_MODELS = ["workflows.StepAttempt", "workflows.StepRecord"] as const;
export const RUN_MODELS = [RUN_MODEL, STEP_RUN_MODEL, "workflows.StepWatch", ...STEP_EVIDENCE_MODELS] as const;

export const StartableRecordWorkflowsDocument = graphql(`
  query StartableRecordWorkflows($models: [String!]!) {
    workflow(where: { subject_model: { _in: $models }, can_start: { _eq: true }, is_published: { _eq: true } }, order_by: [{ name: asc }]) {
      id name published { input_schema }
    }
  }
`);

export const StepDecisionDocument = graphql(`
  query StepDecision($id: String!) {
    steprun_by_pk(id: $id) { decision { ...DecisionCardFields } }
  }
`);

/** The selected run-graph step's result: what it took and gave, and whether it may run again. */
export const StepRunResultDocument = graphql(`
  query StepRunResult($id: String!) {
    steprun_by_pk(id: $id) { id input output can_retry requires_duplicate_acknowledgement }
  }
`);

export const MapItemResultsDocument = graphql(`
  query MapItemResults($ids: [String!]!) {
    steprun(where: { id: { _in: $ids } }) { id output created_at updated_at }
  }
`);

export const RecordTimelineDocument = graphql(`
  query RecordTimeline($records: [TimelineRecordInput!]!, $runLimit: Int = 20, $run: String) {
    record_timeline(records: $records, run_limit: $runLimit, run: $run) {
      open_decision_count
      records {
      record_model record_id
      decisions { ...DecisionCardFields }
      runs {
        id display_name status hold origin subject_model subject_id outcome_label outcome_reads_as summary failure_reason created_at finished_at stopped_at output can_cancel
        run_as { display_name }
        version { workflow { display_name } }
        parent_step { id run { id } }
        trigger_event { record_model record_id changed_at trigger { display_name } }
        graph {
          edges { source outcome target taken }
          nodes {
            key label step_label rank body_key plan outcomes { outcome label }
            item_counts { status count } item_attempts step_run_id
          }
        }
        graph_step_runs {
          id label status hold outcome outcome_label failure_reason wait_reason notes { tone message attempt }
          attempt page_index map_total map_settled created_at updated_at
          can_retry requires_duplicate_acknowledgement
          awaited_run { id display_name status }
          child_runs { id display_name status }
          records { id label operation record_model record_id }
          decision { ...DecisionCardFields }
          map_steps {
            id label node_label map_index status hold outcome_label failure_reason wait_reason notes { tone message attempt }
            can_retry requires_duplicate_acknowledgement updated_at
            awaited_run { id display_name status }
            child_runs { id display_name status }
            records { id label operation record_model record_id }
            decision { ...DecisionCardFields }
          }
        }
      }
      }
    }
  }
`);

export const RecordTimelineAttentionDocument = graphql(`
  query RecordTimelineAttention($records: [TimelineRecordInput!]!) {
    record_timeline(records: $records, include_runs: false) {
      open_decision_count has_runs
      records { record_model record_id decisions { id is_open proposal } }
    }
  }
`);

export const RecordRunStatusDocument = graphql(`
  query RecordRunStatus($records: [TimelineRecordInput!]!) {
    record_timeline(records: $records, run_limit: 1) {
      records {
        record_model record_id
        runs { id status outcome_reads_as }
      }
    }
  }
`);

export const WorkflowRunGraphDocument = graphql(`
  query WorkflowRunGraph($id: String!) {
    workflowrun_by_pk(id: $id) {
      id
      graph_step_runs {
        id status waiting_kind wait_reason outcome outcome_label failure_reason
        attempt page_index map_total map_settled created_at updated_at deadline_at wake_at
      }
      graph {
        nodes {
          key label step_label rank body_key outcomes { outcome label }
          body { step step_label config config_schema }
          item_counts { status count } item_attempts step_run_id
        }
        edges { source outcome target taken item_count }
      }
    }
  }
`);

export const TriggerGrantsDocument = graphql(`
  query TriggerGrants($id: String!) {
    trigger_by_pk(id: $id) {
      id can_edit enabled disabled_reason
      grants { resource_type resource_id relation target_label target_kind }
    }
  }
`);

export const RevokeWorkflowTriggerGrantDocument = graphql(`
  mutation RevokeWorkflowTriggerGrant($id: ID!, $resourceType: String!, $resourceId: String!, $relation: String!) {
    revoke_workflow_trigger_grant(
      id: $id, resource_type: $resourceType, resource_id: $resourceId, relation: $relation
    ) { ok message id }
  }
`);

export const WorkflowStudioDocument = graphql(`
  query WorkflowStudio($id: String!, $target: ID!) {
    workflow_by_pk(id: $id) {
      id permissions subject_model draft draft_revision layout published { number document input_schema }
    }
    workflow_step_choices(id: $target) {
      key label icon category summary defaults config_schema internal outcomes input_schema output_schema schema_depends_on_config
    }
  }
`);

export const WorkflowStepOutcomesDocument = graphql(`
  query WorkflowStepOutcomes($id: ID!, $configurations: [WorkflowStepConfiguration!]!) {
    workflow_step_outcomes(id: $id, configurations: $configurations) { node outcomes input_schema output_schema issues { node path code message } }
  }
`);

export const SaveWorkflowDraftDocument = graphql(`
  mutation SaveWorkflowDraft($id: ID!, $draft: JSON!, $layout: JSON!, $revision: Int!, $nodeKeys: JSON!) {
    save_workflow_draft(id: $id, draft: $draft, layout: $layout, expected_revision: $revision, node_keys: $nodeKeys) {
      ok revision diagnostics { node path code message }
    }
  }
`);

export const PublishWorkflowDocument = graphql(`
  mutation PublishWorkflow($id: ID!, $revision: Int!) {
    publish_workflow(id: $id, expected_revision: $revision) { number dependents document }
  }
`);

/** The records a run worked on, its subject and trigger, and the steps that asked a decision. */
export const RunRelatedDocument = graphql(`
  query RunRelated($run: String!) {
    workflowrun_by_pk(id: $run) {
      id subject_model subject_id
      trigger_event { record_model record_id }
    }
    steprecord(where: { run: { _eq: $run } }, order_by: [{ created_at: asc }]) {
      id label operation record_model record_id
      step_run { id node_label }
    }
    steprun(where: { run: { _eq: $run }, decision: { _is_null: false } }, order_by: [{ rank: asc }, { map_index: asc }]) {
      id label status
      decision { id kind_label is_open verdict_label created_at answered_at answered_by { display_name } }
    }
  }
`);

/** The steps that asked one decision, waiting or settled, with their runs. */
export const DecisionStepsDocument = graphql(`
  query DecisionSteps($decision: String!) {
    steprun(where: { decision: { _eq: $decision } }, order_by: [{ rank: asc }, { map_index: asc }]) {
      id label status
      run { id display_name version { workflow { display_name } } }
    }
  }
`);

/** The newest runs that worked on one record, through the run owner's read and its record run limit. */
export const RecordRelatedRunsDocument = graphql(`
  query RecordRelatedRuns($records: [TimelineRecordInput!]!) {
    record_timeline(records: $records) {
      records {
        record_model record_id
        runs { id display_name workflow_name status outcome_reads_as summary created_at finished_at }
      }
    }
  }
`);
