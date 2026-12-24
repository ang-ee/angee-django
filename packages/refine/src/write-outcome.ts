import { AuthoredEnvelopeError } from "./dialect/authored-hooks";
import { hasGraphQLAnswer, publicGraphQLErrorsFromUnknown } from "./provider";
import { ServerUnavailableError } from "./server-connection";

/**
 * What a write's failure tells about the write:
 * - `not-sent`: the connection boundary refused the request before sending it;
 * - `unconfirmed`: no answer says what happened (no GraphQL answer came back, or the server
 *   answered only with errors it does not make public): the write may have been made;
 * - `refused`: the server refused the write (a validation, input or revision answer, or an
 *   in-band envelope refusal);
 * - `denied`: the server refused who may write;
 * - `conflict`: the request's idempotency key is already spent on another write.
 */
export type FailedWriteOutcome = "not-sent" | "unconfirmed" | "refused" | "denied" | "conflict";

/** An in-band envelope carries only a code, so its denials are named here. */
const ENVELOPE_DENIALS: ReadonlySet<unknown> = new Set([
  "PERMISSION_DENIED", "FORBIDDEN", "UNAUTHENTICATED", "VIEW_AS_READ_ONLY",
]);

/** Read what a failed write's error tells about the write ({@link FailedWriteOutcome}). */
export function failedWriteOutcome(error: unknown): FailedWriteOutcome {
  if (error instanceof ServerUnavailableError) return "not-sent";
  if (error instanceof AuthoredEnvelopeError) {
    if (error.code === "CREATION_KEY_CONFLICT") return "conflict";
    return ENVELOPE_DENIALS.has(error.code) ? "denied" : "refused";
  }
  if (!hasGraphQLAnswer(error)) return "unconfirmed";
  const answers = publicGraphQLErrorsFromUnknown(error).map((item) => item.extensions);
  if (answers.some((answer) => answer.code === "CREATION_KEY_CONFLICT")) return "conflict";
  if (answers.some((answer) => answer.kind === "denial")) return "denied";
  return answers.length > 0 ? "refused" : "unconfirmed";
}
