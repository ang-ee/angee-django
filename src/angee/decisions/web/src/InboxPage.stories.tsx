import { useMemo } from "react";
import * as v from "valibot";
import { operationDocuments } from "@angee/gql/console/actions";
import { GraphQLError, storyAppearance, type RuntimeFixtureProps, RoutedRuntimeFixture, storySchema } from "@angee/storybook/testing";
import { createRouteHref } from "@angee/ui";

import { ProposalSchema, VerdictItemsSchema } from "./proposal";
import { InboxPage } from "./InboxPage";
import { DECISION_MODEL } from "./documents.console";
import { decisionFixture, decisionLinkFixture, decisionResourceFixture, decisionRecordFixture, decisionUserFixture } from "./testing";

export default { title: "Decisions/Inbox", parameters: { angeeOwnRuntime: true, layout: "fullscreen" }, excludeStories: ["DecisionStory"] };
export const Open = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <DecisionStory appearance={storyAppearance(globals)} /> };
export const Closed = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <DecisionStory appearance={storyAppearance(globals)} closed /> };
export const ClosedWithoutAttribution = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <DecisionStory appearance={storyAppearance(globals)} closed emptyFacts /> };
export const OpenWithoutRequester = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <DecisionStory appearance={storyAppearance(globals)} pendingEmpty /> };
export const Multiple = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <DecisionStory appearance={storyAppearance(globals)} multiple /> };
export const OfferedItems = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <DecisionStory appearance={storyAppearance(globals)} offered /> };
export const Inbox = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <DecisionStory appearance={storyAppearance(globals)} inbox /> };
export const Conflict = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <DecisionStory appearance={storyAppearance(globals)} conflict /> };
export const InvalidAttempt = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <DecisionStory appearance={storyAppearance(globals)} invalidAttempt /> };
export const ReadOnly = { render: (_args: unknown, { globals }: { globals: Record<string, unknown> }) => <DecisionStory appearance={storyAppearance(globals)} readOnly /> };

const documents = { console: operationDocuments };
const runtime = {
  routeHref: createRouteHref([{ name: "decisions.inbox", path: "/decisions" }, { name: "decisions.inbox.record", path: "/decisions/$id" }, { name: "notes", path: "/notes" }, { name: "notes.record", path: "/notes/$id" }, { name: "iam.users", path: "/iam/users" }, { name: "iam.users.record", path: "/iam/users/$id" }]),
  routesByResource: {
    [DECISION_MODEL]: { collection: "decisions.inbox", record: { name: "decisions.inbox.record", param: "id" } },
    "notes.Note": { collection: "notes", record: { name: "notes.record", param: "id" } },
    "iam.User": { collection: "iam.users", record: { name: "iam.users.record", param: "id" } },
  },
  auth: { user: { id: "usr_reviewer", name: "Reviewer" }, status: "authenticated" as const, hasRole: () => false },
};

export function DecisionStory({ appearance, multiple = false, offered = false, closed = false, inbox = false, conflict = false, invalidAttempt = false, readOnly = false, emptyFacts = false, pendingEmpty = false }: {
  appearance?: RuntimeFixtureProps["appearance"];
  multiple?: boolean; offered?: boolean; closed?: boolean; inbox?: boolean; conflict?: boolean; invalidAttempt?: boolean; readOnly?: boolean; emptyFacts?: boolean;
  pendingEmpty?: boolean;
}) {
  const schemas = useMemo(() => {
    let conflicting = conflict;
    let rejectAttempt = invalidAttempt;
    let current = decisionFixture({ permissions: readOnly ? [] : ["write"], context: { facts: [{ pointer: "/reference", label: "Reference", value: "R-7", authority: "source" }], references: [] } });
    if (multiple) current = { ...current, proposal: { ...v.parse(ProposalSchema, current.proposal), multiple: true } };
    // The accept alternative offers a typed item, a record item and an item the reader may not read (its key alone).
    if (offered) current = { ...current, proposal: { alternatives: [
      { key: "accept", label: "Accept and archive", outcome: "accepted", items: [
        { key: "review", type: "tag", label: "Quarterly review", record: null, evidence: [] },
        { key: "notes", type: "note", label: "", record: { model: "notes.Note", id: "nte_7", label: "Review notes" }, evidence: [] },
        { key: "private" },
      ] },
      { key: "reject", label: "Keep what is on the record", outcome: "rejected" },
    ] } };
    if (closed) current = { ...current, is_open: false, permissions: [], verdict: ["accept"], verdict_label: "Accept and archive",
      answered_by: { display_name: "Reviewer" }, answered_at: "2026-09-29T09:30:00Z" };
    if (emptyFacts) current = { ...current, answered_by: null, answered_at: null };
    if (pendingEmpty) current = { ...current, requester: null };

    const listed = () => ({ ...current, kind_label: "Review", assignees: [{ id: "usr_reviewer", display_name: "Reviewer" }] });
    return storySchema({
      decide: (args) => {
        if (conflicting) { current = { ...current, revision: (current.revision ?? 0) + 1 }; conflicting = false; }
        if (args.revision !== current.revision) {
          throw new GraphQLError("The decision has changed.", { path: ["decide"], extensions: { code: "STALE_REVISION" } });
        }
        if (rejectAttempt) {
          rejectAttempt = false;
          return { ok: false, message: "Check the answer.", validation_errors: { chosen: ["Choose an offered alternative."] } };
        }
        const chosen = v.parse(v.array(v.string()), args.chosen);
        if (!chosen.length || chosen.some((key) => key !== "accept" && key !== "reject")) throw new Error("Unexpected choice.");
        current = { ...current, is_open: false, permissions: [], revision: (current.revision ?? 0) + 1,
          verdict: chosen, verdict_label: chosen.map((key) => key === "accept" ? "Accept and archive" : "Keep what is on the record").join("; "),
          verdict_items: args.items == null ? null : v.parse(VerdictItemsSchema, args.items),
          answered_by: { display_name: "Reviewer" }, answered_at: "2026-09-29T09:30:00Z" };
        return { ok: true, message: "Decision recorded.", id: current.id };
      },
      decisions_by_pk: listed,
      notes_by_pk: () => ({ id: "nte_7", display_name: "Review notes" }),
      decisions: () => [listed()],
      decisions_aggregate: () => ({ aggregate: { count: 1 } }),
    }, { schema: "console", resources: [
      decisionResourceFixture,
      decisionRecordFixture,
      decisionLinkFixture,
      decisionUserFixture,
    ] });
  }, [multiple, offered, closed, conflict, invalidAttempt, readOnly, emptyFacts, pendingEmpty ]);
  return <RoutedRuntimeFixture appearance={appearance} activeSchema="console" schemas={schemas} collectionPath="/decisions" initialEntry={inbox ? "/decisions" : "/decisions/dcn_review"}
    runtime={runtime} resourceName={DECISION_MODEL} resourceLabel="Decisions" operationDocuments={documents}>
    <InboxPage />
  </RoutedRuntimeFixture>;
}
