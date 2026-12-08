import { graphql, type DocumentType } from "@angee/gql/console";

export const NotionPageProperty = graphql(`
  fragment NotionPageProperty on NotionProperty {
    id
    name
    kind
    status
    values { text url }
  }
`);

export const NotionPage = graphql(`
  query NotionPage($id: String!) {
    pages_by_pk(id: $id) {
      notion {
        kind
        source_url
        connection_id
        data_source_id
        properties_truncated
        stale
        properties { ...NotionPageProperty }
      }
    }
  }
`);

export const NotionDatabaseRows = graphql(`
  query NotionDatabaseRows($limit: Int, $offset: Int, $where: pages_bool_exp, $order: [pages_order_by!]) {
    pages(where: $where, order_by: $order, limit: $limit, offset: $offset) {
      id
      title
      notion {
        kind
        connection_id
        data_source_id
        stale
        properties { ...NotionPageProperty }
      }
    }
    pages_aggregate(where: $where) { aggregate { count } }
  }
`);

export type NotionProperty = DocumentType<typeof NotionPageProperty>;
