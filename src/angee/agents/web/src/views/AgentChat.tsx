import * as React from "react";
import { ShareAccessDialog } from "@angee/iam";
import { holdsPermission, rowPublicId, useModelMetadata, type Row } from "@angee/metadata";
import { ActionMenu, ActionTrigger, Alert, Button, ChatBar, ChatBubble, ChatTypingIndicator, Combobox, ContextBlock, Dialog, DropdownMenu, ErrorBanner, Glyph, InlineEmpty, MessageActions, MessageAttachmentChip, MessageComposer, MessageComposerHint, MessageReasoningFrame, MetaGrid, Select, StatusBadge, StatusDot, Textarea, ToolFallback, textRoleVariants, titleCase, useActionOutcomeMutation, useActionResultRun, useConfirm, useStatusTone, useUiT } from "@angee/ui";
import type { ActionFieldName } from "@angee/gql/console/actions";
import {
  ActionBarPrimitive,
  AssistantRuntimeProvider,
  AttachmentPrimitive,
  ComposerPrimitive,
  MessagePrimitive,
  ThreadPrimitive,
  useAttachment,
  useAuiState,
  useMessage,
  unstable_useThreadMessageIds,
  type ImageMessagePartComponent,
  type ReasoningMessagePartComponent,
  type TextMessagePartComponent,
  type ToolCallMessagePartComponent,
} from "@assistant-ui/react";
import { code } from "@streamdown/code";
import type { Root } from "hast";
import { Streamdown, defaultRehypePlugins } from "streamdown";
import { visit } from "unist-util-visit";

import { useAcpRuntime, type AcpRuntime } from "../useAcpRuntime";
import { configSelectChoices, isSessionToolOption, sessionModelOption, type AcpBooleanOption } from "../acp-client";
import type { AcpSessionCreation, AcpSessionNavigation } from "../acp-session";
import { useAgentsT } from "../i18n";
import { AGENT_MODEL } from "./agent-actions";
import { AgentChooser } from "./AgentChooser";
import { SlashCommandComposer } from "./slash-commands";
import { AgentPermission } from "./AgentPermission";
import { AgentDataAccessAction, AgentDataAccessDialog, CurrentViewAccessHint, useCurrentViewAccess } from "./AgentDataAccess";
import { ToolResultLinks } from "./ToolResultLinks";
import { AGENT_SESSION_MODEL, type AgentChatView, type AgentRosterItem, type McpServerConfig } from "../documents";

/** The selected agent, the view it chats about and the chat surface's presentation inputs. */
export interface AgentChatProps {
  agentId: string;
  draftSurface: string;
  /** A kept-alive conversation cannot own the visible settings dialog while hidden. */
  active?: boolean;
  agentName?: string;
  agentLabel?: string;
  headingRef?: React.Ref<HTMLHeadingElement>;
  view?: AgentChatView;
  presentation?: "panel" | "page";
  welcome?: React.ReactNode;
  /** Additional items in the conversation overflow menu. */
  conversationMenuItems?: React.ReactNode;
  modelHandle?: string;
  agents?: readonly AgentRosterItem[];
  onSelectAgent?: (id: string) => void;
  chooserTriggerRef?: React.Ref<HTMLButtonElement>;
  /** Null is an authoritative fresh session; undefined permits ACP discovery. */
  sessionId?: string | null;
  sessionCwd?: string;
  protocolVersion?: 1 | 2;
  onSessionCreated?: (id: string, origin: AcpSessionCreation, previousId: string | null) => void;
  /** A routed conversation supplies the sessions rail; the ACP runtime owns the session operations. */
  renderSessionNavigation?: (sessions: AcpSessionNavigation) => React.ReactNode;
}

/**
 * Chat with an agent over ACP. The
 * surface is the `@angee/ui` chat primitives: a dense top bar (an agent chooser + a single
 * ⋯ overflow holding conversation actions), streamed markdown replies, and viewer-authorized
 * tool activity, reasoning and sources. `modelHandle` (when known) labels the agent's model in the bar + the
 * Settings dialog.
 *
 * With a roster and selection callback, the bar switches between per-agent chats.
 * The sessions page and record chat use a static label.
 */
export function AgentChat(props: AgentChatProps): React.ReactElement {
  return <AgentChatRuntime key={props.agentId} {...props} />;
}

function AgentChatRuntime(props: AgentChatProps): React.ReactElement {
  const runtimeState = useAcpRuntime({ agentId: props.agentId, draftSurface: props.draftSurface, view: props.view, knownSessionId: props.sessionId, knownSessionCwd: props.sessionCwd,
    protocolVersion: props.protocolVersion, showSessions: props.renderSessionNavigation !== undefined,
    onSessionCreated: props.onSessionCreated });
  return <AssistantRuntimeProvider runtime={runtimeState.runtime}>
    {props.renderSessionNavigation?.(runtimeState.sessions)}
    <AgentChatContent {...props} runtimeState={runtimeState} />
  </AssistantRuntimeProvider>;
}

/** Chat chrome and transcript for the ACP runtime. */
function AgentChatContent({
  agentId,
  active = true,
  agentName,
  agentLabel,
  headingRef,
  view,
  presentation = "panel",
  welcome,
  conversationMenuItems,
  modelHandle,
  agents,
  onSelectAgent,
  chooserTriggerRef,
  renderSessionNavigation,
  runtimeState,
}: AgentChatProps & { runtimeState: AcpRuntime }): React.ReactElement {
  const statusTone = useStatusTone();
  const t = useAgentsT();
  const uiT = useUiT();
  const empty = useAuiState(({ thread }) => thread.isEmpty);
  const page = presentation === "page";
  const placeholder = agentName ? t("chat.namedPlaceholder", { name: agentName }) : t("chat.placeholder");
  const {
    status,
    readOnly,
    operationPending,
    sessionChanging,
    error,
    reconnect,
    sessions,
    sessionRecord,
    sessionClosed,
    canPost,
    canCancel,
    stopping,
    canClose,
    canInspect,
    mcpServers,
    availableCommands,
    imageSupported,
    recordAttached,
    attachRecord,
    clearRecord,
    contextScope,
    renderContext,
  } = runtimeState;
  const effectiveModelHandle = runtimeState.modelHandle || modelHandle;
  const ready = !readOnly && status === "ready";
  const canEdit = canPost && !sessionChanging;
  const nativeSessionId = rowPublicId(sessionRecord);
  const dataAccessVisible = active && !readOnly && sessions.native;
  const accessSessionId = dataAccessVisible ? runtimeState.dataAccessSessionId : null;
  const currentViewAccess = useCurrentViewAccess(accessSessionId, dataAccessVisible ? view : undefined,
    runtimeState.dataAccessSessionPending);
  // The agent's own record (its page, the Sessions page) is not data it needs access to.
  const agentResourceType = useModelMetadata(AGENT_MODEL)?.resource.resourceType;
  const ownAgentView = view?.kind === "record" && view.type === agentResourceType && view.sqid === agentId;
  const accessHintRef = React.useRef<HTMLButtonElement>(null);
  const accessedFromHint = React.useRef(false);
  const [accessDialog, setAccessDialog] = React.useState<{
    sessionId: string | null; starting?: object; awaitingSelection?: boolean; startFailed?: boolean;
  } | null>(null);
  const accessSessionMatches = accessDialog?.sessionId === accessSessionId;
  const accessOpen = dataAccessVisible && accessDialog !== null
    && (accessSessionMatches || accessDialog.starting != null
      || (accessDialog.awaitingSelection === true && runtimeState.dataAccessSessionPending));
  const openAccess = (fromHint = false) => {
    accessedFromHint.current = fromHint;
    setAccessDialog({ sessionId: accessSessionId });
  };
  if (accessDialog && !accessOpen) setAccessDialog(null);
  else if (accessDialog?.awaitingSelection && accessSessionMatches) {
    setAccessDialog({ ...accessDialog, awaitingSelection: false });
  }
  const startAccessSession = sessions.native && sessions.canCreate && sessions.ready && sessions.currentId === null ? () => {
    const starting = {};
    setAccessDialog((current) => current && { ...current, starting, startFailed: false });
    void sessions.create().then((id) => setAccessDialog((current) => current?.starting === starting
      ? { ...current, starting: undefined, sessionId: id, awaitingSelection: id !== null, startFailed: id === null }
      : current));
  } : undefined;
  const accessAgentLabel = agentName ?? agents?.find((agent) => agent.agent_id === agentId)?.agent_name ?? agentLabel ?? t("chat.title");
  const statusLabel = readOnly ? uiT("viewAs.readOnly") : t(`chat.status.${status}`);
  const composerPlaceholder = ready ? (canPost ? placeholder : t("chat.readOnlySession")) : statusLabel;
  const composerRef = React.useRef<HTMLTextAreaElement>(null);
  const permissionCount = React.useRef(0);
  React.useEffect(() => {
    if (permissionCount.current > runtimeState.permissions.length) {
      queueMicrotask(() => composerRef.current?.focus());
    }
    permissionCount.current = runtimeState.permissions.length;
  }, [runtimeState.permissions.length]);

  return (
    <div className="flex h-full min-h-0 flex-col bg-sheet">
      <ChatBar
        start={
          <>
            {agents && onSelectAgent ? (
              <AgentChooser
                agents={agents}
                value={agentId}
                onSelect={onSelectAgent}
                triggerRef={chooserTriggerRef}
                status={status}
                statusLabel={statusLabel}
                modelHandle={effectiveModelHandle}
              />
            ) : (
              <div className="flex min-w-0 items-center gap-2">
                <StatusDot
                  tone={statusTone(status, { closed: "danger" })}
                  label={statusLabel}
                  className={status === "connecting" ? "motion-safe:animate-pulse" : undefined}
                />
                <h2 ref={headingRef} tabIndex={headingRef ? -1 : undefined} className="truncate text-13 font-medium text-fg">
                  {agentLabel || agentName || t("chat.title")}
                  {!page && effectiveModelHandle ? (
                    <span className="font-normal text-fg-muted"> · {effectiveModelHandle}</span>
                  ) : null}
                </h2>
              </div>
            )}
            {/* The single connection live region — re-homes what the dropped status Tag
                announced. Hidden keep-alive instances are display:none, so only the visible
                agent announces its connecting → ready → error transitions. */}
            <span role="status" aria-live="polite" className="sr-only">
              {statusLabel}
            </span>
          </>
        }
        end={<>
          {ready && nativeSessionId && holdsPermission(sessionRecord, "share") ? (
            <SessionShare key={nativeSessionId} sessionId={nativeSessionId} record={sessionRecord} />
          ) : null}
          <ActionMenu label={null} aria-label={t("chat.conversationOptions")}
            glyph="more-horizontal" size="iconSm" align="end">
            {!renderSessionNavigation && sessions.canCreate && <>
              <NewConversationAction sessions={sessions} />
              <DropdownMenu.Separator />
            </>}
            {nativeSessionId && canClose ? (
              <CloseSessionAction sessionId={nativeSessionId} disabled={operationPending} onClosed={sessions.refresh} />
            ) : null}
            {dataAccessVisible ? <>
              <AgentDataAccessAction onOpen={() => openAccess()} />
              <AgentDataAccessDialog open={accessOpen}
                onOpenChange={(open) => { if (open) openAccess(); else setAccessDialog(null); }}
                sessionId={accessSessionMatches ? accessSessionId : null}
                agentLabel={accessAgentLabel} view={view} current={currentViewAccess}
                onStart={operationPending ? undefined : startAccessSession} startFailed={accessDialog?.startFailed}
                finalFocus={accessedFromHint.current ? accessHintRef : undefined} />
            </> : null}
            {active ? <SessionSettingsAction
              modelHandle={effectiveModelHandle}
              view={canInspect ? view : undefined}
              mcpServers={canInspect ? mcpServers : undefined}
              contextScope={contextScope}
              renderContext={renderContext}
              configuration={runtimeState}
            /> : null}
            <ActionTrigger glyph="link" onClick={reconnect} disabled={operationPending}>
              {t("chat.reconnect")}
            </ActionTrigger>
            {conversationMenuItems}
          </ActionMenu>
        </>}
      />
      {error !== null ? <ErrorBanner description={error} className="m-3" /> : null}
      <ThreadPrimitive.Root className={page ? "flex min-h-0 flex-1 flex-col items-center px-4 pb-6 sm:px-8" : "flex min-h-0 flex-1 flex-col"}>
        <div className={page ? `relative flex min-h-0 w-full max-w-3xl flex-col ${empty ? "mt-auto flex-none" : "flex-1"}` : "relative flex min-h-0 flex-1 flex-col"}>
          <ThreadPrimitive.Viewport autoScroll className={page ? "min-h-0 flex-1 space-y-6 overflow-y-auto px-1 py-6" : "min-h-0 flex-1 space-y-3 overflow-y-auto p-3"}>
            <ThreadPrimitive.Empty>
              {welcome ?? <InlineEmpty label={t("chat.empty")} />}
            </ThreadPrimitive.Empty>
            {readOnly && sessions.native ? null : <Transcript layout={page ? "conversation" : "bubbles"} />}
            {canInspect && runtimeState.permissions.map((permission) => (
              <AgentPermission key={permission.id} permission={permission} answer={runtimeState.answerPermission} />
            ))}
          </ThreadPrimitive.Viewport>
          <ThreadPrimitive.ScrollToBottom asChild>
            <Button type="button" variant="secondary" size="iconSm" aria-label={t("chat.scrollToBottom")}
              className="absolute bottom-3 right-3 z-10 rounded-full data-[disabled]:pointer-events-none data-[disabled]:opacity-0">
              <Glyph name="arrow-down" />
            </Button>
          </ThreadPrimitive.ScrollToBottom>
        </div>
        {dataAccessVisible && view && !ownAgentView ? <div className={page ? "w-full max-w-3xl empty:hidden" : "px-3 empty:hidden"}>
          <CurrentViewAccessHint view={view} status={currentViewAccess.status} buttonRef={accessHintRef} onOpen={() => openAccess(true)} />
        </div> : null}
        <SlashCommandComposer commands={canEdit ? availableCommands : []} className={page ? `w-full max-w-3xl ${empty ? "mb-auto" : "mt-3"}` : undefined}>
          <ComposerPrimitive.Root className={page ? "rounded-2xl border border-border-subtle bg-sheet p-4 shadow-sm focus-within:focus-ring" : "border-t border-border-subtle p-3"}>
            <MessageComposer
              input={
                <ComposerPrimitive.Input
                  ref={composerRef}
                  render={<Textarea size={page ? "lg" : "md"} presentation={page ? "document" : undefined} resize="none"
                    // The page composer box owns the single focus ring (focus-within); the field draws none.
                    className={page ? "px-0 focus:[box-shadow:none] focus-visible:[box-shadow:none]" : undefined} />}
                  rows={3}
                  placeholder={sessionClosed ? undefined : composerPlaceholder}
                  aria-label={placeholder}
                  disabled={!canEdit}
                />
              }
              attachments={
                <>
                  {view && canEdit ? <RecordAttachmentChip
                    attached={recordAttached}
                    attachRecord={attachRecord}
                    clearRecord={clearRecord}
                    contextScope={contextScope}
                    renderContext={renderContext}
                  /> : null}
                  <ComposerPrimitive.Attachments>
                    {() => <ComposerImageAttachment readOnly={!canEdit} />}
                  </ComposerPrimitive.Attachments>
                </>
              }
              hint={sessionClosed ? <span role="status">{t("chat.closedSession")}</span> : <MessageComposerHint />}
              actions={
                <>
                  {imageSupported && canEdit ? (
                    <ComposerPrimitive.AddAttachment asChild>
                      <Button type="button" variant="ghost" size="iconSm" aria-label={t("chat.attach")}>
                        <Glyph name="attachment" />
                      </Button>
                    </ComposerPrimitive.AddAttachment>
                  ) : null}
                  <ThreadPrimitive.If running={runtimeState.protocolVersion === 2 ? undefined : false}>
                    <ComposerPrimitive.Send asChild disabled={!canEdit || operationPending}>
                      <Button type="submit" variant="primary" size="sm">{t("chat.send")}</Button>
                    </ComposerPrimitive.Send>
                  </ThreadPrimitive.If>
                  <ThreadPrimitive.If running>
                    <ComposerPrimitive.Cancel asChild disabled={!canCancel}>
                      <Button type="button" variant="danger" size="sm" loading={stopping} loadingText={t("chat.stopping")}>
                        {t("chat.stop")}
                      </Button>
                    </ComposerPrimitive.Cancel>
                  </ThreadPrimitive.If>
                </>
              }
            />
          </ComposerPrimitive.Root>
        </SlashCommandComposer>
      </ThreadPrimitive.Root>
    </div>
  );
}

function SessionShare({ sessionId, record }: { sessionId: string; record: Row | null }): React.ReactElement {
  const [open, setOpen] = React.useState(false);
  return <ShareAccessDialog resource={AGENT_SESSION_MODEL} targetIds={[sessionId]} record={record}
    open={open} onOpenChange={setOpen} />;
}

function CloseSessionAction({ sessionId, disabled, onClosed }: {
  sessionId: string; disabled: boolean; onClosed: () => void;
}): React.ReactElement {
  const t = useAgentsT();
  const confirm = useConfirm();
  const settle = useActionResultRun();
  const [close, state] = useActionOutcomeMutation<ActionFieldName>("close_agent_session", {
    invalidateModels: [AGENT_SESSION_MODEL], errorNotification: false,
  });
  return <ActionTrigger glyph="archive" disabled={disabled || state.fetching} onClick={async () => {
    if (!await confirm({ title: t("chat.closeTitle"), confirm: t("chat.closeConversation") })) return;
    const outcome = await settle(() => close(sessionId));
    if (outcome?.ok) onClosed();
  }}>{t("chat.closeConversation")}</ActionTrigger>;
}

function NewConversationAction({ sessions }: { sessions: AcpSessionNavigation }): React.ReactElement {
  const t = useAgentsT();
  const running = useAuiState(({ thread }) => thread.isRunning);
  return <ActionTrigger glyph="plus" disabled={!sessions.ready || running} onClick={() => { void sessions.create(); }}>
    {t("chat.newConversation")}
  </ActionTrigger>;
}

/** Native id scopes survive session replacement and message-id reconciliation. */
const TranscriptLayout = React.createContext<"bubbles" | "conversation">("bubbles");

/** The runtime's messages, shared by live chat and recorded conversations. */
export function Transcript({ layout }: { layout: "bubbles" | "conversation" }): React.ReactElement {
  const ids = unstable_useThreadMessageIds();
  return <TranscriptLayout.Provider value={layout}>{ids.map((id) => <ThreadPrimitive.Unstable_MessageById key={id} messageId={id}
    components={{ UserMessage, AssistantMessage }} />)}</TranscriptLayout.Provider>;
}

/** One user message: a right-aligned bubble of plain text and any inline images sent with it. */
function UserMessage(): React.ReactElement {
  const layout = React.useContext(TranscriptLayout);
  const failed = useMessage((message) => message.metadata.custom.acpDeliveryFailed === true);
  const t = useAgentsT();
  return (
    <MessagePrimitive.Root className="mb-3">
      <ChatBubble role="user" layout={layout}>
        <MessagePrimitive.Parts components={{ Text: PlainText, Image: UserImagePart }} />
        {failed ? <Alert tone="danger">{t("chat.responseFailed")}</Alert> : null}
      </ChatBubble>
    </MessagePrimitive.Root>
  );
}

const UserImagePart: ImageMessagePartComponent = ({ image, filename }) => (
  <img src={image} alt={filename ?? ""} className="max-h-40 rounded-6" />
);

/** A pending composer image attachment. `SimpleImageAttachmentAdapter` only fills the data-URL
 *  `content` on send, so the preview comes from the pending `file` itself (read via assistant-ui's
 *  `useAttachment`) turned into an object URL. When a file is present it renders a real thumbnail
 *  with an overlaid remove control; it falls back to the labelled chip for any future non-image
 *  (file) adapter. The `display:contents` root supplies the attachment context without adding a box. */
function ComposerImageAttachment({ readOnly }: { readOnly: boolean }): React.ReactElement {
  const t = useAgentsT();
  const file = useAttachment((a) => a.file);
  const name = useAttachment((a) => a.name);
  const previewUrl = useObjectUrl(file);
  return (
    <AttachmentPrimitive.Root className="contents">
      {previewUrl !== null ? (
        <div className="relative">
          <img src={previewUrl} alt={name} title={name} className="h-12 w-12 rounded-6 object-cover" />
          {!readOnly && <AttachmentPrimitive.Remove asChild>
            <Button type="button" variant="secondary" size="iconSm" aria-label={t("chat.removeAttachment")}
              className="absolute -right-1 -top-1 rounded-full">
              <Glyph name="x" />
            </Button>
          </AttachmentPrimitive.Remove>}
        </div>
      ) : (
        <MessageAttachmentChip
          icon={<Glyph name="attachment" className="h-3 w-3" />}
          remove={readOnly ? undefined : (
            <AttachmentPrimitive.Remove asChild>
              <Button type="button" variant="ghost" size="iconSm" aria-label={t("chat.removeAttachment")}>
                <Glyph name="x" />
              </Button>
            </AttachmentPrimitive.Remove>
          )}
        >
          <AttachmentPrimitive.Name />
        </MessageAttachmentChip>
      )}
    </AttachmentPrimitive.Root>
  );
}

/** Hold a live object URL for a `File`, revoking the previous one on change/unmount. Returns null
 *  when no file is present. Owns the `createObjectURL`/`revokeObjectURL` lifecycle so the preview
 *  never leaks a blob URL. */
function useObjectUrl(file: File | undefined): string | null {
  const [url, setUrl] = React.useState<string | null>(null);
  React.useEffect(() => {
    if (file === undefined) {
      setUrl(null);
      return;
    }
    const objectUrl = URL.createObjectURL(file);
    setUrl(objectUrl);
    return () => URL.revokeObjectURL(objectUrl);
  }, [file]);
  return url;
}

/**
 * The runtime owns automatic attachment, consumption and manual toggles for both
 * protocol carriers. Compose the shared attachment chip and reattach button here;
 * native image attachments retain their own adapter and lifecycle.
 *
 * When attached it shows a chip whose label opens an inspector (the freshly rendered
 * `<system_context>`) and whose remove control clears the record; when cleared it shows a button
 * to re-attach the current view.
 */
function RecordAttachmentChip({
  attached,
  attachRecord,
  clearRecord,
  contextScope,
  renderContext,
}: {
  attached: boolean;
  attachRecord: () => void;
  clearRecord: () => void;
  contextScope?: string;
  renderContext: () => Promise<string>;
}): React.ReactElement {
  const t = useAgentsT();
  const [open, setOpen] = React.useState(false);
  React.useEffect(() => {
    if (!contextScope) setOpen(false);
  }, [contextScope]);

  if (!attached) {
    return <Button type="button" size="sm" variant="ghost" onClick={attachRecord}>{t("chat.attachView")}</Button>;
  }

  return (
    <>
      <MessageAttachmentChip
        icon={<Glyph name="file" className="h-3 w-3" />}
        onClick={contextScope ? () => setOpen(true) : undefined}
        remove={
          <Button type="button" variant="ghost" size="iconSm" onClick={clearRecord} aria-label={t("chat.removeAttachment")}>
            <Glyph name="x" />
          </Button>
        }
      >
        {t("chat.viewAttachment")}
      </MessageAttachmentChip>
      <Dialog.Root open={Boolean(contextScope) && open} onOpenChange={setOpen}>
        <Dialog.Portal>
          <Dialog.Backdrop />
          <Dialog.Content>
            <Dialog.Header><Dialog.Title>{t("chat.context")}</Dialog.Title></Dialog.Header>
            <Dialog.Body>
              {open && contextScope ? <ContextPreview key={contextScope} label={t("chat.inspectContext")} renderContext={renderContext} /> : null}
            </Dialog.Body>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
    </>
  );
}

/** The assistant reply, its execution activity and its copy action. */
function AssistantMessage(): React.ReactElement {
  const t = useAgentsT();
  const layout = React.useContext(TranscriptLayout);
  const failed = useMessage((message) => message.metadata.custom.acpTurnFailed === true);
  // Only a turn with nothing to show yet counts as waiting; streaming or tool work is progress.
  const empty = useMessage((message) => message.content.length === 0);
  const running = useAuiState(({ message, thread }) => message.status?.type === "running"
    // A queued prompt can add a native placeholder after the actual foreground reply.
    && (!message.metadata.isOptimistic || !thread.messages.some((entry) =>
      entry.role === "assistant" && !entry.metadata.isOptimistic && entry.status.type === "running")));
  return (
    <MessagePrimitive.Root className="group mb-3">
      <ChatBubble role="assistant" layout={layout}>
        <MessagePrimitive.Parts
          components={{ Text: AssistantText, Reasoning: AssistantReasoning, tools: { Fallback: ToolPart } }}
        />
        {failed ? <StatusBadge value="failed" className="self-start" >{t("chat.failed")}</StatusBadge> : null}
        {running ? (empty ? <TurnProgress /> : <ChatTypingIndicator />) : null}
      </ChatBubble>
      <MessageActions align="start">
        <ActionBarPrimitive.Root>
          <ActionBarPrimitive.Copy asChild>
            <Button type="button" variant="ghost" size="iconSm" aria-label={t("chat.copy")}>
              <Glyph name="copy" />
            </Button>
          </ActionBarPrimitive.Copy>
        </ActionBarPrimitive.Root>
      </MessageActions>
    </MessagePrimitive.Root>
  );
}

const SLOW_TURN_SECONDS = 10;
const STALLED_TURN_SECONDS = 90;

/** The running turn's indicator: elapsed time once it is slow, then a clear notice once it looks stuck.
 *  It never settles the turn itself; the runtime still owns completion, Stop and Reconnect. */
function TurnProgress(): React.ReactElement {
  const t = useAgentsT();
  const [elapsed, setElapsed] = React.useState(0);
  React.useEffect(() => {
    const started = Date.now();
    const timer = setInterval(() => setElapsed(Math.floor((Date.now() - started) / 1000)), 1000);
    return () => clearInterval(timer);
  }, []);
  return <div className="flex flex-col gap-2">
    <div className="flex items-center gap-2">
      <ChatTypingIndicator />
      {elapsed >= SLOW_TURN_SECONDS ? <span className={textRoleVariants({ role: "caption" })}>{t("chat.waitingFor", { seconds: elapsed })}</span> : null}
    </div>
    {elapsed >= STALLED_TURN_SECONDS ? <Alert tone="warning">{t("chat.turnStalled")}</Alert> : null}
  </div>;
}

const PlainText: TextMessagePartComponent = ({ text }) => (
  <span className="whitespace-pre-wrap">{text}</span>
);

/** An empty destination is a label, so leave it as formatted prose. */
function rehypePlaceholderLinks() {
  return (tree: Root) => {
    visit(tree, "element", (node) => {
      const href = node.properties.href;
      if (node.tagName !== "a" || (href !== "#" && href !== "")) return;
      node.tagName = "span";
      node.properties = {};
    });
  };
}

type RehypePlugin = (typeof defaultRehypePlugins)[string];

function requiredPluginPair(name: string) {
  const entry = defaultRehypePlugins[name];
  if (
    !Array.isArray(entry)
    || entry.length !== 2
    || typeof entry[0] !== "function"
    || typeof entry[1] !== "object"
    || entry[1] === null
    || Array.isArray(entry[1])
  ) {
    throw new Error(`Streamdown's ${name} plugin must be a [function, options] pair.`);
  }
  return entry;
}

// The library ships `harden` as [plugin, defaults]. Keep its link policy and take
// away images: a reply is untrusted text, and an image address can carry what the
// agent has read to another host with no click.
const [sanitize, sanitizeDefaults] = requiredPluginPair("sanitize");
const sanitizeTagNames = sanitizeDefaults.tagNames;
if (!Array.isArray(sanitizeTagNames) || !sanitizeTagNames.every((name) => typeof name === "string")) {
  throw new Error("Streamdown's sanitize options must declare tagNames.");
}
const sanitizeAttributes = sanitizeDefaults.attributes;
if (typeof sanitizeAttributes !== "object" || sanitizeAttributes === null || Array.isArray(sanitizeAttributes)) {
  throw new Error("Streamdown's sanitize options must declare attributes.");
}
const [harden, hardenDefaults] = requiredPluginPair("harden");
const raw = defaultRehypePlugins.raw;
if (raw === undefined) throw new Error("Streamdown's raw plugin is missing.");
const assistantRehypePlugins: RehypePlugin[] = [
  raw,
  [sanitize, {
    ...sanitizeDefaults,
    tagNames: sanitizeTagNames.filter((name) => name !== "picture" && name !== "source"),
    attributes: { ...sanitizeAttributes, picture: [], source: [] },
  }],
  rehypePlaceholderLinks,
  [harden, {
    defaultOrigin: hardenDefaults.defaultOrigin,
    allowedLinkPrefixes: hardenDefaults.allowedLinkPrefixes,
    allowedProtocols: hardenDefaults.allowedProtocols,
    linkBlockPolicy: hardenDefaults.linkBlockPolicy,
    allowedImagePrefixes: [],
    allowDataImages: false,
    imageBlockPolicy: "indicator",
    blockedImageClass: "inline-block rounded bg-muted px-3 py-1 text-sm text-muted-foreground",
    blockedLinkClass: "text-muted-foreground",
  }],
];

const AssistantText: TextMessagePartComponent = ({ text }) => (
  <Streamdown
    parseIncompleteMarkdown
    plugins={{ code }}
    rehypePlugins={assistantRehypePlugins}
    lineNumbers={false}
    className="text-13 leading-relaxed"
  >
    {text}
  </Streamdown>
);

const AssistantReasoning: ReasoningMessagePartComponent = ({ text }) =>
  text.trim() ? <MessageReasoningFrame>{text}</MessageReasoningFrame> : null;

const ToolPart: ToolCallMessagePartComponent<{ status: string; outcome: "unknown" | null; input: unknown; sources: unknown }, unknown> = ({ toolName, args, result, isError }) => {
  const t = useAgentsT();
  const layout = React.useContext(TranscriptLayout);
  const { status: toolStatus, outcome, input, sources } = args;
  const settled = useAuiState(({ message: { status } }) =>
    status?.type === "incomplete" || (status?.type === "complete" && status.reason === "stop"));
  const interrupted = settled && (toolStatus === "pending" || toolStatus === "in_progress");
  const label = outcome === "unknown" ? t("chat.toolUnknown") : interrupted ? t("chat.toolInterrupted") : titleCase(toolStatus);
  return (
    <>
      <ToolFallback density={layout === "conversation" ? "quiet" : "card"} toolName={toolName || t("chat.tool")} status={label} input={input} result={result} isError={isError} />
      {toolStatus === "completed" ? <ToolResultLinks sources={sources} /> : null}
    </>
  );
};

type SessionConfiguration = Pick<AcpRuntime, "configOptions" | "configDisabled" | "configError" | "setConfigOption" | "sessions">;

/** Conversation settings and rendered context belong to the visible chat. */
function SessionSettingsAction({
  modelHandle,
  view,
  mcpServers,
  contextScope,
  renderContext,
  configuration,
}: {
  modelHandle?: string;
  view?: AgentChatView;
  mcpServers?: Record<string, McpServerConfig>;
  contextScope?: string;
  renderContext: () => Promise<string>;
  configuration: SessionConfiguration;
}): React.ReactElement {
  const t = useAgentsT();
  const [open, setOpen] = React.useState(false);
  return (
    <>
      <ActionTrigger glyph="settings" onClick={() => setOpen(true)}>{t("chat.settings")}</ActionTrigger>
      <Dialog.Root open={open} onOpenChange={setOpen}>
        <Dialog.Portal>
          <Dialog.Backdrop />
          <Dialog.Content>
            <Dialog.Header><Dialog.Title>{t("chat.settings")}</Dialog.Title></Dialog.Header>
            <Dialog.Body>
              <SessionInfo
                modelHandle={modelHandle}
                view={view}
                mcpServers={mcpServers}
                contextScope={open ? contextScope : undefined}
                renderContext={renderContext}
                configuration={configuration}
              />
            </Dialog.Body>
          </Dialog.Content>
        </Dialog.Portal>
      </Dialog.Root>
    </>
  );
}

/** The settings dialog body, driven by the options advertised for this session. */
function SessionInfo({
  modelHandle,
  view,
  mcpServers,
  contextScope,
  renderContext,
  configuration,
}: {
  modelHandle?: string;
  view?: AgentChatView;
  mcpServers?: Record<string, McpServerConfig>;
  contextScope?: string;
  renderContext: () => Promise<string>;
  configuration: SessionConfiguration;
}): React.ReactElement {
  const t = useAgentsT();
  const { configOptions, configDisabled, configError, setConfigOption, sessions } = configuration;
  const sessionId = sessions.currentId;
  const model = sessionModelOption(configOptions);
  const choices = model ? configSelectChoices(model) : [];
  const tools = React.useMemo(() => configOptions.filter(isSessionToolOption), [configOptions]);
  const servers = Object.keys(mcpServers ?? {});
  return (
    <div className="space-y-3">
      {configError ? <ErrorBanner description={configError} /> : null}
      <MetaGrid rows={[
        [t("chat.model"), sessionId && model && choices.some((choice) => choice.value !== model.currentValue) ? (
          <Select aria-label={t("chat.model")} value={model.currentValue} disabled={configDisabled} placeholder={modelHandle || "—"}
            options={choices.map(({ value, name }) => ({ value, label: name }))}
            onValueChange={(value) => setConfigOption(sessionId, model.id, value)} />
        ) : modelHandle || "—"],
        ...(sessionId && tools.length ? [[t("chat.sessionTools"), <SessionToolPicker key={sessionId} options={tools}
          disabled={configDisabled} onToggle={(id, enabled) => setConfigOption(sessionId, id, enabled)} />] as const] : []),
        ...(view ? [[t("chat.viewLabel"), t("chat.viewOf", { kind: titleCase(view.kind), type: view.type })] as const] : []),
        ...(mcpServers ? [[t("chat.mcpServers"), servers.length === 0 ? "—" : servers.join(", ")] as const] : []),
      ]} />
      {contextScope ? <ContextPreview key={contextScope} label={t("chat.context")} renderContext={renderContext} /> : null}
    </div>
  );
}

/** The options keep their acknowledged values while an individual toggle is in flight. */
function SessionToolPicker({ options, disabled, onToggle }: {
  options: readonly AcpBooleanOption[];
  disabled: boolean;
  onToggle: (id: string, enabled: boolean) => void;
}): React.ReactElement {
  const t = useAgentsT();
  const enabled = React.useMemo(() => options.filter((option) => option.currentValue), [options]);
  return <Combobox.Root<AcpBooleanOption, true> multiple items={options} value={enabled}
    itemToStringLabel={toolOptionLabel} isItemEqualToValue={sameToolOption}
    onValueChange={(next, details) => {
      if (details.reason !== "item-press") return;
      details.cancel();
      if (disabled) return;
      const ids = new Set(next.map((option) => option.id));
      const changed = options.find((option) => option.currentValue !== ids.has(option.id));
      if (changed) onToggle(changed.id, ids.has(changed.id));
    }}>
    <Combobox.Trigger disabled={disabled} aria-label={t("chat.chooseTools")}>
      {t("chat.chooseTools")}
      <Combobox.Icon />
    </Combobox.Trigger>
    <Combobox.Popup>
      <Combobox.Search aria-label={t("chat.searchTools")} />
      <Combobox.Empty>{t("chat.noMatchingTools")}</Combobox.Empty>
      <Combobox.List>{(option: AcpBooleanOption) => (
        <Combobox.Item key={option.id} value={option} disabled={disabled}>
          <Combobox.ItemText>{option.name}</Combobox.ItemText>
          <Combobox.ItemIndicator />
        </Combobox.Item>
      )}</Combobox.List>
    </Combobox.Popup>
  </Combobox.Root>;
}

function toolOptionLabel(option: AcpBooleanOption): string {
  return option.name;
}

function sameToolOption(left: AcpBooleanOption, right: AcpBooleanOption): boolean {
  return left.id === right.id;
}

/** The visible inspector is keyed to one permitted view and session. */
function ContextPreview({ label, renderContext }: { label: string; renderContext: () => Promise<string> }): React.ReactElement {
  const t = useAgentsT();
  const [result, setResult] = React.useState<{ content: string } | { failed: true } | null>(null);
  React.useEffect(() => {
    let active = true;
    void renderContext().then((content) => {
      if (active) setResult({ content });
    }, () => {
      if (active) setResult({ failed: true });
    });
    return () => {
      active = false;
    };
  }, [renderContext]);
  if (result && "failed" in result) return <ErrorBanner description={t("chat.contextFailed")} />;
  return <ContextBlock label={label}>{result ? result.content || t("chat.contextEmpty") : t("chat.contextLoading")}</ContextBlock>;
}
