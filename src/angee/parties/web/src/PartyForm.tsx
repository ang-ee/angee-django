import * as React from "react";
import { useAuthoredQuery } from "@angee/refine";
import { EmptyState, LoadingPanel, registerForm, type RegisteredFormProps } from "@angee/ui";

import { PartyRecordRedirectDocument } from "./documents";
import { usePartiesT } from "./i18n";
import { PartyDetailsForm } from "./PartyDetailsForm";
import { OrganizationForm } from "./OrganizationForm";
import { PersonForm } from "./PersonForm";

const MODEL = "parties.Party";

/** Open the live Party in its subtype form when it has one. */
export function PartyForm(props: RegisteredFormProps): React.ReactElement {
  const t = usePartiesT();
  const id = props.id ?? "";
  const query = useAuthoredQuery(
    PartyRecordRedirectDocument,
    { id },
    { models: [MODEL], enabled: Boolean(id) },
  );
  const party = query.data?.party_record;
  // Only block on the first load; keep the resolved concrete form mounted across
  // background refetches so in-flight edits, the active tab, and scroll survive.
  if (query.isFetching && !party) return <LoadingPanel loadingLabel={t("partyRedirect.loading")} />;
  if (party?.concrete_kind === "ORGANIZATION") {
    return <OrganizationForm {...props} id={party.id} resource="parties.Organization" />;
  }
  if (party?.concrete_kind === "PERSON") {
    return <PersonForm {...props} id={party.id} resource="parties.Person" />;
  }
  if (party) return <PartyDetailsForm {...props} id={party.id} />;
  return <EmptyState icon="parties" title={t("partyRedirect.unavailable")} />;
}

export const partyForm = registerForm(MODEL, PartyForm);
