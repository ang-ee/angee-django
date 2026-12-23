# Integrations and record sync

An integration owns connection intent, credentials and permissions. A concrete
bridge supplies a backend that declares independently ordered stream partitions.
The shared driver handles bounded pages, conditional writes and reconciliation;
domain adapters own protocol parsing and ingest policy.

| Concern | Owner |
|---|---|
| Connection, scheduling, queue admission and run telemetry | [Integration and Bridge](models.py) |
| Epochs, cursors, snapshot closure and reconciliation policy | [SyncStream and its manager](models.py) |
| External identity, observations, applied base, outbox and pin policy | [RecordLink and its manager/queryset](models.py) |
| Inbound failure slots and retry lifecycle | [SyncStateMixin](mixins.py) and [SyncFailure](states.py) |
| Adapter contract and bounded execution | [BridgeImpl](impl.py) and [stream driver](streams.py) |
| Operator actions and inspection | [Console schema](schema.py), [Streams views](web/src/IntegrationStreams.tsx) and [Integration permissions](permissions.zed) |

Manual requests and scheduled polls share locked admission on `Bridge`.
A live sync lock or retained workflow run keeps ownership. After 300 seconds
without an update the [scheduler](scheduler.py) resends a queued occurrence
with the same token and workflow request key. The first delivery to start
consumes it. An abandoned `SYNCING` attempt with no lock or run owner gets
an interruption marker and a new token without claiming another interval.
The scheduler skips rows that want a live session. The live reconciler
owns their recovery: a transient failure of such a row's sync leaves its
runtime health to the live session's runner (`Bridge.record_live_session_failure`).

On [worker drain](../jobs/README.md#graceful-stop), a stream sync commits its
current page and cursor. It records unfinished work as a shutdown interruption
and stays healthy. Like a timeout, this sets `budget_exhausted` and makes the
sync eligible at the next tick. A paused connection continues only an explicitly
requested sync. The first interruption gives it one continuation. Further
continuations require a change in durable stream position, including cursor
or reconciliation state. Repeating a count or refreshing a timestamp cannot
keep the chain alive. A stalled connected bridge falls back to its ordinary
schedule. A paused bridge never starts an interval.

Mounts measure progress by files placed or distance scanned. A stalled scan
at the time limit fails. A worker shutdown can interrupt even a stalled scan
safely. A connected mount can resume it, while a paused mount needs another
request if it made no progress.

`Bridge.request_sync` returns whether it queued work.
`Integration.request_sync` requests every bridge capability of one integration
and counts the syncs it queued.

The connection's sync status combines the **current stream epochs** and the
scheduler's state. A time-limited run can complete while an initial import waits
for the next scheduled sync. The connection keeps the run stage and last
successful run's item count separately. “Records observed” counts retained
replica identities, including records with unresolved issues. “Records current”
counts the subset whose link state is current. Both counts come from the open
epochs and do not add up batch totals. Event-only or streamless connections
have no replica count. The total remote inventory may be unknown. Open failures
are shown independently and can remain after a baseline completes. A dispatched
run stays active until its execution owner settles it, including while its
workflow waits for a step.

Event feeds are append-only and compose their domain's idempotent ingest verb.
They create no replica links. Their unlinked failures belong to the stream's
`inbound` state; closed slots retain evidence without a stream history table.
Stream cursors are plain finite JSON and commit with the records they cover.
Transport runs outside the page transaction; record refusals use savepoints so
later records can continue, while infrastructure failures roll back the page.

Record replicas compare JSON-native local and remote mapped projections against
their protected `applied_base`, a snapshot in the link's own native history.
Observation never advances that base. Remote-only changes apply locally;
local-only changes may write back with a remote version fence. Divergent edits
and remote deletion against a local edit require an explicit choice. Identical
edits converge. Adapters revalidate their local projection under domain locks
before applying.

A conditional write returns authoritative source evidence and version, retained
with the local projection so the driver recognizes its next pull echo. The link
checks its complete retained reflection precondition beside the transport's
remote-version fence. Neither makes the two systems atomic.
Only the driver promotes a primary link; adapters return `ApplyResult` evidence.
The stream declaration alone owns `mapping_version`. The driver stamps it at
promotion, write-back reflection and quarantine; `RecordChange`, `LocalChange`
and `ApplyResult` carry no mapping-version copies. Adapters return only the evidence
apply learned.

A push adapter may version its local projection. It yields each row's exact
`LocalChange.local_version`, read with the projection, and the push records the
version it read beside the base it wrote (`RecordLink.local_version`). That
column's database default is the unknown version `""`, so a release before it,
rolled back onto a migrated database, still creates links. A full
read may then skip every row a link already holds at its current version
(`RecordLinkManager.changed_since_base`). A projection that reads only the row's
own tracked columns, plus a container setting, takes the row's history version
(`RecordLinkManager.with_local_versions`, the setting folded into a digest so a
version stays within `LOCAL_VERSION_LENGTH`). Versions are compared for equality,
never by time: a timestamp is stamped before commit, so a base could postdate an
uncommitted edit. A push also records the newer version of a row touched without
a change to its projection, and baselines a row read without one (its history
predates capture or was pruned) so the next push settles it
(`RecordLinkManager.settle`). A mapping change reads every row again: raise the
stream's `mapping_version` with any change to the projection. What no version
names (such a change left unraised, or a write that skipped history capture)
converges at the stream's sweep: while `SyncStream.sweep_due`, once per
`reconcile_interval`, the read skips nothing, and a push stream's push completes
that sweep.

Each changed observation and application retains its own evidence row.
`RecordLinkManager.observe` writes only differing columns, comparing payload and
metadata as JSON values even when the source hash matches. An unchanged delivery
refreshes only `last_seen_at` and, when needed, `last_verified_generation`, through
the admitted queryset without save signals, history or a timeline entry. An
identical observation at the same time writes nothing. Absence counts, status,
bindings, versions and changed source evidence retain the normal save lifecycle;
`update_sync_status` still gives unresolved failures precedence. Presence facts
remain in substantive history snapshots. Pinning `applied_base` creates no pointer-only history row. History retention is unbounded: deployments budget both full snapshots and
the snapshots from generation changes, when retained links follow the new epoch.
The Streams tab's link history drill-down is the provenance
[History timeline](../provenance/README.md#history-surface) for the link: one
entry per sync changeset with its hash, version, application facts and payloads
as field deltas, read through the link's own authorization.

A baseline adopts matching local identities without an applied base using remote
values. Local-only rows may then be created remotely when a writable baseline
completes. Before enabling two-way sync, review the synchronized local scope.
The adapter's `StreamDefinition` declaration owns every stream policy knob.
Its `authoritative` flag marks the source as the system of record for
what the stream states (`SyncStream.authoritative`, read by statement survivorship);
changing it re-derives the linked subjects through `SyncStreamManager.set_authoritative`.
Direction, snapshot, newer mapping-version and changed mapping-contribution
declarations open a new baseline generation and retain links, policy and failures.
Adapter-private deletion policy remains in stream `config`.
A changed declaration reaches an existing stream when a drain opens it:
[`open_stream`](streams.py) always reconciles the stream with its declaration, on
the generic sync and on a workflow cycle alike. What reaches it is limited to the
declaration's facts: `authoritative` flips and re-derives, a changed `direction` or
`snapshot`, an increased `mapping_version` or a changed `mapping_contributions` list
opens a new baseline generation (a full re-read of that stream), and a changed
`kind` is refused. The generation records
its active mapping version, so reopening the same declaration preserves progress.
A lower declaration preserves the cursor and generation but updates that active
version: rollback output must retain its actual mapping. Returning to the newer
declaration starts a baseline to revisit any output the rollback wrote. Adapters
declare the version once in `StreamDefinition`; the driver stamps all evidence. An unknown
stored version is seeded from the minimum applied link version, or the declared
version for a stream without applied links; never-applied observations and
quarantines do not lower it. Only a newer declaration starts a baseline.
`cursor`, `absence_threshold`,
`tombstone_retention` and `config` seed the first generation only; changing them in
a declaration never changes an existing stream.
An unset `reconcile_interval` adopts a newly declared interval on open without
replaying the baseline; an existing interval is preserved. A change of snapshot
mode takes the new mode's declared interval, so a one-shot withdrawal closes.

A mapping composed from several declarers (a capability's base and the consumer
addons that map more source fields) declares `mapping_contributions` instead: one
`MappingContribution(key, version, sequence=...)` per part. Integrate applies the
parts in sequence order, ties broken by key, whatever order they were collected
in. The stream then owns the version. Its generation retains the ordered keys and
versions it ran with the version it assigned them (`SyncStream.mapping_contributions`),
and any other list (a part added, removed, exchanged, reordered or re-versioned)
opens one baseline under a version above the retained one, above every version
its records were applied with and at least the parts' sum, so every record
replays once and a version never stamps two lists' output. A renumbering that
keeps the order changes nothing. The retained list keeps its version, and a
composed stream's version never lowers: a plain version declared on it later
reads as one part under the empty key, which no declared part may use. A retained
list that no longer names the stream's version counts as changed: a release
before the retained list lowers that version in place and stamps its output with
it, so returning to the same list replays every record once. A declaration with
contributions leaves `mapping_version` at its default; any other version beside
them is refused. The list is a deployment-wide fact: workers declaring different
lists for one stream open a new baseline on every open. Streams written before
the column hold the empty mapping and keep the plain rule. The column's database
default is that empty mapping, so a release before it, rolled back onto a
migrated database, still creates stream generations; they read as never composed.

A declared snapshot with no reconciliation interval closes after its baseline;
explicit resync opens a new generation. Missing cadence alone never means read-once.

A [container](../../../docs/glossary.md#backend) (an address book, a
calendar) is a record of a parent stream, declared with
[`holds_containers`](states.py), and the partition of a child stream whose
declaration names the container's link (`StreamDefinition.container`). The
container row is created on the parent's apply path like any record. A container is live, and its child
declared, only while
[`RecordLinkQuerySet.live_containers`](models.py) admits it: a container whose
absence is being counted pauses its child, and one that stops observing retires
it ([`SyncStreamManager.retire_children`](models.py)); the retirement pass
tombstones the child's links and deletes nothing. The
[driver](streams.py) (`sync_bridge`) owns ordering, deadlines and re-declaration.
Within those dependencies, streams never advanced run first, then peers least
recently advanced, with key/partition ties. The existing `last_advanced_at` is the
durable scheduling fact: a long stream that commits a page past the cycle
deadline lets its waiting peers start the next cycle, even across worker restarts.
Container holders still precede their children, including in the worker pool.
Waiting children lend their priority to their holders; released children compete
with ready roots for the next worker instead of waiting behind all roots.
Lexical order is a tie-breaker, not a dependency declaration.

A replica identity longer than [`EXTERNAL_KEY_LENGTH`](states.py) can hold no link: the
driver records one coalesced stream failure for it, and the rest of the page applies.
Several inbound problems can coexist. For one record link, new source or mapping
evidence closes older versions of the same non-conflict problem while retaining
their history. Stream-level event failures remain independent.
Semantic failures use bounded backoff;
conflicts await an explicit remote/local choice (`RecordLink.resolve_conflict`). Due replica failures re-read
identity through `BridgeImpl.read_keys`; unsupported identity reads fall back to
a baseline with the reason retained in failure details. Refused writes retry
through the outbox. A due refusal with no remaining local candidate closes.
A push stream never applies its remote: keeping the remote of its conflict
records the remote's current version as the link's base over the local
projection, and the next local change writes over it. A push link holds no row
(`RecordLink.live_reference_filter`): deleting the row releases the link
(`RecordLinkManager.release_pushes`), and the push writes its removal as
`write_back(link, None)`.
`RecordLink.pin()` withholds automatic application and push; `unpin()` resumes
them. Admin actions dispatch to those owners.

Inventory and absence reconciliation are resumable bounded pulses. Compound
children follow their immutable aggregate parent for absence and retries; the
adapter owns child application evidence. Neither reconciliation nor generation
changes silently discard open failures or domain rows.
An adapter whose native pagination includes its full inventory and absence checks
declares `BridgeImpl.reconciles_on_pull` and returns `StreamPage.reconciled=True`
only on the exhausted final page. The driver
stamps `last_reconciled_at` atomically with that page; ordinary deltas do not move
it. The adapter starts a due inventory on its next pass. This avoids a separate
key sweep, including when an interval elapses during a delta. The driver's
retirement passes still run.

See the [Integration and worker contracts](../../../docs/backend/guidelines.md#integration-and-worker-contracts)
for invariants, the owners above for exact contracts, and
[`preview_push`](streams.py) for read-only push inspection. The
[Directory addon](../parties/README.md) composes this protocol for its directory
backends, CardDAV among them, each syncing in the direction its backend declares.

RecordLink declares `merge_policy = MOVE`: merging a target moves its links to
the survivor. Both remote cards receive the survivor's projection, subject to
each stream's write-back policy and remote preconditions.
Provider presets are contributed through the existing implementation registry:
subclass `OAuthProviderType`, declare a unique `key`, and contribute
`"ANGEE_OAUTH_PROVIDER_TYPE_CLASSES.<key>"` from the owning addon's autoconfig.
`OAuthClient.provider_type` choices and defaults come from `ImplClassField`.
The provider's `refine_grant(protocol, tokens)` runs after code exchange and
before profile lookup or credential persistence. It can call
`OAuthClientProtocol.exchange_grant(grant_type, **grant)` for an additional
wire exchange. Those names distinguish refinement from a token request.
`OAuthClient.token_endpoint_auth_method` selects body or HTTP Basic client
authentication for both token-request formats. `OAuthClient.token_identity_keys`
names the non-secret token-response keys connect reads the account from when
userinfo cannot; token material is never among them. Presets seed both through
`defaults`, like the other registration fields.
Product presets and registrations belong to their capability addons; a vendor
whose one client serves several capabilities has its own addon
([`integrate_google`](../integrate_google/__init__.py),
[`integrate_microsoft`](../integrate_microsoft/__init__.py)).

One client serves every consumer of a provider: a capability declares its client,
its scopes and the credentials it admits once (`OAuthConnectIntent` in
[`impl.py`](impl.py)), and integrate reads them through
`Integration.oauth_scopes_for(oauth_client)` and `Integration.credential_blockers`.
A protocol capability whose scope is each provider's own reads it from the
client's provider instead and answers `None` for a client whose provider declares
none: an IMAP mailbox asks for the scope of `OAuthProviderType.imap_access`
([`oauth/providers.py`](oauth/providers.py)), Gmail's `https://mail.google.com/`.
`Integration.served_by` is the one predicate for that `None`: the readiness
projection, the connect gate (which refuses a client handed to it that cannot
serve, `oauth_client_not_connectable`), the account picker and a grant's
persistence all read it. Provider presets own facts about reaching their
services (Google's IMAP server and scope). The owners of the
connect rules are `OAuthClient.requested_scopes` (scopes),
`CredentialManager.upsert_for_user` (one credential per external account and the
grant checks), `Integration.attach_connection` and `Integration.account_binding_blocker`
(the account binding: a saved row bound to an account refuses another identity,
also after it signs in with a password),
`Integration.credential_blockers` (which credentials a row accepts: its binding,
then its implementation's `OAuthConnectIntent.credential_blockers`, the refusal
`admit_credential` raises on every attachment and the connect picker shows, in
one pass; an implementation declares its own refusals in `credential_blocker`,
and `IntegrationImpl.one_integration_per_account` adds "Already connected" for an
account another live integration of its key signs in with, under the credential's
row lock), `Integration.has_capability` (a bare `Integration` row admits any
credential and needs no scope),
`Integration.can_choose_credential` (only the owner, holding `write`, chooses what
an integration signs in with; OAuth Connect composes it, and
`Integration.lock_for_credential_choice` judges it again on the row an attachment
locks, with the chosen credential the chooser's own, so a transfer committed
meanwhile stands: `attach_connection(chooser=)` for OAuth Connect's reuse and
completion, and a capability's own sign-in verbs),
`Integration.reads_with` (an OAuth grant of the capability's
client covering its scopes), `Integration.connectable_credentials` (the user's
accounts it reads with, offered from an unsaved row before the capability
exists), `OAuthProviderType.authorize_params` (the prompt),
[`connect.complete_account_connect`](connect.py) (account identity: userinfo, the
`token_identity_keys`, then the verified ID token) and
`connect.complete_external_account_link` (the consent restart). A credential stored
without an account, before credentials were per account, and the integrations it
serves without a binding bind to the first account that connects.

A capability connected with one of the user's accounts projects its connect facts
through the `ConnectWithAccount` GraphQL interface ([`schema.py`](schema.py)),
built with `ConnectWithAccount.of` from an unsaved row (`IntegrationManager.build`)
for a new one, or from the saved row a record verb changes. Its query spreads the
`ConnectWithAccountFields` fragment and is read through `useConnectWithAccountQuery`,
which reloads it as the user's accounts change and as the capability's own
`models` change (the rows "Already connected" counts); its dialog composes
`ConnectWithAccountAction` (given the capability's authored connect mutation over
`{ credentialId }`, which its `MutationDialog` runs), or
`useConnectWithAccountField` among its other fields
([`ConnectWithAccountAction.tsx`](web/src/connect/ConnectWithAccountAction.tsx)):
the account choice and "Connect another account" with the capability's scopes,
which returns to the page the connect started from, as record Connect does
(`useConnectReturnHref`). The action is a toolbar verb that adds a record, or a
record-menu verb that changes one, which passes its own `glyph` and its result's
`successMessage`. An account the row refuses (its `blocked_reason`,
`Integration.credential_blockers`) is listed with that reason and cannot be chosen.
While the capability has no ready OAuth client (`oauth_client` is null) and the
user holds no account it reads with, the field says the connection is not
configured instead, and links an administrator to the OAuth providers page.

Connection adapters declare `IntegrationImpl.requires_connection_discovery = True`
to opt into asynchronous `discover_connection`/`apply_discovery`. Manual and
credential-only implementations leave it false. Overriding a method alone does not enable discovery.

`Bridge.dispatch_inbound` verifies and lands through the concrete capability
under its polling advisory lock. Call it outside atomic blocks so the lock
covers committed landing. A busy bridge raises transient `IntegrationError`;
the inbound transport must arrange redelivery.

Provider presets can compute `userinfo_params(protocol, access_token)`;
connect and OIDC login/link pass them to
`OAuthClientProtocol.fetch_userinfo(access_token, params=…)`.
Provider proofs and query vocabulary stay in the provider addon. Connect and
OIDC login/link share `OAuthClientProtocol.exchange_identity`, which exchanges,
refines and reads userinfo. OIDC login verifies the nonce-bound ID token from the
code exchange, independently of the refined material stored for API access.
Server-side signing reads confidential material only
through `OAuthClientProtocol.confidential_client_secret()`; public clients are
refused before secret storage is accessed; confidential clients without a secret
are refused too. `OAuthClient.is_public_client` owns that classification.

`OAuthClient.configuration_state` is the readiness rule;
`OAuthClientQuerySet.ready_registrations` applies it to each slug's preferred
registration for the picker, connect and the operation-local
[registration snapshot](oauth/registrations.py), which the console projections
pass to `Integration.is_oauth_connectable`. Readiness reads public
configuration fields, never client secrets. A client id and secret are RFC 6749
`VSCHAR` strings, one rule, `client_credential_problem` in [`fields.py`](fields.py):
their columns (`OAuthClientIdField`, `OAuthClientSecretField`) store a value
written to them without surrounding whitespace and refuse any other character
outside printable ASCII, naming the character and its position, never the value,
on `full_clean` and on a save, an insert or `QuerySet.update` that sets them; an
expression is refused. Other secrets keep any character. A row that holds such a
character from before keeps it through writes that leave it unchanged (disabling,
renaming, discovery, a settings sync or a resource load without a secret), and is
judged by `OAuthClient.client_credential_problem`: its client id makes it
`needs_client`; its secret is refused where a flow starts
(`OAuthClient.require_configured`) and before any token request
(`OAuthClientProtocol`), so it never reaches the provider as `invalid_client`, and
that refusal marks no user's grant failed; the console's
`client_credential_problem` says which value to re-enter. OIDC
metadata discovery resolves OAuth endpoints independently of connection
discovery. Host
settings are applied through `oauth_clients` after resources load.
`Credential.is_reconnect_required` uses status, failed refresh or mint, and expiry.
A refresh refusal `is_transient_failure` does not admit is recorded as
`last_refresh_status="failed"`; an active credential still retries at its next
refresh, so fixing a deployment-side refusal (`invalid_client`) heals every grant.
A refusal of the grant itself (`OAuthFlowError.refuses_grant`, an expired or
revoked `invalid_grant`) also marks the credential `EXPIRED`: it is exchanged and
logged once, and `Integration.credential_inactive` keeps every sync that needs it
out (`Bridge._queue_sync`, `mark_sync_started`): a scheduled interval advances
without a run, an error or a log line, a lost queue claim is settled, and a
requested sync is refused with "Reconnect this account before syncing." New
consent (`upsert_for_user`) reactivates the credential and the next interval
syncs. A transient refusal is retried on the next use.
A credential that `is_reconnect_required` is never chosen as it is: the connect
picker lists it refused (`Integration.credential_blockers`) and attaching it is
refused (`Integration.admit_credential`), after the capability's own refusal and
otherwise in its kind's words (`CredentialKindHandler.reconnect_refusal`: an
OAuth account is connected again, a key is entered again). Reconnecting such a grant asks the provider for consent
up front (`connect_integration_target`, `start_account_connect`), and a
reconnect over an inactive grant carries nothing forward from it, so a provider
that remembers the earlier consent and issues no refresh token restarts the
connect asking for consent (`ConsentRequired`). An account connect also asks for
the scopes the integrations served by the user's grants at that client need
(`CredentialManager.scopes_to_renew`), never requiring them of another account.
A `scope_not_granted` refusal names what is missing by
`OAuthClient.scope_label`, the provider preset's `scope_labels`, and every
account-link refusal is logged once by its code at `complete_external_account_link`.
A `static_token` is stored without the whitespace a paste brings around it and
otherwise as entered, since not every one becomes a header (a calendar feed
subscription keeps its feed address as one). Where it becomes a bearer header,
a token with a space, a control character or anything outside printable ASCII is
refused with a permanent `IntegrationError` asking for it to be re-entered, which
never quotes it; a connection test that sends a request meets it. The kind's own
probe (`Integration.probe_credential`) checks the token without building a
header, so a feed address tests usable. An inactive static token produces no
headers: it fails closed through `Credential.require_active`, as a minted scoped
token does, with a permanent `IntegrationError` asking for the token again.
A `jwt_bearer` credential holds a provider signing key (a pasted key file, such as a
Google service-account key) and mints one access token per scope set through the
JWT bearer grant (RFC 7523); consumers call `Credential.auth_headers(scopes=...)`.
Only a refusal of the key or identity marks it failed, re-entering the key file
clears that, and the signing key is never its generic secret.
`Credential.refreshable` derives refreshability from the current client and grant
material; it is never stored as a copy of client policy. Ordinary access-token
expiry with a refresh grant does not ask for new consent.
Callers can scope a liveness check to credential preparation with
`with credential_liveness.set(require_live)` from [credentials](credentials.py).
Renewal checks after acquiring the lock, after re-reading the credential
and immediately before starting an OAuth refresh.

The credential form edits **name** for non-OAuth kinds through
the existing `update_credentials_by_pk` resource. `Credential.editable_fields`
projects that ownership and `validate_details` enforces it on writes: OAuth
exchanges retain control of their name. Expiry is read-only; it reports provider
metadata and does not promise an expiry-at-use gate. The existing credential `write` and
field gates still apply; this resource admits the credential's user or a
platform administrator, subject to its guarded related reads.

**Replace secret** is a confirmed, danger-styled record-menu action for platform
administrators. `replace_credential_secret` takes the handler's write-only
`CredentialMaterialInput` and delegates to `Credential.replace_secret` and
`replace_material`. The handler selects the token, Basic-auth pair, application
keys, SSH key or JWT key file and requires all replacement fields to be nonempty.
Only static-token creation allows an empty placeholder. OAuth must use its
connection flow instead. Zed owns the complete `replace_secret` permission
(`admin->member & write`), sealed against bypassing fragment arms (`integrate.E001`).
The mutation, model and `replacement_fields` projection all use that permission;
the mutation has no additional administrator permission class.
Owners without that permission can rename a
manual credential but are neither offered nor allowed to replace its secret.
Creation and replacement share field presentation: PEM and JSON use textareas,
public identifiers use text, and single-line secrets use masked inputs. Secret
inputs declare `autoComplete="new-password"` and transient mutation handling;
responses contain no secret.

Replacement keeps the credential id, owner and integration attachments. The
locked replacement uses the handler's `carry_forward` to decide what survives,
discards stale material and cached scoped tokens, and applies handler-derived metadata.
Attached integrations read the new material on their next credential load. One
whose capability requires connection discovery discovers again first, below;
otherwise replacement does not restart an already authenticated connection, and
it never revokes a remote key.

Connection discovery locates the external resource; a REBAC binding grants a
relationship. Integration owns the `discovery_*` handshake, and the task is
named `integrate.discover_connection`. Every credential attach
enters `await_discovery`, clears completion and advances `discovery_generation`.
So does a re-entered secret, on either path: `Credential.replace_material`, and
`create_local_credential` with a name the user's credential already has (the
console's create, a connect flow that keys its credential by name). Both go
through `CredentialManager.reenter_secret`. It refuses a credential an
integration attaches as material its discovery derived: re-enter the grant it was
derived from. When the write changed the row's kind or decrypted material, every
integration the credential serves admits it again (`Integration.admit_credential`,
the rule attachment and the connect picker use; a refusal rolls the re-entry
back), and in the same transaction each whose capability requires discovery
awaits it again, so none syncs on facts found with the old secret. An unchanged
re-entry changes nothing. An account-less OAuth credential adopted by the first
account its user connects sends the integrations attaching it to discover again
too; reconnecting an account already bound does not. `update_material` refuses the
fields the kind stores as its own secret (`CredentialKindHandler.secret_material_fields`:
its input fields, every token an OAuth grant stores, or what a `jwt_bearer` key file
becomes). It and `replace_material`'s validation read the kind of the row as locked,
never a stale instance's. No-op discovery settles synchronously.

Lock order. Integrate's owners take row locks in one order: the external account
first (an OAuth connect links it, `ExternalAccountManager.link`, and an account's
disconnect, `CredentialManager.disconnect_account`, locks it before anything
else); then an integration's capability rows (`Integration.lock_capability`: the
concrete row, then its multi-table ancestors), several integrations in
primary-key order, before the credential they use and before the integration's
streams; then the credential; then the credential's user, which a sign-in
method's disconnect check locks (`Credential.check_disconnect`); a stream's
current epoch before its record links. `CredentialManager.lock_with_served_integrations`
is the one place that takes a credential with the integrations it serves, for a
re-entry, a reconnect, an adoption and a credential's deletion or disconnect
(`Credential.lock_for_delete`); when what the credential serves changed between
its two reads, or an integration it read was deleted before its lock, it
releases every lock to a savepoint and takes them again in that order, and after
three changed sets it gives up with a transient `IntegrationError`. A grant, an
ownership transfer and a delete of an integration take its capability rows the
same way (`Integration.lock_for_record_access`, `Integration.lock_for_delete`).
A page's stream lock reads its integration without locking it.
The worker runs
`IntegrationImpl.discover_connection(credential) -> ConnectionDiscovery` outside
transactions under the sync advisory lock. The result contains adapter-owned
`data` and, optionally, a `DerivedCredential(kind, name, material)`.

`finish_discovery(credential_pk=…, generation=…, discovery=…)` locks the
integration, verifies both original task values, and invokes the adapter's
`apply_discovery(discovery)` with a freshly loaded row. This hook performs only
database work. An adapter that keeps the remote account it found refuses another
there with `IntegrationError`; discovery then fails with that operator message and
sync stays refused. Integrate persists derived material through the credential
manager (`store_derived`, which sends no integration already using that name to
discover again and overwrites a credential of the name that nothing holds or that
another integration attaches as derived; one something else holds fails the
discovery with a message naming the credential to rename)
and `attach_connection`; adapters never persist credentials or implement
the generation fence. Integrate then settles and sends
`signals.discovery_finished.send(sender=type(instance), instance=instance)` on commit.
The source grant is retained in `discovery_credential` so reconnect can regenerate
resource-specific credentials. Ordinary refresh, a minted scoped token and
transient material (`Credential.update_material`) preserve discovery. Re-consent
preserves direct attachments but regenerates tokens derived from the old grant.
A callback also reconnects a disconnected attachment of the same credential.
A changed credential identity
invalidates its attachments, preserving pauses. Disconnecting a source grant
releases its derived attachments and disposes of unused derived material. So do
detaching a derived credential and deleting the integration that holds it (its
grant lost or not), in the same transaction, unless something else still uses it.
What holds a credential is read from its model's reverse relations
(`CredentialManager.unattached`: another integration, an account, an agent's or
an MCP server's reference); the delete reads the integration's links from its
locked row, and the credential is locked before it is judged unheld. Switching
the external account on an in-use credential is refused.

The minute scheduler redispatches due pending discovery, with robust sends and
independent scheduler steps. Transport errors, timeouts and server failures
retry with exponential backoff capped at one hour; a provider horizon wins when
it is longer. Five remote attempts exhaust one generation. Lock contention consumes no
attempt. Retry discovery admits the integration owner and platform admins;
Resume, Pause and Disconnect remain platform-admin operations. The permissions
are declared by integrate's Zed schema and projected in the row query.
A repeated lifecycle value is a no-op. Required connection discovery
suspends live desire through `Bridge.update_live_state(desired=STOPPED, …)` so
an existing session cooperatively releases the advisory lock. It leaves sync
stages and retained workflow runs intact. `discovery_ready` / `ready_for_work()`
are the shared admission rule; generation zero preserves existing integrations
until their next attachment or Resume. There is no separate polling repair scan.
A run already admitted stops once discovery is pending. Every commit to a stream
or its links takes the stream lock (`SyncStreamManager.lock_current`): a page, a
push's reflection, a sweep's phase and absences, a retained failure, a conflict
decision. There the stream's integration, read with the stream, is asked
`require_discovery_ready()`: a pending discovery refuses transiently, and so does
a disconnected integration's, which runs when it is connected again; one that
finished without success refuses permanently with its own operator message. The
driver asks again, on the integration as stored (one read), before each remote
write (each write-back of a two-way page, each push candidate,
`RecordLink.resolve_conflict`) and each reset (`reset_stream`). A secret
re-entered or a credential attached since admission leaves discovery pending, so
the run sends nothing more and commits nothing it read (a transient
`IntegrationError`); earlier pages and their cursor stay, and the next run waits
for discovery. A commit that rests on no remote fact goes through
`angee.integrate.states.exempt_from_discovery()`, the one way past that check, named
where it commits: pinning and unpinning a record, dismissing a failure, and
reopening a conflict whose follow-through was refused. So does the reflection of a
write already sent, and the remote's refusal of one: its effect has landed, so a
page that sent a write commits what it read and sent, then stops. Retrying a
failure asks for remote work and waits for discovery.
A workflow sync step checks readiness before any IO or lock
(`workflows_integrate.steps.bridge_io`): a pending discovery parks it in a time
wait, with the discovery message as a note and no attempt spent, and a failed
one fails it with that message. Once it holds the bridge lock it asks again, on
the bridge as stored (`Integration.require_stored_discovery_ready`), and waits as
for contention when that refuses. One limit is left there: a step already in its IO
when discovery turns pending meets the refusal inside it, spends that one attempt
(as a transport failure caused by the refusal), and the next attempt waits.
Outbound delivery asks the transport channel's integration the same way
(`angee.messaging.delivery.run_message_delivery`), before and again under the
delivery lock: a pending discovery defers the send as lock contention does,
spending no attempt, and a failed one fails it with the discovery's message.
Discovery's own apply writes no stream. While a run holds the sync lock discovery
cannot settle, so readiness stands for the generation the run was admitted under.
Three limits still hold: a multi-partition workflow step runs without the sync
lock, so a discovery that succeeds between a page's extraction and its commit
lets that page commit; an attach on a capability that requires no discovery
settles at once and does not stop a run; and the check before a write is not
atomic with a re-entry, so an adapter that reads its credential again between
the check and the send can send that one write with the new secret.

An HTTP API connection (`integrate.HttpApiConnection`, a plain Integration child
like Tavily's, with no sync) holds an https base URL, the exact hosts a full URL
may use and a credential (a static token sent in its named header or query
parameter, or as a bearer token; OAuth; basic auth). Changing where it sends its
credential, its base URL or allowed hosts, needs write on that credential, as
does lending it to a workflow principal (`delegate`). Untrusted XML, from CardDAV
or a workflow request, is parsed by `angee.integrate.xml.parse_untrusted_xml`,
which refuses any document type; integrate registers the Expat floor check
`angee.E035`. `HttpClient.request(deadline=)` bounds a whole request.

A vendor's JSON request is `HttpClient.request_model` ([outbound HTTP](http.py)):
one pinned, size-capped request whose answer is validated into a Pydantic model;
a capped request asks for an unencoded answer. Whatever brings it no usable
answer is one `HttpRefusal`, classified once: a transport failure, a 408, a 429
or a 5xx other than 501 and 505 is transient and waits for the answer's
`Retry-After`; any other status, and
a success that is over the cap, cannot be decoded or does not validate, are
permanent, because the same request brings the same answer. The status decides
before the body does: a refused answer whose body is over the cap or cannot be
decoded keeps its status, with no body, and is never read past the cap. A
whole-resource poll reads a permanent answer again on its next run. The rest is
the adapter's to state: a pager shrinks its page, and an adapter that reads one
record per request raises that record's oversized or unreadable answer as the
record's `SemanticError`, so the driver quarantines it while the page of results
continues (Notion's page content does). The vendor's
`error=` factory turns the refusal into its `IntegrationError` with
`HttpRefusal.as_error(error, service, *, public_message=None, transient=None, retry_after=None)`,
whose default message names the service and nothing the answer said. The vendor
states its own cases through that hand-off, reading their signals from the
refusal's `status`, `body` and `headers`: its words as `public_message`, a
refusing status it knows a later attempt outlives (a rate limit answered with a
403) as `transient=True`, and a wait its body or headers name as `retry_after`,
used instead of the answer's `Retry-After` and implying transience. The
refusal's `headers` are a read-only copy of the answer's without the credential
and cookie headers, and neither its `repr` nor any owner message shows a header
value. A refusal keeps the failure that stopped its request: its `cause` tells a request
`not_sent` ("could not be reached") from one `unreachable` after it may have
been sent ("did not answer"). Not yet on the refusal: `download_bounded` (and
`download_capped` over it) returns `None` alike for its size, deadline and
redirect limits, and it and `stream` raise the raw transport error, so their
callers (calendar feeds, media and attachment downloads, page analysis) word and
classify a failed download themselves; moving them onto the refusal is the
remaining work. A request the
HTTP library will not build, a header value it cannot encode or will not send,
is `not_sent` and permanent (`RequestNotBuiltError`), worded as a request that
could not be sent as configured; it chains none of the library's text, which
quotes the value, a credential perhaps.

`IntegrationError(public_message, transient=…, retry_after=…)` owns the optional
positive provider horizon. Integrate's own console actions are guarded by
`integrate.schema.integration_action_guard`, `action_guard` with an
`IntegrationError` as an expected refusal: it is answered in band with its public
message (an `OAuthFlowError` keeps its code), and a permanent one is logged at
warning level. `RequestNotSentError` declares that no HTTP request
bytes were written; its `transient` says whether a later attempt can send it: a
failed connect, DNS or TLS handshake can be retried safely, a request the library
would not build (`RequestNotBuiltError`) cannot. Callers read `transient`, never
the type.
Failures after sending retain an uncertain transport outcome. A hint implies transience unless explicitly declared
otherwise. Aggregate failures retain a partition's horizon even when another
partition has a permanent refusal. `BridgeSyncError` retains stream
and partition identity and is transient when `is_transient_failure` holds for
every failed partition's cause, using their longest hint. Bridge schedules at the later of its normal interval
and that hint, while paused rows stay unscheduled.

Concrete types compose `IntegrationOAuthMixin` (included in `BridgeTypeMixin`)
and the public connection projection. Native scalar annotations read credential
status, vendor hints and the selected concrete implementation through elevated
subqueries. Native prefetch hints batch credential-owned refresh evidence, and
REBAC permission projections batch the declared admissions. Credential status
and reconnect health are null for readers who cannot write the integration; secret material is never
projected. Live sessions require completed discovery in addition to healthy
runtime status.
`ConnectOAuthButton` accepts optional vendor-owned labels. Its optional `row`
path consumes `CONNECT_RECORD_FIELDS`; existing callers may keep their own
selection and supply `start({redirectUri, next})` without a row. integrate
contributes the record's Connect verb (`INTEGRATION_CONNECT_ACTION_ID`) at the
`integrate.Integration#actions` parent, so every subtype's record page offers
it, read "Reconnect" once its grant needs new consent; the server's
`can_connect` decides whether it shows, and the consent re-attaches the same
record when it names the bound account. Resume reads "Reconnect" on a
disconnected record that still holds a healthy grant.

Integration capabilities use native Hasura resources with
`IntegrationWriteBackend`. Its creation factory prepares implementation defaults
before validation; updates dispatch connection, lifecycle, ownership and config
changes through `Integration.prepare_patch`. Credential references resolve through
the caller's native write queryset, so hidden credentials are refused as not
found. Provider and VCS console writes retain their administrator gate while
their forms inherit the generated resource's writable and required fields.

`Integration`, `WebhookSubscription` and `ExternalAccount` compose `OwnerMixin`:
`owner` is a column, never a stored tuple. An editable integration owner changes
through `transfer_ownership`, including native Hasura patches. A
platform-managed integration is inserted with `save(ownerless=True)`. An external
account takes only the owner its linking verb names; that verb claims an unowned
account, and disconnect releases only the caller's ownership. Its transfer is
admin-only because sign-in resolves an identity to its owner. A credential's
`user` relation names whose authority it carries; it is not ownership.

### Configured field mappings

A provider that imports configurable fields can use a registered
[`FieldMapping`](mappings.py). A target addon registers the class through
`ANGEE_FIELD_MAPPING_CLASSES.<key>` in autoconfig. The class declares a target
model label, code version, logical fields built from import-export `Field` and
`Widget`, and any required slots or typed configuration. The provider decodes
values by stable source ID, validates the logical field bindings, and keeps only
the bound input values needed for replay. A present null is passed through
native field cleaning. An absent bound value is a record-local refusal.

The mapping's `project` returns comparable JSON and a digest for any references
that can change independently of the source. Its `apply_record` writes through
the target owner's API inside the driver's record savepoint, and
`withdraw_record` withdraws its link's assertions by default. A source adapter
retains stream identity, contributes the validated binding identity and code
version to `MappingContribution`, and reports bad input as `mapping_refused`
without copying source values into the failure details.
