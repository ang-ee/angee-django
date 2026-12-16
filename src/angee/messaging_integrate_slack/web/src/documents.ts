import { graphql } from "@angee/gql/console";

// Slack connection verifies the user token, and the optional app-level token for
// live Socket Mode events, before creating the channel and its static-token credential.
export const ConnectSlackChannel = graphql(`
  mutation ConnectSlackChannel($name: String!, $token: String!, $app_token: String!) {
    connect_slack_channel(name: $name, token: $token, app_token: $app_token) {
      id
      lifecycle
      runtime_status
    }
  }
`);
