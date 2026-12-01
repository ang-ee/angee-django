import { parse } from "graphql";
import type { TypedDocumentNode } from "@angee/refine";
import { currentUserSelection, identitySelection, type AngeeCurrentUserData } from "./documents.public";

export interface AngeeViewAsIdentityResult {
  current_user: AngeeCurrentUserData;
  real_user: AngeeCurrentUserData;
}

export interface AngeeViewablePeopleResult {
  viewable_people: { id: string; name: string }[];
}

/** IAM's console identity, the session or previewed user and the real one; no generated project schema import. */
export const AngeeViewAsIdentityDocument = parse(`
  query AngeeViewAsIdentity($refs: [String!]!) {
    current_user { ${identitySelection} }
    real_user { ${currentUserSelection} }
  }
`) as TypedDocumentNode<AngeeViewAsIdentityResult, { refs: string[] }>;

/** The people the real user may preview, read for the view-as picker apart from the identity. */
export const AngeeViewablePeopleDocument = parse(`
  query AngeeViewablePeople {
    viewable_people { id name: display_name }
  }
`) as TypedDocumentNode<AngeeViewablePeopleResult, Record<string, never>>;
