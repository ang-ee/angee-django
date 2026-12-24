// Non-CRUD console operations the agents pages invoke. Model CRUD is derived from
// the SDL by the ResourceList; only bespoke *custom* operations are authored here as
// typed `graphql()` documents (no hand-written result types). Single-id
// `{ ok, message }` action mutations use `useActionMutation(field)` from
// `@angee/refine` at the call site — no document is authored here.

import { graphql, type DocumentType } from "@angee/gql/console";
import { jsonObjectFromUnknown, type JsonObject } from "@angee/ui";
import * as v from "valibot";

// The server owns the endpoint and protocol version: routed v1 uses a fresh token;
// same-origin v2 uses session cookies. MCP servers and the model config are session inputs.
export const AgentChatEndpointMutation = graphql(`
  mutation AgentChatEndpoint($id: ID!) {
    agent_chat_endpoint(id: $id) {
      url
      token
      expires_at
      mcp_servers
      model_handle
      protocol_version
      can_start
      session_bootstrap { session_id }
    }
  }
`);

// One MCP server entry inside the endpoint's `mcp_servers` map. The map crosses the
// GraphQL `JSON` scalar, so its shape is opaque on the wire and must be parsed (not
// asserted) at the network boundary — `AgentChatEndpointSchema` does that with valibot.
const McpServerConfigSchema = v.object({
  type: v.string(),
  url: v.string(),
  headers: v.optional(v.record(v.string(), v.string())),
});

export type McpServerConfig = v.InferOutput<typeof McpServerConfigSchema>;

// The endpoint payload, with the opaque `mcp_servers` JSON map narrowed per entry. The
// `agent_chat_endpoint` mutation field is non-null server-side, so the wrapping data is
// required; only `mcp_servers` rides the JSON scalar and so is validated here.
export const AgentChatEndpointSchema = v.object({
  url: v.string(),
  token: v.string(),
  expires_at: v.string(),
  mcp_servers: v.record(v.string(), McpServerConfigSchema),
  model_handle: v.string(),
  protocol_version: v.union([v.literal(1), v.literal(2)]),
  can_start: v.boolean(),
  session_bootstrap: v.nullable(v.object({ session_id: v.nullable(v.string()) })),
});

export type AgentChatEndpoint = v.InferOutput<typeof AgentChatEndpointSchema>;

// The server defaults the instance name to the template's name. The schema's
// optional name alongside two required arguments makes this an authored action.
export const CreateAgentFromTemplate = graphql(`
  mutation CreateAgentFromTemplate($id: ID!, $idempotency_key: String!) {
    create_agent_from_template(id: $id, idempotency_key: $idempotency_key) {
      ok
      message
      id
      code
      validation_errors
    }
  }
`);

/** Type-level permissions for raw catalogue creation through the standard resource form. */
export const AgentCataloguePermissions = graphql(`
  query AgentCataloguePermissions($refs: [String!]!) {
    current_user { permitted(refs: $refs) }
  }
`);

// V1 renders view context fresh per prompt as a separate content block; v2 sends
// the view envelope on session/new and on prompts with Current view attached.
// The server renders v2 context; prompt content blocks never contain its rendering.
// Explicit context inspection also uses this authored operation.
export const RenderAgentPrompt = graphql(`
  mutation RenderAgentPrompt($id: ID!, $view: JSON!) {
    render_agent_prompt(id: $id, view: $view)
  }
`);

export const ConnectInferenceProvider = graphql(`
  mutation ConnectInferenceProvider(
    $id: ID!
    $redirectUri: String!
    $next: String!
  ) {
    connect_inference_provider(
      id: $id
      redirect_uri: $redirectUri
      next: $next
    ) {
      ...ConnectOAuthResultFields
    }
  }
`);

// The view envelope for v1 context rendering and v2 session/prompt metadata.
export interface AgentChatView extends Record<string, unknown> {
  kind: "record" | "list" | "dashboard";
  type: string;
  sqid?: string;
  sqids?: string[];
  params?: Record<string, unknown>;
}

/** Normalize the view envelope at its JSON boundary, including ACP session metadata. */
export function agentChatViewInput(view: AgentChatView): JsonObject {
  const params = jsonObjectFromUnknown(view.params);
  return {
    kind: view.kind,
    type: view.type,
    ...(typeof view.sqid === "string" ? { sqid: view.sqid } : {}),
    ...(Array.isArray(view.sqids) && view.sqids.every((value) => typeof value === "string")
      ? { sqids: view.sqids }
      : {}),
    ...(params === undefined ? {} : { params }),
  };
}

/** Changes to these records can alter whether a caller can open a chat. */
export const CHAT_AVAILABILITY_MODELS = ["agents.Agent", "agents.InferenceModel", "agents.InferenceProvider"] as const;
export const AGENT_SESSION_MODEL = "agents.AgentSession";
export const SESSION_RECORDER_MODEL = "agents.SessionRecorder";

/** Fresh authorization evidence for the active, exact native session. */
export const AgentSessionAccessDocument = graphql(`
  query AgentSessionAccess($sessionId: ID!, $view: AgentViewAccessInput, $includeGrants: Boolean! = false, $grantOffset: Int! = 0) {
    agent_session_access(session_id: $sessionId, view: $view, include_grants: $includeGrants, grant_offset: $grantOffset) {
      subject
      subject_type
      subject_relation
      current_view
      grants @include(if: $includeGrants) {
        id resource target_model target_id relation source_label direct caveat_name
      }
      next_grant_offset @include(if: $includeGrants)
    }
  }
`);

export type AgentSessionAccess = NonNullable<DocumentType<typeof AgentSessionAccessDocument>["agent_session_access"]>;

/** Resolve the identity needed to open a readable session in the Sessions view. */
export const AgentSessionRecordDocument = graphql(`
  query AgentSessionRecord($id: String!) {
    agent_sessions_by_pk(id: $id) { id agent_id }
  }
`);

/** One page of a recorded conversation, whose turns can each hold megabytes. */
export const RecordedTurnsDocument = graphql(`
  query RecordedTurns($sessionId: String!, $limit: Int!, $offset: Int!) {
    agent_turns(where: { session: { _eq: $sessionId } }, order_by: [{ index: asc }], limit: $limit, offset: $offset) {
      id
      kind
      prompt
      updates
    }
    agent_turns_aggregate(where: { session: { _eq: $sessionId } }) { aggregate { count } }
  }
`);

/** The files the reader's imports refused. */
export const RefusedSessionFilesDocument = graphql(`
  query RefusedSessionFiles {
    session_recorders { id refused_files { name message } }
  }
`);

export const EnsureSessionUploadTarget = graphql(`
  mutation EnsureSessionUploadTarget($backend_class: String!) {
    ensure_session_upload_target(backend_class: $backend_class) { recorder_id drive_id }
  }
`);

export const HomeAgent = graphql(`
  query HomeAgent {
    home_agent {
      agent_id
      agent_name
      can_chat
      can_configure
      can_configure_tools
    }
  }
`);

/** The actor's preferred agent for the drawer. */
export const ResolveSessionForView = graphql(`
  query ResolveSessionForView($view: JSON!) {
    resolve_session_for_view(view: $view) {
      agent_id
    }
  }
`);

/** Agents the current actor can call or reach through a shared session. */
export const AgentRoster = graphql(`
  query AgentRoster {
    chat_agents {
      agent_id
      agent_name
      owner_name
      status
      model_handle
    }
  }
`);

export type AgentRosterItem = DocumentType<typeof AgentRoster>["chat_agents"][number];
