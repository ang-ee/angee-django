import * as React from "react";
import {
  Action, Field, Form, Group, RowsListView, LoadingPanel, ErrorBanner,
  NavLink, Tab, registerForm, useResourceRecordHrefLookup,
  useActionResultMutation, useBesideOpener, useRecordAction, useRecordChromeContext,
  type ContainerChild, type ListColumn,
  type RegisteredFormProps,
  useMimeLabel,
  useResolvedWidget,
} from "@angee/ui";
import { useAuthoredQuery } from "@angee/refine";
import { ResourceQuery } from "@angee/metadata";

import { enMessagingMessages, useMessagingT } from "./i18n";
import { MessagePartsDocument, MessageReaderDocument, type PartListRow } from "./documents";
import { MessageReader } from "./MessageReader";

const MODEL = "messaging.Message";
const PART_MODEL = "messaging.Part";
// A part's attachment is a storage.File; its routed record page (breadcrumbs
// included) is the follow target for the attachment cell.
const FILE_MODEL = "storage.File";
const STAR_MODEL = "messaging.MessageStar";
const MESSAGE_TAG_FIELDS = ["tags.id", "tags.name", "permissions"];

// The structural tab defaults to grouping the part rows by role (title / header /
// body / quoted / signature); regrouping by fragment.hash through the shared
// grouping chooser turns the same view into the dedup/interconnection lens.
const PART_GROUP = { field: "role" } as const;
const NO_PARTS: readonly PartListRow[] = [];
const PART_QUERY = ResourceQuery.forRows({ fields: {
  id: { scalar: "ID" },
  position: { scalar: "Int" },
  role: { scalar: "String" },
  type: { scalar: "String" },
  disposition: { scalar: "String" },
  name: { scalar: "String" },
  "fragment.hash": { scalar: "String" },
  "fragment.text": { scalar: "String" },
  "fragment.part_count": { scalar: "Int" },
} });

type PartRow = PartListRow;

function partColumns(
  t: ReturnType<typeof useMessagingT>,
  recordHref: ReturnType<typeof useResourceRecordHrefLookup>,
  mimeLabel: (mime: string | null | undefined) => string,
): readonly ListColumn<PartRow>[] {
  return [
    { field: "position" },
    { field: "role" },
    { field: "type", render: (row) => mimeLabel(row.type) },
    { field: "name" },
    {
      field: "fragment.part_count",
      header: t("parts.shared"),
      render: (row) => {
        const fragment = row.fragment;
        if (!fragment?.hash) return null;
        const parts = fragment.part_count ?? 1;
        const messages = fragment.message_count ?? 1;
        if (parts <= 1) return <span className="text-fg-subtle">{t("parts.unique")}</span>;
        return (
          <span className="font-medium">
            {t("parts.sharedBy", { parts: String(parts), messages: String(messages) })}
          </span>
        );
      },
    },
    {
      field: "fragment.text",
      header: t("parts.text"),
      render: (row) => {
        const fragment = row.fragment;
        if (fragment?.text) {
          return <span className="block max-w-96 truncate text-fg">{fragment.text}</span>;
        }
        // An attachment part links to its storage.File record page (breadcrumbs
        // included) so the filename opens the file in-app instead of being dead
        // text — the same follow pattern record pointers use. Degrades to
        // plain text where storage.File has no routed page.
        const file = row.file;
        // Prefer the part's own name: one File is content-addressed and can back
        // parts from many messages, so the per-part name is the reliable one; the
        // shared file title/filename is the fallback. (The transcript's attachment
        // chips resolve the same way through the shared `MessagePartsView` owner.)
        const label = row.name || file?.title || file?.filename;
        if (!label) return null;
        const href = file?.id ? recordHref(FILE_MODEL, file.id) : undefined;
        return href ? (
          <NavLink href={href} variant="inline">{label}</NavLink>
        ) : (
          <span className="text-fg-subtle">{label}</span>
        );
      },
    },
  ];
}

/** The message's structural content: its part rows as a compact embedded list
 *  filtered to this record, grouped by role by default. Its search row stays on
 *  so the grouping chooser can regroup by shared fragment for the dedup lens. */
function MessageParts(): React.ReactElement {
  const t = useMessagingT();
  const { recordId } = useRecordChromeContext();
  const recordHref = useResourceRecordHrefLookup();
  const mimeLabel = useMimeLabel();
  const columns = React.useMemo(() => partColumns(t, recordHref, mimeLabel), [t, recordHref, mimeLabel]);
  const query = useAuthoredQuery(MessagePartsDocument, { id: recordId }, {
    models: [MODEL, PART_MODEL, FILE_MODEL],
    records: [{ model: MODEL, id: recordId }],
  });
  return (
    <RowsListView<PartRow>
      rows={query.data?.messages[0]?.parts ?? NO_PARTS}
      query={PART_QUERY}
      presentation="embedded"
      scope="local"
      search={{ box: true }}
      fetching={query.isFetching}
      error={query.error}
      columns={columns}
      defaultGroup={PART_GROUP}
      emptyContent={t("parts.empty")}
    />
  );
}

/** The message read like an email. An attachment opens where the page opens a file it
 *  references (the record's file panel), else in the reader beside the body. */
function MessageRecordReader(): React.ReactElement {
  const t = useMessagingT();
  const { recordId } = useRecordChromeContext();
  const openBeside = useBesideOpener();
  const [previewPartId, setPreviewPartId] = React.useState<string | null>(null);
  const query = useAuthoredQuery(MessageReaderDocument, { id: recordId }, {
    models: [MODEL, PART_MODEL, FILE_MODEL, STAR_MODEL],
    records: [{ model: MODEL, id: recordId }],
  });
  const message = query.data?.messages[0];
  const previewPart = React.useCallback((partId: string | null) => {
    const fileId = partId ? message?.parts?.find((part) => part.id === partId)?.file?.id : undefined;
    if (!fileId || !openBeside(FILE_MODEL, fileId)) setPreviewPartId(partId);
  }, [message, openBeside]);
  if (query.isFetching && !query.data) return <LoadingPanel loadingLabel={t("messages.loadingBody")} />;
  if (!message) return <ErrorBanner description={t("messages.bodyUnavailable")} />;
  return <MessageReader message={message} previewPartId={previewPartId} onPreviewPartChange={previewPart} />;
}

/** The record's tags, editable unless the form is read-only. */
function MessageTags(): React.ReactElement | null {
  const RecordTags = useResolvedWidget("angee.tags.recordTags")?.edit;
  const { formReadOnly } = useRecordChromeContext();
  return RecordTags ? <RecordTags readOnly={formReadOnly} /> : null;
}

/** A section label in messaging's words, with its English for a runtime that has not loaded them. */
const label = (key: keyof typeof enMessagingMessages) => ({ namespace: "messaging", key, fallback: enMessagingMessages[key] });

/**
 * The Message form's own sections, each a named child of `messaging.Message#sections`
 * beside the ones other addons contribute, so an app hides any of them under its
 * condition (`{ "messaging.content": { hide: true }, when: { app: "…" } }`). The
 * status, the tags and the reader make the sheet; Content and Envelope are panes.
 */
export const messageSections: Readonly<Record<string, ContainerChild<React.ReactNode>>> = {
  "messaging.status": { sequence: 1, content: <Group><Field name="status" readOnly /></Group> },
  "messaging.tags": { sequence: 20, content: <Group savedOnly content={<MessageTags />} /> },
  "messaging.reader": { sequence: 21, content: <Group savedOnly content={<MessageRecordReader />} /> },
  "messaging.content": {
    sequence: 30,
    content: <Tab id="content" label={label("messages.tabContent")}><MessageParts /></Tab>,
  },
  // The reader shows the sender and date; the envelope keeps the transport facts, the wire id among them.
  "messaging.envelope": {
    sequence: 40,
    content: <Group label={label("messages.groupEnvelope")} columns={2} pane="envelope">
      <Field name="platform" readOnly />
      <Field name="direction" readOnly />
      {/* Why delivery last failed reads only for those who may act on it (send_held), as Retry does. */}
      <Field name="delivery_error" label={label("messages.deliveryError")} readOnly
        widget="textarea" showWhen={(record) => typeof record.delivery_error === "string"} />
      <Field name="delivery_attempts" label={label("messages.deliveryAttempts")} readOnly
        showWhen={(record) => typeof record.delivery_attempts === "number" && record.delivery_attempts > 0} />
    </Group>,
  },
};

/** The canonical Message detail, reused by Messages and passive record peeks: its title and delivery
 *  verbs; its sections are `messageSections`. */
function MessageForm({ resource: _resource, readOnly, ...props }: RegisteredFormProps): React.ReactElement {
  const t = useMessagingT();
  const [retry, retryState] = useActionResultMutation("retry_message_delivery", {
    invalidateModels: [MODEL, "messaging.Thread"],
  });
  const [acknowledge, acknowledgeState] = useActionResultMutation("acknowledge_message_delivery", {
    invalidateModels: [MODEL, "messaging.Thread"],
  });
  const retryDelivery = useRecordAction(async (id, context) => {
    const revision = context.record?.revision;
    if (typeof revision !== "number") return;
    await retry(id, { expected_revision: revision });
  });
  const markAsSent = useRecordAction(async (id, context) => {
    const revision = context.record?.revision;
    if (typeof revision !== "number") return;
    await acknowledge(id, { expected_revision: revision });
  });
  const returning = React.useMemo(() => [...(props.returning ?? []), ...MESSAGE_TAG_FIELDS], [props.returning]);
  return <Form
    {...props}
    resource={MODEL}
    readOnly={readOnly}
    returning={returning}
    title={({ record }) => messageSubject(record?.title, t("messages.noSubject"))}
  >
    <Field name="title" title readOnly />
    <Field name="revision" hidden readOnly />
    <Field name="delivery_actions" hidden readOnly />
    <Action id="retry-delivery" label={t("messages.retryDelivery")} primary
      disabled={retryState.fetching || acknowledgeState.fetching}
      confirm={(record) => ({ title: t("messages.retryDelivery"), body: t(String(record.status).toUpperCase() === "UNCERTAIN"
        ? "messages.retryDeliveryConfirm" : "messages.retryFailedDeliveryConfirm") })}
      visibleWhen={(record) => typeof record.revision === "number" && Array.isArray(record.delivery_actions) && record.delivery_actions.includes("retry")}
      run={retryDelivery} />
    <Action id="mark-as-sent" label={t("messages.markAsSent")}
      disabled={retryState.fetching || acknowledgeState.fetching}
      confirm={{ title: t("messages.markAsSent"), body: t("messages.markAsSentConfirm") }}
      visibleWhen={(record) => typeof record.revision === "number" && Array.isArray(record.delivery_actions) && record.delivery_actions.includes("acknowledge")}
      run={markAsSent} />
  </Form>;
}

export const messageForm = registerForm(MODEL, MessageForm);

export function messageSubject(value: unknown, fallback: string): string {
  const subject = typeof value === "string" ? value.trim() : "";
  return subject || fallback;
}
