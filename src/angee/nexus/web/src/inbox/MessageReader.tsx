import { useMemo, useState } from "react";
import { useAuthoredQuery } from "@angee/refine";
import { useModelMetadata, type Row } from "@angee/metadata";
import { isStatusUpdate, MessageReader } from "@angee/messaging";
import { resolvedSender, senderDisplayName } from "@angee/parties";
import {
  ActionMenu,
  ActionTrigger,
  Alert,
  Button,
  Collapsible,
  ErrorBanner,
  formatDateTime,
  Glyph,
  LoadingPanel,
  MetaGrid,
  RecordHeader,
  RecordChrome,
  optionLabel,
  useEnumOptions,
  useResourceView,
  type RecordChromeContext,
} from "@angee/ui";

import { InboxMessage } from "./documents";
import { useNexusT } from "../i18n";
import { INBOX_MODELS, type InboxNavigation, type InboxScope } from "./state";
import { useInboxBreadcrumbs } from "./breadcrumbs";

const MESSAGE_MODEL = "messaging.Message";

/** A message replaces the results or transcript while their route state stays intact. */
export function InboxMessageReader({
  scope,
  navigation,
}: {
  scope: InboxScope;
  navigation: InboxNavigation;
}) {
  const t = useNexusT();
  const view = useResourceView();
  const query = useAuthoredQuery(
    InboxMessage,
    { ...scope, id: navigation.message },
    // The reader shows a missing message itself (the banner with Retry), so the read raises no toast.
    { models: INBOX_MODELS, enabled: Boolean(navigation.message), errorNotification: false },
  );
  const [copied, setCopied] = useState(false);
  const [actionError, setActionError] = useState<string>();
  const loadedMessage = query.data?.inbox_message.message;
  const message = loadedMessage?.created_at === null ? undefined : loadedMessage;
  // A merged sender handle keeps the message; its survivor carries the party identity.
  const identity = resolvedSender(message?.sender);
  const statusUpdate = message ? isStatusUpdate(message) : false;
  useInboxBreadcrumbs(navigation, {
    message: statusUpdate ? t("inbox.statusUpdate") : message?.title || t("inbox.message"),
    resultsHref: statusUpdate ? navigation.updatesHref(view.state) : undefined,
    conversation: message?.thread && !statusUpdate ? { id: message.thread.id, label: message.thread.conversation_label ?? t("inbox.conversation") } : undefined,
  });
  const uses = useMemo(() => {
    // The server count is already distinct messages per target, not per part.
    const byTarget = new Map((query.data?.inbox_message.uses ?? [])
      .filter((use) => use.target.startsWith("file:") || use.count > 1)
      .map((use) => [use.target, use]));
    return [...byTarget.values()].map((use) => {
      const part = message?.parts?.find((part) => part.id === use.part_id);
      return { ...use, label: part?.name || part?.fragment?.text || t("inbox.sharedText") };
    });
  }, [query.data?.inbox_message.uses, message?.parts, t]);
  async function copyLink() {
    try {
      await navigator.clipboard.writeText(window.location.href);
      setCopied(true);
    } catch (error) {
      setActionError(error instanceof Error ? error.message : String(error));
    }
  }
  const metadata = useModelMetadata(MESSAGE_MODEL);
  const directions = useEnumOptions(MESSAGE_MODEL, "direction", { casing: "upper" });
  const statuses = useEnumOptions(MESSAGE_MODEL, "status", { casing: "upper" });
  const platforms = useEnumOptions(MESSAGE_MODEL, "platform", { casing: "upper" });
  // The open message is a record: its header controls come through form#chrome like any other.
  const chrome = useMemo<RecordChromeContext | null>(() => message ? {
    resource: MESSAGE_MODEL,
    dataProviderName: metadata?.resource.schemaName,
    canonicalResource: MESSAGE_MODEL,
    recordId: message.id,
    record: message as unknown as Row,
    formReadOnly: true,
  } : null, [message, metadata?.resource.schemaName]);
  const direction = message ? optionLabel(directions, message.direction) : undefined;
  return (
    <section
      aria-label={t("inbox.message")}
      className="flex h-full min-h-0 flex-col"
    >
      <RecordHeader
        density="compact"
        headingLevel={1}
        crumbs={statusUpdate ? t("inbox.updates") : message?.thread?.conversation_label}
        title={statusUpdate ? t("inbox.updateBy", { sender: senderDisplayName(message?.sender) }) : message?.title || t("inbox.details")}
        status={message && !message.thread ? { label: t("inbox.standalone") } : undefined}
        actions={message ? <>
          {chrome ? <RecordChrome value={chrome} /> : null}
          <ActionMenu label={null} aria-label={t("inbox.messageActions")} glyph="more-vertical" size="iconSm">
            <ActionTrigger glyph="link" onClick={() => void copyLink()}>{t(copied ? "inbox.copied" : "inbox.copyLink")}</ActionTrigger>
            <ActionTrigger glyph="users" onClick={() => navigation.connect(`participants:${message.id}`, message.id)}>{t("inbox.participants")}</ActionTrigger>
            <ActionTrigger glyph="link" onClick={() => navigation.connect(`relations:${message.id}`, message.id)}>{t("inbox.relations")}</ActionTrigger>
            {identity?.party_link_confirmed && identity.party ? (
              <ActionTrigger onClick={() => navigation.connect(`handles:${identity.party!.id}`, message.id)}>{t("inbox.handles")}</ActionTrigger>
            ) : null}
            {identity ? (
              <ActionTrigger onClick={() => navigation.select(
                identity.party_link_confirmed && identity.party ? `party:${identity.party.id}` : `handle:${identity.id}`,
              )}>{t("inbox.exploreSender")}</ActionTrigger>
            ) : null}
          </ActionMenu>
        </> : undefined}
      />
      {query.isPending ? (
        <LoadingPanel />
      ) : query.error || !message ? (
        <div className="grid gap-3 p-4">
          <ErrorBanner title={t("inbox.unavailable")} description={query.error?.message ?? t("inbox.unavailableHint")} />
          <div><Button size="sm" variant="secondary" onClick={() => void query.refetch()}>{t("inbox.retry")}</Button></div>
        </div>
      ) : (
        <div className="min-h-0 flex-1 overflow-auto p-6">
          <MessageReader
            message={message}
            onOpenReply={navigation.openInContext}
            activePartId={navigation.part}
            onPreviewPartChange={(partId) => {
              const file = message.parts?.find((part) => part.id === partId)?.file;
              if (file) navigation.previewFile(file.id, message.id);
            }}
          >
            {/* One labelled action per exact content target, with its distinct message count. */}
            {uses.length ? (
              <div className="flex flex-wrap gap-2">
                {uses.map((use) => (
                  <Button key={use.target} size="sm" variant="secondary" className="max-w-full" onClick={() => navigation.connect(use.target, message.id)}>
                    <Glyph name="link" />
                    <span className="max-w-48 truncate">{use.label}</span>
                    {t("inbox.accessibleUses", { count: use.count })}
                  </Button>
                ))}
              </div>
            ) : null}
            {!query.data?.inbox_message.matches ? (
              <Alert tone="info" format="banner">
                {statusUpdate ? t("inbox.updateOutside") : t("inbox.outside")}
                {statusUpdate ? <Button size="sm" variant="secondary" onClick={() => navigation.showUpdates(view.state)}>{t("inbox.viewUpdates")}</Button> : null}
              </Alert>
            ) : null}
            <ErrorBanner description={actionError ?? null} />
            {identity?.party && !identity.party_link_confirmed ? (
              <Alert tone="info">
                {t("inbox.suggested")}: {identity.party.display_name}
              </Alert>
            ) : null}
            <Collapsible.Root>
              <Collapsible.Trigger className="text-13 font-medium">
                {t("inbox.details")}
              </Collapsible.Trigger>
              <Collapsible.Panel className="space-y-3 pt-3">
                {/* The envelope's labelled facts; the reader's own header names the participants. */}
                <MetaGrid
                  rows={[
                    [t("inbox.connectedAccount"), message.channel?.display_name ?? "—"],
                    [t("inbox.platform"), optionLabel(platforms, message.platform)],
                    [t("inbox.direction"), direction ?? "—"],
                    [t("inbox.status"), optionLabel(statuses, message.status)],
                    [t("inbox.received"), message.received_at ? formatDateTime(message.received_at) : "—"],
                  ]}
                />
              </Collapsible.Panel>
            </Collapsible.Root>
          </MessageReader>
        </div>
      )}
    </section>
  );
}
