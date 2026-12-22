import * as React from "react";
import { IntegrationSyncColumns } from "@angee/integrate";
import { Column, List, ResourceList } from "@angee/ui";

import { SESSION_RECORDER_MODEL } from "../documents";
import { sessionRecorderForm } from "./SessionRecorderForm";

/** The drives other AI tools' sessions are imported from. */
export function SessionRecordersPage(): React.ReactElement {
  return (
    <ResourceList resource={SESSION_RECORDER_MODEL} form={sessionRecorderForm} placement="inline" routed>
      <List resource={SESSION_RECORDER_MODEL}>
        <Column field="display_name" />
        <Column field="backend_class" />
        <Column field="drive" />
        <Column field="owner" />
        <Column field="lifecycle" widget="statusBadge" />
        {IntegrationSyncColumns()}
      </List>
    </ResourceList>
  );
}
