// Pure projections of history entries for rendering; no React, no transport.

export type StatementVerb = "asserted" | "applied" | "withdrawn" | "quarantined" | "deprecated";

/**
 * The verb a statement version states: its first version asserts, a later
 * version applies when survivorship picked it, otherwise its status speaks.
 */
export function statementVerb(statement: {
  history_type: string;
  status: string;
  applied: boolean;
}): StatementVerb {
  if (statement.status === "WITHDRAWN") return "withdrawn";
  if (statement.status === "QUARANTINED") return "quarantined";
  if (statement.status === "DEPRECATED") return "deprecated";
  if (statement.history_type === "CREATED") return "asserted";
  return statement.applied ? "applied" : "asserted";
}
