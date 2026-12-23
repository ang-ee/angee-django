---
name: integrate-bridges
description: "Adds a bridge or sync source on angee.integrate: a BridgeImpl adapter selected by ImplClassField, StreamDefinition partitions and SyncStream cursors, RecordLink replicas, credentials and OAuth presets, live sessions, tests. Use for 'add a bridge', 'sync a vendor', 'new channel backend'."
---

# Integrate Bridges

Run `angee-design` first. Integrate owns connection intent, credentials, scheduling and the stream driver; a
source addon contributes one adapter class, its registry key and its tests. Reference example throughout:
`src/angee/messaging_integrate_imap` (a `ChannelBackend` over IMAPClient); the generic test adapters live in
`src/angee/integrate/testing/adapters.py`.

## Use when

- "Sync `<vendor>` mail / contacts / repos / events into `<addon>`."
- "Add an `<x>_integrate_<vendor>` addon" or "a new channel / directory / VCS backend."
- "Add a live session (QR pairing, long-lived connection) for `<vendor>`."
- "Write back local changes to `<vendor>`" or "resolve a sync conflict."
- Not for the OAuth login flow itself (`iam_integrate_oidc`) or workflow-driven stream stages (`workflows_integrate`).

## Owners

| File or module | Owns | Reference |
|---|---|---|
| `src/angee/integrate/README.md` | The owner table: connection, epochs/cursors, links, failures, adapter contract, console | the owner table in `src/angee/integrate/README.md` |
| `impl.py` | `IntegrationImpl`, `BridgeImpl` (adapter contract), `LiveBridgeImpl` (session facts, `start_live`) | `src/angee/integrate/impl.py` |
| `models.py` | `Integration`, `Bridge` (scheduling, locks, live state), `SyncStream` + manager, `RecordLink` + manager, `Credential`, `OAuthClient` | `src/angee/integrate/models.py` |
| `states.py`, `streams.py` | `StreamDefinition` knobs; `StreamPage`, `RecordChange`, `ApplyResult`, errors, driver verbs | `src/angee/integrate/states.py`; `CursorInvalid`, `SemanticError`, `open_stream`, `advance_stream`, `reconcile_stream`, `sync_bridge` in `src/angee/integrate/streams.py` |
| `credentials.py`, `oauth/providers.py` | `CredentialKind` handlers; `OAuthProviderType` presets via `ANGEE_OAUTH_PROVIDER_TYPE_CLASSES` | `CredentialKind`, `CredentialKindHandler` in `src/angee/integrate/credentials.py`, `src/angee/integrate/oauth/providers.py` |
| `tasks.py`, `scheduler.py`, `constants.py` | Due-bridge and discovery dispatch, `run_bridge_session`, task names and tick constants; a manual request is `Bridge.request_sync` | `discover_connection`, `sync_bridge_now`, `sync_due_bridges`, `run_bridge_session`, `ensure_bridge_sessions` in `src/angee/integrate/tasks.py`; `enqueue_pending_discoveries`, `enqueue_due_bridges` in `src/angee/integrate/scheduler.py` |
| `session.py`, `session_runner.py`, `session_process.py`, `live.py` | Worker-only loop, outcome handling, fresh-interpreter host, console-safe pairing facts | `LiveSession` in `src/angee/integrate/session.py`, `run_bridge_session_job` in `src/angee/integrate/session_runner.py`, `BridgeSessionProcess` in `src/angee/integrate/session_process.py`, `PairingState` and `session_store_path` in `src/angee/integrate/live.py` |
| The capability's donor | The concrete bridge model a source extends (`messaging.Channel`, `parties.Directory`, `integrate_vcs.VcsBridge`) and its `ImplClassField` | `Channel` and its `backend_class` in `src/angee/messaging/models.py`, `ChannelBackend.registry_setting` in `src/angee/messaging/backends.py` |
| `testing/` and `tests/` | Native registry fixtures, scripted adapters and the test bridge contribution | `make_integration` and `current_stream` in `testing/records.py`; `ConnectionAdapter` and `LiveConnectionAdapter` in `testing/adapters.py`; `ConnectionBridge` in `tests/models.py` |

## Reuse first

- The capability's backend base before `BridgeImpl` itself: `ChannelBackend` already implements `apply_record`
  through `Message.objects.ingest`, `finish_page`, `test_connection` and `deliver` (`src/angee/messaging/backends.py`).
- The stream driver: `open_stream`, `advance_stream`, `reconcile_stream`, `push_stream`, `sync_bridge`
  (`src/angee/integrate/streams.py`) own paging, cursor commit, quarantine, conflicts
  and parallelism; an adapter extracts and applies only.
- `Bridge.run_sync`, `claim_sync`, `record_sync_error`, `update_live_state`, `claim_live_account`
  (`src/angee/integrate/models.py`) own lifecycle, telemetry and locks.
- `Credential.auth_headers`, `ensure_fresh`, `Integration.fresh_credential` and `load_connection_credential`
  (`src/angee/integrate/models.py`) own token material and refresh; `HttpClientMixin`/`angee.integrate.http` own outbound HTTP with the SSRF pin,
  and `HttpClient.request_model` is a vendor's typed JSON request.
- `IntegrationError(public_message, transient=, retry_after=)` (`src/angee/integrate/errors.py`) is the only
  exception an operator sees; `RequestNotSentError` marks a request not sent, safe to retry when `transient`.
- `LiveSession` (`src/angee/integrate/session.py`) owns the wake loop, QR reporting and cooperative stop;
  `session_store_path` (`src/angee/integrate/live.py`) owns the store convention.
- The stack rows for the protocol client ([Backend](../../../../../docs/stack.md#backend): the IMAPClient, neonize and telethon rows); parse with
  the library, never a hand-rolled protocol.

## Steps

1. **Create the addon and pick the donor.** Folder `src/angee/<capability>_integrate_<vendor>` (`angee-addon`);
   `[project].dependencies` names the capability/integrate distributions and vendor client
   (`src/angee/messaging_integrate_imap/pyproject.toml`). If the capability has no concrete bridge yet → add it
   there first as a `Bridge` child declared with `inherits="integrate.Integration"` and an `ImplClassField` selector
   (`Channel` in `src/angee/messaging/models.py`), never in the vendor addon. **Owner rule:** the capability owns
   the row, the vendor addon owns one implementation ([Repository Role](../../../../../AGENTS.md#repository-role)).

2. **Register the implementation key in `autoconfig.py`** (IMAP):

   ```python
   SETTINGS = {
       "ANGEE_CHANNEL_BACKEND_CLASSES.imap": "angee.messaging_integrate_imap.backend.ImapChannelBackend",
   }
   ```

   The dotted key merges into the capability's registry named by the base class `registry_setting`
   (`src/angee/messaging/backends.py`); `ImplClassField.check()` validates it. Seed the vendor row under
   `[resources] master` with `adopt = "slug"`. **Owner rule:** the registry setting and `ImplClassField` own
   selection ([stack](../../../../../docs/stack.md#backend) "Implementation-registry choice"); no addon-local lookup table.

3. **Write the adapter** (IMAP, abbreviated; `ImapChannelBackend` in `src/angee/messaging_integrate_imap/backend.py`):

   ```python
   class ImapChannelBackend(AnymailEmailChannelBackend):
       key = "imap"; label = "IMAP"; icon = "mail"
       defaults = {"vendor": "imap"}
       client_class = IMAPClient                       # seam tests replace with an in-memory server

       def streams(self, *, deadline=None) -> tuple[StreamDefinition, ...]:
           self._load_credentials(); client = self._connect()
           return tuple(StreamDefinition(key="messages", partition=name)
                        for name in sorted(self._select_mailboxes(client)))

       def extract(self, stream, page_bound, *, deadline=None) -> StreamPage:
           self._load_credentials()                     # row reads are fine here: no transaction is open
           ...  # bounded fetch; UIDVALIDITY change -> raise CursorInvalid()
           return StreamPage(records=messages, cursor=deepcopy(self._cursor), exhausted=not work.uids)

       def test_connection(self) -> str:
           ...  # dial, log in, log out; failures raise ImapError (an IntegrationError)
   ```

   `streams()` declares each partition once with its `StreamDefinition` knobs (`kind`, `direction`, `cursor`,
   `reconcile_interval`, `absence_threshold`, `tombstone_retention`, `snapshot`, `authoritative`, `mapping_version`
   or `mapping_contributions`, `config`, `container`; `StreamDefinition` in `src/angee/integrate/states.py`). If one
   declarer owns the mapping → bump `mapping_version`. If several declarers compose it (a base plus the consumer
   addons that map more fields) → declare `mapping_contributions` as one `MappingContribution(key, version,
   sequence=...)` per part, in any order, and never a version of your own: integrate orders the parts by sequence,
   then key, and the stream retains the ordered list and gives
   every change of it a new version (`SyncStreamManager.current` in `src/angee/integrate/models.py`), never a
   bridge-side column. A directory composes its consumers' `DirectoryMapping` classes into its contacts stream this
   way (`DirectoryBackend.contacts_stream` in `src/angee/parties/backends.py`); a pull-only vendor backend only asks
   its source for `mapped_fields()` and passes their values to `observe(..., row=...)`. If a partition is itself a
   record of another
   stream (an address book, a calendar) → declare that parent stream with `holds_containers=True`, create the
   container row in its `apply_record`,
   report a complete listing's misses as `StreamPage.absent`, and declare one child per
   `RecordLink.objects.containers_of(bridge, key)` link with `container=<link>` and `partition=<link external key>`
   (`DirectoryBackend.streams` in `src/angee/parties/backends.py`); the driver pauses the child of an unavailable
   container and retires the child of one that stops observing. `extract` returns one page and the cursor that
   covers it; the driver commits both. If the source is a mutable replica → return `RecordChange` rows and implement
   `enumerate_keys`, `read_keys` (set `supports_identity_reads = True`) and, for two-way, `local_changes` +
   `write_back` (`src/angee/integrate/impl.py`). If the capability base already builds and applies records
   (`DirectoryBackend` in `src/angee/parties/backends.py`, `CalendarBackend` in `src/angee/calendar/backends.py`) →
   implement its capability-named hooks (a directory's `extract_contacts`, `read_contacts` and `contact_keys`),
   make payloads with its `observe` and pages with its `record_changes`, declare its `direction`, and inherit
   `read_keys`, `enumerate_keys` and `apply_record`; otherwise apply through the domain's idempotent ingest verb and return
   `ApplyResult(target=...)` (`ChannelBackend.apply_record` in `src/angee/messaging/backends.py`). **Owner rule:**
   [Integration and worker contracts](../../../../../docs/backend/guidelines.md#integration-and-worker-contracts): the cursor commits with the records it
   covers, the driver alone promotes links, adapters never persist cursors or credentials.

4. **Credentials and OAuth.** Read material through the row, and reload the credential per unit of work
   (`Integration.fresh_credential()`): a credential instance answers from the snapshot it was loaded with, so a
   revocation or re-entered key reaches only a reloaded instance. Then call
   `credential.auth_headers()`, the kind's own authorization (`src/angee/integrate/models.py`); a vendor SDK that
   takes a raw token reads `credential.secret_value()`, which a key-only kind leaves empty. A
   minting kind (`jwt_bearer`) needs the backend's scopes: `credential.auth_headers(scopes=...)`, called in
   autocommit. Kinds are `CredentialKind` handlers (`src/angee/integrate/credentials.py`). If the vendor already
   has a client (Google's `google` row from `src/angee/integrate_google/providers.py`) → set `oauth_client` to its
   slug and declare the adapter's extra scopes in `oauth_scopes` (`OAuthConnectIntent` in
   `src/angee/integrate/impl.py`). If the scope is each provider's own (a protocol, such as IMAP over XOAUTH2) →
   keep the `{vendor}` client and override `oauth_scopes_for(oauth_client)` to read it from the client's provider
   preset, answering `None` for a provider that declares none and `()` for no client (`ImapChannelBackend.oauth_scopes_for` in
   `src/angee/messaging_integrate_imap/backend.py` over `OAuthProviderType.imap_access`). The adapter's
   `credential_blocker` is its own refusal of a credential, reading no row; `credential_blockers`, its batch
   answer for the picker and every attachment, is integrate's (`OAuthConnectIntent` in
   `src/angee/integrate/impl.py`), and the model declares none. If one account must sign in at most one live row
   of this backend → declare `one_integration_per_account = True` (`IntegrationImpl`: "Already connected", one
   batched read and the credential's row lock), never a copy of it. If it reads with one of the user's accounts
   → its `credential_blocker` composes `Integration.reads_with`, and its connect dialog offers
   `Integration.connectable_credentials` through the `ConnectWithAccount` interface and
   `ConnectWithAccountAction` (`src/angee/integrate/README.md`), never a local picker. If the vendor needs an OAuth preset → subclass `OAuthProviderType` with a
   unique `key` and contribute
   `"ANGEE_OAUTH_PROVIDER_TYPE_CLASSES.<key>"` (`src/angee/integrate/README.md`, `RefiningProvider` and `ContributedProvider` in `src/angee/integrate/testing/oauth.py`). If the
   connection must locate a remote resource first → `requires_connection_discovery = True` with
   `discover_connection`/`apply_discovery` (`IntegrationImpl` in `src/angee/integrate/impl.py`, `src/angee/integrate/README.md`).
   **Owner rule:** integrate persists credentials and the discovery fence; adapters return facts (`src/angee/integrate/README.md`).

5. **Live sessions (only for a long-lived connection).** Subclass `LiveBridgeImpl`: set `session_queue` (a
   dedicated queue; the stack runs it on the threads pool), `session_class` (a worker-only `LiveSession`
   subclass), and `session_isolation = "process"` when the vendor SDK can abort the interpreter
   (`LiveBridgeImpl` in `src/angee/integrate/impl.py`; fixture: `LiveConnectionAdapter` in `src/angee/integrate/testing/adapters.py`). The capability's row
   sets `live_impl_field` to its selector (`src/angee/messaging/models.py`). `start_live` enqueues
   `integrate.run_bridge_session` with `expires` of one tick (`LiveBridgeImpl.start_live` in `src/angee/integrate/impl.py`); the
   reconciler `ensure_bridge_sessions` restarts healthy connected bridges (`src/angee/integrate/tasks.py`).
   Add the queue to `celery_queues`. [Live queue discovery](../../registry.py) reads all registered
   live implementations without loading rows. The [coverage check](../../checks.py) compares those
   queues with `ANGEE_JOB_QUEUES` when supplied. See [worker checks](../../../jobs/README.md#worker-checks)
   for external workers. The separate `integrate.sync_bridge_now` task uses the bulk kind on prefork.
   **Owner rule:** [Task pitfalls](../../../jobs/skills/jobs-tasks/references/pitfalls.md)
   "A long-lived Celery task needs the three-check wake loop": `LiveSession` owns it; a session never writes `lifecycle` ([Integration and worker contracts](../../../../../docs/backend/guidelines.md#integration-and-worker-contracts) "A lifecycle column is declared intent").

6. **Errors and operator messages.** Raise an `IntegrationError` subclass composed from facts the operator owns
   (`ImapError` in `src/angee/messaging_integrate_imap/backend.py`); pass `transient=`/`retry_after=` for throttling.
   Over HTTP, `HttpRefusal` (`src/angee/integrate/http.py`) classifies every failed answer once: send with
   `self.http.request_model(method, url, model=..., error=lambda refusal: refusal.as_error(VendorError, "Vendor"))`.
   The vendor states only its own cases, never a status table of its own, through that hand-off
   (`as_error(error, service, *, public_message=None, transient=None, retry_after=None)`: its words, a refusing status
   it knows to be transient, and a wait its body or headers name, used instead of the answer's `Retry-After`), reading
   their signals from the refusal's `status`, `body` and `headers` (a copy without credentials or cookies). A refused
   answer keeps its status even when its body is over the cap or cannot be decoded. If the adapter reads one record
   per request → it raises that record's oversized or unreadable answer as the record's `SemanticError` (the
   `NotionSnapshot.content_refused` path in `src/angee/knowledge_integrate_notion/backend.py`); integrate does not.
   Record-level refusals raise `SemanticError` (quarantined, page continues); infrastructure errors propagate
   (page rolls back) (`BridgeImpl.apply_record` in `src/angee/integrate/impl.py`). **Owner rule:** [Integration and worker contracts](../../../../../docs/backend/guidelines.md#integration-and-worker-contracts)
   "An integration failure reaches the operator only as an IntegrationError".

7. **Test the bridge.** Script the vendor, never patch the adapter: HTTP through `mock_transport`
   (`src/angee/integrate/testing/http.py`), a protocol client through the owner's in-memory server behind the
   `client_class` seam (`ImapServer` and `imap_server` in `src/angee/messaging_integrate_imap/testing/server.py`,
   whose scripted events cover withheld answers, expunges and refusals); the driver path with `make_integration(..., model=Channel,
   backend_class="imap")` and `current_stream(bridge, "messages", partition)` (`src/angee/integrate/testing/records.py`), then
   `open_stream`/`advance_stream` or `Channel.run_sync` onto real tables (the `src/angee/messaging_integrate_imap/tests/test_messaging_imap.py` module docstring).
   Generic contract tests use `MemoryAdapter`/`ReadKeysAdapter` (`src/angee/integrate/tests/test_integrate_streams.py`) and the
   `ConnectionBridge` fixture registered under `ANGEE_TEST_CONNECTION_CLASSES` (`src/angee/integrate/tests/autoconfig.py`). Live
   loops use `FakeLiveSession` (`src/angee/integrate/testing/live.py`). Install `angee.integrate.testing` after
   `angee.integrate` in a bare host (`src/angee/integrate/testing/__init__.py`). **Owner rule:**
   [source-addon test models](../../../../../docs/checks.md#source-addon-test-models) own concrete adoption.

8. **Expose operator surfaces through the owners.** Connection test, pause/resume/disconnect, resync and
   conflict resolution already exist on the console schema and `Streams` views (the owner table in `src/angee/integrate/README.md`); a vendor
   addon adds only vendor-specific verbs on the donor row (`ImapChannel` in `src/angee/messaging_integrate_imap/models.py`)
   through `angee-graphql` and `angee-pages`.

## Do not

- A private cursor table, checkpoint column or `last_synced_at` on the bridge: `SyncStream.cursor` and its generation own position ([Integration and worker contracts](../../../../../docs/backend/guidelines.md#integration-and-worker-contracts) "The cursor commits with the records it covers").
- A container's remote id in a column (`source_href`, `external_ref`) or a container row created in `streams()`: the parent stream's `RecordLink` owns its identity and its apply path creates the row; the child names it as `container` (`BridgeImpl.streams` in `src/angee/integrate/impl.py`, the container paragraph of `src/angee/integrate/README.md`).
- Persisting the cursor, promoting a link or writing credential material inside an adapter: the driver and credential manager own those (`BridgeImpl.apply_record` in `src/angee/integrate/impl.py`, `src/angee/integrate/README.md`).
- Choosing a winner on divergent edits or a remote tombstone against a local edit: conflicts await explicit resolution ([Integration and worker contracts](../../../../../docs/backend/guidelines.md#integration-and-worker-contracts) "Compare both mapped sides with their pinned applied base").
- Running `extract`/`enumerate_keys` inside an enclosing transaction, or network IO inside `prepare_page`/`apply_record`: extraction runs outside the page transaction and may read the row (the IMAP adapter reloads credentials per page through `fresh_credential`, `ImapChannelBackend._load_credentials` in `src/angee/messaging_integrate_imap/backend.py`, `src/angee/integrate/models.py`); the driver refuses extraction in an atomic block (`advance_stream` in `src/angee/integrate/streams.py`) and application does database work only (`src/angee/integrate/impl.py`; [Integration and worker contracts](../../../../../docs/backend/guidelines.md#integration-and-worker-contracts) "The cursor commits with the records it covers").
- Re-raising a vendor exception's text or passing `str(exc)` to the operator ([Integration and worker contracts](../../../../../docs/backend/guidelines.md#integration-and-worker-contracts) "An integration failure reaches the operator only as an IntegrationError").
- A `LiveBridgeImpl` without `session_queue`, which would put a session that outlives a tick on the shared prefork queue: `start_live` refuses it (`LiveBridgeImpl.start_live` in `src/angee/integrate/impl.py`; [Task pitfalls](../../../jobs/skills/jobs-tasks/references/pitfalls.md) "A long-lived Celery task needs the three-check wake loop").
- A worker writing `Integration.lifecycle` to report an outcome: report on `runtime_status` and the live desire ([Integration and worker contracts](../../../../../docs/backend/guidelines.md#integration-and-worker-contracts) "A lifecycle column is declared intent").
- A second scheduler, polling loop or `models_with` registry for bridges: `integrate.sync_due_bridges` and `ensure_bridge_sessions` own dispatch (`src/angee/integrate/tasks.py`; [Integrate pitfalls](references/pitfalls.md) "Bridge scheduling follows the final MTI kind").

## Verify

Done means: the key resolves through the capability's `ImplClassField` (its `check()` passes), `streams()`
declares each partition once, a driver round trip commits records with their cursor and a repeated run is
idempotent, `test_connection` returns an operator message and raises only `IntegrationError`, and (live) the
session exits within one wake on stop, shutdown and lost lock.

- In a lane (jj workspace: no host, database or JS install): the addon's host
  (`uv run --locked python -m angee.base.testing.host angee.<addon>`), integrate's host for
  `src/angee/integrate/tests/test_integrate_streams.py`, ruff and mypy on touched files, `tests/test_layering.py` —
  [Python and composition contracts](../../../../../docs/checks.md#python-and-composition-contracts). PostgreSQL-only
  concurrency modules skip on SQLite and are reported separately.
- Only on integrated `src`: composed host boot, resources load of the vendor row, SDL/codegen for any schema
  change, the stack's queue worker for the session queue, and a browser pass over the Streams tab —
  [composition and schema](../../../../../docs/checks.md#composition-and-schema), [browser verification](../../../../../docs/checks.md#browser-verification).
- Loop: `.agents/skills/slice/SKILL.md`. False green: in-memory client tests prove parsing and paging, not the
  cursor commit; only a driver test on real tables does ([what CI actually runs](../../../../../docs/checks.md#what-ci-actually-runs)).

## Pitfalls

- Declaration knobs `cursor`, `absence_threshold`, `tombstone_retention`, `config` seed the first generation only; an unset `reconcile_interval` adopts its declaration on open, and a changed snapshot mode takes its declared cadence. A changed `direction`/`snapshot`, an increased `mapping_version` or any change of the `mapping_contributions` list opens a new baseline and a changed `kind` is refused (`src/angee/integrate/README.md`).
- A composed mapping's version is not the sum of its parts: removing a part lowers the sum and exchanging one can keep it, which would skip the replay. Declare the parts as `mapping_contributions` and let the stream retain them (`src/angee/integrate/README.md`); a change of their sequence order is a change, because parts apply in order, and a renumbering that keeps it is none.
- A declared snapshot without `reconcile_interval` closes after its baseline; a missing interval alone never means read-once ([Integration and worker contracts](../../../../../docs/backend/guidelines.md#integration-and-worker-contracts) "Read-once requires a snapshot source and closure").
- Advisory locks are process-local on SQLite: `claim_account` is serialized by the lock, not the database (`claim_account` in `src/angee/integrate/impl.py`, `task_locks_are_cross_process` in `src/angee/base/locks.py`).
- A child capability's second intent axis (live desire) is unset by generic lifecycle verbs; the reconciler selects on lifecycle and closes it ([Integrate pitfalls](references/pitfalls.md) "An Integration child's second intent axis").
- A latching `runtime_status=ERROR` gate must be cleared by the repair verb itself ([Integrate pitfalls](references/pitfalls.md) "A latching gate needs a reset").

## Read next

- [Integrate pitfalls](references/pitfalls.md)
- [Integration and worker contracts](../../../../../docs/backend/guidelines.md#integration-and-worker-contracts)
- [Integrate README](../../README.md), [Stack: backend](../../../../../docs/stack.md#backend): the authlib, httpx2 and provider SDK rows
- Skills: `angee-addon`, `angee-models` (the donor row), `jobs-tasks` (queues, budgets), `angee-resources` (the vendor row), `angee-tests`, `slice`

## Sources

<!--
Docs: src/angee/integrate/README.md (whole); docs/backend/guidelines.md sections Record sync, Integrations and workers, Integration and worker contracts (cited by anchor and bullet title); docs/stack.md #backend (messaging-protocol rows and the implementation-registry choice); docs/checks.md #python-and-composition-contracts, #source-addon-test-models, #composition-and-schema, #frontend-packages-and-addon-fragments, #browser-verification, #what-ci-actually-runs; AGENTS.md (Repository Role).
Code: src/angee/integrate/{impl.py,states.py,streams.py (def list),models.py (def list),session_process.py,live.py,session.py,session_runner.py,sync_runner.py,tasks.py,scheduler.py,queue.py,constants.py,autoconfig.py,pyproject.toml,credentials.py (def list),errors.py (def list),http.py (def list),discovery.py (def list),locks.py (def list),testing/*};
src/angee/messaging/backends.py; src/angee/messaging/models.py; src/angee/messaging_integrate_imap/{pyproject.toml,autoconfig.py,README.md,backend.py,models.py};
src/angee/platform_integrate_vcs/pyproject.toml; src/angee/integrate/testing/{adapters.py,streams.py}; src/angee/integrate/tests/{conftest.py,test_integrate_streams.py,test_integrate_live.py}; src/angee/messaging_integrate_imap/tests/test_messaging_imap.py; tests/{conftest.py,settings.py}.
Doc gaps: no docs/ walkthrough for writing an adapter; the contract is in impl.py docstrings and the README; derived from IMAP and the test adapters.
Mismatches: platform_integrate_vcs is a catalog tier, not a bridge (its bridge is integrate_vcs.VcsBridge); src/angee/integrate/README.md links owner modules by bare filename while docs/ link with paths.
-->
