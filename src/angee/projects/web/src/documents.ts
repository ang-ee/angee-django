import { graphql, type DocumentType } from "@angee/gql/console";

/** A phase selection carries the revision shown when the choice was made. */
export const SetProjectCurrentMilestoneDocument = graphql(`
  mutation ProjectsSetCurrentMilestone($id: ID!, $milestone: ID!, $expected_revision: Int) {
    set_project_current_milestone(id: $id, milestone: $milestone, expected_revision: $expected_revision) {
      ok message validation_errors id
    }
  }
`);

/** Audience changes use the task's dedicated permission and revision guard. */
export const SetTaskVisibilityDocument = graphql(`
  mutation ProjectsSetTaskVisibility($id: ID!, $visibility: TaskVisibility!, $expected_revision: Int) {
    set_task_visibility(id: $id, visibility: $visibility, expected_revision: $expected_revision) {
      ok message validation_errors id
    }
  }
`);

// Activities belong to their record. Completion posts on that record's chatter.
export const RECORD_ACTIVITY_MODELS = ["projects.Activity", "projects.ActivityType", "messaging.Message"] as const;

export const RecordActivityFields = graphql(`
  fragment RecordActivityFields on ActivityNode {
    id
    title
    note
    state
    due_date
    activity_type
    assignee { id username display_name }
    permissions
  }
`);

export const RecordActivitiesDocument = graphql(`
  query ProjectsRecordActivities($modelLabel: String!, $recordId: ID!) {
    record_activities(model_label: $modelLabel, record_id: $recordId) { ...RecordActivityFields }
    activity_types { id key name glyph }
  }
`);

export const ScheduleRecordActivityDocument = graphql(`
  mutation ProjectsScheduleRecordActivity(
    $modelLabel: String!, $recordId: ID!, $title: String!, $note: String = "", $dueDate: Date,
    $activityType: String
  ) {
    schedule_activity(input: {
      model_label: $modelLabel, record_id: $recordId, title: $title, note: $note, due_date: $dueDate,
      activity_type: $activityType
    }) { ok message validation_errors id }
  }
`);

export const LogRecordActivityDocument = graphql(`
  mutation ProjectsLogRecordActivity(
    $modelLabel: String!, $recordId: ID!, $activityType: String!, $occurredOn: Date!, $note: String!
  ) {
    log_activity(input: {
      model_label: $modelLabel, record_id: $recordId, activity_type: $activityType, occurred_on: $occurredOn,
      note: $note
    }) { ok message validation_errors id }
  }
`);

export type RecordActivitiesPayload = DocumentType<typeof RecordActivitiesDocument>;
export type RecordActivityRow = RecordActivitiesPayload["record_activities"][number];
