// Authored reads for the bounded graph and overview rollups.
// Tie/Cadence CRUD uses the generated resources.

import { graphql } from "@angee/gql/console";

export const NexusPartyGraph = graphql(`
  query NexusPartyGraph(
    $rootId: ID
    $circleId: ID
    $lenses: [String!]
    $depth: Int!
    $limit: Int!
  ) {
    party_graph(
      root_id: $rootId
      circle_id: $circleId
      lenses: $lenses
      depth: $depth
      limit: $limit
    ) {
      truncated
      nodes
      edges
    }
  }
`);

export const NexusGraphDefaultRoot = graphql(`
  query NexusGraphDefaultRoot {
    parties(order_by: [{ display_name: asc }], limit: 1) {
      id
    }
    circles(order_by: [{ position: asc }, { name: asc }], limit: 1) {
      id
    }
  }
`);

export const NexusNetworkPane = graphql(`
  query NexusNetworkPane($rootId: ID!) {
    party_graph(root_id: $rootId, lenses: ["ego"], depth: 1, limit: 20) {
      nodes
      edges
      truncated
    }
  }
`);

export const NexusOverview = graphql(`
  query NexusOverview($peekLimit: Int!) {
    nexus_overview(peek_limit: $peekLimit) {
      fading_count
      due_count
      fading_ties {
        id
        gravity
        last_interaction_at
        party_a {
          id
          display_name
        }
        party_b {
          id
          display_name
        }
      }
      due_cadences {
        id
        cadence_days
        touch_due_at
        party {
          id
          display_name
        }
      }
    }
  }
`);
