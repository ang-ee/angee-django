import type { ReactElement } from "react";
import { Field, Form, Group, type RegisteredFormProps } from "@angee/ui";

import { usePartiesT } from "./i18n";

/** The Party-owned fields of a record without a concrete contact subtype. */
export function PartyDetailsForm(props: Omit<RegisteredFormProps, "resource">): ReactElement {
  const t = usePartiesT();
  return (
    <Form defaultRecordTab="notes" {...props} resource="parties.Party">
      <Field name="display_name" title />
      <Group label={t("common.notes")} pane="notes" columns={1}>
        <Field name="notes" />
      </Group>
    </Form>
  );
}
