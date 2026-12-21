import * as React from "react";
import { useGroupRecordTabs } from "./group-record-tabs";
import type { DocumentType } from "@angee/gql/console";
import { holdsPermission } from "@angee/metadata";
import {
  Action,
  ActionTrigger,
  ChipList,
  Column,
  EmptyState,
  Field,
  Form,
  Group,
  List,
  ListView,
  MutationDialog,
  mutationDialogValueCodecs,
  PaneToolbarHost,
  ResourceList,
  defineRowAction,
  rowIdVariables,
  type ListColumn,
  type DescriptorField,
  type MutationDialogValues,
  type RecordPanelContext,
  type RowActionDeclaration,
  type StringIdRow,
  useAuthoredResourceMutation,
  useEnumOptions,
} from "@angee/ui";
import { ThreadTranscript } from "@angee/messaging";

import {
  AddSpaceMembership,
  ConfirmSpaceMembership,
  DismissSpaceMembership,
  RemoveSpaceMembership,
  SetMembershipNotifications,
  SPACE_MEMBERSHIP_INVALIDATES,
  UpdateSpaceMembershipRole,
} from "./documents";
import { useSpacesT } from "./i18n";

const MODEL = "spaces.Group";

type MembershipNotifications = DocumentType<typeof SetMembershipNotifications>["set_membership_notifications"];
type MembershipStatus = DocumentType<typeof ConfirmSpaceMembership>["confirm_membership"]["status"];
interface MembershipRow extends StringIdRow {
  permissions?: readonly string[];
  viewer_is_holder?: boolean;
  status?: MembershipStatus;
  notification_policy?: MembershipNotifications["notification_policy"];
  subtype_keys?: MembershipNotifications["subtype_keys"];
}
interface SpaceThreadRow extends StringIdRow {
  title?: { text?: string | null } | null;
  groups?: ReadonlyArray<{ id?: string | null; name?: string | null } | null> | null;
}
type SpaceMembershipRole = DocumentType<typeof AddSpaceMembership>["add_space_membership"]["role"];

/** Narrow a dialog value onto the wire's MembershipRole enum, defaulting MEMBER. */
function membershipRole(value: unknown): SpaceMembershipRole {
  return (
    value === "OWNER"
    || value === "MODERATOR"
    || value === "MEMBER"
    || value === "VIEWER"
  )
    ? value
    : "MEMBER";
}

function threadColumns(
  t: ReturnType<typeof useSpacesT>,
): readonly ListColumn<SpaceThreadRow>[] {
  return [
    {
      field: "title.text",
      header: t("group.threads.title"),
      render: (thread) => (
        <span className="block min-w-0 truncate">
          {thread.title?.text || t("group.threads.untitled")}
        </span>
      ),
    },
    {
      field: "groups",
      header: t("group.threads.audience"),
      render: (thread) => <ChipList items={(thread.groups ?? []).map((group, index) => ({
        id: group?.id ?? `${group?.name ?? "unknown"}:${index}`,
        label: group?.name || t("group.threads.unknownAudience"),
      }))} />,
    },
    { field: "message_count", header: t("group.threads.messages") },
    { field: "last_message_at" },
  ];
}

export function GroupRosterTab({ recordId, form }: RecordPanelContext): React.ReactElement {
  const t = useSpacesT();
  const [roleRow, setRoleRow] = React.useState<MembershipRow | null>(null);
  const [notificationRow, setNotificationRow] = React.useState<MembershipRow | null>(null);
  const [add, addState] = useAuthoredResourceMutation(AddSpaceMembership, {
    invalidateModels: SPACE_MEMBERSHIP_INVALIDATES,
  });
  const [updateRole, updateState] = useAuthoredResourceMutation(
    UpdateSpaceMembershipRole,
    { invalidateModels: SPACE_MEMBERSHIP_INVALIDATES },
  );
  const [setNotifications, notificationState] = useAuthoredResourceMutation(
    SetMembershipNotifications,
    { invalidateModels: SPACE_MEMBERSHIP_INVALIDATES },
  );
  const busy = addState.fetching || updateState.fetching || notificationState.fetching;
  const roleOptions = useEnumOptions("spaces.Membership", "role", { casing: "upper" });
  const availableRoles = form.displayRecord?.membership_roles;
  const addRoleOptions = React.useMemo(
    () => roleOptions.filter((option) => Array.isArray(availableRoles) && availableRoles.includes(option.value)),
    [availableRoles, roleOptions],
  );
  const policyOptions = useEnumOptions("spaces.Membership", "notification_policy", { casing: "upper" });
  const notificationFields = React.useMemo<readonly DescriptorField[]>(
    () => [{
      name: "policy",
      label: t("group.roster.notifications"),
      widget: "select",
      options: policyOptions,
      required: true,
    }],
    [policyOptions, t],
  );
  const addFields = React.useMemo<readonly DescriptorField[]>(
    () => [
      {
        name: "party",
        label: t("group.roster.party"),
        required: true,
        relation: { resource: "parties.Party", labelField: "display_name" },
      },
      {
        name: "role",
        label: t("group.roster.role"),
        widget: "select",
        options: addRoleOptions,
        required: true,
      },
    ],
    [addRoleOptions, t],
  );
  const roleFields = React.useMemo<readonly DescriptorField[]>(
    () => [
      {
        name: "role",
        label: t("group.roster.role"),
        widget: "select",
        options: roleOptions,
        required: true,
      },
    ],
    [roleOptions, t],
  );
  const columns = React.useMemo<readonly ListColumn<MembershipRow>[]>(
    () => [
      { field: "party.display_name", header: t("group.roster.party") },
      { field: "role", header: t("group.roster.role") },
      { field: "status" },
      { field: "created_at" },
    ],
    [t],
  );
  const rowActions = React.useMemo<readonly RowActionDeclaration<MembershipRow>[]>(
    () => [
      defineRowAction({
        kind: "authored",
        id: "confirm-membership",
        label: t("group.roster.confirm"),
        document: ConfirmSpaceMembership,
        variables: rowIdVariables,
        invalidateModels: SPACE_MEMBERSHIP_INVALIDATES,
        primary: true,
        variant: "ghost",
        visible: (row: MembershipRow) => row.status !== undefined && row.status !== "CONFIRMED" && holdsPermission(row, "write"),
        disabled: () => busy,
        pendingPolicy: "disable-actions",
        toast: { successTitle: () => t("group.roster.confirmed"), failureTitle: () => t("group.roster.confirmError"), description: () => t("group.roster.confirmError") },
      }),
      defineRowAction({
        kind: "authored",
        id: "dismiss-membership",
        label: t("group.roster.dismiss"),
        document: DismissSpaceMembership,
        variables: rowIdVariables,
        invalidateModels: SPACE_MEMBERSHIP_INVALIDATES,
        variant: "ghost",
        placement: "menu",
        visible: (row: MembershipRow) => row.status === "SUGGESTED" && holdsPermission(row, "write"),
        disabled: () => busy,
        pendingPolicy: "disable-actions",
        toast: { successTitle: () => t("group.roster.dismissed"), failureTitle: () => t("group.roster.dismissError"), description: () => t("group.roster.dismissError") },
      }),
      defineRowAction({
        kind: "page",
        id: "change-membership-role",
        label: t("group.roster.changeRole"),
        icon: "pencil",
        variant: "ghost",
        visible: (row: MembershipRow) => holdsPermission(row, "write__role"),
        disabled: () => busy,
        pendingPolicy: "disable-actions",
        onSelect: (row: MembershipRow) => setRoleRow(row),
      }),
      defineRowAction({
        kind: "authored",
        id: "remove-membership",
        label: t("group.roster.remove"),
        document: RemoveSpaceMembership,
        variables: rowIdVariables,
        invalidateModels: SPACE_MEMBERSHIP_INVALIDATES,
        confirm: {
          title: () => t("group.roster.removeTitle"),
          body: () => t("group.roster.removeDescription"),
          confirm: () => t("group.roster.remove"),
        },
        toast: {
          successTitle: () => t("group.roster.removed"), failureTitle: () => t("group.roster.removeError"),
          description: () => t("group.roster.removeError"),
        },
        icon: "trash",
        variant: "ghost",
        visible: (row: MembershipRow) => holdsPermission(row, "delete"),
        disabled: () => busy,
        pendingPolicy: "disable-actions",
      }),
      defineRowAction({
        kind: "page",
        id: "set-membership-notifications",
        label: t("group.roster.notifications"),
        icon: "bell",
        variant: "ghost",
        visible: (row: MembershipRow) => row.viewer_is_holder === true,
        disabled: () => busy,
        pendingPolicy: "disable-actions",
        onSelect: (row: MembershipRow) => setNotificationRow(row),
      }),
    ],
    [busy, t],
  );
  return (
    <>
      <ListView<MembershipRow>
        resource="spaces.Membership"
        presentation="embedded"
        fields={[
          "id", "party.display_name", "role", "status", "created_at",
          "permissions", "viewer_is_holder", "notification_policy", "subtype_keys",
        ]}
        baseFilter={{ group: { exact: recordId } }}
        columns={columns}
        rowActions={rowActions}
        toolbarActions={
          addRoleOptions.length > 0 && (
            <MutationDialog
              trigger={<ActionTrigger variant="primary" glyph="plus" disabled={busy}>{t("group.roster.add")}</ActionTrigger>}
              title={t("group.roster.add")}
              fields={addFields}
              initialValues={{
                role: addRoleOptions.find((option) => option.value === "MEMBER")?.value ?? addRoleOptions[0]?.value,
              }}
              submitLabel={t("group.roster.add")}
              submittingLabel={t("group.roster.adding")}
              errorFallback={t("group.roster.addError")}
              parseValues={parseAddMembershipValues}
              mutation={(values, options) => add({
                group: recordId,
                party: values.party,
                role: values.role,
              }, options)}
            />
          )
        }
        emptyContent={t("group.roster.empty")}
      />
      <MutationDialog
        open={roleRow !== null}
        onOpenChange={(open) => {
          if (!open) setRoleRow(null);
        }}
        title={t("group.roster.changeRole")}
        fields={roleFields}
        initialValues={{ role: String(roleRow?.role ?? "MEMBER") }}
        submitLabel={t("group.roster.saveRole")}
        submittingLabel={t("group.roster.savingRole")}
        errorFallback={t("group.roster.roleError")}
        parseValues={parseMembershipRoleValues}
        mutation={(values, options) => updateRole({
          id: roleRow?.id ?? "",
          role: values.role,
        }, options)}
        onSubmitted={() => setRoleRow(null)}
      />
      <MutationDialog
        open={notificationRow !== null}
        onOpenChange={(open) => {
          if (!open) setNotificationRow(null);
        }}
        title={t("group.roster.notifications")}
        fields={notificationFields}
        initialValues={{ policy: notificationRow?.notification_policy }}
        submitLabel={t("group.roster.saveNotifications")}
        submittingLabel={t("group.roster.savingRole")}
        errorFallback={t("group.roster.notificationsError")}
        parseValues={parseNotificationValues}
        mutation={(values, options) => setNotifications({
          id: notificationRow?.id ?? "",
          policy: values.policy,
          subtype_keys: notificationRow?.subtype_keys ?? [],
        }, options)}
        onSubmitted={() => setNotificationRow(null)}
      />
    </>
  );
}

function parseAddMembershipValues(values: MutationDialogValues) {
  return {
    party: mutationDialogValueCodecs.requiredString(values.party, "party"),
    role: membershipRole(values.role),
  };
}

function parseMembershipRoleValues(values: MutationDialogValues) {
  // The update `_set` surface writes the lowercase model value, unlike the add
  // mutation's real enum. Parsing owns that wire casing; submit adds row context.
  return { role: membershipRole(values.role).toLowerCase() };
}

function parseNotificationValues(
  values: MutationDialogValues,
): { policy: MembershipNotifications["notification_policy"] } {
  const policy = mutationDialogValueCodecs.requiredString(values.policy, "policy");
  if (policy !== "INBOX" && policy !== "EMAIL" && policy !== "MUTED") {
    throw new TypeError("Select a valid notification policy.");
  }
  return { policy };
}

export function GroupThreadsTab({ recordId }: RecordPanelContext): React.ReactElement {
  const t = useSpacesT();
  const [selectedThread, setSelectedThread] = React.useState<{
    groupId: string;
    threadId: string;
  } | null>(null);
  const selectedThreadId =
    selectedThread?.groupId === recordId ? selectedThread.threadId : null;
  const columns = React.useMemo(() => threadColumns(t), [t]);

  return (
    <ResourceList<SpaceThreadRow>
      resource="spaces.GroupThread"
      scope="local"
      placement="split"
      splitLayout={{ primarySize: 38, contentMinSize: 40, stackBelow: 720 }}
      className="min-h-96 overflow-hidden rounded-6 border border-border-subtle"
      hideCreate
      recordId={selectedThreadId}
      onSelect={(threadId) => {
        setSelectedThread(
          threadId ? { groupId: recordId, threadId } : null,
        );
      }}
      selectFirstRecord
      fields={["id", "title.text", "groups.id", "groups.name", "message_count", "last_message_at"]}
      baseFilter={{ groups: { exact: recordId } }}
      columns={columns}
      emptyContent={t("group.threads.empty")}
      renderRecord={({ recordId: threadId }) =>
        threadId ? (
          // The transcript's controls publish into this pane's own toolbar row.
          <PaneToolbarHost><ThreadTranscript threadId={threadId} /></PaneToolbarHost>
        ) : (
          <EmptyState fill icon="comments" title={t("group.threads.empty")} />
        )
      }
    />
  );
}

/** Shared spaces compose the common resource list, roster list, and messaging thread detail. */
export function SpacesPage(): React.ReactElement {
  const t = useSpacesT();
  const tabs = useGroupRecordTabs();
  return (
    <ResourceList resource={MODEL} placement="inline" routed recordTabs={tabs}>
      <List resource={MODEL}>
        <Column field="name" />
        <Column field="parent.name" header={t("group.parent")} />
        <Column field="visibility" header={t("group.visibility")} />
        <Column field="created_at" />
      </List>
      <Form resource={MODEL} returning={["permissions", "membership_roles"]}>
        <Field name="name" title />
        <Group label={t("group.details")} columns={2}>
          <Field name="slug" />
          <Field name="parent" label={t("group.parent")} />
          <Field name="visibility" label={t("group.visibility")} readOnly />
        </Group>
        <Field name="description" />
        <Action
          id="visibility-public"
          placement="menu"
          label={t("group.makePublic")}
          confirm={{ title: t("group.makePublic"), body: t("group.makePublicConfirmBody") }}
          set={{ visibility: "public" }}
          visibleWhen={(record) => record.visibility !== "PUBLIC"}
        />
        <Action
          id="visibility-private"
          placement="menu"
          label={t("group.makePrivate")}
          set={{ visibility: "private" }}
          visibleWhen={(record) => record.visibility !== "PRIVATE"}
        />
      </Form>
    </ResourceList>
  );
}
