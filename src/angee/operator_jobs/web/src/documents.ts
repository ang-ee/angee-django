import { graphql } from "@angee/gql/console";

export const JobsStatusQuery = graphql(`
  query JobsStatus($refresh: Boolean!) {
    jobsStatus(refresh: $refresh) {
      freshness collecting collector_age_seconds age_seconds fresh_for coverage findings unacked
      workers { role node classification pool concurrency queues active reserved scheduled }
      queues { name ready consumers kinds routed_by }
      inflight { key count age_seconds seconds_to_deadline }
      beat { name state age_seconds stale }
    }
  }
`);
