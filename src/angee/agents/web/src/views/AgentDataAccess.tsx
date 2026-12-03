import * as React from "react";
import { PrincipalGrants, ShareAccessTarget } from "@angee/iam";
import { useSchemaFieldMetadata } from "@angee/metadata";
import { useAuthoredQuery } from "@angee/refine";
import {
  ActionTrigger, Button, Dialog, ErrorBanner, InlineEmpty, LoadingPanel, SectionHeading, useUiT,
} from "@angee/ui";

import { AGENT_SESSION_MODEL, AgentSessionAccessDocument, type AgentChatView, type AgentSessionAccess } from "../documents";
import { useAgentsT } from "../i18n";

type AccessStatus = NonNullable<AgentSessionAccess["current_view"]> | "NO_SESSION" | "CHECKING" | "FAILED";

const ACCESS_MODELS = [AGENT_SESSION_MODEL, "agents.Agent", "iam.Relationship", "iam.Group"] as const;

function useSessionDataAccess(sessionId: string | null, view?: AgentChatView, grantOffset?: number) {
  const { resources } = useSchemaFieldMetadata();
  const viewModel = view && resources.find((resource) => resource.resourceType === view.type)?.modelLabel;
  const diagnosticView = view?.kind === "dashboard" && !viewModel ? undefined : view;
  const query = useAuthoredQuery(AgentSessionAccessDocument, sessionId ? {
    sessionId,
    ...(diagnosticView ? { view: {
      type: diagnosticView.type, kind: diagnosticView.kind,
      ...(diagnosticView.sqid === undefined ? {} : { sqid: diagnosticView.sqid }),
      ...(diagnosticView.sqids === undefined ? {} : { sqids: diagnosticView.sqids }),
    } } : {}),
    ...(grantOffset === undefined ? {} : { includeGrants: true, grantOffset }),
  } : undefined, {
    enabled: Boolean(sessionId && (diagnosticView || grantOffset !== undefined)),
    dataProviderName: "console",
    errorNotification: false,
    // Only inventory changes offset, and its observer is keyed to one exact session.
    keepPreviousData: grantOffset !== undefined,
    models: viewModel ? [...ACCESS_MODELS, viewModel] : ACCESS_MODELS,
  });
  return { diagnosticView, query };
}

/** A view check runs even for participants who cannot inspect grant inventory or turn activity. */
export function useCurrentViewAccess(sessionId: string | null, view: AgentChatView | undefined, connecting: boolean) {
  const { diagnosticView, query } = useSessionDataAccess(sessionId, view);
  let status: AccessStatus | undefined;
  if (diagnosticView) {
    if (!sessionId) status = connecting ? "CHECKING" : "NO_SESSION";
    else if (query.isFetching || query.isPending) status = "CHECKING";
    else if (query.isError) status = "FAILED";
    else status = query.data?.agent_session_access?.current_view ?? "UNAVAILABLE";
  }
  const verdict = query.isError ? null : query.data?.agent_session_access?.current_view;
  return { status, recordAvailable: verdict === "READABLE" || verdict === "DENIED", retry: () => { void query.refetch(); } };
}

function useViewStatusLabel(status: AccessStatus | undefined, view: AgentChatView | undefined): string | undefined {
  const t = useAgentsT();
  switch (status) {
    case "NO_SESSION": return t("access.noSession");
    case "CHECKING": return t("access.checking");
    case "FAILED": return t("access.failed");
    case "UNAVAILABLE": return t("access.unavailable");
    case "RESTRICTED": return t("access.restricted");
    case "COLLECTION": return t("access.collection");
    case "READABLE": return t(view?.kind === "record" ? "access.readable" : "access.selectionReadable");
    case "DENIED": return t(view?.kind === "record" ? "access.denied" : "access.selectionDenied");
    default: return undefined;
  }
}

/** Keep the access verdict visible beside the current view attachment. */
export function CurrentViewAccessHint({ view, status, buttonRef, onOpen }: {
  view: AgentChatView;
  status: AccessStatus | undefined;
  buttonRef?: React.Ref<HTMLButtonElement>;
  onOpen: () => void;
}): React.ReactNode {
  const t = useAgentsT();
  const label = useViewStatusLabel(status, view);
  return label ? <div className="flex flex-wrap items-center gap-x-2">
    <span role="status" className="text-12 text-fg-muted">{label}</span>
    <Button ref={buttonRef} type="button" variant="ghost" size="sm" onClick={onOpen}>{t("access.title")}</Button>
  </div> : null;
}

export function AgentDataAccessAction({ onOpen }: { onOpen: () => void }): React.ReactElement {
  const t = useAgentsT();
  return <ActionTrigger glyph="auth" onClick={onOpen}>{t("access.title")}</ActionTrigger>;
}

export function AgentDataAccessDialog({ open, onOpenChange, sessionId, agentLabel, view, current, onStart, startFailed, finalFocus }: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  sessionId: string | null;
  agentLabel: string;
  view?: AgentChatView;
  current: ReturnType<typeof useCurrentViewAccess>;
  onStart?: () => void;
  startFailed?: boolean;
  finalFocus?: React.RefObject<HTMLButtonElement | null>;
}): React.ReactElement {
  const t = useAgentsT();
  const uiT = useUiT();
  const label = useViewStatusLabel(current.status, view);
  return <Dialog.Root open={open} onOpenChange={onOpenChange}>
    <Dialog.Portal>
      <Dialog.Backdrop />
      <Dialog.Content size="lg" finalFocus={finalFocus}>
        <Dialog.Header>
          <div className="flex items-center justify-between gap-2">
            <Dialog.Title>{t("access.title")}</Dialog.Title>
            <Dialog.Close />
          </div>
          <Dialog.Description>{t("access.scope", { name: agentLabel })}</Dialog.Description>
        </Dialog.Header>
        <Dialog.Body className="grid gap-4">
          {view && label ? <section className="grid gap-2">
            <SectionHeading label={t("access.currentView")} />
            {current.status === "FAILED" ? <ErrorBanner description={label}
              actions={<Button type="button" size="sm" onClick={current.retry}>{uiT("collection.retry")}</Button>} />
              : <p role="status" className="text-sm text-fg-muted">{label}</p>}
          </section> : null}
          {open && sessionId ? <SessionGrantInventory key={sessionId} sessionId={sessionId}
            agentLabel={agentLabel} view={view} refreshCurrent={current.status ? current.retry : undefined}
            currentViewAvailable={current.recordAvailable} />
            : open && !label ? <InlineEmpty label={t("access.noSession")} /> : null}
          {startFailed ? <ErrorBanner description={t("access.startFailed")} /> : null}
          {open && !sessionId && onStart ? <div>
            <Button type="button" size="sm" variant="primary" onClick={onStart}>{t("chat.newConversation")}</Button>
          </div> : null}
        </Dialog.Body>
      </Dialog.Content>
    </Dialog.Portal>
  </Dialog.Root>;
}

function SessionGrantInventory({ sessionId, agentLabel, view, currentViewAvailable, refreshCurrent }: {
  sessionId: string;
  agentLabel: string;
  view?: AgentChatView;
  currentViewAvailable: boolean;
  refreshCurrent?: () => void;
}): React.ReactElement {
  const t = useAgentsT();
  const uiT = useUiT();
  const [offsets, setOffsets] = React.useState<readonly number[]>([0]);
  const { query } = useSessionDataAccess(sessionId, undefined, offsets.at(-1) ?? 0);
  const access = query.data?.agent_session_access;
  const refresh = () => { refreshCurrent?.(); void query.refetch(); };
  if (query.isError) return <ErrorBanner description={t("access.failed")}
    actions={<Button type="button" size="sm" onClick={refresh}>{uiT("collection.retry")}</Button>} />;
  if (access === null) return <InlineEmpty label={t("access.unavailable")} />;
  const recipient = access ? {
    subject: access.subject, label: agentLabel, type: access.subject_type, relation: access.subject_relation,
  } : undefined;
  const next = access?.next_grant_offset;
  const loading = query.isFetching || query.isPlaceholderData;
  return <>
    {recipient ? <ShareAccessTarget key={JSON.stringify([view?.type, view?.sqid, recipient.subject])}
      recipient={recipient} current={currentViewAvailable && view?.kind === "record" && view.sqid
        ? { type: view.type, id: view.sqid } : undefined} /> : null}
    <section className="grid gap-2">
      <div className="flex items-center justify-between gap-2">
        <SectionHeading label={t("access.inventory")} />
        <Button type="button" variant="ghost" size="sm" disabled={loading} onClick={refresh}>{t("access.refresh")}</Button>
      </div>
      {loading || !access ? <LoadingPanel loadingLabel={t("access.checking")} />
        : access.grants == null ? <InlineEmpty label={t("access.inventoryUnavailable")} />
        : <>
          <p className="text-sm text-fg-muted">{t("access.inventoryDescription")}</p>
          <PrincipalGrants grants={access.grants} fetching={false} recordLabels emptyContent={t("access.noVisibleGrants")} />
        </>}
      {offsets.length > 1 || next != null || query.isPlaceholderData ? (
        <div className="flex justify-end gap-2" aria-busy={loading}>
          <Button type="button" variant="secondary" size="sm" focusableWhenDisabled
            disabled={loading || offsets.length === 1}
            onClick={() => setOffsets((previous) => previous.slice(0, -1))}>{t("access.previousGrants")}</Button>
          <Button type="button" variant="secondary" size="sm" focusableWhenDisabled
            disabled={loading || next == null}
            onClick={() => { if (next != null) setOffsets((previous) => [...previous, next]); }}>{t("access.nextGrants")}</Button>
        </div>
      ) : null}
    </section>
  </>;
}
