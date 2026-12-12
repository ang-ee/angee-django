import type { ReactElement } from "react";
import { Column, List, ResourceList } from "@angee/ui";

import { HTTP_API_CONNECTION_MODEL, httpApiConnectionForm } from "./http-api-connection-form";

/** Use the native resource collection and record form for HTTP API connections. */
export function HttpApiConnectionsPage(): ReactElement {
  return (
    <ResourceList resource={HTTP_API_CONNECTION_MODEL} form={httpApiConnectionForm} placement="inline" routed>
      <List resource={HTTP_API_CONNECTION_MODEL}>
        <Column field="display_name" />
        <Column field="base_url" />
        <Column field="lifecycle" widget="statusBadge" />
      </List>
    </ResourceList>
  );
}
