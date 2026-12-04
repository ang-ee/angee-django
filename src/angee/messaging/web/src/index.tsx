export { messageFeedRows, messageFeedWindow, messageFeedRevalidation } from "./message-feed";
import { defineBaseAddon, resourcePageRoutes } from "@angee/app";
import { lazyRouteComponent } from "@tanstack/react-router";
import { Inbox, Mail, MessagesSquare, Reply, Send } from "lucide-react";

import { AccessFollowers } from "./AccessFollowers";
import { enMessagingMessages } from "./i18n";
import { messagingPreviews } from "./previews";
import { channelForm } from "./ChannelForm";
import { messageForm, messageSections } from "./MessageForm";
import { MessagingOverviewContribution } from "./MessagingOverviewContribution";
import type { RecordThreadConversationProps } from "./RecordThreadConversation";
import { RecordChatterPane } from "./RecordChatterPane";
import { FollowRecordChrome } from "./FollowRecordChrome";
import { RecordConversationsGroup } from "./RecordConversationsGroup";
import { RecordConversationPane } from "./RecordConversationPane";
import { THREAD_ATTACHMENT_MODEL, THREAD_CHATTER_EDGE } from "./documents";

export { CHANNEL_MODEL } from "./documents";
export { RecordChatterPane, type RecordChatterPaneProps } from "./RecordChatterPane";
export {
  defineChannelBridgeAddon,
  defineChannelPollBridgeAddon,
  type ChannelBridgeAddonOptions,
  type ChannelConnectAction,
  type ChannelPollBridgeAddonOptions,
  type ChannelRecordAction,
} from "./channel-bridge-addon";
export {
  ChannelPairingAction,
  PairingDialog,
} from "./PairingDialog";
export { usePairingConnect } from "./usePairingConnect";
export { useMessagingT, type MessagingT } from "./i18n";
export {
  ConnectChannelAction,
  type ConnectChannelActionProps,
  type ConnectChannelFields,
  type ConnectChannelParseValues,
  type MutationConnectChannelActionProps,
  type PairingConnectChannelActionProps,
} from "./ConnectChannelAction";

// The reusable record-thread conversation owner (transcript + composer + mark-read
// + live refetch): the record-chatter pane composes it below, and a discuss room
// composes the same one — no second transcript implementation.
export {
  RecordThreadConversation,
  type RecordThreadConversationProps,
  type RecordThreadConversationChrome,
} from "./RecordThreadConversation";
export {
  RecordThreadStream,
  type RecordThreadStreamProps,
  type RecordThreadStreamSource,
  type StreamChildItem,
  type StreamCreateAction,
  type StreamSectionHeading,
} from "./RecordThreadStream";
export {
  ThreadTranscript,
  type ThreadTranscriptProps,
  type ThreadTranscriptReply,
  type TranscriptOrder,
} from "./ThreadTranscript";
// A new email from the channels the viewer may send on; a host renders it in its header.
export { NewMessageAction, type NewMessageActionProps } from "./NewMessageAction";
// A message read like an email: the summary row every message list renders and
// the reader a message's record composes (Messages, Nexus).
export {
  MESSAGE_SUMMARY_FIELDS,
  MessageSummary,
  MessagePaneRow,
  useMessageChannelLabel,
  isStatusUpdate,
  type MessageSummaryData,
} from "./MessageSummary";
export { MessageReader, type MessageReaderProps } from "./MessageReader";
export type { MessageReaderData } from "./documents";

/**
 * The tones of a message's delivery status, scoped to the message's `status` field: an app that
 * shows messages declares them in its `vocabulary` (messaging's own below; Nexus for its inbox).
 * A draft is waiting, not a problem, so it is neutral (the shared word reads amber, as Uncertain
 * does); Failed keeps the shared danger.
 */
export const MESSAGE_STATUS_TONES = { DRAFT: "neutral", QUEUED: "info", SENT: "success", UNCERTAIN: "warning" } as const;

export interface MessagingAddonOptions {
  /** Composer shortcut for this app's Activity comment source. */
  submitKey?: NonNullable<RecordThreadConversationProps["submitKey"]>;
}

/** Configure messaging's app contribution through the existing addon manifest. */
export const defineMessagingAddon = ({ submitKey = "enter" }: MessagingAddonOptions = {}) => defineBaseAddon({
  id: "messaging",
  routes: [
    ...resourcePageRoutes("messaging.messages", "/messaging/messages", lazyRouteComponent(() => import("./MessagesPage"), "MessagesPage"), "messaging.Message"),
    ...resourcePageRoutes("messaging.threads", "/messaging/threads", lazyRouteComponent(() => import("./ThreadsPage"), "ThreadsPage"), "messaging.Thread"),
    ...resourcePageRoutes("messaging.channels", "/messaging/channels", lazyRouteComponent(() => import("./ChannelsPage"), "ChannelsPage"), "messaging.Channel"),
  ],
  menus: {
    messaging: { label: "Messaging", icon: "inbox" },
    // A plain message list. "Inbox" names Nexus's explorer.
    "messaging.messages": { parent: "messaging", label: "Messages", route: "messaging.messages", icon: "inbox", sequence: 10 },
    "messaging.threads": { parent: "messaging", label: "Threads", route: "messaging.threads", icon: "threads", sequence: 20 },
    "messaging.channels": { parent: "messaging", label: "Channels", route: "messaging.channels", icon: "channel", group: "platform" },
  },
  icons: { inbox: Inbox, threads: MessagesSquare, send: Send, reply: Reply, channel: Mail },
  i18n: { messaging: enMessagingMessages },
  // Channel pairing states on the composed status vocabulary: the overview and lists share them.
  statusTones: { paired: "success", logged_out: "danger", duplicate_account: "danger", awaiting_scan: "info", awaiting_password: "warning" },
  // A message's delivery status, scoped to its field: the words are generic, so no global claim.
  vocabulary: [{ app: "messaging", resources: { "messaging.Message": { fields: { status: { tones: MESSAGE_STATUS_TONES } } } } }],
  forms: { "messaging.Channel": channelForm, "messaging.Message": messageForm },
  // An email file (message/rfc822) previews as its message in `PreviewPane`.
  previews: messagingPreviews,
  containers: {
    "iam#access-roles": {
      "messaging.followers": { content: { kind: "people", render: AccessFollowers } },
    },
    // The Channels list's Connect menu: each vendor's child renders ActionTrigger or
    // ConnectChannelAction, with any dialog it opens inside it so focus returns to the menu.
    "messaging.channels#toolbar": {},
    "parties.overview#items": {
      "messaging.channel-health": { sequence: 30, content: <MessagingOverviewContribution /> },
    },
    // Comments and source conversations on the Timeline; Discussion is the record's thread.
    "timeline#kinds": {
      "messaging.comment": { content: { label: "Comments", icon: "comments", tone: "info", verb: "Open in Discussion", target: { tab: "messaging.discussion", focus: "message" } } },
      "messaging.conversation": { content: { label: "Conversations", icon: "channel", tone: "muted", verb: "Open conversation", target: { tab: "messaging.conversation" } } },
    },
    "record#aside": {
      "messaging.conversation": { sequence: 19, content: {
        label: "Conversation", icon: "channel", panelClassName: "p-0", strip: false,
        target: { model: THREAD_ATTACHMENT_MODEL },
        render: (context, selection) => <RecordConversationPane context={context} attachmentId={selection?.target} />,
      } },
      "messaging.discussion": { sequence: 20, content: {
        label: "Discussion", icon: "comments", panelClassName: "p-0",
        when: (context) => context.route?.recordEdges?.includes(THREAD_CHATTER_EDGE) ?? false,
        // A newly targeted message starts with clear scope/search filters.
        render: (context, selection) => <RecordChatterPane key={selection?.target} context={context} selection={selection} submitKey={submitKey} />,
      } },
    },
    // The Message form's own sections, named so an app can hide one under its condition.
    "messaging.Message#sections": messageSections,
    // Follow is a record-header control; what to be told about sits behind the Discussion's overflow.
    "form#chrome": {
      "messaging.follow": { sequence: 30, content: <FollowRecordChrome /> },
    },
    // The conversations a record came from, in the Links tab.
    "related#groups": {
      "messaging.conversations": { sequence: 40, content: {
        label: "Conversations",
        edge: { model: THREAD_ATTACHMENT_MODEL },
        relatedCount: { models: [THREAD_ATTACHMENT_MODEL, "messaging.Thread"] },
        render: (context, label) => <>{label()}<li><RecordConversationsGroup context={context} /></li></>,
      } },
    },
  },

});

const messaging = defineMessagingAddon();

export default messaging;
