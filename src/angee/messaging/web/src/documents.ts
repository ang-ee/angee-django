import { graphql, type DocumentType } from "@angee/gql/console";

/** many_actions retains each selected row's revision and outcome. */
export const SendHeldDraftsDocument = graphql(`
  mutation MessagingSendHeldDrafts($selection: [ActionSelectionInput!]!) {
    send_held_drafts(selection: $selection) { id ok message code }
  }
`);
export const DiscardHeldDraftsDocument = graphql(`
  mutation MessagingDiscardHeldDrafts($selection: [ActionSelectionInput!]!) {
    discard_held_drafts(selection: $selection) { id ok message code }
  }
`);

/** The model every messaging-owned channel surface binds to. */
export const CHANNEL_MODEL = "messaging.Channel";
/** The edge a record carries its chatter and source conversations through. */
export const THREAD_ATTACHMENT_MODEL = "messaging.ThreadAttachment";
/** The `recordEdges` entry of a type that keeps chatter: the edge's chatter role, which only threaded models carry. */
export const THREAD_CHATTER_EDGE = `${THREAD_ATTACHMENT_MODEL}:chatter`;

// Messaging-owned read dependencies and mutation invalidation keys. The shared
// useRecordThreadQuery also observes the parent record's ledger refreshes.
export const READ_MODELS = [
  "parties.Handle",
  "messaging.Thread",
  THREAD_ATTACHMENT_MODEL,
  "messaging.Message",
  "messaging.ThreadFollower",
  "messaging.ThreadNotification",
  "messaging.Reaction",
  "messaging.MessageStar",
] as const;

/** Typed projection rendered by the Message record's structural parts list. */
export const MessagingPartListRow = graphql(`
  fragment MessagingPartListRow on PartType {
    id
    position
    role
    type
    disposition
    name
    cid
    parent_part { id }
    fragment { id kind hash text part_count message_count }
    file { id filename title }
  }
`);

/** Structural content is read through its message, never a cross-record parts list. */
export const MessagePartsDocument = graphql(`
  query MessagingMessageParts($id: String!) {
    messages(where: { id: { _eq: $id } }, limit: 1) {
      id
      parts { ...MessagingPartListRow }
    }
  }
`);

/** Reopenable live-channel pairing state; updates ride channelChanged. */
export const ChannelPairing = graphql(`
  query ChannelPairing($id: ID!) {
    channel_pairing(id: $id) {
      state
      qr
      message
      can_skip
      account_label
      duplicate_channel_name
    }
  }
`);

/** Bounded health summary for the Parties overview contribution. */
export const MessagingChannelHealth = graphql(`
  query MessagingChannelHealth($limit: Int!) {
    channels(order_by: [{ display_name: asc }], limit: $limit) {
      id
      display_name
      backend_class
      pairing_state
      sync_stage
      last_sync_completed_at
      sync_error
    }
    channels_aggregate {
      aggregate {
        count
      }
    }
  }
`);

/** Shared projections keep domain reads small and preserve their authorization surface. */
export const MessageSenderFields = graphql(`
  fragment MessageSenderFields on HandleType {
    id
    display_name
    value
    party_link_confirmed
    avatar { id url }
    party { id display_name display_avatar { id url } }
    merged_into { id party_link_confirmed party { id display_name display_avatar { id url } } }
  }
`);

export const MessagePartFields = graphql(`
  fragment MessagePartFields on PartType {
    id
    name
    type
    position
    role
    disposition
    cid
    parent_part { id type }
    fragment { id text }
    file {
      id
      filename
      content_hash
      title
      size_bytes
      url
      mime_type { mime_type label }
    }
  }
`);

/** One level of actor-readable reply context, shared by readers and transcripts. */
export const MessageReplyFields = graphql(`
  fragment MessageReplyFields on MessageType {
    id
    preview
    message_type
    sender { ...MessageSenderFields }
    thread { id modality }
  }
`);

/** What `MessageReader` presents: the envelope, reply context, body parts and files. */
export const MessageReaderFields = graphql(`
  fragment MessageReaderFields on MessageType {
    id
    platform
    thread { id modality }
    channel { id display_name }
    title
    preview
    sent_at
    created_at
    starred
    sender { ...MessageSenderFields }
    reply_to { ...MessageReplyFields }
    recipients {
      id
      role
      handle { ...MessageSenderFields }
    }
    parts { ...MessagePartFields }
  }
`);

/** One actor-readable message for its record page and peeks. */
export const MessageReaderDocument = graphql(`
  query MessagingMessageReader($id: String!) {
    messages(where: { id: { _eq: $id } }, limit: 1) {
      ...MessageReaderFields
    }
  }
`);

export const SetMessageStarredDocument = graphql(`
  mutation MessagingSetMessageStarred($id: ID!, $starred: Boolean!) {
    set_inbox_message_starred(id: $id, starred: $starred) {
      id
      starred
    }
  }
`);

export const ReactionGroupFields = graphql(`
  fragment ReactionGroupFields on MessageReactionGroupType {
    reaction
    count
    self_reacted
    handles { id display_name value }
  }
`);

export const RecordReactionGroupFields = graphql(`
  fragment RecordReactionGroupFields on RecordMessageReactionGroupType {
    reaction
    count
    self_reacted
    handles { id display_name value }
  }
`);

export const MessageFeedWindowFields = graphql(`
  fragment MessageFeedWindowFields on MessageFeedPage {
    count
    older_cursor
    has_older
    has_more_in_window
    has_older_than_through
  }
`);

export const RecordThreadSummaryFields = graphql(`
  fragment RecordThreadSummaryFields on RecordThreadType {
    id
    title { text }
    message_count
    last_message_at
  }
`);

export const RecordUserFields = graphql(`
  fragment RecordUserFields on UserType { id username display_name }
`);

// One owner for the record-feed message selection: the four operations that
// return a full chatter message (the thread read + post/update/delete payloads)
// spread this fragment instead of repeating the field set. `can_edit`/`can_delete`
// are server-resolved capabilities (rebac + mail rules) the feed reads directly —
// never a client heuristic. The client-preset resolves the fragment by name.
export const RecordMessageFields = graphql(`
  fragment RecordMessageFields on RecordMessageType {
    id
    preview
    direction
    status
    starred
    needaction
    message_type
    can_edit
    can_delete
    can_trash
    author_label
    is_self
    is_reply
    edited_at
    sender {
      id
      display_name
      value
    }
    reply_to {
      id
      preview
      message_type
      subtype {
        key
        name
        description
      }
    }
    subtype {
      key
      name
      description
    }
    sent_at
    created_at
    reaction_groups {
      ...RecordReactionGroupFields
    }
    parts {
      ...MessagePartFields
    }
  }
`);

// One projection for the transcript's window reads and authoritative retained-ID
// revalidation. Messaging owns the total order and opaque fixed-window cursors.
// A row written here and going out shows its delivery: status, when it is due to go
// out or be retried, and the attempts made (`is_locally_written` with `direction`).
export const TranscriptMessageFields = graphql(`
  fragment TranscriptMessageFields on MessageType {
    id
    channel { id display_name }
    feed_order_key
    direction
    preview
    reply_to { ...MessageReplyFields }
    message_type
    status
    is_locally_written
    scheduled_at
    delivery_attempts
    sent_at
    created_at
    sender {
      ...MessageSenderFields
    }
    parts {
      ...MessagePartFields
    }
    reaction_groups {
      ...ReactionGroupFields
    }
  }
`);

export const ThreadTranscriptDocument = graphql(`
  query MessagingThreadTranscript(
    $threadId: ID!
    $limit: Int!
    $beforeCursor: String
    $throughCursor: String
    $afterCursor: String
    $anchor: String! = ""
    $allCopies: Boolean! = false
  ) {
    thread_message_feed(
      thread_id: $threadId
      all_copies: $allCopies
      before_cursor: $beforeCursor
      through_cursor: $throughCursor
      after_cursor: $afterCursor
      anchor: $anchor
      limit: $limit
    ) {
      ...MessageFeedWindowFields
      newer_cursor has_newer has_newer_than_before
      messages {
        ...TranscriptMessageFields
      }
    }
  }
`);

export const ThreadTranscriptRevalidateDocument = graphql(`
  query MessagingThreadTranscriptRevalidate($threadId: ID!, $ids: [ID!]!, $allCopies: Boolean! = false, $anchor: String! = "") {
    thread_message_feed_revalidate(thread_id: $threadId, ids: $ids, all_copies: $allCopies, anchor: $anchor) {
      messages {
        ...TranscriptMessageFields
      }
      absent_ids
    }
  }
`);

/**
 * The channels the viewer may send a new email on (the server's `sendable` filter), at
 * most two: enough to tell none (no New message), exactly one (the dialog's channel,
 * fixed) and a choice. With the bound `compose_message` takes, the dialog's To hint.
 */
export const MessagingSendableChannels = graphql(`
  query MessagingSendableChannels {
    channels(where: { sendable: { _eq: true } }, order_by: [{ display_name: asc }], limit: 2) {
      id
      display_name
    }
    message_recipient_limit
  }
`);

/** Which of a transcript's channels the viewer may send on: the email rows on them offer Reply. */
export const MessagingSendableChannelIds = graphql(`
  query MessagingSendableChannelIds($ids: [String!]!) {
    channels(where: { sendable: { _eq: true }, id: { _in: $ids } }) {
      id
    }
  }
`);

/**
 * One outgoing message through `compose_message`: a new email on `channel`, or an answer
 * to `reply_to`. Each refusal of an argument is keyed by its name as the schema spells it;
 * a keyed replay returns the original, whatever its delivery became.
 */
export const MessagingComposeMessage = graphql(`
  mutation MessagingComposeMessage(
    $text: String!
    $idempotency_key: String!
    $queued: Boolean!
    $reply_to: ID
    $channel: ID
    $to: [String!]
    $cc: [String!]
    $bcc: [String!]
    $subject: String! = ""
    $scheduled_at: DateTime
  ) {
    compose_message(
      text: $text
      idempotency_key: $idempotency_key
      queued: $queued
      reply_to: $reply_to
      channel: $channel
      to: $to
      cc: $cc
      bcc: $bcc
      subject: $subject
      scheduled_at: $scheduled_at
    ) {
      ok
      message
      code
      validation_errors
      id
    }
  }
`);

export const MessageSourceCopiesDocument = graphql(`
  query MessagingMessageSourceCopies($id: ID!) {
    message_source_copies(id: $id) {
      ...TranscriptMessageFields
      external_id
      permissions
      channel { id display_name }
    }
  }
`);

export const IdentifyMessageSourceCopyDocument = graphql(`
  mutation MessagingIdentifyMessageSourceCopy($left: ID!, $right: ID!, $same: Boolean!) {
    identify_message_source_copy(left: $left, right: $right, same: $same)
  }
`);

// The recipient picker's "add anyone" catalogue. IAM's `colleagues` surface
// returns active users the actor reaches through REBAC; the admin-only `users`
// catalogue is out of reach here by design.
export const MessagingRecipientUsersDocument = graphql(`
  query MessagingRecipientUsers($limit: Int = 100) {
    colleagues(limit: $limit) {
      id
      username
      display_name
      email
      is_active
    }
  }
`);

export const RecordFollowerFields = graphql(`
  fragment RecordFollowerFields on RecordThreadFollowerType {
    id
    notification_policy
    subtype_keys
    party { id display_name }
    user { id username is_active }
  }
`);

/** Chatter omits the optional reply-count resolver; explicit stream queries can select it. */
export const RecordThreadDocument = graphql(`
  query MessagingRecordThread(
    $modelLabel: String!
    $recordId: ID!
    $search: String = ""
    $messageLimit: Int = 50
    $before: ID = null
    $after: ID = null
    $around: ID = null
    $messageTypes: [String!] = []
  ) {
    record_thread(
      input: {
        model_label: $modelLabel
        record_id: $recordId
        search: $search
        message_limit: $messageLimit
        before: $before
        after: $after
        around: $around
        message_types: $messageTypes
      }
    ) {
      error
      error_code
      thread_post_access
      permissions
      thread {
        ...RecordThreadSummaryFields
      }
      has_older_messages
      has_newer_messages
      message_result_count
      removed_message_count
      audience_label
      post_kinds
      messages {
        ...RecordMessageFields
      }
      follower_count
      is_following
      self_follower {
        ...RecordFollowerFields
      }
      suggested_recipients {
        reason
        source
        user {
          id
          username
          display_name
          email
          is_active
        }
      }
      subtypes {
        key
        name
        description
        internal
        default
      }
      unread_count
      needaction_count
      attachment_count
      notifications {
        id
        notification_type
        message {
          id
          preview
        }
      }
      followers {
        ...RecordFollowerFields
      }
    }
  }
`);

export const RecordSourceThreadsDocument = graphql(`
  query MessagingRecordSourceThreads($modelLabel: String!, $recordId: ID!) {
    record_source_threads(input: { model_label: $modelLabel, record_id: $recordId }) {
      id
      label
      created_at
      thread {
        id
        title { text }
        message_count
        last_message_at
      }
    }
  }
`);

export type RecordSourceThreadRow = DocumentType<typeof RecordSourceThreadsDocument>["record_source_threads"][number];

export const PostRecordMessageDocument = graphql(`
  mutation MessagingPostRecordMessage(
    $modelLabel: String!
    $recordId: ID!
    $body: String!
    $kind: RecordMessagePostKind = COMMENT
    $replyToId: ID = null
    $attachmentIds: [ID!] = []
    $recipientUserIds: [ID!] = []
    $autofollowRecipients: Boolean = false
    $idempotencyKey: String = null
  ) {
    post_record_message(
      input: {
        model_label: $modelLabel
        record_id: $recordId
        body: $body
        kind: $kind
        reply_to_id: $replyToId
        attachment_ids: $attachmentIds
        recipient_user_ids: $recipientUserIds
        autofollow_recipients: $autofollowRecipients
      }
      idempotency_key: $idempotencyKey
    ) {
      error
      error_code
      follower_count
      is_following
      unread_count
      needaction_count
      attachment_count
      message {
        ...RecordMessageFields
      }
      thread {
        ...RecordThreadSummaryFields
      }
    }
  }
`);

export const UpdateRecordMessageDocument = graphql(`
  mutation MessagingUpdateRecordMessage(
    $modelLabel: String!
    $recordId: ID!
    $messageId: ID!
    $body: String!
  ) {
    update_record_message(
      input: {
        model_label: $modelLabel
        record_id: $recordId
        message_id: $messageId
        body: $body
      }
    ) {
      error
      error_code
      follower_count
      is_following
      unread_count
      needaction_count
      attachment_count
      message {
        ...RecordMessageFields
      }
      thread {
        ...RecordThreadSummaryFields
      }
    }
  }
`);

// Moderation keeps a comment, moved to the trash: only the record's moderators
// list and restore it. The thread read refreshes through READ_MODELS.
export const TrashRecordMessageDocument = graphql(`
  mutation MessagingTrashRecordMessage(
    $modelLabel: String!
    $recordId: ID!
    $messageId: ID!
    $reason: String!
  ) {
    trash_record_message(
      input: {
        model_label: $modelLabel
        record_id: $recordId
        message_id: $messageId
        reason: $reason
        confirm: true
      }
    ) {
      error
      error_code
      removed_message_count
    }
  }
`);

export const RestoreRecordMessageDocument = graphql(`
  mutation MessagingRestoreRecordMessage(
    $modelLabel: String!
    $recordId: ID!
    $messageId: ID!
  ) {
    restore_record_message(
      input: {
        model_label: $modelLabel
        record_id: $recordId
        message_id: $messageId
        confirm: true
      }
    ) {
      error
      error_code
      removed_message_count
    }
  }
`);

export const RecordRemovedMessagesDocument = graphql(`
  query MessagingRecordRemovedMessages($modelLabel: String!, $recordId: ID!) {
    record_removed_messages(input: { model_label: $modelLabel, record_id: $recordId }) {
      error
      error_code
      message_result_count
      messages {
        id
        preview
        author_label
        trashed_at
        trash_reason
        trashed_by_label
      }
    }
  }
`);

export const DeleteRecordMessageDocument = graphql(`
  mutation MessagingDeleteRecordMessage(
    $modelLabel: String!
    $recordId: ID!
    $messageId: ID!
  ) {
    delete_record_message(
      input: {
        model_label: $modelLabel
        record_id: $recordId
        message_id: $messageId
      }
    ) {
      error
      error_code
      deleted_message_id
      message_result_count
      follower_count
      is_following
      unread_count
      needaction_count
      attachment_count
      thread {
        ...RecordThreadSummaryFields
      }
      messages {
        ...RecordMessageFields
      }
    }
  }
`);

export const SetRecordMessageReactionDocument = graphql(`
  mutation MessagingSetRecordMessageReaction(
    $modelLabel: String!
    $recordId: ID!
    $messageId: ID!
    $reaction: String!
    $action: String = "toggle"
  ) {
    set_record_message_reaction(
      input: {
        model_label: $modelLabel
        record_id: $recordId
        message_id: $messageId
        reaction: $reaction
        action: $action
      }
    ) {
      error
      error_code
      reaction_groups {
        ...RecordReactionGroupFields
      }
      message {
        id
        reaction_groups {
          ...RecordReactionGroupFields
        }
      }
    }
  }
`);

export const SetRecordMessageStarredDocument = graphql(`
  mutation MessagingSetRecordMessageStarred(
    $modelLabel: String!
    $recordId: ID!
    $messageId: ID!
    $starred: Boolean = null
  ) {
    set_record_message_starred(
      input: {
        model_label: $modelLabel
        record_id: $recordId
        message_id: $messageId
        starred: $starred
      }
    ) {
      error
      error_code
      starred
      message {
        id
        starred
      }
    }
  }
`);

export const MarkRecordThreadReadDocument = graphql(`
  mutation MessagingMarkRecordThreadRead($modelLabel: String!, $recordId: ID!) {
    mark_record_thread_read(
      input: {
        model_label: $modelLabel
        record_id: $recordId
      }
    ) {
      error
      error_code
      unread_count
      needaction_count
    }
  }
`);

export const MarkRecordMessageDoneDocument = graphql(`
  mutation MessagingMarkRecordMessageDone(
    $modelLabel: String!
    $recordId: ID!
    $messageId: ID!
  ) {
    mark_record_message_done(
      input: {
        model_label: $modelLabel
        record_id: $recordId
        message_id: $messageId
      }
    ) {
      error
      error_code
      unread_count
      needaction_count
      message {
        id
        needaction
      }
      thread {
        ...RecordThreadSummaryFields
      }
    }
  }
`);

export const SetRecordFollowingDocument = graphql(`
  mutation MessagingSetRecordFollowing(
    $modelLabel: String!
    $recordId: ID!
    $following: Boolean!
    $notificationPolicy: String = "inbox"
    $subtypeKeys: [String!] = []
  ) {
    set_record_following(
      input: {
        model_label: $modelLabel
        record_id: $recordId
        following: $following
        notification_policy: $notificationPolicy
        subtype_keys: $subtypeKeys
      }
    ) {
      error
      error_code
      follower_count
      is_following
      follower {
        ...RecordFollowerFields
      }
    }
  }
`);

export type ThreadTranscriptRow =
  DocumentType<typeof ThreadTranscriptDocument>["thread_message_feed"]["messages"][number];
export type PartListRow = DocumentType<typeof MessagingPartListRow>;
export type MessageReaderData = DocumentType<typeof MessageReaderFields>;
export type MessageReplyData = DocumentType<typeof MessageReplyFields>;

export type RecordThreadPayload = DocumentType<typeof RecordThreadDocument>["record_thread"];
export type RecordMessageRow = NonNullable<RecordThreadPayload["messages"]>[number];
export type SuggestedRecipientRow =
  NonNullable<RecordThreadPayload["suggested_recipients"]>[number];
export type RecipientUserRow =
  NonNullable<DocumentType<typeof MessagingRecipientUsersDocument>["colleagues"]>[number];


export const MessagingAccessFollowersDocument = graphql(`
  query MessagingAccessFollowers($modelLabel: String!, $recordId: ID!) {
    record_thread(input: { model_label: $modelLabel, record_id: $recordId, message_limit: 1 }) {
      followers { user { assignment_subject username } }
    }
  }
`);
