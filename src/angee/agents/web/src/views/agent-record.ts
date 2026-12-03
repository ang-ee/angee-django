import type {
  Row,
} from "@angee/metadata";

/** The Agent form pane targeted by the home configuration link. */
export const AGENT_TOOLS_TAB = "tools";

/** Read a string field off the boundary record (`Record<string, unknown>`), or "". */
export function stringField(record: Row | null, key: string): string {
  const value = record?.[key];
  return typeof value === "string" ? value : "";
}

/** Read a backend-owned boolean fact off the boundary record. */
export function booleanField(record: Row | null, key: string): boolean {
  return record?.[key] === true;
}

// The agent carries two state axes, each reading as its UPPERCASE enum name:
// `lifecycle` is the provision journey and `runtime_status` is observed health.
export function agentLifecycle(record: Row | null): string {
  return stringField(record, "lifecycle").toUpperCase();
}

export function agentRuntime(record: Row | null): string {
  return stringField(record, "runtime_status").toUpperCase();
}

export type AgentInstanceKind = "workspace" | "service";

/** Narrow the backend instance kind once for provisioning views and typed i18n families. */
export function agentInstanceKind(record: Row | null): AgentInstanceKind | undefined {
  const kind = stringField(record, "conflict_kind").toLowerCase();
  return kind === "workspace" || kind === "service" ? kind : undefined;
}
