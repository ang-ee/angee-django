import { graphql } from "@angee/gql/console";

export const NexusGraphEvidenceSearch = graphql(`
  query NexusGraphEvidenceSearch($query: String!) {
    graph_search(query: $query) {
      hits {
        id
        rank
        kind
        citation { model id title }
        text
        field
        heading_path
      }
      nodes {
        id
        kind
        label
        citation { model id title }
      }
      edges {
        id
        source
        target
        predicate
        citations { model id title }
      }
      truncated
      failures { arm }
    }
  }
`);
