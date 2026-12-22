# IMAP mailboxes

## Signing in

A mailbox signs in with a username and password, or with one of the person's
OAuth accounts over XOAUTH2.

**Connect IMAP** takes a host, a security mode, a port and a login. The
[connect service](connect.py) runs the backend's connection test (resolve the
host within the backend's timeout, dial, log in) on an unsaved channel and
credential, outside any transaction, before anything is saved: a host that does
not resolve or a refused login fails the connect with the backend's own message
and saves nothing.

**Connect with a Google account** creates a mailbox read with an OAuth account.
The provider owns the facts: its preset declares its IMAP server and the scope its
server takes a token with (`OAuthProviderType.imap_access`, read through
`ImapChannelBackend.imap_access`; Google: `imap.gmail.com` and
`https://mail.google.com/`), so nobody types a host. One verb is offered per
provider whose ready OAuth client declares IMAP access (`imap_account_providers`);
a deployment with no such client shows none. The dialog lists the person's
accounts of that provider that granted the scope, each by its email, and
**Connect another account** runs the provider's flow with its account chooser,
asking for the scope. Each account becomes its own channel, named by its email,
with the provider's vendor, whose client it connects through; the login is the
account's email unless the channel's config names one. One account reads one
mailbox: an account another channel already reads is listed and refused "Already
connected", under the credential's lock (integrate's rule, which the backend
declares: `IntegrationImpl.one_integration_per_account`). The list reloads when
a channel is created or switched.

A channel read with an account reads its provider's server at every sign-in
(`ImapChannelBackend.server`); the server is never copied into the channel. A
typed host stays in the config, unread while the account signs in.

Switching is the channel's own, one owner each way
(`ImapChannel.sign_in_with_account`, `sign_in_with_password`), on the row read
under its lock. Only its owner, holding `write`, switches it
(`Integration.can_choose_credential`, projected as `can_choose_credential`), and
both record verbs wait for that projection, so a writer who is not the owner sees
neither:

- **Sign in with a Google account** on an IMAP channel points it at one of the
  owner's own accounts in place; the username and password it replaces are
  retired (`CredentialManager.retire_unattached`). Its dialog lists the accounts
  for this channel (`imap_account_providers(id:)`): one the channel cannot take is
  listed with why, never refused only once chosen.
- **Update credential** re-enters a password in place, or signs a channel read
  with an account in with a new username and password, with the `imap` vendor
  back; a channel that read its provider's server and typed none now types that
  server, which a password needs. The account's own credential stays the account's.
- Either way the mailboxes and cursors stay. A new-mail starting point stays when
  the new sign-in reads the same mailbox (`ImapChannelBackend.mailbox`: the same
  host and login name, port and security apart): it is rebound to the new
  sign-in. A switch to another mailbox keeps the old binding, so the next sync
  stops and asks for a new starting point.

A channel stays bound to the account it was first connected as, through a switch
to a password too (`Integration.account_binding_blocker`): it may sign in with
that account again, its dialog lists every other account with "This integration
is connected to another account", and another channel lists that account
"Already connected". A channel connected through an account without
the scope (before mailboxes asked for it) offers integrate's **Connect**, which
asks for it, as a calendar does (`Integration.lacks_oauth_scopes`); a channel
signed in with a password lacks nothing and is not offered it. A provider whose
preset declares no IMAP access is refused at connect, never with a token the
server would reject.

## The owner's own addresses

A mailbox's own addresses are the aliases its config lists (`own_addresses`)
and the address it signs in as: the configured login, the signed-in account's
email and the credential's username, one spelling each
(`ImapChannelBackend.account_handles`). Direction reads them, so mail from any of
them is outbound. Once a connection's discovery commits, each is claimed as the
channel owner's own (`Channel.claim_own_addresses`, through
`HandleManager.claim_control`): the owner controls it and it resolves to the
owner's person, unless someone else already holds it, when the claim is left for
review. The senders of the mailbox's mail are never claimed, so a shared inbox
makes no one's address its owner's. Channels connected before this ran claim
theirs with `manage.py claim_channel_addresses`; a rerun claims nothing new.

## Historical imports

### Mbox files

Import a plain mbox archive through **Files → select the file → Run workflow →
Archive import from file**. The review offers writable, **paused IMAP channels**;
choose the channel whose history should receive the messages. Resume the channel
when the workflow finishes. The IMAP addon installs the shared archive workflow
through its `workflows_integrate` dependency.

If no writable IMAP channel is paused, **Confirm archive targets** fails with an
instruction to pause one. Pause the intended channel and retry that step to open
the destination selection; nothing is imported before you confirm a destination.

The source can be an uploaded Storage File or a file already on disk. For a large
archive, connect a local-folder mount in **Files → Mounts**, use reference mode,
and sync the mount to index the file before starting its workflow. Keep the file
unchanged during import. Local files are read in place; other Storage backends
use a temporary local copy for each attempt and need enough free disk space.
The importer verifies the Storage content hash; changed files must be re-indexed
and imported in a new run.

The [extractor](extractor.py) uses Python's `mailbox.mbox` reader and the same MIME
parser as live IMAP. It retains attachments, message dates, sender direction and
reply links. It imports historical records without emitting `message_ingested`
or advancing live IMAP cursors, and never connects to the mail server. Existing
messages with the same Message-ID are preserved; an identical archive replay can
repair late parent/thread links. ID-less messages use a raw-byte digest, so an
export that changes their bytes cannot deduplicate against the live copy.

Native workflow checkpoints bound each import page to 25 messages or 64 MiB of
raw mail. A single message over 64 MiB fails explicitly. Retrying a failed item
replays its last unfinished page safely; cancellation stops at the next heartbeat.
Reconciliation passes link replies even in reverse-order exports. The completion
result reports archive entries and passes, not a count of newly created messages.
The native mbox reader scans its table of contents for each page; remote sources
also require another temporary copy, so local reference mounts suit large files.
ZIP exports and Apple Mail directory bundles must first be extracted to their
plain mbox files. Mbox `From ` separator escaping follows the standard library's
mboxo reader.

### Mailbox samples

A paused IMAP channel can preview mailbox headers and import an explicitly
selected historical sample without moving its live polling cursor. Preview
opens the mailbox read-only and uses `BODY.PEEK[HEADER]`; import also uses
read-only access and reports whether mailbox flags changed during the operation.
Channel admission and import policy live on the [channel donor](models.py).

The console exposes `preview_imap_sample` as a paged GraphQL **query**;
`import_imap_sample` remains a mutation. Choose a date window or all dates,
preview the newest matching messages, then load older pages. Loading older
messages retains selection; changing any preview input or explicitly starting
a fresh preview clears it. An import accepts at most 50 selected messages.

The [backend preview owner](backend.py) pins the mailbox UID identity and an
upper UID boundary. Searches stay below that boundary and, on continuation,
below the previous page. New arrivals cannot enter the selection. A changed
UID identity or unavailable snapshot requires a fresh preview.

The first search computes the matching count once. Each continuation carries
the preceding count and subtracts only UIDs whose disappearance is confirmed
between that page's search and header fetch. Expunges elsewhere are not
rescanned, so the banner's snapshot count is not a current mailbox total.
An unanswered fetch for a UID still present fails instead of silently advancing.
The frozen `ImapSamplePreviewRequest` carries this contract from the flat
GraphQL arguments through the model to the backend.

The [web action](web/src/ImportImapSampleAction.tsx) composes `DialogForm` fields
with React Hook Form for values, validation, and submission. Only a valid submitted
request reaches `useAuthoredKeysetFeed`; incomplete drafts never become mailbox
requests. Form values normalize mailbox names once; validation messages are linked
to their invalid inputs, including both ends of an invalid date window. Invalid
page sizes show a validation error instead of being clamped.
The operations expose no sample-limit metadata, so the exported
`IMAP_SAMPLE_LIMIT` is the frontend's one bound, checked against the backend owner.
Native Query pages retain loaded headers, mailbox
identity, and the snapshot count, including when a page is empty. The dialog
reads those page facts; continuation cursors stay private to the feed adapter. The preview opts out of automatic refetches and
retries; mailbox probes follow explicit preview and load-older actions. A fresh
preview resets the query's pages through the shared owner.

Mailbox polling stores each mailbox position in its `SyncStream.cursor`.
Future-only policy belongs to the bridge's configuration. The paused
starting-point action snapshots remote boundaries before its transaction and
installs those positions through the driver's stream reset owner; epoch resets
preserve current configuration. Retired bridge cursor formats are not read by
the live backend.

Polling admits IMAP commands and reconnect retries only within the driver's
extraction deadline, using IMAPClient's native connection and socket timeouts.
If a page runs out of budget, its records are discarded and its durable cursor
stays unchanged; the next attempt rebuilds the UID plan from that position.
Expired sessions shut down locally instead of waiting for a LOGOUT response.
A message the parser fails on, for any reason, still lands through the
raw-message fallback, so one poison message never stalls its mailbox; worker
cancellation propagates to the task owner with the cursor unchanged.

The deadline bounds transport work between commands; it does not interrupt an
atomic page application. Configure the existing `sync_page_bound` and
`sync_time_budget` on slow channels to leave time for page application and task
settlement below the worker's limit.
