# Messaging contracts

Record chatter and source conversations have different identity. `Thread.kind`
is `chatter` for the one owned thread per record parent and `conversation` by
default. `Thread.objects.ensure_chatter(record)` creates it;
`Thread.objects.chatter_for(record)` only looks it up. `ThreadAttachment` retains
source links; its live `role` is always `source`. Historical attachment roles keep
the former vocabulary so retained evidence remains readable. A record-parented conversation stays
in the inbox unless its redirect group contains chatter. Chatter folds
through core `MergeableMixin`: the retired thread redirects to its survivor,
while its messages, follower occurrences and history stay on their physical rows.
The current record owns read, post and moderation admission through the record
permissions its model declares on `ThreadedModelMixin`: `thread_read_access`
(default `read`), `thread_post_access` and `thread_moderate_access` (both default
`write`). A record whose `write` reaches people who must not edit, delete or trash
other people's comments names a narrower `thread_moderate_access`. A record's
chatter thread has no owner, so the record's creator keeps nothing of it, its
messages, parts or files after losing the record; the record lends its readers the
thread through its canonical `Thread.parent`. Messaging contributes comments,
its existing composer, and linked source conversations to the framework Activity
stream; provenance contributes record history independently through the same owner.

`Thread.parent` is fixed at insertion, including an explicit parentless choice. A
channel-backed conversation defaults to the channel's canonical Integration;
record chatter supplies its record when creating the thread. Chatter hosts must
declare a REBAC resource type so the engine can resolve their canonical identity.
A bridge creates a private source thread with `parent=None`, even when it retains a source channel.
The bridge owns that classification. `Thread.access_parent` chooses the record
parent for chatter and the thread itself for parentless or channel conversations,
preserving direct conversation readers. `ThreadParentMixin` applies that binding
to messages, parts, reactions, recipients, edges, followers and attachments under
the shared persistence lock. Source-thread corrections move the message and its
owned parents together; standalone provider events retain a channel parent.
Folding record chatter moves those parents to the survivor without changing the
retained threads' parents or physical message identities.

The notification inbox is `ThreadNotificationQuerySet.inbox()`: the recipient's
own rows filtered by the returned message's current parent in the same SQL query.
Revocation and parent moves remove unreadable rows immediately. Notification
recipient, message, thread and source attachment identities are immutable.
Chatter notifications and follows have no attachment: the surviving thread owns
their record context. Every write validates the message and source attachment bindings. Rendering uses that
same filtered collection. Family children have no top-level GraphQL collection;
read them through their message or thread.

Source threads and messages remain channel occurrences. A native `same_as` pair
statement is the identity fact, and applying it folds the newer copy into the
older through core `MergeableMixin` as a retained redirect (`merged_into`): no
message, member, cursor or part moves, so reply, correction, delivery, unread
cursors and provider purge always address the physical occurrence. Readers
collapse copies through `canonical()`, which keeps showing a copy whose survivor
the reader cannot reach, so an account that sees only its own channel still sees
the message. Show source copies lists the survivor and every readable copy with
its channel and reply transport. The `messaging.source_identity` rule asserts an
RFC Message-ID match after the envelope commits (account-local chat/provider ids
are never compared); people confirm or keep copies separate through the same
statement, and a kept-separate decision splits the redirect and refuses a later
fold. The pair rule principal is granted read and write on threads and messages
like the parties statement sources.

Whom a message is addressed to is one concept at two levels. As addresses it is
the message's `Recipient` rows, one per mailbox of a handle and envelope role
(`to`, `cc`, `bcc`) beside its one sender, `Message.sender`; as accounts it is chatter's direct
addressees, `recipient_user_ids` when a comment is posted and
`suggested_recipients` when one is composed. A project whose migration history
still has messaging's `Participant` copies the template
`compose_migrations/messaging/participants_to_recipients.py`, which renames the
model with its rows; `CHANGELOG.md` gives the steps.

An authoritative source audience correction uses
`Message.objects.correct_source_thread(message, channel=..., expected_thread=..., thread=...)`.
The native owner compares the locked previous thread, requires the envelope and
both threads to belong to that channel, and refuses locally authored messages.
It preserves part identities and MIME content, reuses storage file occurrences
at the corrected access parent without moving shared originals, and repairs
recipients and both physical thread counters in the same transaction.
`ingest(..., explicit_thread=..., expected_thread=...)` composes the same command
with envelope ingestion; absent the exact precondition, changing an explicit
source thread remains refused. Historical ingestion suppresses live message
events while retaining native content history and counter updates.

An outgoing message is written by
[`MessageManager.compose`](managers.py) alone: its row, parts, recipients,
sender, thread and delivery hand-off. Callers pass intent and never write its
rows; hand-written outgoing rows are superseded. It runs as its actor and
decides before it claims or writes: who may answer a message is
`Message.require_reply`, whom and from where it is answered is
`Message.reply_envelope` (its refusal is `Message.reply_error`, which intake's
email route asks too), and posting on a record is the chatter's own gate,
`ThreadedModelMixin.require_post`. An email is sent from its channel's default
sender, and its text part is only its own text, never made from its HTML.
Each typed recipient is one entry, as
[`MessageManager.clean_recipient`](managers.py) reads it and as `compose` lands
it: a bare address or one explicit `Name <address>`. An entry a mail library
would read as another address or as several, or whose name or address a mail
header would not carry as read (a NUL byte, a control character, an
encoded-word opener: [`header_text`](email.py), the rule every subject and
display name the email backend writes takes), is refused (`invalid`) under its
role, never re-read. `compose` lands every address as typed, the channel's
sender as configured, on the handle the handle owner finds for it
(`HandleManager.find_identities`): any letter case or domain spelling of a
stored address is that handle, which keeps the spelling it was first stored in
and is what the message shows and search finds. The recipient row records the
address as typed (`Recipient.address`), and the message is mailed at it
(`Recipient.envelope_address`), From as the channel configures it
(`outbound_sender`; the sender's own while that is refused), so an address with
no handle yet is stored, shown and addressed as typed; a provider's alias is a handle of its own. Only an address
the caller handed is recorded: a recipient a reply inherits from its parent is
answered as its handle stores it (a reply is handed no address of its own:
To, Cc and Bcc on one are refused, `reply_addressed`), and an ingested one
records none. A recorded address is always, as written, a spelling of its
handle's address or of a handle merged into it (`Handle.is_spelling_of(...,
merged=True)`, checked when the row is saved). Who writes decides what a
merge does (`MessageManager._land_addressees`): a person's compose to an
address a contact administrator merged into another records nothing and
follows the merge to the kept handle's value, which is what a merge is for and
why only a contact administrator may merge two addresses; system mail
(`compose_as_system`, so `send_mail`) records the address on the kept
handle's row and goes exactly there, so a merge never redirects an account's
or a workflow's mail: two such addresses in one role are two rows on the kept
handle, each mailed at its own, while two spellings of one address are one row
(`Handle.spelling_key_of`), and a reader of the message sees the kept handle
twice in that role. A person's compose in another spelling of the kept
handle's own address is mailed as typed. An address no transport here can
carry (`require_carried`: one whose part before the `@` is outside ASCII, as no
transport here speaks SMTPUTF8, or whose domain is no host name in its IDNA
form, such as one with a non-ASCII space right after the `@`, or longer than
`Handle.DOMAIN_NAME_LIMIT`) is refused `cannot_carry` before anything is
written, for a person's recipient as for a system mail's and a sender. The
recipient rule trims an entry of ASCII whitespace only (`ADDRESS_WHITESPACE` in
`angee.base.email_addresses`, the handle owner's trim): an entry a non-ASCII
space pads at either end is no address as written and is refused (`invalid`)
naming it as typed, never trimmed onto the address it pads, and so is a sender
setting so padded (under `channel`) and a batch Django's mail API hands the
system mailer with such a recipient. Only an address no
compose was handed fails at delivery with that reason: a recipient a reply
inherits from its parent, the kept handle a person's address was merged into,
and a row written before the rule. A spelling of an address the transport
carries is always carried, as the spelling key keeps any character whose lower
case would be ASCII. The reader (`Recipient.envelope_address`) asks
the message's channel what a recorded address the handle's merges no longer
name means (the merge it was written under reverted, a row written past that
check): on the system channel (`Channel.system_only`), and for a message
whose channel is gone, which the reader cannot tell from system mail, the whole
message is refused, settled failed with the reason "A recipient of this message no longer
names the address it was written for.", so system mail is exact or not sent and
never reaches the kept handle's mailbox, and a new mail lands on the address's
own handle; a person's row, which records only spellings of its own handle and
follows the handle, is mailed at the handle's value with a warning naming the
row. The one place a recorded address can outlive its handle's value is
`HandleManager.reidentify` (and `upsert`'s external-id path into it), which
rewrites a live handle's value: the row keeps the spelling it was given, and
the message is read as above each time. A name inbound mail stored with a literal encoded word is
written on the wire as `header_text` carries it, so an answer to its sender
still reaches that sender. An address with an internationalised domain is
stored as typed and written on the wire with its domain in ASCII (IDNA) form;
one whose local part is outside ASCII, which inbound mail stores as it came,
cannot be delivered, as no transport here speaks SMTPUTF8: a compose handed one
is refused (above), and the delivery of one no compose was handed fails with
that reason stored, naming the address. One whose handle holds a domain the
transport cannot write fails the same way with the domain's reason, never with
the codec's error; a stored value a non-ASCII space pads is such a value, since
delivery trims ASCII whitespace only, and is never written as the plain
address. A `Reply-To` entry is trimmed the same way after the mail parser
removes folding white space and comments: a lone entry a non-ASCII space pads
is no address, so the answer is refused (`reply_to_invalid`), unless the domain
rule reads the space as a letter, when the answer goes to that address of its
own and its delivery fails. Whom an answer is addressed to is stated once,
`Message.reply_addressees`: the Reply-To's addresses, else the sender only when no
Reply-To is carried, which every caller composes. A message takes at most
[`MessageManager.recipient_limit()`](managers.py) addresses across `to`, `cc`
and `bcc` (`ANGEE_MESSAGING_MAX_RECIPIENTS`, 50) and
`ANGEE_MESSAGING_MAX_ATTACHMENTS` attachments (20), both settings
contributed in [`autoconfig.py`](autoconfig.py); more is refused (`too_many`)
under the argument that crosses the bound, before anything is read; an answer
taking more addresses than that from its parent's `Reply-To` is refused under
`reply_to`, and `Message.reply_error` says so. A
`scheduled_at` without an offset is refused (`naive_datetime`), never read in
the server's zone. The docstrings own the exact refusals and hold rules.

An email answer carries a Message-ID minted as Django mints one and renders
the parent's as `In-Reply-To` and `References`, so an answer arriving on the
channel it was sent from threads back onto its conversation. A message a person
starts opens a thread of its own; inbound mail joins it only through those
threading headers, never by its subject, which groups inbound mail with inbound
mail alone ([`ThreadManager.resolve`](managers.py)). An answer to a mail sent
from a record's chatter lands on that chatter as an email, not a comment, so it
is answered by email in turn.

The console composes through the `compose_message` mutation, a verb over
`compose` rather than a generic insert (its docstring in [`schema.py`](schema.py)
says why). It answers `parent` or sends on `channel`, takes a required
`idempotency_key` and `queued`, and returns an `ActionResult` whose `id` is the
message, fresh or replayed. Readers of a message read back its `status`,
`scheduled_at` and [`Message.delivery_attempts`](models.py); those who hold
`send_held` also read why delivery last failed,
[`Message.delivery_error`](models.py), as they read `delivery_actions`. Every
reader reads `is_locally_written`, which tells a message written here, an
internal note included, from one synced from its source
([`Message.is_locally_written`](models.py)); delivery status belongs to an
outgoing one. A channel's `permissions` answer `reply`; the channels filter
`sendable` keeps the channels the reader may send a new email on, `reply` on a
channel [`ChannelQuerySet.outbound_email_rule`](managers.py) admits, whose
sender is checked only when a message is sent; and `message_recipient_limit`
states the recipient bound.

A channel's backend is chosen by connecting it, and its form shows the backend
read-only: a channel whose backend is no longer registered (its addon removed) is
not repaired there; connecting the channel again is the remedy.

Outbound transport implements `ChannelBackend.deliver(message)` and returns the
two-field `DeliveryOutcome(accepted, provider_id=None)` from
[`backends.py`](backends.py). Acceptance settles the existing row to `sent` and
records the provider id. An identity collision retains the client id and records
`delivery_conflict`, while still settling `sent`. A declined outcome or legacy
`False` settles FAILED. Only messaging's own pre-send envelope validation is a
definite validation refusal; a transport-raised `ValidationError` is uncertain.
Backends raise integrate's `IntegrationError(transient=True, retry_after=…)` only
after definite non-acceptance. `DeliveryUncertain` represents a possible publish
whose acknowledgement was lost; unclassified post-send exceptions also settle
uncertain and never trigger a blind retry. A missing
`retry_after` uses exponential backoff. The fourth refused provider attempt fails
permanently. Lock contention defers work without consuming an attempt.

`Message.deliver()` composes `queue_message_delivery`; the task composes
`Message.objects.claim_delivery` and `record_delivery`. `Message.reserve_delivery`
locks the row, decides eligibility and sets a bounded delivery lease; the dispatch
publishes the reserved identifiers through the jobs owner's on-commit hook. The periodic
`release_held_messages` task releases due drafts/retries and recovers expired
unclaimed dispatch leases, with SQL eligibility, skip-locked claims and a savepoint per row. A
message recorded while the broker is unreachable is not lost: the failed hand-off is logged at
`ERROR` (`django.db.backends.base`) without failing the caller, the row stays queued, and the
release (every 60 seconds, from the jobs beat scheduler) hands it off again once its dispatch
lease has passed, `DELIVERY_TASK_EXPIRES` (300 seconds) after it was reserved, spending no
delivery attempt. Retry
settlement retains the enqueue-owned lease through the next scheduled attempt;
terminal settlement clears it. Queued rows without a lease are never released
automatically, even if they carry a due schedule.

`claim_delivery` commits a `delivery_claim` effect marker under the row lock before
network I/O. Its lease exceeds both worker limits using `angee.jobs.timeouts`.
Settlement checks that marker; superseded claims cannot settle a later
attempt. An expired claimed lease becomes `uncertain`, retains its parent answer
reservation, and sets `delivery_possibly_accepted`. `ChannelBackend.reconciles_delivery()`
admits automatic recovery only when `deliver()` safely reconciles the prior effect
before repeating it. Otherwise an operator calls `message.acknowledge_delivery`
or `message.retry_delivery` with an actor and observed revision, using the same
`send_held` permission as held replies. Acknowledge records sent without network
I/O; retry explicitly accepts repeat-effect risk and also admits FAILED rows.
Both record `acknowledged_by`; retry resets delivery attempts. These verbs are
the console GraphQL mutations `acknowledge_message_delivery` and
`retry_message_delivery`, each requiring `id` and `expected_revision`.
Automatic lookup retains UNCERTAIN and its revision, backs off exponentially,
and stops for operator-only rows after five unsuccessful recovery attempts.
The possibly-accepted marker survives operator retry and transport construction
failures. Only SENT settlement or an authoritative absence lookup clears it.
Local trash cannot retract a possibly public reply: it retains answer evidence
and can still reconcile or be acknowledged. Explicit retry restores a trashed
attempt before queueing it. A live reconciliation lease refuses both operator
verbs with `DeliveryReconciliationBusy`; idle recovery backoff does not.
For UNCERTAIN rows, `scheduled_at` is the next recovery horizon. A broker lease
alongside it protects a pending task; a lease with no horizon protects a live
worker. Recovery settlement clears that lease and schedules the next horizon.
Delivery tasks are pinned to the stack's `celery` prefork queue because threads
workers cannot enforce the worker time limits on which the lease depends.
If sync has already ingested a reconciled provider identity in the same channel,
that provider row remains visible. `record_delivery` retains the local attempt
as a trashed SENT audit row, with `delivery_conflict` pointing to the provider id;
its idempotency key and provenance survive without a second visible row or count.
Advisory task locks reduce contention; the row claim is authoritative. This is
at-most-once recovery of an uncertain effect, not an exactly-once provider guarantee.

Email uses the provider's definite refusal evidence: SMTP 4xx retries and SMTP
5xx fails; connection failure before SMTP sending retries. Once sending begins,
lost acknowledgements remain uncertain. For HTTP ESPs, Anymail-wrapped connect
timeouts and new-connection/DNS failures retry because no request was sent;
generic connection failures, read timeouts and HTTP 5xx remain uncertain. HTTP
4xx fails except 429, which retries. Uncertain mail requires operator resolution.

A **held draft** is an untrashed outbound draft, as defined by
`Message.held_draft_fields()`. A future `scheduled_at` holds delivery until due;
a draft with no release instant requires operator approval indefinitely.
`Message.objects.send_held_drafts(selection, *, actor)` and
`discard_held_drafts(selection, *, actor)` accept the GraphQL owner's
`ActionSelectionInput(id, expected_revision)` selection and return ordered
`ActionResult` outcomes. They authorize one bounded selection through channel
`write`, check every revision, and use `many_actions` for per-row refusals. The
channel's grantable `replier` relation grants `reply` (answering on the channel and
composing a new message there) together with comment read; `Channel.reply_permission`
is that permission's one name, which `Message.require_reply` and `compose` decide.
All untrashed messages count in their thread, including drafts, queues and failures.
Inserts use `F()` deltas; loss/restoration and settlement use a thread-scoped
aggregate with the same model predicate. Queueing never changes the count.

Moderation uses `trash_record` / `restore_record` and the native trash model.
Trashing an unsent outbound row cancels its delivery. Restoration never queues it
again. Generic message scalar updates are disabled; tags use the tags addon's
`tag` and `untag` mutations.
The channel's grantable `annotator` relation permits tag changes on readable
threads and messages. It grants no read, reply, content-edit or channel-management
access; pair it with `reader` when an automation needs to classify inbox content.
Trashed messages remain unavailable to annotators who cannot read them.
A message reader takes its sender address from the message's own envelope,
`Message.source_header_values`; `sender_name` names a sender only for readers of
its Handle. The Handle row, its tags and history stay parties directory data
under the Handle's own read; messaging contributes no Handle read arm.
If removal races with an already accepted provider publish, settlement records
`sent` while retaining trash. Restoring that row never publishes it again.

`ANGEE_MESSAGING_PROTECTED_LOCAL_KEYS` is contributed in
[`autoconfig.py`](autoconfig.py). Addons append their provenance keys there.
`Message.protected_local_keys()` owns the setting read. Ingest strips incoming
protected keys and retains their stored values, including on provider echoes;
echoes of locally authored delivery states preserve sender, direction and parts.
Synced own messages remain provider-owned: edits, sender updates and late-parent
repair land normally, and new own messages emit the live event. Trusted Python
callers contribute provenance at reply creation. Message metadata is never a
GraphQL write argument.

The single-message GraphQL `message_text(id)` projection reads native BODY fragments
and caps its result at 4 KiB of UTF-8, after the message read gate. List types carry
no body-text resolver. Console held actions use the filterable `is_held` projection,
capture displayed revisions and confirm publication. Every settled id is removed
from selection; retrying a row refusal selects a fresh row and revision. A transport
error retains selection. Selection-limit read errors explain disabled actions.

An email file (`message/rfc822`, the type IMAP keeps raw mail under) previews as its
message: the web fragment contributes the `messaging.email` provider to `PreviewPane`
through the manifest `previews`, with a `maxSize` of 10 MiB, so a larger file falls
through to the generic file fallback. postal-mime parses the file in the browser,
and the preview keeps only what it shows. The subject, in the message's
`Content-Language`, sits over `MessageEnvelope`, the sender, To/Cc/Bcc and date
header `MessageReader` also uses. The body toggles between the HTML and plain-text
alternatives when both exist, and the attachments are listed under it. The HTML
renders in `@angee/ui`'s `MessageHtmlFrame`, the sandbox `MessagePartsView` uses: its
inline images arrive as data URLs, and remote images stay blocked until the reader
loads them. HTML files keep the built-in source view.

Email delivery distinguishes definite refusals from uncertain acceptance. SMTP
4xx and provider rate limits retry; SMTP 5xx and permanent HTTP 4xx fail. SMTP
timeouts/disconnects after sending starts and ambiguous provider HTTP 5xx settle
uncertain, requiring acknowledgement before another send. DNS, TLS, connect
timeout and greeting disconnects during connection opening retry as not sent.

A channel asserts statements only through its protocol's declaration:
`ChannelBackend.source_kind` (default `None`, refused as a source) is what
`Channel.source_kind` returns, so an `Integration` principal resolves to it through
its capability child. Takeout and export backends declare `SourceKind.IMPORT` and
assert as the channel's `integration_ptr`, the same row that owns the takeout's
`SyncStream` and observed `RecordLink`s.

A channel held a public form in columns of its own until web forms took forms
over. [`webforms.py`](webforms.py) keeps `default_webform_schema` alone, the
default that `Channel.form_schema` named, because every initial messaging
migration authored while those columns existed imports it.

## Mailers

Messaging delivers every email through one mailer, `MAILERS["transport"]`:
Django's SMTP backend, or an Anymail ESP backend with its `ANYMAIL`/`ANYMAIL_*`
settings. Without one, delivery is not configured: nothing is sent, and a send
is refused (`OUTBOUND_EMAIL_NOT_CONFIGURED`). The sender opens, sends through,
and closes that mailer; it never contacts an implicit localhost SMTP transport.
Django's default mailer, `MAILERS["default"]`, is messaging's
[`SystemMailer`](email.py), contributed by [`autoconfig.py`](autoconfig.py): it
records each email Django sends (a password reset, `sendtestemail`, a link an
addon mails) on the system channel, and messaging delivers it through the
transport. A consumer that sends its organisation's own mail may instead send it
straight through the `transport` mailer by name (`TRANSPORT_MAILER_ALIAS`): that
mail is outside messaging, which neither records, delivers nor retries it. This
is a deliberate exception, and it ends when named system work can compose on an
ordinary channel. A deployment states only the transport:

```yaml
MAILERS:
  transport:
    BACKEND: django.core.mail.backends.smtp.EmailBackend
    OPTIONS:
      host: smtp.example.test
      port: 587
      use_tls: true
```

An email channel sends from the address its own config names (`from_email`), else
from the deployment's `DEFAULT_FROM_EMAIL` (`AnymailEmailChannelBackend.outbound_sender`).
While that address is not one valid address the transport can carry, a send on the
channel is refused under `channel`: the person sending reads only that the channel
needs a valid sender address, and an operator fixes the channel's `from_email`, or
`DEFAULT_FROM_EMAIL` when the channel names none. A sender's host has two labels or
more, or is `localhost`: Django's domain rule, which the sender rule asks, reads
no other single label as a host, so a `DEFAULT_FROM_EMAIL` such as
`webmaster@mailhost` leaves the deployment without system mail
(`Channel.objects.system_mail_configured()` is false) until it names a host such
as `mail.example.test`.

Settings load refuses, naming the edit, a mailer setting that collides with the
one messaging owns: a deployment's own `MAILERS.default` (rename it to
`MAILERS.transport`, or remove it when a transport is stated), and a transport
that is the system mailer, which would deliver nothing. Django itself refuses its
legacy `EMAIL_*` settings beside `MAILERS`, which messaging always states: move
them into `MAILERS.transport` `OPTIONS`. The host no longer consumes `EMAIL_URL` or `EMAIL_BACKEND`
environment inputs; existing django-yamlconf overlays own secret values. One
limit belongs to the settings loader: a `MAILERS` written as a Python literal in
`settings.py` loses its raw marker once messaging contributes the default beside
it, so a `{...}` in one of its values is expanded as a settings reference;
`MAILERS` stated in `settings.yaml` or an overlay is unaffected.

| The deployment states | Result |
|---|---|
| nothing | the system mailer is the default; delivery is not configured |
| `transport` | the default is contributed; delivery is configured |
| `default: angee.messaging.email.SystemMailer`, with or without `transport` | accepted; configured exactly when `transport` is stated |
| its own `default` | refused: rename it to `transport` |
| its own `default` and `transport` | refused: remove `default` |
| `transport` as the system mailer | refused |
| a legacy `EMAIL_*` setting | refused by Django: move it into `MAILERS.transport` `OPTIONS` |
| `transport` as Django's locmem, console, file or dummy backend | starts; `check --deploy` reports `messaging.E004` |

Delivering a recorded message marks its context, and the system mailer refuses
to record while the mark is set: a transport that hands delivery back to Django's
default mailer (a subclass of the system mailer, or a wrapper that sends through
`mailers.default`) fails that delivery, and nothing is recorded again. The mark
closes re-entry in the delivering thread; a wrapper that hands off to another
thread or a queue is not seen by it, so the settings-load refusal is the early
instruction.

Error mail goes through the transport, never the system channel, which lives in
the database the error may be about. Messaging contributes `LOGGING` as Django's
`DEFAULT_LOGGING` with one change, the `mail_admins` handler naming
`using: transport` (with no transport, Django drops the report). It is contributed
raw, so the settings loader keeps the `django.server` formatter's `{server_time}`
as text. A host that states its own `LOGGING` keeps it, and Django applies its
`DEFAULT_LOGGING` first and the host's block over it: a block that does not name
the `django` logger keeps Django's own `mail_admins` there, which sends through
the system mailer. `messaging.W001` reports an `AdminEmailHandler` on any
configured logger that names no `using`, or the default. A host's own block
keeps Django's loggers and names the transport on the handler that reports
errors:

```yaml
LOGGING:raw: true
LOGGING:
  version: 1
  disable_existing_loggers: false
  filters:
    require_debug_false:
      (): django.utils.log.RequireDebugFalse
    require_debug_true:
      (): django.utils.log.RequireDebugTrue
  formatters:
    django.server:
      (): django.utils.log.ServerFormatter
      format: "[{server_time}] {message}"
      style: "{"
  handlers:
    console:
      level: INFO
      filters: [require_debug_true]
      class: logging.StreamHandler
    django.server:
      level: INFO
      class: logging.StreamHandler
      formatter: django.server
    mail_admins:
      level: ERROR
      filters: [require_debug_false]
      class: django.utils.log.AdminEmailHandler
      using: transport
  loggers:
    django:
      handlers: [console, mail_admins]
      level: INFO
    django.server:
      handlers: [django.server]
      level: INFO
      propagate: false
```

## Original authorship

`Message.original_author` records the concrete user who submitted the
content through the authenticated native compose or chatter action. Python
callers supplying explicit authenticated intent pass `authored_user` and
the same user actor. Service accounts and ambient actors retain attribution only. Read
`original_author_id` under the ordinary Message read policy. A null value
means Messaging has no original-author proof for the current content, including
historical imports and messages with only sender headers. Quoted text and
copied headers carry no authorship proof.

Native compose and chatter stamp proof after assembling their content. Each
attachment must be ready to retain proof. The Part owner invalidates proof for
affected Messages when parts are replaced, moved, or removed. Removing a file
or fragment, or replacing an indexed file's bytes, also clears proof. A comment
edit retains its previous author alongside the prior content hashes. Delivery
retries preserve the unchanged message and its proof.

## System mail

The system channel is messaging's install row `messaging.system_channel`
(backend `system`, `SystemChannelBackend`; vendor `messaging.email`), loaded by
provision and recreated by the next load if deleted. It is ownerless and carries
no grant. `ChannelManager.system_channel()` is its one lookup, read as named
system work; absent, it refuses with `SystemChannelMissing`
(`SYSTEM_CHANNEL_MISSING`, under `channel`).

[`MessageManager.compose_as_system`](managers.py) writes system mail there:
one queued email per new request, through `compose`'s own writer, in the caller's
transaction, from the deployment's `DEFAULT_FROM_EMAIL`
(`AnymailEmailChannelBackend.default_sender`; the channel names no sender of its own).
It takes a named `reason` and `to`, `cc`, `bcc`, `subject`, `text` and `html`,
never a channel. Its rows record the causing actor as `created_by`, which grants
nothing on messaging rows, and its conversation is recorded in the caller's
changeset, under the causing user. A handle it creates, the sender's or a
recipient's, has no creator: the handles are written under messaging's non-user
attribution (`messaging/system:outgoing`), so their history is a changeset of
its own beside the caller's, with the caller's change reason, naming no user.
Each new request mints its own Message-ID. An optional `idempotency_key` names one
admitted send in the calling reason's scope, and retrying its exact request
returns the original Message.

A system sender that must recheck facts or audience at delivery declares a
[`DeliveryAdmission`](delivery.py) in `ANGEE_MESSAGING_DELIVERY_ADMISSION_CLASSES`
and passes a `DeliveryAdmissionRef` with the subject and bounded JSON arguments.
The owner acquires its domain locks and rechecks the actual retained recipient
and its current authority before the Message claim. The same gate applies
when lookup proves a previous attempt absent and a fresh provider call would
follow. `DeliveryDeferred` uses native queue recovery without consuming a delivery
attempt. A permanent refusal supersedes the retained Message. The sender can
also call `supersede_delivery` from its named system admission transaction.
Supersession fences new queue and operator attempts. A possibly accepted attempt
can still reconcile, and accepted messages remain historical. Read the subject's
guarded mail with `for_delivery_admission` under its normal Messaging scope.
`Channel.objects.system_mail_configured()` (`ChannelManager`) is the one
answer callers ask, from settings alone, whether system mail can be sent: the
backend the registry binds to the system key decides (a transport and a default
sender the sender rule accepts, for messaging's own), and `compose_as_system`
refuses exactly when it is false. `SystemChannelBackend.system_mail_configured()`
is that backend's own contract, which callers do not name. The sender rule is
`MessageManager.clean_recipient`, the one check every address messaging lands
takes, plus `require_carried`: a sender whose part before the `@` is outside
ASCII is refused, as no transport here speaks SMTPUTF8, and so is one whose
domain is no host name in its IDNA form. A recipient's rule is
`Message.objects.clean_sendable_recipient(entry, key=...)`, the same two, which
every compose applies to each recipient it is handed and a caller asks before
offering a send; both read nothing. A system mail is mailed exactly at the address its
caller gave, after that rule, which its recipient row records, on whichever
handle holds any spelling of it; it goes out from `DEFAULT_FROM_EMAIL` as
configured, whatever spelling the sender's handle was first stored in.

An error report hides every local of every frame of the system write, from the
system mailer and `compose_as_system` down to the ORM's and the SQL's, and of
the shared writer `_write_outgoing` down for any mail (`sensitive_variables`).
The delivery path is hidden the same way for any mail, as a message's string
form is its preview: `Message.deliver` down, the worker's
`run_message_delivery` down to the transport library's own frames, the release
task's `release_held_messages` down, and the operator's `retry_delivery` and
`acknowledge_delivery` down. Django's filter applies only with `DEBUG` off, so a
debug page shows them all, and it never filters an exception's own message. A
transport's error never leaves the delivery task: when recording its failure fails
too, that failure is raised on its own and the transport's error is logged by its
types alone. What is still not filtered is a database error's own text, and a
caller's own frames above the system mailer. An ordinary `compose`'s report
therefore shows hidden frames below the writer, while `compose`'s own frame is
not marked. Frames above the system mailer are the caller's: Django's
`send_mail` holds the message it was given, so a caller that mails a credential
through Django's mail API marks its own frame with a bare `@sensitive_variables()`:
a named list still shows `send_mail`'s `message` and the wrapper's arguments. The delivery path logs a
message's id and an error's type, never the message, and the recorded
`delivery_error` keeps a transport's own text private. Nobody retries or
acknowledges a system mail whose delivery failed or is uncertain, when its declared
`write` permission refuses the action; the release task sends a lost one again. A failed or
uncertain system mail stays so: once its transient retries are spent, nothing
tries it again and no person can retry or acknowledge it; the feature that sent
it sends a new one.

The system mailer carries what a Django email can mean on the system channel:
`to`, `cc`, `bcc`, the subject, a plain or HTML body and one HTML alternative.
It drops `Message-ID` and `Date`, and does not carry `from_email`: system mail
goes from the default sender, which replaces `SERVER_EMAIL` on a direct
`mail_admins` too. It refuses attachments, `reply_to`, any other header, any
other body or alternative type, an `AnymailMessage`, an empty body (which Django
itself would send), and a recipient the transport cannot carry (`cannot_carry`,
under its role), so a mail that could never leave is never recorded as sent. A batch is recorded whole or not at all; built with
`fail_silently`, it logs a refusal and reports none sent.

The interim policy authorizes a channel through its Integration and messages
through their stored parent. Threads use their parent and direct viewer/commenter/
editor/manager grants. `messaging.E003` seals thread `share` and `delete`; it no
longer asserts a separate system-channel or inbox permission model.

The transport's existing `system_only` rules continue to exclude the system
channel from outbound selection and workflow trigger sources. Sending uses
`comment`, and existing message mutations use `write`. The old policy's
system-mail audience guarantees are not supplied by this interim wiring; area
packages own the remaining inbox and activity preconditions.
