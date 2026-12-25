# Changelog

Notable structural and behavioral changes to the Angee framework and its addons.
The format loosely follows [Keep a Changelog](https://keepachangelog.com).
Releases get version-keyed headings; earlier pre-release entries remain grouped
by the dated effort that landed them, newest first. Day-to-day detail lives in git history — this file
keeps the load-bearing decisions and the deferred follow-ups that outlive the
working plans that produced them. Principles live in `docs/`; concrete contracts
live in code docstrings.

## Unreleased — shared addon contracts, native embeddings and passage search

- **[Prefetched references show the display fields their model declares](docs/backend/guidelines.md#rebac).**
  django-zed-rebac 0.51.0 is the floor (`>=0.51.0,<0.52`). Under
  `REBAC_DISPLAY_FIELDS`, which base's autoconfig sets to `fallback`, REBAC now
  delivers a target the reader may not read on a caller-supplied to-one level as a
  display row, as its joined reads already did. Such a level is a `Prefetch` given a
  queryset, `rebac_prefetch_related()`, or the strawberry-django optimizer's rewrite
  of a relation into one, over a forward foreign key or one-to-one or a reverse
  one-to-one; a bare `Prefetch("fk")` delivers none.
  - `actor_scoped_to_one` and `actor_scoped_public_id` answer a page's unreadable
    references with their model's declared display fields, and a page of one row
    costs the same queries as a page of many.
  - A row no page prefetched, such as a mutation payload, reads its target on the
    relation's own level for that row alone, where it used a private lookup, so
    REBAC decides it as it does a page's. That level reads the target model's
    default queryset, not the selected type's queryset or optimizer hints. It costs
    two statements for a display row and one otherwise.
  - A plain to-one field the optimizer reads on such a level, and any code reading
    a relation a caller prefetched, now gets the display row where it got null.
  - A hidden forward key whose model declares no display fields is its identity
    (`redacted_reference`), on a page now as for a single row when the key is a
    `to_field` column. To-many levels deliver no display rows.
  - This retires the debt the joined display-row change below recorded: explicit
    and prefetched references are no longer identity-only.

  **Behavior change:** a `("id",)` declaration counts. It covers `iam.User` and the
  25 other framework models that declare it: `tags.Tag`, `money.Currency`,
  `storage.Backend`, `provenance.Changeset` and the rest. Their caller-supplied
  to-one levels deliver identity-only display rows. Such a level may filter, group
  or deduplicate only on the model's key, the relation's matching key and its
  display fields, the default manager's filters included. REBAC refuses with
  `PermissionDenied`:
  - any other filter, `GROUP BY` or `distinct()`, including one across a relation;
  - a subquery at any depth not read as the level's actor (one carrying its own
    `sudo()` or `system_context()` is allowed);
  - a sliced queryset combined with `|` or `^`;
  - hand-written SQL.

  So a caller's `Prefetch("owner", queryset=User.objects.filter(is_active=True))`
  now raises. No framework read is refused. A declaring model also declares what
  its default manager filters, which `AngeeManager.filtered_fields()` names (a
  trashable model's `is_trashed`). `angee.E066` now refuses one that does not at
  startup, instead of every such reference failing at runtime. On a prefetch level
  that column shows nothing more; a joined reference, which does not apply the
  default manager, shows whether an unreadable target is trashed. `angee.E066`
  also refuses a declaring model that omits a state field `StateTransitions`
  guards. REBAC hides a display row's other columns by assigning them `None`,
  which the guard refuses on a loaded row (`TransitionNotAllowed`), joined or
  prefetched. Declare the state or no display fields; no framework model needs to. The guideline
  rule now reads "Unreadable references retain identity; declared display fields
  appear on every to-one reference". No migration or schema change.

- **[Executed-plan assertions have one test owner](src/angee/base/testing/queries.py).**
  `capture_executed_plans(match)` replays each matched read a verb issued under
  `EXPLAIN (ANALYZE, FORMAT JSON)`, with its parameters, on exit and in a
  read-only savepoint it rolls back; a matched non-`SELECT` statement or
  `executemany` raises before it runs. Its docstring names what PostgreSQL
  refuses there, what the rollback undoes, and what the match must leave out
  (session-level advisory locks). `plan_nodes(plan)` walks a plan's nodes.
  `capture_planner_memory` shares the capture and its read-only explain. The
  inbox exclusion and checklist page checks use them in place of their private
  walkers, and their PostgreSQL plan contracts now run in the PostgreSQL lane.
  `PartQuerySet.attached_files` states its bound: its skip reason runs per
  candidate part, so a membership subquery (`parts__in`) is bounded by value on
  an indexed Part column, and an `Exists` is correlated with `OuterRef` on one.
  The docs section is now *Query budgets and plans*.
- **Prefork children get 30 s to start.** The jobs addon sets
  `CELERY_WORKER_PROC_ALIVE_TIMEOUT = 30` (Celery's default is 4 s). Since billiard
  4.3, macOS spawns prefork children, and each one sets up Django and every addon
  before it reports up. Under load that took longer than 4 s, so Celery killed each
  replacement child in turn and a worker kept losing children until restarted.
  Linux still forks, so its children report up at once. Restart workers to apply.
  No migration.

- **[Combined reads keep the parent reader and permission](src/angee/base/querysets.py).**
  A parent check admits only its own selection. Set operations scope each
  operand on its model, and Boolean combinations apply the reader's permission
  to the resulting selection.
- **[Hierarchy moves use one `update()` call](src/angee/base/models/hierarchy.py).**
  REBAC may split the write into key batches and validates the whole move
  before commit. Each moved row gets one history version. Forest creation
  validates every path before the first parent or path update.

- **[Which checklist items run is a selection outside the content token](src/angee/checklists/README.md#switch-items-off).**
  A model declares `ChecklistMixin.checklist_selection_expression()`, the SQL
  value of what decides it, and `checklist_switched_off(selection)`, the rule that
  turns it into the items switched off; `checklist_marks(selection)` validates
  the rule's answer and orders its codes as the checklist declares them.
  `ChecklistResultManager.select(record, revision=)` records the selection's
  marks itself, audited as `checklists.select`, on a record still at `revision`
  and not closed: `switched_off` for an item switched off, and for one switched
  on again its latest other result at the token restored when settled
  (`ChecklistResult.restored_from`), or the mark `switched_on` while its check
  waits. A check switched off or on records that item alone and moves no token.
  Gates read what is recorded and do not wait for a check switched on;
  `checklist_completed`, the stored state's `complete` and the new
  `ChecklistResultManager.completed(record)`, for a gate that should wait, need
  every item to follow the selection. A selection's inputs are an authorization
  surface the product gates. A finding for an item
  switched off raises `SwitchedOffChecklistItem`; `record_batch` marks the items
  switched off and raises `StaleChecklistSelection` for a batch of other items.
  `ChecklistState` keeps the marks it was assessed at (`marks`) and the
  items not applied yet (`unapplied`, `Unapplied`: `off` to mark, `on` to restore
  or mark `switched_on`, both applied whatever runs are open, and `check` while a
  `switched_on` mark waits for the run started once none is open at the token,
  which the open run's end asks for; `ChecklistRefresh.applies_selection`),
  and a refresh compares the marks, so a change of the rule reaches the records as
  a change of its value does.
  **Breaking:** `ChecklistMixin.checklist()` declares the mark codes
  `switched_off` and `switched_on` for every item of every model, and a donor
  that declares either is an `E004` problem; a finding carrying one is refused.
  A selecting model whose checklist does not extend that declaration is `E006`.
  `ChecklistStatuses` takes `output=` where it took `select=`.
- **[A checklist's run applies its selection and withdraws questions it no longer asks](src/angee/workflows_checklists/README.md#refresh-a-records-checklist).**
  The bridge's refresh withdraws the open question of an item switched off, so
  its run can end, and applies the selection before starting a run, on any
  offered record whose token the check workflow's user may read: the checklist
  owner records the marks, which need no write that a product lends only to an
  admitted run, and no empty run. A step asks nothing for an item switched off
  since it was resolved, and the refresh withdraws again once its marks record.
  An answer about an item switched off is refused when given
  (`checklist_question_stands`) and never applied by its step.
- **[The checklist sweep drains between full passes](src/angee/workflows_checklists/README.md#sweep-a-models-records).**
  A sweep makes the full pass, reading every offered record's token and
  selection, only when its model is due (`ChecklistSweep.due`): set by
  `refresh_checklists()` and every hour by `workflows_checklists.full_pass`.
  The minute's scheduled sweep drains what the stored states say is due
  (`ChecklistStateManager.stored`). A refresh that starts no run takes no place
  from `ANGEE_WORKFLOW_CHECKLIST_SWEEP_CONCURRENCY`. **Breaking:**
  A record outside the check workflow's reach is kept with its token
  (`ChecklistSweep.unreachable`): the drain leaves it until the token moves, the
  full pass takes it again, and a sweep says once how many it newly left out.
  `request_sweep` loses `recover_within`, `request_drain` sends a sweep that
  leaves the model as due as it is, and `records_to_refresh` returns each taken
  record's answer by key. **Consumers:** a change no request names now waits up
  to an hour for the full pass, where the scheduled sweep found it within a
  minute: call `refresh_checklists()` for what a token or selection reads.
- **[A change coalesced from a batch names its model](src/angee/base/signals.py).**
  `publish_bulk_update` sets `ModelChange.coalesced_from` on the rows it observes
  for an `AngeeModel.change_batch_targets` batch: the stored checklist state's
  publication of its records names `checklists.ChecklistState`. An observer that
  refreshes a record's checklist when the record changes skips those, so its
  refreshes no longer chain sweeps.
  **Upgrade:** `makemigrations` adds `ChecklistState.marks`,
  `ChecklistState.unapplied`, `ChecklistResult.restored_from` and
  `ChecklistSweep.unreachable`; migrate before the workers restart.
  `CHECKLIST_RULE_VERSION` is 2, so every stored checklist state is assessed
  again at the next provision. `restored_from` is a foreign key, so its migration also
  builds an index on the results table. On a large PostgreSQL host, build it
  concurrently and keep the migration state as declared: wrap the generated
  `AddField` in `SeparateDatabaseAndState`, with that `AddField` as its
  `state_operations` and the same field with `db_index=False` as its
  `database_operations`; then, in a second migration with `atomic = False`, a
  `SeparateDatabaseAndState` whose `database_operations` are one
  `AddIndexConcurrently` of `models.Index(fields=["restored_from"], ...)` and
  whose `state_operations` are empty. The history then agrees with the model, so
  `makemigrations --check` stays clean, and writes to results go on while the
  index builds. A host that cannot hold the lock the foreign key's check takes
  also adds the field with `db_constraint=False` there, and adds the constraint
  `NOT VALID` and then validates it with `RunSQL`.
  A model that later stops declaring a selection keeps its marks: bump its
  check-logic version with that change (`manage.py checklist_states` warns).
- **Agents know the current date.** An in-process agent answered relative-date questions
  ("due this month", "overdue") against a guessed year: every request sent only the agent's
  stored instructions. `render_current_date` (`angee.agents.context`) states the English
  weekday, ISO date, zone name and UTC offset in Django's current time zone, the project's
  `TIME_ZONE` unless a caller activated one. `PydanticAISessionRunner` resolves the zone on
  the task thread and sends the date as the named dynamic instruction `current_date` with
  `on_change='append'`: stored history keeps it in trusted instruction baseline and delta
  parts, never in a user prompt part, and a new day keeps the cached instruction prefix.
  `Agent.infer` (the `agent_call` workflow step) sends the agent's instructions and the date
  as native instruction parts through the new keyword `instructions` of
  `InferenceModel.infer` and `inference_request_parameters`, the date a dynamic part after
  the static text. The bounded runner now trims each request in `before_model_request`,
  before Pydantic AI settles the instruction prefix, instead of in `prepare_model_request`,
  which runs after it: a trim that drops the date's baseline or latest change opens a window
  from today's date. Its request budget counts the instructions sent once, and its history
  budgets measure messages without each request's recorded instructions, which a later run
  never sends again. Angee stores no person's time zone, so a turn reads in the project's
  zone. Operator-rendered runtimes (`claude_code`, `opencode`)
  receive their instructions once at provisioning and have no per-run seam here.
  `angee.agents.testing.drivers.freeze_current_date` fixes the stated date in tests. No
  migration.
- **Agents link every record a generated reader returns.** A `query_*` or
  `read_*` reader of a model identified by a public `ID` publishes a record
  reference per returned row under `PUBLIC_SOURCES_META`, as `search_pages`
  and `read_page` do, so the chat lists the rows as links to their records'
  pages. It declares `source_label=RECORD_REPRESENTATION`: the resource's
  `record_representation` labels each reference when the row projects it as a
  directly read text field every record reader may read (the `source_label`
  rule); otherwise the label is empty, and the chat's `RecordReference` reads
  the record's name as the viewer, in one batched read per model for each tool
  result, so people, organizations and parties show their names. An agent
  cites a record whose reference has an empty label by its ID
  (`read_agent_result`'s description). References come only from the rows the
  actor-scoped call returned, at most `MAX_QUERY_LIMIT` (50) per answer, each
  label stripped and cut to `SOURCE_LABEL_MAX_CHARS` (200). A row with a blank
  label is now referenced with an empty label instead of being left out, and a
  written record with one is recorded as written, its run record label left
  empty. A run record's label now keeps what its column holds instead of
  overflowing it. No migration or schema change.
- **Locked settings say why, and group controls are named by their label.**
  `Switch`/`SwitchRow` and `SegmentedControl` take `disabledReason` (the tooltip and
  accessible description, the control staying focusable), through the one
  `useDisabledReason` owner that `Button` and `Checkbox` now share; a `SwitchRow`'s
  `description` describes its switch, which its label names. `SegmentedControl.controlRef`
  lands on the pressed (or first enabled) item, for a widget's `controlRef`; its reason
  wins over `disabled`, locking the group (`aria-disabled`) while Tab and the arrow keys
  still reach its items; a given `value` controls the choice (`null` for none), a left-out
  one leaves it to `defaultValue`; an empty option can be chosen; its unused
  `allowEmpty` is removed. A widget whose
  control is a group declares `WidgetDefinition.controlLabelMode: "group"` (a
  `DescriptorField`'s own mode overrides it), and both form paths name it by the
  field's label (`aria-labelledby`) through `fieldLabelNamesGroup`. `Group` `hint`
  and `Field` `description` accept a message key, resolved as labels are; a declared
  `GroupDescriptor` resolves to a `ResolvedGroupDescriptor`. The switch widget's words
  are ui messages (`widget.toggle`, `widget.on`, `widget.off`). Named debt:
  `fieldDescriptor` still casts its declared props to `FieldDescriptor`, which this
  change widened to `description`; the fix mirrors the group split, `fieldDescriptor`
  and `parsePageFields` returning a declared type and `resolveFieldLabels` a
  `ResolvedFieldDescriptor`, at the cost of about 40 `field.label` readers in
  `packages/ui` and 12 addon references.
- **A REBAC-joined unreadable row shows the display fields its model declares.** A
  related row the reader may not read, which REBAC joins (`rebac_select_related`) and
  delivers as a display row with its model's display fields (`display.declare` or
  `Meta.rebac_display_fields`, while `REBAC_DISPLAY_FIELDS` is on), answered only its
  id, label and redaction ledger in GraphQL. `ReferenceDisplayRead` now also answers
  each non-relation column such a row holds unredacted, through that column's own
  resolver; undeclared columns, relations and computed fields still read null, and a
  model declaring `("id",)`, as the framework's do, stays identity-only. Explicit and
  prefetched references (`redacted_reference`, `actor_scoped_to_one`,
  `actor_scoped_public_id`) stay identity-only, whatever the model declares: a known
  debt until django-zed-rebac delivers display rows per prefetch level
  (`_RelatedFieldReads.get_prefetch_querysets` through `display.deliver`; blocked on
  that library change and release). New check `angee.E066` refuses a relation declared
  as a display field. The backend guideline's rule now reads "Unreadable references
  retain identity; declared display fields appear on REBAC-joined rows". No migration.
- **An actorless eager scope of a parent-access model keeps its `system_context`
  block's admission.** System code builds a lazy selection whose relations it reads
  inside a `system_context` block; a queryset's own system pin never carries to its
  relations. `AngeeQuerySet.scoped` on a parent-access model (a stored file, for one)
  with no reader, inside such a block, now takes REBAC's own eager scope, which keeps
  the block's admission after it ends as it does for every other model. It returned
  the lazy rows, so a selection built in the block, such as `Part.attachments()`'s
  file read, failed closed once the block ended. A pinned reader, and the reader a
  related manager takes from its instance, keep parent admission inside the block
  and after it. No migration.
- **Agents list records by summary and filter them, and know the open vault.**
  A generated `query_*` reader returns a resource's declared `summary_fields`
  (`hasura_model_resource`), else its `record_representation` and status or
  choice (`enum`) fields, instead of the first eight fields; tasks return title,
  status, priority and due date, projects title, status and dates. Its new
  `filter` argument takes the resource's own filters with `exact`, `inList`,
  `gt`, `gte`, `lt`, `lte` and `isNull`
  (`{"project": {"exact": "prj_…"}, "status": {"inList": ["OPEN"]}}`), enum
  operands only as the reader returns them, in the same scoped `where` as `search`;
  the resource query translates it (`DataResourceQuery.where`,
  `DataQueryFilter.comparison`), and curated tools opt in with
  `GraphQLTool.filter_fields`. `angee.mcp.E001` now compiles every generated
  reader. Knowledge opens each vault at `/knowledge/vaults/<vault>`, so the
  chatter attaches it as a `knowledge/vault` record. A `search_pages` or
  `search_passages` call that omits `vault` runs in the vault its conversation
  last attached while the person asking and the agent both read it
  (`GraphQLTool.view_defaults` by model label, published with the resource's
  REBAC type and read with `tool_view_defaults`; `readable_viewed_record`); an
  explicit `null` still searches every readable vault. In `@angee/app`,
  `isRecordRoute` is the one record-route rule: a child route declaring another
  `recordModel` is not its collection's record route, and the route tree stamps
  it on every route it builds, index routes included, as
  `staticData.recordRoute` for `useRouteRecordId`; `@angee/ui/runtime/route-href`
  owns `normalizeRoutePath` and `trailingRouteParamName`. No migration or stack
  re-render; tool readers change shape, so prompts that relied on the old
  summary leaves should read the record instead.
- **[A checklist says what its items and codes mean](src/angee/checklists/README.md).**
  `ChecklistItem` takes an optional `description`, and `Checklist.extend(codes=...)`
  accepts a mapping of each code to what it means, read by
  `Checklist.code_meaning`; a blank meaning is an `E004` problem, and neither
  enters the digest. `ChecklistDeclaredItemType` (`ChecklistDeclaredItem`)
  projects a declaration before any record is checked, for an owner's own read.
  Declarations with bare code tuples are unchanged. No migration.
- **A stored model label outlives its model's addon.** `ModelLabelField` is a
  held-value column (`HeldValueMixin`): a row whose label names a model no longer
  installed saves its other fields and keeps the label, and its history copy
  records it, so unpublishing a workflow a removed addon installed no longer fails
  on its `subject_model`. Setting or changing to such a label, an insert and
  `QuerySet.update` still refuse it. A history copy of any held-value column now
  turns off `HeldValueMixin.checks_writes` (formerly `ImplClassField.refuses_unknown_keys`).
  No migration.
- **[A workflow can be unpublished](src/angee/workflows/README.md).**
  `WorkflowManager.unpublish` withdraws a workflow's published version under the
  `publish` permission and disables its enabled triggers, keeping its draft,
  versions, runs and history; `manage.py unpublish_workflow <key>...` runs it as a
  trusted operator, all keys or none. A workflow a removed addon installed, whose
  published version names unregistered steps, is retired this way, and
  `workflows.W003` then lists it no more; its hint names the command for a
  published version. Publishing and narrow resource loads now recover contributed
  extensions from the newest version (`Workflow.retained_extensions`), so a
  republish after an unpublish keeps them. No migration.
- **[An automated sender may send one message in twenty unmarked](src/angee/messaging/managers.py).**
  `MessageQuerySet.automated_sender_ids` no longer requires every message of an
  address to carry a list or automation header: a system's address sends the odd
  transactional notice, and its oldest mail, without one, which made it a person
  to every consumer (parties' shared senders, nexus suggesters). At most one
  message in twenty (`AUTOMATED_MAIL_UNMARKED`) may be unmarked; an address with
  fewer than twenty messages must still have them all marked. A person read almost
  only through lists that keep posters' addresses now counts as automated too, as
  one read only through them already did. No migration.
- **[An administrator can merge a person's two accounts by procedure](src/angee/iam/skills/iam-account-merge/SKILL.md),
  and [the runtime skill covers data health on a populated stack](.agents/skills/angee-runtime/references/data-health.md).**
  Two operating guides over existing verbs; documentation only, no migration.
- **[A mail channel's own addresses are its owner's](src/angee/messaging_integrate_imap/README.md#the-owners-own-addresses).**
  `ChannelBackend.account_handles` names the handles a channel's account signs in
  as and is configured to send as; the base names none, and IMAP names its
  configured aliases and its login. Once a channel's connection discovery commits
  (integrate's `discovery_finished`), `Channel.claim_own_addresses` claims each for
  the channel's owner through `HandleManager.claim_control`, so the owner's own
  addresses resolve to the owner, not to other parties; an address someone else
  holds is left for review, and the senders of the channel's mail are never
  claimed. Chat bridges expose no signed-in identity yet and claim nothing.
  **Upgrade:** run `manage.py claim_channel_addresses` once to claim the addresses
  of channels connected before this; a rerun claims nothing new.
- **[Message family rows stored before R1 are bound to their access parent](src/angee/messaging/compose_migrations/messaging/parent_backfill.py).**
  Messaging's `r1_schema` added the access-parent columns empty and shipped no
  data step, so every message, part, recipient, reaction, message edge, follower
  and thread attachment stored before a host crossed R1 kept a `NULL` parent, and
  the message read rule (`parent__messaging_thread->read`) admitted no one to them.
  Rows stored since are bound at insertion; only the old rows needed this.
  `parent_backfill` binds each unbound row to the parent the binding writer gives
  it: a thread with no record or a channel's is its own access parent, a merged
  thread takes its survivor's, any other its record, a message without a thread
  its channel, rows naming a message their message's, and history rows their
  live row's. It writes only rows without a parent, in primary-key batches that
  each commit, so an interrupted run resumes; a row the rule cannot reach, such
  as one whose thread's record no longer exists, is refused by name after the
  rest are bound. Message files stay where storage's R1 cutover homed them.
  **Upgrade:** a host that held messages before R1 copies
  `src/angee/messaging/compose_migrations/messaging/parent_backfill.py` to
  `runtime/messaging/migrations/<next>_parent_backfill.py`, replaces
  `0000_messaging_parent_link_leaf` with its current messaging leaf, runs
  `makemigrations --check`, migrates, then runs `VACUUM (ANALYZE)` on the seven
  family tables: every bound row is a new tuple in each of their indexes, so a
  large host writes WAL in proportion and should migrate in a quiet period.
  Fresh hosts need nothing.
- **[A decision kind reads by the label its asker declares, and an answer can edit a record it would create](src/angee/decisions/README.md#kinds).**
  `ANGEE_DECISIONS_KINDS` maps a kind to `{"label", "description"}` (`DecisionKind`,
  checked as `decisions.E005`); the asking addon contributes it with `:append`, and
  `Decision.kind_label` and the new `kind_description` read it, falling back to the
  key in words. intake, workflows_parties and workflows_integrate declare theirs. An
  `Alternative` may describe records it would create (`creates`: `RecordCreate`s
  keyed apart from the concerns, each a concrete `model` and its fields set or
  chosen), and a `choose` may name the `initial` value its answerer starts from,
  which an answer that leaves it out takes (`DecisionProposal.answered`). Decisions
  validates an answer's values for a record to create as its create would take them
  and creates nothing: the asker creates it through
  `RecordActions.resolve(actions.new_record(), ...)`. The card renders it beside the
  concerned records; workflows' generic `apply_proposals` refuses it, and a
  configured `ask_decision` step refuses it when its definition loads.
  `@angee/ui` exports `modelDisplayLabel`, which names the record to create, and
  parties adds `HandleQuerySet.identity_of(user_id)`, the user's own handles on
  the one rule `excluding_identity_of` drops.
- **[An expired or revoked OAuth grant waits for reconnect instead of failing every cycle](src/angee/integrate/README.md).**
  A refresh the provider refuses with `invalid_grant` (`OAuthFlowError.refuses_grant`)
  now marks the credential `EXPIRED` beside `last_refresh_status="failed"`, so it is
  exchanged and logged once instead of on every use. `Integration.credential_inactive`
  keeps every sync that needs it out (`Bridge._queue_sync`, `mark_sync_started`):
  the interval advances quietly, a lost queue claim is settled, and a requested
  sync is refused with "Reconnect this account before syncing." New consent
  reactivates it. Other permanent refusals stay active and retry, so fixing a
  deployment-side `invalid_client` still heals every grant. Reconnecting a grant
  that `is_reconnect_required` asks the provider for consent up front
  (`connect_integration_target`, the new `connect.start_account_connect` behind
  `connect_account_start`), and a reconnect over an inactive grant carries
  nothing forward, so a provider that skips its consent screen and issues no
  refresh token restarts the connect with consent instead of storing a dead one.
  An account connect asks again for the scopes the user's grants at that client
  serve (`CredentialManager.scopes_to_renew`) without requiring them of another
  account, and a `scope_not_granted` refusal names the missing access from the
  provider preset's new `OAuthProviderType.scope_labels` (`OAuthClient.scope_label`;
  Google's and Microsoft's catalogues derive from theirs) through
  `OAuthFlowError.detail`. Account-link refusals are logged once by code at
  `complete_external_account_link`. Resume is no longer offered beside Connect on
  a grant that lacks scopes. The record Connect/Reconnect verb is contributed once at
  `integrate.Integration#actions` (`INTEGRATION_CONNECT_ACTION_ID`), so every
  OAuth subtype's record, a Google Calendar source or an IMAP channel included,
  offers Reconnect in place; `connectIntegrationAction()` and the posts and
  Notion copies of it are removed. Resume reads "Reconnect" on a disconnected
  record. A credential that `is_reconnect_required` is listed refused in the
  connect picker and refused on attach (`Integration.credential_blockers`,
  `admit_credential`), so choosing an existing account never binds a dead grant
  without new consent; a capability's own refusal keeps its wording, and otherwise
  the kind's new `CredentialKindHandler.reconnect_refusal` words it. Channel rows
  inherit integrate's Connect too. No migration.
- **A merge can unite two owners' keyed rows.** `MergePolicy.UNITE` declares a
  reference inside a unique set (an owner's key) whose rows of one key on both
  sides of a merge are one record: `Reference.unite` folds each merged-side row
  into the kept side's row of the same other values (or the record a retired
  one merged into) through the pointing model's own merge
  (`MergeableMixin.unite`, refused by the new `validate_unite`, by default
  `validate_merge`; the base refusals are now `validate_fold`) and moves the
  rest. In a tree scoped by the column, the hierarchy moves the branches
  (`HierarchyMixin.unite_branches`, through the new system-only `transplant`),
  parents first under their partners, and pairs fold children first, so the
  kept tree's place for a shared key stands. `HierarchyMixin` now owns a default
  `parent` merge contract (children move under the survivor through the
  hierarchy; children of another scope stay), replacing per-model copies.
  `angee.E061` asks the merging model (`MergeableMixin.move_refusals`) and
  refuses a `UNITE` on a model that is not mergeable or pairs on no single
  unique set, one whose retired pair rows would stay on a merged record the
  merge drops, and a default move of a tree's scope or parent column, which only
  the hierarchy writes. `EvidenceReference.of_pk` names a record by its key
  without loading it.
- **An account that asked or owns a question merges.** A decision is
  append-only, so every account reference on it blocked an account merge. The
  question's owner now moves to the account kept (`Decision.merge_contract`,
  an owner write), so it answers what stays open; who asked, who answered and
  who wrote stay as receipts (`KEEP`).
- **A merge cannot meet a column its write rules refuse.** A new system check,
  `angee.E061`, names every column a record merge moves (`moved_references()`)
  whose default move would be refused under the merge's `"merge"` reason,
  which until now refused every merge of a record it named at run time: a
  collection closed to generic edits, an audited `system_written` update, a
  system field, a binding or an immutable identity
  (`Reference.move_refusals`, over the queryset's `validate_collection_update`
  and the model's new `PersistenceRulesMixin.update_refusal`; row-value
  validators still run at merge time). Each owner decides: it admits
  `"merge"` for the column, moves the reference in its `merge_contract`, keeps
  it as `KEEP` history, or refuses the merge with `BLOCK`.
  - **`binding_move_reasons` is per column**: a mapping from binding attname
    to the verbs that may rebind it, accumulated along the MRO like
    `immutable_write_reasons`, replacing the model-wide tuple; a tuple, or
    a key that is no binding column, fails `angee.E065`. A consumer declaring the
    tuple maps it, e.g. `dict.fromkeys(("concept_id", ...), (...))`.
  - **`merge_contract_references`** names the references a model's
    `merge_contract` owns: only those reach it, it must move them (returning
    `NotImplemented` raises), and E061 leaves them to it; `None`, the default,
    offers it every reference as before, and E061 checks them all. A contract
    takes the default move with the new `Reference.reassign`. The in-repo
    contracts that guarded one reference by name declare it and drop the guard;
    a name that is no field of the model fails `angee.E064`.
  - Account-merge findings: a storage `File`'s and `Folder`'s `owner` and a
    `ThreadNotification`'s `user` admit `merge` (one inbox item per message:
    a notification both accounts had collapses into the kept one, read if
    either read it); an `AgentSession`'s `user` moves through the session's
    own merge contract; receipts stay as `KEEP` history (the audit stamps of
    agent sessions and turns, inference models, MCP tools, skills, VCS
    repositories and templates, post metrics and quotas, a `Message`'s
    `original_author`, a `Milestone`'s `reached_by`, a `Proposal`'s
    `submitted_by`, `decided_by` and `retired_by`, a `Round`'s `opened_by` and
    `closed_by`, a `Workflow`'s service `user`); and a `Proposal`'s
    `responder`, a `Review`'s `reviewer` and a `Round`'s `facilitator` and
    `task` are `BLOCK`, so the merge refuses while such a row names the merged
    record. A membership's `group` no longer admits `merge` (groups never
    merge).
  - Check ids: base's manager-preservation check is now `angee.E062` (it
    shared `angee.E053` with provenance's merge-history check), and base's
    `merge_subject_fields` check is now `angee.E063` (it shared `angee.E060`
    with the public-id prefix check).
  - `angee.base.querysets.owner_write` is the one owner write a retained
    reference's removal and the resource loader's stamps share.
  No migration.

- **A record whose creation a keyed changeset recorded can be merged.**
  `Changeset.created_row` is history, like the changeset's `origin`: its
  `merge_policies` now declare it `KEEP`. Until now the pointer refused the
  merge of any mergeable record created under an idempotency key
  (`changesets (created_row) still refer to it.`): an account, an intake task,
  any GraphQL `insert_*_one` given an `idempotency_key`. Replaying the key
  (`claim_created`, `replay_created`) returns the created record's new
  `MergeableMixin.successor()`: the survivor when the merge made one identity
  (it moved the references), the record itself for a source copy, which keeps
  its own. Callers gate that row's read as before; intake's task replay now
  refuses an unreadable survivor with `PermissionDenied` instead of failing
  with `DoesNotExist`. No migration.
- **django-zed-rebac 0.50.9 is the floor.** A relation backed by a
  `GenericForeignKey` now compares its content type with the one id its
  natural key selects instead of an `IN` subquery, so PostgreSQL probes the type
  column's index; generic-parent permission reads (messages, message edges,
  record bindings) no longer walk the whole edge table per parent type when
  planner estimates are off. The floor also brings the library's 0.50.5–0.50.6
  fixes, never published separately; 0.50.8 builds a compiled PostgreSQL read's
  readable set once per statement instead of once per outer row, so nested
  permission reads (message transcripts, conversation groups) no longer rebuild
  it for every row. 0.50.9 compiles an admin's covered read to the policy fence
  alone (rows with a dangling parent become visible to that actor, and a
  revocation applies from the next request), keeps a read of up to 256 known ids
  to those ids' readable union, and drops PostgreSQL 18's wrapped membership test
  for restricted subqueries, so non-admin inbox pages no longer time out.

- **A create-only implementation selector holds on every model.**
  `ImplClassField(create_only=True)` owns its rule
  (`ImplClassField.refuses_change`, enforced by its `pre_save`): a save writing
  another key over the one its stored row holds is refused on any model that
  declares the field, where until now only a model composing `ImplDefaultsMixin`
  refused it and any other saved the change. The selector still moves once off a
  key its choices no longer name. A model that does not remember its loaded keys
  reads the held key once for each save that writes the selector. No migration.

- **[A catalogue model says whether it runs on its provider's own host](docs/howto/inference.md).**
  `InferenceModel.runs_locally` is `True` when the provider endpoint serves the
  model, `False` when it forwards requests to `InferenceModel.remote_host`, and
  `None` when placement is unknown. Ollama refresh records it from the documented
  `remote_host` and `remote_model` fields of `/api/tags`, so a pulled cloud model
  reads `False` whatever its name; a failed or partial read leaves a model
  unknown, never local. The fact rides the existing `config` JSON as
  `remote_host`, and OpenAI-compatible backends add listing facts through
  `OpenAIInferenceBackend._listed_models`. No migration; existing rows read
  unknown until their provider's next refresh.

- **[An extractor keeps its reader's run state](src/angee/provenance/README.md).**
  `provenance.Extractor` gains `watermark`, the instant its reader has read up to
  (`None` before any pass), and `basis_hash`, the digest of what that pass ran
  under (its prompt, or the list it chose from). An incremental reader resumes
  from them: a pass locks its extractor, states and withdraws, and writes both in
  that transaction. `updated_at` stays the row's own save time, so a reader no
  longer keeps progress in it or recovers its basis from its statements'
  `basis_hash`. Only the latest pass's state is kept; members who read the
  extractor cannot move it. **Upgrade:** two new columns on the extractor table.
  Hosts that review their own migration history author them
  (`manage.py makemigrations provenance`) before provisioning. Existing extractors
  start with no run state. A reader that kept its watermark in `updated_at` copies
  it into `watermark` in its own data migration, or its next pass reads from the
  start.

- **[Two contacts holding one phone number are proposed as one person](src/angee/parties/README.md).**
  When a number's handles are resolved to two different live parties of one owner (a
  card's number and the WhatsApp account on it resolved to another contact, two
  cards of one address book sharing a number, or a national-format card number that
  reads as the other's international number), the new `parties.same_number` rule
  states their same-as pair at `0.4` (`0.3` through a national reading), so it joins
  the same-as review on the Review page and the merge page, where a person merges or
  keeps them separate; nothing merges by itself. A number on more than two parties,
  on a person and an organization, or on a shared sender proposes nothing, nor do two
  contacts of one pull-only directory, whose merge is refused; a pair kept separate is
  never proposed again; unsupported pairs are withdrawn; a pair the address-pair
  rule supports yields to it. `PartyManager.reconcile_same_numbers` runs in the
  scheduled `parties.refresh_handle_suggestions` after `reconcile_same_as`.
  `PartyManager.pairable` is the one kind rule both same-person rules keep,
  `PartyManager.carried_number` the one number reading both phone passes keep, and
  `PartyManager.pull_directories` the bulk read `directory_merge_blocker` judges by.

- **[A national-format phone number is suggested for the international one it can be](src/angee/parties/README.md).**
  A contact card's number stored without its `+` (as dialled at home, or as bare
  international digits) never met the same person's WhatsApp, iMessage or Signal
  account, because its key is the phone rule's fallback digits. `reconcile_suggestions`
  (the scheduled `parties.refresh_handle_suggestions`) now reads each such number in
  every region of its creator's international numbers (`Handle.national_readings`,
  `Handle.phone_region`); when exactly one reading is a number the creator has a
  handle of, the party holding either side is suggested for the unresolved handles on
  the other side by the new `parties.national_number` rule at `0.3`, below review
  confidence, so a person accepts or dismisses it on the Review page. No default
  country is assumed, readings matching several of the creator's numbers suggest
  nothing, nothing is linked silently, resolved handles are left alone, and
  unsupported suggestions are withdrawn on the next run. `Handle.fallback_key_filter`
  is the phone rule's fallback test in SQL. `HandleQuerySet.held_in_partition` is the
  partition the twin, national-number and display-name suggesters read; the
  display-name pass no longer offers a trashed or merged-away party, and withdraws
  such suggestions on its next run. **Upgrade:** provisioning loads the new install
  rule; no migration.

- **[A merge that ends a number's ambiguity lets the twin rule link it](src/angee/parties/README.md).**
  When two parties held one address, the `parties.normalized_twin` rule suggested
  each for a twin handle at `0.3` and never asked about that handle again, so
  merging the two parties left the handle unlinked at `0.3` until a person
  confirmed it. `reconcile_suggestions` (the hourly `parties.refresh_handle_suggestions`)
  now asks again about a handle the rule judged ambiguous once its twins name one
  live party and every current stance of the rule names that party, none applying
  (the merge collapsed the pair's two stances onto the survivor): it states that
  party at `1.0` and the link applies. Trashing one holder of a shared line links
  nothing, and a person's dismissal still outranks the rule. A `parties.national_number`
  suggestion stays a `0.3` suggestion for review after such a merge: that rule never
  links. No migration.

- **[An agent can run the parties review with a person](src/angee/parties/skills/parties-review/SKILL.md).**
  The `parties-review` capability skill is the procedure: measure the queue by rule
  and engagement, present a handle suggested for two parties once as a candidate pair,
  present batches with console links and flags, apply only what the person
  approved as that person (a survivor's chosen name through the merge's
  `field_overrides`), offer renames, re-measure. Parties' MCP tools gain
  `list_same_as_pairs`, `dismiss_same_as` and `update_party` over the existing
  console fields; the review queue pages with `offset` and projects each suggested
  party's kind; and the write tools' descriptions require the person's explicit
  approval. No migration.

- **[A decision can ask which of a set of records or typed items to keep](src/angee/decisions/README.md).**
  An `Alternative` may offer `items`, each an `OfferedItem`: a record (`record`), or a
  typed item its asker names (`type`, `label`), with `evidence` naming the records a
  typed item is drawn from. Asking admits every record an item names for the asker and
  every participant. `decision.decide(..., items={"<alternative>": ["<item>", ...]})`
  (GraphQL `decide(items:)`) answers each chosen alternative that offers items with any
  subset, and the verdict keeps it in authored order as `verdict_items`;
  `DecisionProposal.choose(..., items=decision.verdict_items)` returns the chosen
  alternatives offering only their selected items. A reader is shown an item they may
  not read as its key alone and cannot select it: the GraphQL `proposal` field is now
  `Decision.proposal_for(reader)`, read for a list in one batch. The decision card
  renders a chosen alternative's items as a multi-select. Proposals without items
  store, compare and read as before. **Upgrade:** hosts that review their own
  migration history author the new nullable `verdict_items` column and the widened
  `decisions_verdict_consistent` constraint (`manage.py makemigrations decisions`)
  before provisioning. No data step.

- `angee.nexus`, `angee.parties`, `angee.messaging`, `angee.spaces`: **Removed:
  the nexus addon and parties' circles.** Classifying people and conversations
  (who belongs to which group, how strong a tie is, the inbox's explorer over
  them) is product logic, so it leaves the framework; a consumer addon may
  provide the replacement. Stacks that still use these features lose them.
  - `angee.nexus` is deleted with its distribution `angee-nexus` and web package
    `@angee/nexus`: `Tie`, `Cadence`, the inbox explorer page and its GraphQL
    fields (`inbox_*`, `set_inbox_message_starred`), the party graph
    (`party_graph`) and its network pane, the parties overview contribution, the
    `nexus.correspondence` timeline kind, its Celery tasks and the `nexus/*`
    permissions. The `angee` meta-distribution no longer requires it and the
    `full` project profile no longer selects it.
  - Parties: `Circle` and `CircleMember` (`parties/circle`,
    `parties/circle_member`) are deleted with their GraphQL resources
    (`circles`, `circle_members`) and change subscriptions, the Circles page, a
    person's Circles tab, the merge page's circle panel and the MCP tools
    `create_circle`, `add_to_circle` and `remove_from_circle`; `read_party` no
    longer lists circle memberships. `PartyQuerySet.in_circle`, `unassigned`,
    `with_circle_names` and `circle_members_prefetch`, `Party.circle_names`,
    `PersonType.circle_names` and `PartyType.circle_members` are removed. The
    People page keeps its All people and To review views:
    `people_workbench(scope:)` takes `ALL` or `TO_REVIEW`, and its `circle`
    argument and `circles` and `unassigned_count` fields are gone.
  - Messaging: `InboxSelection.circle`, the `circle=` argument of
    `MessageInbox.selection`, `scoped` and `results`, the navigator's `circle`
    axis and `circles` lens (`circle_membership_source`) and
    `InboxNavigatorRow.circle` are removed. The membership-source seam stays:
    `InboxNavigator.tree_lenses` is empty and `membership_axes` holds the
    `organization` axis, and a subclass declares its own as before.
  - `angee.parties.mixins.MembershipDecisionMixin` is deleted. Its last user,
    `spaces.Membership`, keeps its review in one
    [`status`](src/angee/spaces/models.py) (`Membership.MembershipStatus`:
    `suggested`, `confirmed`, `dismissed`) in place of `is_confirmed` and
    `is_dismissed`; `confidence` stays. Only a confirmed row grants its role,
    as before: the group's role relations filter `memberships__status` and the
    field gates `write__is_confirmed` and `write__is_dismissed` become
    `write__status`. GraphQL's `SpaceMembershipType.status` (filterable)
    replaces the two flags, and `confirm_membership` and `dismiss_membership`
    return it. The pm demo seats load with `status: confirmed`.
  **Upgrade:**
  - A stack that lists `angee.nexus` in `settings.yaml` removes it, or installs a
    consumer addon that provides the replacement, then removes `angee-nexus`
    from its Python requirements and sources and `@angee/nexus` from its web
    package where it names them, locks both and restarts the application.
  - Without the addon the `nexus` label is history-only: its tables and its
    migration history stay as they are, and `makemigrations` writes nothing
    for them. A consumer addon that keeps the `nexus` app label takes over that
    history and those tables. To drop them, `manage.py retire_history nexus
    --purge` writes and applies the label's deletions; export the cadences
    first, which people wrote (ties are recomputed from messaging).
  - Host `makemigrations` writes `DeleteModel` for `parties.Circle`,
    `CircleMember` and `HistoricalCircleMember`. **Circle data is dropped:**
    export it, or import it into the replacement, first. While those tables
    hold rows, the drop guard refuses the deletion (`unsafe autodetected
    drop`): copy the [`retire_circles.py`](src/angee/parties/compose_migrations/parties/retire_circles.py)
    template into `runtime/parties/migrations/`, pin its placeholder dependency
    to the host's parties leaf, and run `makemigrations` afterwards.
  - The spaces membership change keeps every seat's review: copy the
    [`membership_status.py`](src/angee/spaces/compose_migrations/spaces/membership_status.py)
    template into `runtime/spaces/migrations/` before `makemigrations` and pin
    its placeholder dependency to the host's spaces leaf. It adds `status` to
    the membership and its history, writes `dismissed` where `is_dismissed` was
    set, `confirmed` where only `is_confirmed` was, and `suggested` elsewhere,
    then removes both flags, declared to the drop guard. Without it,
    `makemigrations` refuses the change while any membership exists (`unsafe
    autodetected drop`); a removal written by hand instead loses every
    confirmation, so each seat becomes a suggestion and no one keeps roster
    access.
  - Provision's permission sync prunes the `nexus/*`, `parties/circle` and
    `parties/circle_member` definitions (parties' schema is at revision 45,
    spaces' at 10). `manage.py remove_stale_contenttypes` removes the stale
    content types and their `auth.Permission` rows; it lists what it deletes
    and asks first.
  - A consumer that wrote `is_confirmed` or `is_dismissed` on a membership, or
    filtered on them, writes and filters `status`; one that imported
    `MembershipDecisionMixin`, the circle models or `angee.messaging.testing.models.Circle`
    composes its own.

- **[One person's two accounts merge into one](src/angee/iam/README.md#merging-accounts).**
  `iam.User` composes `MergeableMixin`, so a platform administrator merges a
  second account into the one kept through the shared `merge_records` verb
  (target type `auth/user`). What the merged account owns or wrote moves; an
  integration moves with its credential and external account, so a bridge stays
  connected, unlike `transfer_ownership`. The merged account's stored grants
  (memberships, roles, direct shares) move with their lifecycle claims through
  `User.move_merged_grants`, a new `MergeableMixin` hook, and the new
  `move_subject_grants` grant writer. A text column holding the account's
  subject reference is a merge reference when its model declares it in
  `MergeContractMixin.merge_subject_fields` (`SubjectReference`, checked by
  `angee.E063`); provenance
  declares a statement's `asserted_by`, so the merged account's stances become
  the kept one's. Parties folds the merged account's person into the kept
  account's (`Person.merge_contract`), storage drops the duplicate Trash smart
  folder (`Folder.merge_identity`) and a sign-in link stays with its account
  (`SignInLink.merge_policies`). The merged account stays as an inactive
  redirect with an unusable password, and frees its username and email for the
  kept account. Protected accounts are never merged away, and an account merge
  cannot be reverted (`Changeset.revert` refuses a merge of records that keep no
  history; such a merge no longer lists their table as touched). Migration: the user
  table gains `merged_into`; a project runs `makemigrations iam` and migrates.

- **[A merge keeps the stance a source still holds over one it withdrew](src/angee/provenance/README.md).**
  When a record merge folds two subjects' statements and one source holds a stance
  under the same key on both, `StatementManager.merge` keeps the stance the source
  has not withdrawn current, whichever record survives, and supersedes the
  withdrawn one beneath it with its values and history. Before, the trust
  ordering alone decided, so a newer withdrawn confirmation could displace the
  same person's live deny and let another source's value through. Between two
  stances of one standing the trust ordering still decides. A consumer that
  supersedes the withdrawn stance itself before calling the merge can drop that
  step. No migration.

- **[A decision kind can be mailed to nobody](src/angee/decisions_messaging/README.md#who-is-mailed).**
  `ANGEE_DECISIONS_MESSAGING_AUDIENCES` accepts a third audience, `none`
  (`MailAudience.NONE`), for a kind whose questions never leave the application by
  mail. Its questions are never mailed, whether asked, asked again by a supersede or
  reminded (the scheduled reminders included), and no digest lists them. Addressing
  does not override it: an addressed question of that kind is not mailed either. An
  addon that asks its own kinds adds their audiences from its `autoconfig.py`:
  `"ANGEE_DECISIONS_MESSAGING_AUDIENCES:append": {"<kind>": "none"}`. No migration;
  existing mappings mail as before.

- **A record label declares the relations it reads, and a list of generic
  references reads them with its targets.** `AngeeModel.record_display_label_fields()`
  names the lookup paths a model's record label reads (none by default);
  `record_display_label_relations(model)` derives the to-one relations they walk.
  `RecordRefMixin.record_targets_prefetch` selects them with each referenced
  type's targets, so a generic-pointer list of titled threads (a workflow run's
  subject label, a decision's concern labels) no longer reads each title once per
  row. **Breaking:** `messaging.Thread.display_title_fields()` is renamed
  `record_display_label_fields()`; a GraphQL type naming it as its `display_name`
  hint uses the new name with `select_related=record_display_label_relations(Thread)`.

- **[An automated reader states what it read as an extraction](src/angee/provenance/README.md).**
  Provenance adds `Extractor`, a statement principal beside `Rule` and `Seed`
  (`xtr_`, `provenance/extractor`): one row per automated reader and what it reads
  for, keyed by a unique `key`. A model or parser that files or fills records need
  not sign as a rule: its statements carry `SourceKind.EXTRACTION`, read
  "Read automatically, not confirmed", are unverified (`FactAuthority.UNVERIFIED`)
  and rank where an aspect's precedence places extraction. A source obtains its
  extractor with `Extractor.objects.get_or_create(key=...)` inside its named system
  work; a rerun's `withdraw_unsupported(extractor, ...)` withdraws only that key's
  statements. **Upgrade:** hosts that review their own migration history author
  the new table (`manage.py makemigrations provenance`) before provisioning, and
  the provision's permission sync takes the new definition. No data step.

- **A public-id prefix names one model across the installed composition.** Base's
  system check `angee.E060` (`check_sqid_prefixes`) refuses two installed models
  declaring the same `sqid_prefix`, or one prefix beginning another; an MTI
  child or a proxy declaring none shares its parent's by construction. It
  replaces the GraphQL schema build's `assert_unique_sqid_prefixes`, which judged
  only the models a schema exposed. **Upgrade:** a host whose installed models
  share a prefix, unexposed ones included, fails `check` and `migrate` until one
  of them declares its own.
  **Breaking:** the framework declared `rls_` twice, so a relationship
  statement (`parties.RelationshipStatement`) now takes `rst_`, and
  `portfolio.Release` keeps `rls_`. Every relationship statement's public id
  changes from `rls_…` to `rst_…`, and an old id or a link holding one no
  longer resolves to it. No data migration: a public id is derived from the
  prefix and the primary key, and nothing the framework stores holds a
  relationship statement's id. The public ids it does store (the resource
  ledger's `target_id`, statement `evidence`, workflow references, decision
  proposals) name records, decisions and handle statements; a relationship
  statement's id is only read out, as a field's provenance `statement_id`.

- **An inbox navigator subclass groups people by its own memberships.** A
  subclass names, in `InboxNavigator.membership_axes`, the method that returns
  an axis's `InboxMembershipSource`: the reader's buckets, the membership rows
  that place parties in them (`party_id` and a foreign key to the bucket), the
  label column and the unassigned bucket's label. A `tree` source's buckets
  compose `HierarchyMixin`, and each holds its subtree's members.
  `InboxNavigator.tree_lenses` maps a lens to such an axis; its rows are
  `<axis>:<public ID>` and carry their bucket. Header pages, scoped pages and
  the tree all follow from the source. The organisation axis is declared this
  way and behaves as before. No migration or schema change.

- **[An Outlook.com or Hotmail mailbox connects with a Microsoft account](docs/howto/microsoft-oauth-client.md).**
  The new `angee.integrate_microsoft` addon owns the `microsoft` provider preset
  (`MicrosoftType`: the Microsoft identity platform's endpoints for personal
  accounts, `offline_access` among the default scopes, Outlook's IMAP server and
  scope as its `imap_access`) and seeds the deployment's bare `microsoft` client.
  The IMAP channel's account connect offers it once the client is registered; no
  IMAP or connect code changed. A host enabling it adds the addon and provisions.

- **People's citations of a retired subject may follow its replacement.** A
  subject owner overrides `StatementsMixin.statement_recite_blocker(to)`, which
  refuses by default; then `subject.recite_citations(to, actor=actor, reason=...)`
  points each person's statement citing the subject as evidence
  (`recitable_citations()`) at `to`, or drops the reference where it already
  cites `to`. Values, source, status and time stay; each change is recorded in
  the statement history with the reason. The actor needs `delete` on the subject
  and `read` on `to`. Other sources' citations stay and keep the subject cited;
  `cited_by_statements(besides_recitable=True)` leaves people's citations out,
  and `evidence_citations()` lists the citing statements by table. No migration
  or stack re-render.

- **[Operator Workers](src/angee/operator_jobs/README.md).** The new
  `angee.operator_jobs` bridge adds read-only worker coverage, queues,
  in-flight counts, recent failures and beat history. Refresh releases the
  request's idle database connection, keeps timed-out collectors visible and
  uses a versioned cache. Only fresh observations can indicate draining.
  The console uses enum codes for translated labels and shows **Unknown**
  for unfamiliar codes. Regenerate console clients with the updated schema.
  New full-profile projects include it. Existing hosts enable the addon,
  update dependency locks and restart the application. No migration or
  further stack re-render is needed once the worker layout is deployed.
- **[Job maintenance reports](src/angee/jobs/README.md#maintenance-reports).**
  `jobs status` adds database time, beat history and in-flight counts.
  `--report quiesced` and `--report drained=<queue> --since <time>` list
  blockers and manual fences. Pass the current render with `--layout-from`.
  Both reports exclude dormant READY steps on terminal runs. Live bridge
  sessions remain visible without blocking a hold. Only a drain requires
  valid bridge occurrence timestamps. Exit 0 describes one sample only. Keep the
  manual checks until all workers are upgraded and `angee stack update
  --template` has rendered the layout. Mixed versions give exit 2.
  No migration or additional re-render after the coverage rollout.

- **[Jobs status and worker coverage](src/angee/jobs/README.md#worker-coverage).**
  `python manage.py jobs status --check coverage --layout-from angee.yaml`
  verifies live workers against the applied render and exits 2 if the
  checker still uses an old layout or routing. Broker evidence requires
  Kombu 5.7.0 and Redis ack emulation. Re-render with
  `angee stack update --template` and restart all workers. Keep the
  manual subscription checks until the layout is present and all workers
  are upgraded. Mixed versions give exit 2. No migration or routing change.

- **[Chat shows Stopping…](src/angee/agents/README.md#stop-and-acknowledgement).**
  Stop stays disabled while the turn winds down. ACP v2 also tells other
  tabs when the foreground turn is stopping, including on resume and replay.
  Deploy ASGI and the web bundle in either order. Older clients ignore the
  flag and older servers give feedback only in the requesting tab.
  No migration or stack re-render is needed.

- **[ACP delivery recovery](src/angee/agents/README.md#acp-prompts).**
  Internal delivery failures now close the socket with 1011 instead of
  returning `-32603` or leaving the transcript stalled. Prompts waiting on
  the connection lock stop when the socket closes. Every 30 seconds idle
  v2 viewers recover missed turns and v1 checks only the newest turn.
  Restart ASGI normally. No migration, stack re-render or web update is
  required.

- **[Stop requests cancellation of remote MCP calls](src/angee/agents/README.md#tool-effects).**
  Workers send `notifications/cancelled` for plain calls in flight. Tools
  with optional task support now run as plain calls subject to the session
  read timeout (five minutes by default). Tools that require tasks remain
  available without wire cancellation. Unconfirmed effects
  still read **Result unknown**. Old and new workers can run together.
  No migration or stack re-render is needed.

- **[Faster Stop and live tool results](src/angee/agents/README.md#stop-and-acknowledgement).**
  Healthy workers check for Stop every second during silent inference,
  save tool results promptly and bound each progress broadcast to one
  second. Text and thought trigger timed saves at most once per second.
  After a failed save, progress and tool results wait one second before
  retrying. Stop polls leave the SQLite writer free and summarize
  repeated failures once per renewal period.
  Roll out with a graceful worker restart. Older workers still check at
  renewal, about every five seconds. No migration or stack re-render.

- **[Stage Celery lanes before routing](docs/howto/getstarted.md#stage-celery-lane-changes).**
  On Step 4 stacks, `angee stack update --template` leaves routing off.
  Verify subscriptions before enabling it. New stacks pass
  `--input celery_lane_routing=true`. Use `celery_staged_lane` for later
  changes to one lane. Expand the general worker before retiring a lane.
  By default even dev stacks add a full agents process with eight threads
  (about 550 MiB, up to eight task connections and one keeper connection).
  Bulk stays off until explicitly enabled
  after deploying drain-aware bridge sync (#807) everywhere. No migration.
  `celery_queues` rejects empty entries, duplicates and all five reserved
  names, including `workflows` even at zero workflow capacity.
  Missing enabled lanes (`jobs.E003`) or declared live queues (`integrate.E005`)
  block provision and stack startup. Blank session queues warn by backend.
- **[Bridge recovery](src/angee/integrate/README.md)** preserves queued
  occurrences across resends and gives abandoned attempts a new token.
  The live reconciler retains desired live sessions. Immediate continuation
  after a drain or timeout now applies to every stream bridge, extending
  the previous mount behavior. While paused, only an explicitly requested
  sync gets a continuation. Further continuations require progress and
  never start a polling interval. No migration or stack re-render is needed
  for the recovery changes.
- **[Turn lease tests](src/angee/agents/README.md#turn-leases) control renewal and expiry.**
  Long turns cross several lease periods without waiting for a background
  thread to win a timing race. Worker lifecycle tests observe committed
  renewals with the normal lease. No migration or stack re-render.
- **Bridge syncs honor worker drain.** Running pages commit their cursors before
  stopping. The next due poll resumes unfinished work, and sync progress records
  the shutdown without a failure. No migration or stack re-render is required.

- **[Jobs routes by kind](src/angee/jobs/README.md#workers-and-routing).**
  Addons register exact task names. A host's own `CELERY_TASK_ROUTES`
  disables kind routing unless it includes `angee.jobs.lanes.route`.
  The workflow adapter's `workflow_queue()` and the agents, webforms and
  workflow checklists autoconfig `settings(namespace)` hooks were removed.
  Hosts with a workflow queue and no control lane now receive
  `workflows.tick` on `celery`. Restart beat to refresh stored routes.
  Workers refuse unsupported pools, incompatible subscriptions and insufficient
  declared stop grace for turns. Decision mail's final channel retry waits
  40 minutes. Redis visibility stays at 3,600 seconds.
  No migration is required.
- **[Workflow steps can declare a bulk workload](src/angee/workflows_celery/README.md).**
  Celery can route stream stages, rescans and archive execution to a separate
  prefork queue on initial delivery and recovery. If classification reads
  fail, the batch still goes to the workflow queue. Bulk routing is off
  by default. No migration or stack re-render is required for this change.
- **A subject's owner may let its statements leave with it.** Statements stay
  retained by default, and a subject carrying them still cannot be deleted. A
  subject owner whose own hard deletion is admitted overrides
  `StatementsMixin.statement_purge_blocker()`, which refuses by default; then
  `subject.purge_statements(actor=actor)` deletes the subject's own statement
  rows and its own withdrawn, unapplied claims on other records, so nothing is
  left citing it, records each deletion in the statement history, and the caller
  deletes the subject in the same transaction. The actor needs `delete` on the
  subject. A claim the subject still holds on another record
  (`holds_live_claims()`), or a statement of another source that names, pairs or
  cites the subject (`cited_by_statements()`), refuses the purge. No migration or
  stack re-render.
- **[Celery workers drain on warm parent SIGTERM](src/angee/jobs/README.md#graceful-stop).**
  Leave `REMAP_SIGTERM` unset. Workers validate `ANGEE_JOBS_DRAIN_DELAY`
  at startup and retry marker creation on failure. Children require a working
  watcher. Live bridges wake immediately. After 10 seconds by default, turns
  are interrupted and workflow IO can yield at safe checkpoints. Access denial
  and journal failure take precedence over restart advice. Workflow prompts
  direct readers to check the step. Failed turns never replay automatically.
  Existing group stops or short grace periods can still force recovery.
  No migration or stack re-render (`angee stack update`) is required.
- **Celery services get role-specific shutdown grace in both runtimes.**
  Local services signal only the parent. Upgrade angee-operator to
  **v0.30.0 or later** before `angee stack update --template`. Quiesce fully
  for the first switch, which still uses the old stop policy, then restart
  changed services. On [rollback](docs/howto/getstarted.md#graceful-celery-restarts),
  restore the previous template, restart and verify live definitions before
  downgrading the operator. No database migration is required.

- **In-memory subscriptions receive deferred worker updates on their own
  event loop.** This lets ACP clients see tool progress while a turn is
  running. Shared Redis delivery is unchanged. No migration or stack re-render.

- [`PydanticAISessionRunner`](src/angee/agents_runtime_pydantic/README.md#trust-boundary)
  restores the two hooks that #775 removed. `agent_capabilities()` and
  `agent_output_type()` are trusted extension points. No migration or stack re-render.

- **A check-logic version rechecks open records; sweeps start a bounded number
  of runs.** A result stays current while its record's content token is
  unchanged, so a fix to a check's rule left recorded results in place. Each
  addon that contributes check logic now declares its version under its app
  label, `Checklist.extend(logic_versions={...})`, and the model's
  `checklist_revision_expression()` covers `Checklist.logic_digest`: bumping a
  version makes every open record's results stale, and the refresh or sweep
  records them again, keeping the earlier results as history. Closed records
  keep the results they were decided on. `Checklist.digest` leaves the versions
  out. A bridge sweep starts no run while
  `ANGEE_WORKFLOW_CHECKLIST_SWEEP_CONCURRENCY` (default 10) check runs of its
  model are running, newest records first, and leaves the rest to the next
  sweep, so a token change on every record no longer floods the workflow
  queue. No migration or stack re-render.

- **Breaking change to `agent_call`: a hook before the request, and kept usage.**
  Override [`AgentCall.before_request(ctx, agent)`](src/angee/workflows_agents/README.md#agent-call)
  to build the prompt or refuse with a fallback or failure. Access and
  availability checks now precede rendering, so a blocked agent falls back
  even with a broken template. `AgentCall.ask` returns
  `(InferenceResult | None, reason)` and `AgentCall.fallback` accepts
  `usage=`. Both successful outcomes require `usage` beside `output`,
  including counters for a paid response the step rejects. Update overrides
  and consumers that expect an exact output shape. Existing rows stay
  unchanged. No migration, schema regeneration, stack re-render or
  compatibility shim.
- **ACP delivery and recovery.** A failed send, a session validation
  exception or deletion of an unsettled v2 echo closes the socket with
  1011 so clients can [rebuild the transcript from history](src/angee/agents/README.md#acp-prompts).
  V2 preserves outstanding response counts and the unnamed Stop target
  across access changes. Retries stay ordered after index reuse and leave
  unrelated skipped history alone. Web retries keep the attachment choice
  even if another attempt fails before Current view returns.
  No migration or stack re-render is required.
- **ACP prompt retries and targeted Stop.** ACP v1 and v2 accept
  `_meta.angee.idempotencyKey` on prompts. A v2 retry returns the original
  message ID and adds `settled` after the connection has delivered the ending.
  Running updates supply `turnId` for v2 Stop, which can cancel a pending
  turn before a worker claims it. **Client compatibility change.** An unnamed
  v2 Stop works only during the first live turn per session on a connection.
  Name later turns or reconnect. Web v2 Stop targets the displayed turn
  and ignores a click if the stream has advanced. Dashboard widgets retry
  independently and keep their view attachment choice across remounts.
  Web v1 keeps showing work until the prompt resolves.
  [Upgrade or roll back the server and bundle together](src/angee/agents/README.md#deploying-or-rolling-back-acp-prompts).
  No migration or stack re-render is required.
- **Agent turn journals are bounded.** [Workers](src/angee/agents/README.md#turn-execution-and-recovery)
  limit journals to 4 MiB and drop excess progress. The payload budget ends
  at 3 MiB of journal use including reservations. Later tool records and
  oversized payloads use `TOOL_PAYLOAD_OMITTED` and preserve exact identities
  and outcomes. Each ID and title must fit 1 KiB of PostgreSQL JSON text,
  including quotes and escapes. The only accepted `angee/outcome` value
  is `"unknown"`. A call without room for minimal evidence fails as
  `unsaved` before dispatch. Ordinary capacity flushes retry transient errors.
  Admission requires a verified, committed opening. Workers defer soft time
  limits across journal writes and verify saved content before changing
  status. A rejected tool payload leaves valid sibling results intact.
  Custom sink wrappers must forward `recover_result(update, admission=admission)`
  with the original invocation's handle for interrupted parallel tool calls.
  Existing journals stay readable in both
  directions. Follow the [turn lease restart procedure](src/angee/agents/README.md#deploying-or-rolling-back-turn-leases)
  for rollout and rollback. No migration or stack re-render is required.

- **Renewable agent turn leases and a breaking runtime contract.** Celery
  workers renew 60-second database leases. Stop normally reaches silent work
  within 5 seconds and the control sweep recovers a crashed worker's turn in
  about 75 seconds. After PostgreSQL terminates a stalled renewal, the next
  round checks for Stop on a fresh connection. SQLite compares deadlines
  at millisecond precision.
  Runtimes enter `SessionUpdateSink.runner(deadline)` first, delegate through
  wrappers and call `require_live()` between blocking setup phases inside
  the work scope. Stop during a credential read prevents OAuth refresh.
  All cleanup steps share one cutoff. An earlier database deadline applies
  before commit. Only a confirmed commit extends work. Confirmed expiry
  prevents renewal and publication on settlement retries even after a
  database clock correction. Remove independent
  runner timeouts and publish buffered answers only after teardown. After
  verifying 4d, drain pending deliveries or fence claims before the
  [chained restart and direction-specific checks](src/angee/agents/README.md#deploying-or-rolling-back-turn-leases).
  No migration or immediate re-render is required. The next `angee stack update`
  applies the PostgreSQL connection and TCP timeouts.

- **Breaking change to agent tools and MCP writes (4d).** Runtimes enter
  `SessionUpdateSink.runner(deadline)`, call `checkpoint()` before model
  requests, obtain a `ToolAdmission` from `open_call`, then `dispatch` once.
  Native writers call `guard_mutation(admission=admission)` before commit.
  Ordinary emissions refuse openings. Import `TurnStopped` from `angee.agents.runners` and
  pass execution to `toolsets_for_session(session, execution)`.
  `acp_projection` returns inspection, updates, failure and notice.
  Built-in writers must be compiled GraphQL mutations. Each owns a transaction
  with fresh attribution that retains workflow origin and task correlation.
  Queries use a savepoint inside a caller's atomic block. MCP operations refuse
  captured writes and attribution refinements on other connections. Use
  `atomic()` for savepoints around captures or refinements. A joined failure
  or discarded refinement aborts the mutation. The runner never follows remote
  MCP redirects and reports **Result unknown** after dispatch if the server
  redirects the call. Registration checks include
  hidden and middleware-injected writers. Writers must retain both FastMCP's
  `_run` and the compiler's `run`.
  Workflow output validation preserves commit evidence.
  A saved but unreadable result and an unconfirmed effect carry different advice. ACP, GraphQL,
  specialist results, workflows and chat use effective outcomes, including
  **Result unknown** for interrupted calls, even without a recorded tool name.
  Only named calls can ground an answer. Existing hosts need the
  [coordinated stop](src/angee/agents/README.md#coordinated-upgrade-4d)
  and regenerated schemas and web assets. No migration or stack re-render.

- **Workflow turn release.** Close and Stop reuse the single ordered session
  lock through `StateTransitions.lock_rows`. Stop locks turn batches by primary
  key and applies changes in queue order. This fix requires no additional
  migration or stack re-render beyond the 4c upgrade below.

- **Breaking change to workflow turn admission (4c).** Replace
  `AgentSession.post(dispatch_expires=...)` with `post(admission=...)`.
  The turn keeps its governor, generation and one start deadline.
  `WorkflowRun.generation` advances on each open-to-terminal transition.
  `AgentTurn.admission_refusal` preserves the cause of refusal across wakes.
  `dispatch_expires`, `redeliver_turn`, `MAX_PENDING_REDISPATCHES` and
  `close_as_system` are removed. Delivery repair includes governed heads.
  The new `run_lock_scope` collects cleanup for one ordered
  `AgentSession.objects.release` before commit. Cancellation and deadline
  settlement remove watches after that release. PostgreSQL bridge hosts
  require `deadlock_timeout` above 250 ms. Existing hosts require
  [a brief full stop and migrations](src/angee/agents/README.md#turn-admission-upgrade-4c).
  W2 cancels unverified pending work and wakes its waiters. Retry posts a new
  bound turn. All Workflows hosts need G1. No stack template re-render is required.
- **Fixed a PostgreSQL deadlock when deleting a session creator.** A concurrent
  claim, Stop or expiry can finish before deletion clears the creator's
  attribution. The session and turns are retained. This fix needs no additional
  migration or stack re-render beyond the Stop upgrade below.
- **Agent turns can retry saving a result without rerunning the agent.**
  Each claim binds progress and settlement to one attempt and service user.
  Retried writes preserve each update and count usage once. Deeply nested
  tool output survives settlement. If the worker cannot serialize an update,
  it keeps earlier pending updates and fails the turn. ACP receives a separate
  terminal status even if a progress event exceeds the transport's integer
  range.
  Agents and workflows share `database_timeout` in `angee.base.transactions`,
  alongside `sqlstate`. The existing workflow import still works.
  Before upgrading to STOPPING, migrate `AgentTurn.attempt` and `claim_token`
  and measure the PostgreSQL check scan on a populated copy. The fence
  requires no stack re-render.
- **Agent Stop now holds the execution slot until acknowledgement or expiry.**
  Turn status includes `STOPPING` in Django and GraphQL. Regenerate the host
  SDL and clients. Runners must call `emit.record_usage` before asynchronous
  cleanup. Stop keeps confirmed counters and verified progress. Check tool
  effects before retrying interrupted work. The new control task expires lost
  claims and repairs head deliveries. `AgentSession.enqueue_execution` is removed. Post through the
  session and use `stop_turns` for a batch. New deliveries call
  `agents.run_session(session_id, turn_id)`. The session-only form remains
  for pre-upgrade messages.
  Recovery uses `statement_deadline` and `atomic_with_lock_timeout` from
  `angee.base.transactions` to bound new statements and lock waits.
  **Existing hosts require a coordinated migration.** Apply the 4a fence
  (`attempt`, `claim_token`) first. Follow the
  [cutover and recovery runbook](src/angee/agents/README.md#turn-admission-upgrade-4c)
  for the fields, interruption and constraint templates (M1–M3) plus the
  workflows watch template (W1) on bridge hosts before the 4c chain. Skip the normal chained
  restart. Snapshot the stopped host, run the individual operator jobs
  and check the verification SQL before starting control, beat, workers
  and web in order. Templates and verification SQL ship through 3.x
  and are removed in 4.0. Hosts with the control worker and standalone beat
  need no stack re-render.
- **Breaking workflow changes.** `WorkflowRun.objects.reap_interrupted()` and
  `WorkflowRun.interrupt()` are removed. Delete calls to them. Existing
  INTERRUPTED runs remain readable. Graceful interruption settles the worker's
  IO attempt as INTERRUPTED. Expired claims on active runs are reaped as
  TIMED_OUT. The production stop signal stays disabled in this release.
  `StepContext` now requires a `horizon` field. The `WorkflowExecutor` methods
  `begin_effect`, `retract_effect`, `heartbeat`, `raise_if_canceled` and `record`
  now take `ctx` in place of `step_run`.
  Duplicate-effect retry now requires the reviewed attempt number. Reload open
  consoles before confirming a retry. Old bundles get a GraphQL argument error
  on that action. Binding reprocess acknowledgement remains a separate follow-up.
  **Hosts need a migration** to widen `StepAttempt.result` to 11 characters.
  Run `makemigrations workflows`, migrate, regenerate the SDL and console
  operations, and restart all workers and mutation servers together. No stack
  re-render is needed. Once an interrupted attempt is stored, rollback requires
  a database restore.
- **A reset may keep one cited revision of a lineage.**
  `Extraction.objects.discard_after(kept_id, ids, actor=...)` discards exactly the
  revisions newer than `kept_id` and moves the lineage head back to it, under
  `discard_exact`'s lock, manage authority and native protection. The kept
  revision and older ones stay unchanged; the next retention allocates the
  revision after it. `discard_exact` still takes only complete lineages.
- **Removed the parent permission width check.** Permissions with more than six
  `parent__*` arrows no longer require `ParentAccessMixin`. Adding the mixin
  left the SQL for unbounded reads unchanged because `parent_filter` delegates
  them to the native policy compiler. This is the second retirement of
  `angee.E054`. The width check reused the ID after messaging retired its
  webform migration check. Never reuse this ID.
- **Slack messages can arrive live; Slack sender emails are kept.** A
  connected Slack channel now runs a live session on the `slack` queue
  (`SlackSession`). The session runs the channel's cursor-based stream sync when
  it starts and then on each `poll_interval`. Give the channel an app-level
  token (`xapp-`, scope `connections:write`) at connect time or later with
  `update_slack_app_token`. The session then also opens Socket Mode, and each
  pushed `message` event lands within seconds. Events are acknowledged on
  receipt, so one that fails to land, or one missed during a disconnect, is
  read by the next timed sync; a transient failure landing one (a dropped
  database connection, Slack not answering) ends the session instead. The
  session reports itself paired once its first sync succeeds. A failed sync
  ends the session. A transient failure (a read timeout, a dropped
  connection, a Slack server error or an exhausted rate limit, which keeps
  Slack's `Retry-After` as its `retry_after`) leaves the channel healthy, and
  the live-session reconciler restarts the session after `live_retry_at` on
  its doubling backoff, which keeps doubling until a sync succeeds. A refusal
  of the user token or its scopes ends it with a runtime error that names the
  token. Slack refusing the app-level token does not: the session keeps
  syncing on its interval and its pairing report says why. A running session
  notices a new or cleared app-level token within one wake and ends cleanly;
  the reconciler starts it again with the change. The manifest is now named
  Angee Automations. It enables Socket Mode, subscribes the installing user's `message.channels`,
  `message.groups`, `message.im` and `message.mpim` events, and adds
  `users:read.email`, whose address lands on the sender's Slack handle as
  `metadata.email`.
  **Upgrade:** add `slack` to the stack's `celery_queues` so its threads worker
  hosts the session; without it, a Slack channel is no longer read. Then
  reinstall the Slack app from the updated manifest to grant the new scope and
  events.
- **A transiently failed partition no longer makes a bridge sync permanent.**
  `BridgeSyncError` is transient when `is_transient_failure` says every
  partition's cause is, so a raw read timeout or reset connection counts like a
  declared transient `IntegrationError`. `is_transient_failure` also judges a
  urllib `URLError` by the failure it wraps. `Bridge.record_sync_error` leaves a
  live-desired bridge's runtime health alone on a transient failure: the live
  session's runner (`Bridge.record_live_session_failure`) owns that outcome and
  defers the restart through `live_retry_at` instead of finding the bridge
  latched broken.
- **A Slack conversation the token cannot read no longer fails the sync.**
  `conversations.history`, `conversations.replies` or `conversations.members`
  refusing one conversation (`channel_not_found`, `not_in_channel`,
  `channel_is_limited_access`, `team_access_not_granted`) skips it for the poll,
  logs one warning and keeps the refusal in its stream cursor as
  `conversation.unreadable`; its watermarks stay, so it resumes when access
  returns. A deleted thread parent (`thread_not_found`) leaves the reply rescan.
  Token-wide refusals and rate limits still fail the poll. Senders, mentions and
  titles carry names: a user `users.list` lacks (a Slack Connect member) is read
  once through `users.info`; `<@U…>`, `<#C…>`, `<!here>` and links render as
  Slack shows them; a channel is titled `#name`, a DM its peer and a group DM
  its other members. An integration's post (`bot_message`) lands, sent by the
  bot under its posted name. A Slack thread reply answers its parent through
  `in_reply_to`, so it lands with `Message.reply_to`. The user token is sent only
  to Slack file hosts; an external file (`is_external`, a foreign host) stays a
  media marker. **Upgrade:** none; rows ingested before keep raw mention text
  and no reply pointer until their conversation is read again (a stream resync),
  and a thread keeps a title it already has.
- **A pre-R1 image drive serves images again.** Before R1, storage's image
  drive gave every signed-in user read through one stored `viewer` grant to every
  user (`auth/user:*`); R1 states that audience as the drive's `signed_in`
  visibility, and `DriveManager.image_drive` refuses a drive that holds any
  grant. No upgrade removed the old grant, so on every host that provisioned its
  image drive before R1 each `FileManager.ingest_image` (contact photos, chat
  avatars, logos) failed with `UploadTargetNotFound`. The
  `storage/image_drive_audience` template gives each drive holding that grant
  `signed_in` visibility, the same audience, and deletes the grant; it refuses,
  naming them, wildcard drive grants R1 has no equivalent for (another relation
  or subject type, a userset, a caveat or an expiry). `ingest_image`'s error now
  names both reasons there may be no image drive instead of only a missing
  default drive.
  **Upgrade:** a host whose storage ran before R1 archives the database,
  quiesces web and workers, copies the template to
  `runtime/storage/migrations/<next>_image_drive_audience.py` after the storage
  templates it copied for R1 (`parent_link` last), replacing `0000_storage_leaf`
  with its explicit previous storage migration, and migrates. Hosts without such
  a grant need not copy it. Fresh hosts provision the image drive with
  `signed_in` visibility and need nothing.

- **A message attachment lands in its message's parent, never on the drive
  root.** Inbound attachments used to land ownerless on the default drive root
  first and were then copied into the message's parent. The drive root holds
  one row per content hash, so any personal file there with the same bytes (on
  an upgraded host, every pre-R1 attachment, which the channel owner owned)
  refused the ingest with "The existing bytes belong to a personal file". The
  sync or live session then failed on that message on every retry, and no later
  mail or chat arrived. `ingest_bytes(..., record=message.parent)` now stores
  the attachment directly where the message lives. An ownerless ingest that
  meets identical bytes already in its own parent, a record included, returns
  that row (`created` false) instead of "identical bytes already exist", so a
  logo repeated in one thread deduplicates. Pre-R1 attachments keep their owner
  and remain readable as before. No migration.
- **A mount whose source went away says so.** A sync whose `check_source` refuses
  (a moved local folder, a missing iPhone backup) now fails with "The mount's
  source is missing or unreadable; restore it or remove the mount." instead of
  the generic invalid-configuration refusal. Provisioning still receives the
  backend's `ValidationError`.
- **A live session survives a message it cannot land.** `LiveChannelSession`
  logs and skips one queued message whose parse or ingest fails permanently and
  lands the rest of its batch; a transient failure still restarts the session.
  An unclassified failure while the task thread processes a received event is
  raised as the transient `angee.integrate.session.LiveEventError`, so
  `Bridge.record_live_session_failure` restarts the session on its backoff
  instead of latching `runtime_status=error` until the operator's repair. Before,
  one message whose attachment could not be stored parked WhatsApp and Telegram
  channels for days. **Migration: none.** A bridge already latched by such a
  failure stays latched until its repair verb (or a disconnect/connect) runs.
- **Django typing follows the declared queryset and model.** System reads and
  trash scopes preserve custom queryset methods. Signature repairs cover field
  readability on project bindings, actor and permission arguments on portfolio
  reports, and permission projections on plain Django querysets.
  Reader lookups distinguish wildcard audiences from individual accounts.
  Checklist results reject missing parents. Statement resets still require
  `manage` and now explicitly refuse pair subjects. Message moves require
  `share` on the stored source thread even when the relation is hidden.
  File drafts reject stale record types and work keys require a guarded queue lookup.
- **Celery beat preserves declared task expiry.** The jobs scheduler now
  saves `options.expires` from `CELERY_BEAT_SCHEDULE` and passes it to Celery
  after a database reload. The next beat start updates existing rows in place.
  Hosts need no migration or stack re-render (`angee stack update`).
- **Celery workers support macOS spawn with namespace settings.** Jobs now
  pins Celery from Git for thread-pool expiry and shutdown, routing and hard
  timeout fixes. Celery brings in billiard 4.3.2 or later. Spawned workers and
  embedded beat finish Django startup before accessing the database schedule.
  Keep long-lived bridge sessions on their dedicated threads queues. Hosts
  need a dependency refresh and restart. No migration or stack re-render
  (`angee stack update`) is required.

- **A mount sync stops at its time budget and continues.** A large mount no
  longer runs into the worker's soft time limit and fails: `Mount.sync` stops
  before its next directory or file at the bridge's cycle deadline
  (`angee.integrate.sync.sync_cycle_deadline`, the worker's task budget shortened
  by `sync_time_budget`, which `sync_bridge` now reads too), reports
  `budget_exhausted`, and skips the trash and folder sweep a partial walk cannot
  decide. `Mount._next_sync_at` makes such a run due again at once, polling or
  not, so the due scheduler continues it within a minute; each continuation
  skips the files earlier runs placed, by their File-owned freshness, until a
  walk completes. `Bridge.sync_budget_exhausted` is the one read of that report,
  shared with `Bridge.sync_status`.
- **Celery recovery has dedicated capacity.** Land this change after both
  #758 (`feature/beat-expires`), which preserves the workflow tick's 45-second
  expiry, and #759 (`feature/celery-main`), which pins Celery to `0e500e09c40a`.
  Celery 5.6.3 with threads and `--disable-prefetch` can over-reserve after
  reconnect and execute expired or revoked work (#10345, #11078).
  `angee stack update --template` adds two Python processes per Celery stack,
  a two-thread `celery-control` worker and a singleton `celery-beat`. Until
  re-render, `ANGEE_CONTROL_QUEUE` stays unset and routing and services stay
  unchanged. No host migration is required. On code upgrade, workflow batches
  and lock waits are bounded and all Jobs hosts default to Redis connect and
  socket timeouts of 1 s and 2 s respectively. For external or TLS Redis, tune
  dotted keys such as `CELERY_BROKER_TRANSPORT_OPTIONS.socket_connect_timeout`.
  Assigning the whole mapping replaces the other bounds. On a process-mode
  stack, restart the `angee dev` supervisor after the re-render: it cannot
  load services added while it runs. See the
  [upgrade and rollback steps](src/angee/jobs/README.md#upgrading-a-stack).

- **A task names the parties its source names.** `projects.Participant` is a
  party's involvement in one project or one task (`task` beside a now optional
  `project`; exactly one is set). The task mapping resolves bound `parties`
  within its new `party_source` and states each as the task's `participant`
  statement, keyed by party; `Task.apply_participant` keeps the participant while
  a stance names it, so a changed relation or a removed source record withdraws
  it. The unread `source_parties` projection is gone (task mapping version 3).
  `Task.objects.involving_parties(parties)` and
  `Project.objects.involving_parties(parties)` read the rows a party takes part
  in, newest first, in the caller's scope. A party merge keeps one participation
  where both parties took part in the same project or task.
  `ReplicaPartition.target` takes the expected model and returns only a live row
  of it (not trashed, not merged away), the rule the task and party mappings each
  repeated. A task's audience label reads "people with access to this task",
  since its participants are parties, not readers. Hosts make and apply the
  participant and task statement migrations, and sync the projects permission
  revision.
- **A party of neither kind merges into a person or an organization.** A plain
  party (a supplier a person named from a bill) holds no person's or organization's
  own facts, so `Party.merge` folds it into a survivor of either kind, which it
  adopts; a person and an organization still refuse each other, and a survivor of
  neither kind takes only parties of neither kind. `Party.kind_merge_blocker` is
  the one rule: the batch merge (`PartyManager.merge_duplicates`) reads it too, and
  keeps the oldest member of the set's kind, so a plain party never survives a
  person or an organization, and two plain parties now merge in a batch.
  `HandleQuerySet.held` returns the handles of an address with the party it
  resolves to, confirmed or not; `confirmed` narrows it. A pull replica record
  that mints its party proposes it, as the `directory_match` rule
  (`PartyManager.propose_replica_matches`), as each live party recorded before by
  its display or legal name or a held email address, of a kind the two can merge
  as and named by no other record of the stream, for the same-as review.
- **Checklist findings carry declared codes.** `ChecklistFinding.codes` names
  why a finding has its status, for a program to count and branch on; its detail
  says it to a person. `Checklist.extend(codes=...)` declares, by item key, the
  codes each item's findings may carry, and under `None` those every item's
  findings may carry; a donor appends codes to any item. `checklists.E004`
  reports malformed, duplicate and misplaced codes. `ChecklistResult.codes`
  stores them: `record`, `record_batch` and `checklist_record(codes=)` refuse a
  code the checklist does not declare for the item, and the workflow bridge
  records the finding's codes. `ChecklistItemAssessment.codes` and the GraphQL
  item's `codes` read them. No status, digest or `CHECKLIST_RULE_VERSION` reads
  them, so no stored checklist state is assessed again.
  **Upgrade:** hosts that review their own migration history author the new
  column (`manage.py makemigrations checklists`) before provisioning; earlier
  results read no codes.

- **The chatter-kind upgrade adopts parentless chatter threads (#702, #720).** A
  thread from before threads carried their record, with no channel and exactly one
  chatter edge, adopts that edge's record as its parent, and its history rows do
  too. Its family rows (messages, parts, reactions, recipients, message edges,
  followers, attachments), and those of threads merged into it that carry a
  record, move to the new canonical access parent as `Thread.merge_fields` moves
  them; message files move with their messages, or their parts take the file the
  new parent already holds with the same content. Two edges, a channel, a record
  that no longer exists, or an access parent that would not exist are all found
  before any row changes and refused together, naming the first 20 threads and
  edges of each kind. The `kind` index moves to
  `chatter_kind_schema`, so PostgreSQL builds it after the data step commits.
  **Upgrade:** hosts that have not applied `chatter_kind` copy both current
  templates, in order; hosts that already applied them keep their copies.

- **The universal admin holds the workflow-wide roles (#737).** `workflows/role`
  admits `angee/role:admin#member` again, and the workflows install grants link
  `workflows/role:editor` and `workflows/role:runner` to it, so `rebac.W004` no
  longer warns. Admins already managed every workflow through its `admin`
  relation, so no permission changes; the editor role still never publishes.
  **Migration: none**; `rebac sync` (which provision runs) stores the union, then
  `resources load` writes the two install grants.

- **Policy change: a workflow run's starter may cancel its own run.** The run's
  `cancel` permission admits its starter or a workflow `write` holder, including
  a service user that started it with only `comment`. Immediate and deferred
  cancellation, GraphQL and console eligibility use this permission. Retry,
  operator resumption, reprocess, question answering, editing and error visibility
  keep their existing permissions.

- **A waiting workflow step asks its open question again.** Its asker calls
  `executor.reask_decision(decision_id)` (when the question's assignees went stale,
  say), and `DecisionStep.run` asks again: an unchanged question is kept
  (`Decision.asks_the_same`), a changed one is replaced through
  `Decision.objects.supersede(..., held_by=run)`, and a step that finishes without
  asking withdraws it. Supersede still refuses a question a requesting record
  retains unless `held_by` names that one holder. A run's actor now reads, and never
  answers, the questions its steps asked, so a question without a requester can be
  asked again with permissions enforced; consumers' per-kind copies of that read
  become redundant. **Migration: none**; `rebac sync` applies the new read arms.

- **Notion sync avoids unchanged JSON rewrites and stream starvation (#732).**
  Record-link observations save only changed fields; presence refreshes create
  no history or save-hook events. Notion delta queries filter by `last_edited_time`
  with a boundary-minute overlap; full inventories run daily by default, including
  the pages stream's discovery sweep. Integrate gives waiting peers priority while
  preserving container dependencies. **Migration: none.** Existing unset stream
  intervals adopt the declaration on open. New mapped payloads omit
  `inventory_started_at`; existing payloads ignore and retain it until a real
  source payload change, avoiding an upgrade-wide rewrite.

- **Sentry feedback tab.** With a web DSN, `startErrorReporting` also starts
  Sentry's feedback form, and the console's right edge shows a Feedback tab after
  the Agents tab (`base.feedback`, sequence 20) that opens it. Feedback names the
  signed-in person (id, username, email; the real person during a preview) and can
  include a screenshot. Error events carry no person. A docked-drawer child may now
  declare `attach` instead of `render`: `DrawerRail` hands the tab's button to it
  and runs the returned detach on unmount, and the tab opens no drawer. Without a
  DSN, the SDK is never loaded and no tab appears. An app that narrows
  `shell#drawers-right` with `only` hides the tab too. The child exists only while
  reporting runs, so a layer that names `base.feedback` in `only` or `except` fails
  to compose on a host without a web DSN.
- **The framework requires django-zed-rebac 0.50.4.** Since 0.50.3 a native
  relation load (a lazy to-one access or a prefetch) applies the reader's field
  gates, so a row reached through a relation carries that reader's redactions. A
  label shown across a permission boundary comes from its owner: the workflow
  publisher refusal names the publisher through `user_display_label`. Each gated
  lazy load adds its gate decision; a parties merge set costs eight more
  statements, four of them actor-scoped. 0.50.4 adds `REBAC_EVALUATOR_SCOPE_REUSE`,
  off by default, which keeps decisions for one evaluator scope.
- **sentry-sdk 3.** `angee.base` and `angee.graphql` require `sentry-sdk>=3.1,<4`.
  sentry-sdk 3 removed `send_default_pii` and `include_local_variables`, so a host
  with `SENTRY_DSN` set failed at settings import (#728). The privacy policy is now
  `data_collection`: no user identity, cookies, request bodies, GraphQL variables,
  generative-AI or MCP payloads, database query parameters, queue payloads or
  stack-frame variables. Error logs still become events, through an explicit
  `LoggingIntegration` (events at ERROR, breadcrumbs at INFO, no Sentry Logs), and
  message events still carry no stack (`attach_stacktrace=False`), as on 2.x. CI
  composes with a DSN against the locked SDK, so the path is covered.

- **Trusted reference admission for workflow service users.** Canonical models
  allow-list narrow permissions; trusted installs bind a map to a workflow's own
  user. Versions pin the map and subject model outside editable graph documents.
  Explicit step/input opt-ins, decision asking and checklist evidence re-read
  current rows without changing reader, child or write access. `Ask` records its
  concerns through the pinned map where applicable; participant reads stay ordinary.
  A concrete model and its canonical model share one map entry. Refused recording
  discards notes and rolls back database body writes. Checks `angee.E058` and
  `angee.E059` validate the model and workflow declarations. `angee.E059` and
  `workflows.W003` pass over tables and columns that pending migrations have yet
  to add, so `migrate` starts on a fresh or previous-release database. **Upgrade:** before
  automatic authoring, copy [the migration template](src/angee/workflows/compose_migrations/workflows/reference_admission.py)
  into the host's workflows migration history and pin its explicit dependency.
  It adds empty maps and backfills retained subject types without changing graph
  hashes. Keep the template for hosts predating this release; fresh hosts use
  their initial schema. See [the contract](src/angee/workflows/README.md#reference-admission).
- **Web surfaces read redaction stubs.** A reference to a record the reader cannot
  read is an identity stub (`id`, `display_name`, `redacted_fields`; every other
  field null), so the generated types make those fields nullable. The addon web
  packages treat a null list as empty and a null value as absent, with no
  assertions. A decision card the reader cannot read shows "You cannot see this
  question." with no choices. `senderDisplayName` (`@angee/parties`) treats a stub
  sender, whose `value` reads null, as no sender: the caller's fallback stands, so an
  outgoing message keeps its channel's name. A calendar the reader cannot name
  offers no toggle; its events show with the rest. Fixtures name the current
  permissions: `write` for a decision and a held send, `delete` for "Merge into…".
- **Stored checklist state.** A model whose every token change reaches a refresh
  (`ChecklistRunSubject`) keeps the status rule's answer per record in the new
  `checklists.ChecklistState` table. Its lists, filters, counts, `ChecklistNode`
  projection and `checklist_in_flight_page` read it through
  `ChecklistStatuses.for_rows`, one indexed probe per row instead of the token and
  every item. It is derived from results, kept by the result writers and the
  refresh, and rebuilt by `manage.py checklist_states` (`--all`, `--check`), which
  every provision runs. The status rule and `ChecklistAssessment` gates are
  unchanged.
  **Upgrade:** hosts that review their own migration history must author the new
  table (`manage.py makemigrations checklists`) before provisioning; without it
  provision fails and the services it holds stay stopped. The first provision then
  assesses a state for every record with results.
- **Lists lag a token change until the refresh.** For a kept model, a list cell,
  filter, count, the node projection (record pages and mutation payloads included)
  and in-flight show what was assessed before a change of the content token,
  until `refresh_checklist()`, `refresh_checklists()` or the minute sweep reaches
  the record. `checklist_assessment()`, `blocking_unmet`, `checklist_completion`,
  `announce_completion` and recording read the current token. In-flight is never
  `pending` for a record without a token. **Consumer action:** a test that changes a
  record and then reads those lists brings the state current through the recording
  verbs or `ChecklistState.objects.rebuild(everything=True)`.
- **A page's `ChecklistAssessment.revision` is the stored token for a kept model.**
  It moves with the stored statuses beside it. ARP's
  `Invoice.bill_next_step_facts` compares it with the asking question's token
  (`approval_checks_need_attention`) next to the same stored status, so the pair
  lags together and stays coherent.
- **Checklist results have one insert path.** `ChecklistResultManager.record` and
  `record_batch` are the only way to insert a result: a save, bulk insert or
  fixture load of a `ChecklistResult` is refused, so every result reaches its
  record's state. **Consumer action:** a fixture that inserted results directly
  (ARP's `retired()`) records them through the verbs, declaring a retired key for
  the recording only.
- **Removed keywords.** `ChecklistRunSubject.checklist_in_flight_page` no longer
  takes `revisions`, and `checklist_completion` no longer takes `record_ids` or
  `revisions`; no caller passes them.
- **A record's latest result per item is one index probe per result.** The page's
  latest results and the rule's retired-key status no longer re-rank a record's
  results once per result row, which was quadratic in a record's results.
- **A change broadcast waits at most the channel layer's socket timeout.** A send
  that outlasts it is cancelled and raises; a transport loop that stopped is
  started again, and one predicate decides what is an in-memory layer.

- `angee.workflows_integrate`, `angee.integrate`: **HTTP request step and HTTP API
  connections.** `http_request` sends one request and returns its parsed body
  (JSON, XML through `angee.integrate.xml`, or text). Without a connection its
  URL names an https host literally; with an `integrate.HttpApiConnection` (a
  base URL, exact allowed hosts and a credential: a static token in a named
  header or query parameter, or OAuth or basic auth) it joins paths to the base
  URL. Each value a placeholder puts in the URL is percent-encoded and `.`/`..`
  segments are refused. Changing where a connection sends its credential, and
  lending it to a workflow principal (`delegate`), needs write on that
  credential. A request that provably sent nothing retries, even a POST; the
  request has a total deadline within its claim (`HttpClient.request(deadline=)`).
  **Removed:** the `http_fetch`, `feed_sources_from_markdown` and `dedupe_items`
  steps that came and went with this change set.

- `angee.workflows`: **Transform data and Read table steps.** `transform_data`
  maps the fields of one object, or of each item of a list, by dotted paths and
  constants; `read_table` returns the first Markdown table's rows. Configs share
  `workflows.schemas`' `TemplateText`, `TemplateLine`, `JsonSchema`,
  `ObjectSchema`, `InputNames` and `NamedInputsConfig`.

- `angee.workflows`: **Workflow-wide roles.** `workflows/role:editor` writes and
  creates any workflow but never publishes (`publish` is the workflow's own
  editors and managers); `workflows/role:runner` reads and starts any workflow.
  A run is read by its starter and the workflow's `read_runs` (viewers,
  commenters, editors, managers), never through a role. Never grant a role to a
  shared assistant's service user.

- `angee.workflows`: **Templates read items only.** Workflow format text renders
  through `TemplateFormatter`: `{input[key]}` lookups, no attribute access, no
  conversion and no format spec. A step run keeps at most 2 MiB of output.

- `angee.workflows_agents`: **`call_tool` passes the assistant's tool gate.** A
  tool runs only when the built-in catalogue enables it, the run's actor holds
  `use` and it needs no approval (`agents.grants.allowed_tools`), checked at
  publication and when the step runs; a human-published version runs its tools
  only for its publisher (`WorkflowVersion.require_publisher_runs`).

- `angee.workflows`: **Retired step keys stay registered.** `close_conversation`
  (a pass-through) and `knowledge_file_page_text` stay registered as internal
  steps for versions published before they retired; `workflows.W003` (a
  database check) lists a live version that names an unregistered step.

- `angee.mcp`: **Nullable outputs list null among their types.** A nullable
  GraphQL field's output schema is `{"type": [T, "null"]}`, so a binding path
  reads through it; only an untyped node takes an `anyOf` null branch. The MCP
  `search` argument filters only when a tool declares `search_fields`, and
  passes to the resolver otherwise.

- `angee.knowledge`, `angee.mcp`: **A write says what it did.** The page
  `PageManager.create_in` and `create_or_replace_titled` return carries
  `write_operation` (`created` or `changed`), projected on `PageType`; an MCP
  mutation tool that declares `writes="created_or_changed"` reads it, instead
  of inferring a creation from a first revision.

- `angee.base`: **`schema_assignable` reads tuples and pattern properties.**
  Arrays compare each position, its `prefixItems` entry or else `items`; a
  property the source does not list meets its matching `patternProperties`
  before `additionalProperties`, so a closed target no longer accepts a source
  whose patterns admit more keys.

- `angee.workflows`: **`schema_depends_on_config` is declared.** A step that
  overrides `input_schema` or `output_schema` to read its node's config sets the
  class attribute `schema_depends_on_config = True`; it is no longer inferred
  from method identity. The Studio reads each node's, and each map body's,
  projected input contract instead of adding the configured `inputs` itself.

- `angee.integrate`: **One untrusted-XML parser.** `angee.integrate.xml`
  (`parse_untrusted_xml`, `DtdRefused`) refuses any document type in bounded
  feeds for CardDAV and the HTTP request step; `angee.integrate` registers the
  Expat floor check `angee.E035`.

- `@angee/ui`: **FormSpec `showWhen` and the model-label widget.** A field may
  declare `showWhen: {field, in}` to show beside a sibling's value; `modelLabel`
  picks a model by its readable name. `RowsField` stays fixed-length; a
  variable list of name/value rows uses the `list` widget.

- `angee.workflows_*`: **Every step type names an icon.** `Step.icon` defaults
  to the workflows glyph (`versions`); steps declare a base-registry glyph where
  one fits (`agent`, `filter`, `link`, …), as other implementations do.

- `angee.workflows_*`: **Step addons name themselves.** The agents,
  checklists, extraction, integrate, knowledge, parties and posts workflow
  addons declare an `AppConfig.verbose_name`, so a step's palette `category`
  reads "Agents" instead of Django's default "Workflows_Agents".

- `angee.workflows`: **Run graph edges carry an item count.**
  `WorkflowRunGraphEdge.item_count` gives, for a taken edge into a map, the
  items that map admitted; for any other taken edge, the length of the
  source's `items` output list. Both are read as row annotations, never the
  payload; the count is null when the edge was not taken or no list is known.

- `angee.workflows`: **A run's name is its workflow's name.** It no longer
  carries a start time: the server has no reader time zone, so the time in the
  name disagreed with the page's own start time. Read `created_at` for the time.

- `angee.mcp`, `angee.workflows_agents`: **A refused tool call keeps its cause.**
  A form-level validation error and any other expected refusal now reach the
  agent and the `call_tool` failure reason with their public message; only an
  internal error stays "The operation could not be completed."

- `angee.workflows`, `angee.ui`: **Studio graph reads once.** A node shows its
  label (or its step type) over its key, with the type badge only when it adds
  something. An `error` outcome gets a port only when the draft routes it. The
  Studio turns off `GraphEditor`'s new `connectionList`, so the canvas fills the
  tab and links carry no repeated port name.

- `angee.workflows`, `angee.ui`: **Studio inspector edits routes.** The step
  inspector reads header (title, key, summary), Settings, Inputs, Output and
  Next. Each bound input shows its source as a "node / field" pill. Output lists
  the step's fields (`workflow_step_choices.output_schema`), closed for a fixed
  output. Next picks each outcome's target (another step, a new step, or no
  route; an unrouted error "Ends the run") and offers "Insert a step here" and
  "Remove route", all by keyboard. The `jsonSchemaFields` widget now reads as a
  field list (name, type, required) instead of raw JSON.

- `angee.ui`, `angee.workflows`: **Studio and run graphs share one look.**
  `GraphViewEdgeStyle.curve` draws bezier edges whose arrow takes the edge's
  colour; a routed port is filled and an unrouted one hollow; a status chip
  carries its tone's icon. The Studio and the run graph both curve their edges.
  A run graph node's status says how long a settled step took, and untaken
  routes fade.

- `angee.workflows`: **Steps panel reads calmly.** Steps show their name; only
  the highlighted one shows its summary. Steps the workflow uses are marked
  "in use", groups show their count, and a panel opened from a route says
  "Adds after {step} › {outcome}".

- `angee.workflows`: **Run graph routes count their items.** A taken edge reads
  `WorkflowRunGraphEdge.item_count` and labels the route ("30 items").

- `angee.workflows`: **A failed run closes as handled.** `can_cancel` still
  settles a failed run's error hold; on a failed run the action reads "Close as
  handled", while a running run keeps "Stop and do it manually".

- `angee.workflows`: **The run graph's step inspector reads result first.**
  Selecting a step shows its status, outcome, how long it took and where it
  went, then its error and Retry when `can_retry`, then its input and output
  (`StepRunResult`, read only for the selected step); attempts, page and dates
  follow. A map lists its items a page at a time through the shared resource
  list (status, outcome, `StepRun.output_size` and duration) and reads one
  item's result only when it is opened.

- `angee.base` / `@angee/ui`: **FormSpec `widgetOptions`.** A field annotation
  (object of JSON values) carries widget-specific options from Python
  `json_schema_extra` to the widget as `field.widgetOptions`. `jsonSchemaFields`
  reads `valueField`: the named sibling holds one value per schema field, shown
  as a value column, written with the schema (rename moves it, remove drops it),
  shown in the JSON view, with a validity line. A host can confirm a removal
  through `SchemaFieldRemovalProvider`. The object widget now passes its value as
  `row` and an `onRowChange` to its children.
- `angee.workflows_agents` / `angee.workflows`: **Agent call fallback in the
  output editor.** `AgentCallConfig.output` declares `valueField: "fallback"`;
  the Studio no longer renders `fallback` as its own JSON field, shows each
  fallback in Output, and asks before removing a field a later step binds.

- `angee.workflows`: **Steps panel shows each step's glyph.** A step reads its
  `workflow_step_choices.icon` through the icon registry, and its group heading
  is the server's `category` as given.

- `angee.workflows_agents`: **`call_tool` runs only for its publisher, reads included.**
  A read-only tool also runs as the run's actor and its result lands in a run the
  publisher can read, so a delegated starter is refused for every tool, not only
  for writes.

- `angee.workflows_agents`, `angee.agents`: **Agent steps share one contract.**
  `AgentPromptConfig` and `AgentStep` own the agent, prompt, named inputs, the
  `output` answer schema and the access checks of `agent_call` and
  `start_conversation`. `AgentSession.post(output_schema=)` makes a turn end on
  a matching object (kept in `AgentTurn.output`); the pydantic-ai runner asks
  again with the reasons when it does not match. The research writers answer
  `{markdown}`, and `knowledge_file_pages` files `output.markdown`. A map's item
  schema now carries its body's configured output. **Removed:**
  `close_conversation`; a run closes the conversations it started when it
  finishes. Workflows that routed to it drop that node.

- `angee.workflows`, `angee.ui`: **Studio reads every step the same way.** The
  inspector shows type, input sources, settings and each outcome's target or
  "Not connected"; one problems list holds every draft issue and selects its
  node. The palette groups step types by category (or addon) and searches name,
  key and summary. Wrong bindings stay a server draft check, not a client copy.
  The `jsonSchemaFields` widget edits an object JSON schema as a field list and
  keeps each field's constraints; the agent call's output uses it. The run page
  lists notes under each attempt when a step ran more than once.

- `angee.workflows`, `angee.mcp`: **An assistant can author and run workflows.**
  Six MCP tools: `list_step_types` (with a `search` word matched against each
  step's key, label, category and summary), `create_workflow`,
  `read_workflow_draft` (the generated `read_workflow` stays the resource
  reader), `edit_draft` (a whole draft against its revision; returns its
  issues), `start_run` and `explain_run`; none publishes.
  `workflow_step_choices` lists step types in key order and takes optional
  `offset` and `limit`. Steps declare `grant_targets(config)`; publish refuses
  a node whose publisher cannot delegate a target (`publisher_access`). An MCP
  tool refused for a stale revision now says the current revision.
- `angee.workflows`: **A step's notes belong to the attempt that wrote them.**
  `ctx.note(message, *, tone, kind, data)` notes are kept on `StepAttempt.notes`,
  a failed attempt's too, bounded per attempt; `StepRun.notes` is removed. The
  GraphQL `notes` of a step lists every attempt's notes in order with its
  attempt number. A reprocess no longer copies notes: a reused row links the row
  that ran (`StepRun.reused_from`) and shows its attempts' notes.
  **Upgrade:** a host whose workflows history has `StepRun.notes` copies
  `compose_migrations/workflows/step_notes_to_attempts.py` unchanged, pinning its
  placeholder to the host's workflows leaf, before `makemigrations`. It adds the
  two fields, links reused rows, gives each row's notes to its latest attempt,
  logs how many rows had notes and no attempt, and drops `StepRun.notes`.

- **The REBAC storage layout default is now `denormalized`** (`angee.base`
  autoconfig, `REBAC_LOCAL_BACKEND_STORAGE`), and the framework requires
  django-zed-rebac 0.50.2. With enforcement off it still resolves the request's
  actor; lazily scoped querysets stay scoped when used as CTE bodies, set
  operands or raw SQL; `rebac sync` refuses unsafe relation edits. Measured on the framework's policy, registry list
  reads cost about twice as much, and at 40,000 rows per type they exceed five
  seconds where denormalized stays under 0.6 s; 1.0 of the engine removes the
  registry layout. **Upgrade:** a stack whose relationships are in the registry
  tables either pins `REBAC_LOCAL_BACKEND_STORAGE: registry` in its
  `settings.yaml` (rebac's `W005` then warns that registry is deprecated), or
  stops writes and runs
  `python manage.py rebac migrate-storage --to denormalized --replace` before
  restarting on the new default. Without either, rebac refuses: `rebac.E031`
  fails startup checks, and the first relationship write raises
  `ImproperlyConfigured`, so provisioning cannot load grants into the empty
  table. After a cutover `rebac.W022` reports the retained registry copy until
  it is cleared.

- **Checklist citations respect source read access.** Scalar, page and GraphQL
  assessments retain readable findings while withholding private citation identities.
  Native field gates also protect evidence identity columns on reverse relations,
  older results and raw projections. One source batch admits assessment identities
  and labels, including after revocation.
- **Exact workflow discard includes retained questions.** Current and earlier
  created questions use the decision owner's requester declarations for complete
  teardown and refusal of ownership outside the selected runs.
- **Candidate admission and requester identity remain explicit.** Unsaved parent
  rows check their own bindings even with context or bounded-only policies;
  disabling REBAC enforcement preserves pinned and ambient requesters while
  actorless owner writes remain refused.
- **Parent reads use native policy without eager discovery or bypass audits.**
  Bounded parent proofs keep lazy subqueries; scalar and unbounded reads honor
  effective policy overrides. Unsaved checks use the candidate's own bindings,
  and bounded-only guards reject direct or conditional permission overlap.
- **Checklist refresh admits temporary writers transactionally.** Subject run
  admission precedes the result-create check. Denial rolls back grants, work and
  dispatch; exhausted findings use an admitted run that settles even with no items.
- **Exact reset composes protected owners.** Workflow runs, trigger events,
  decisions and complete extraction lineages expose `discard_exact(..., actor=...)`.
  They require manage authority, retain native deletion protection and refuse
  incomplete sets or live/shared work. Workflow retention shares the same ordered
  root deletion. Decision contributors cooperate through `discard_dependents`;
  mail notices participate while delivered messages survive. Subjects can call
  `withdraw_statements(actor=...)` to retain authored values, evidence and history.
  Reset callers must also compose existing link release, complete checklist-result
  deletion and file purge owners; direct protected-child deletion remains refused.
- **Owner verbs retain caller authority.** `require_access` refuses missing actors
  in every strict mode unless a named sudo scope is active. Resource loading captures
  its caller before elevation so publication retains that actor's attribution.

- **Chatter is a thread kind.** `Thread.kind` distinguishes the unique chatter
  per record parent from conversations (the default); source conversations keep
  their inbox behavior even with a record parent. Chatter lookup and creation
  move to `Thread.objects.chatter_for(record)` and `ensure_chatter(record)`.
  `message_thread_attachment()` is removed; use `message_thread()`.
  `ThreadAttachment` retains source links only, with `role="source"`; its history
  keeps the retired `chatter` value readable without recreating live chatter edges.
  `record_thread` keeps its GraphQL shape; resource metadata names the capability
  `messaging.Thread:chatter`.
  **Upgrade:** after `parent_link`, copy
  `src/angee/messaging/compose_migrations/messaging/chatter_kind.py` into the
  host's messaging history and replace its placeholder with that explicit leaf,
  then copy `chatter_kind_schema.py` directly after it (its placeholder names
  `chatter_kind`), before automatic migration authoring or provisioning. The data
  step classifies threads (a parentless chatter thread adopts its only chatter
  edge's record as parent, with its family and history rows), retains follower
  receipts and notifications, then removes live chatter edges; the schema step
  then indexes `kind` and adds the chatter constraints. Reversal recreates those
  edges with new ids. A refused data step names the threads and edges it
  refuses and changes nothing: give each thread its record or remove the stray
  edge, then migrate again. Keep these templates until hosts carrying chatter attachments have
  crossed the upgrade. Fresh hosts use their initial migrations. No permission
  grants change.

- **Populated pre-R1 hosts cross R1 and the parent rename with templates.** The
  R1 schema templates add columns but carry no data, and the `parent_link`
  templates rename state that only R1 hosts hold, so a host with data on the
  release before R1 had no path to either. Four templates fill the gap:
  `posts/r1_schema` (post metrics' root link, feed follows' user),
  `storage/r1_cutover` (each file's home becomes its folder, else its drive; each
  verified file binds a blob per drive and content hash), `projects/r1_cutover`
  (activity history; tasks drop their retired activity, subject and
  clarification fields) and `proposals/r1_cutover` (each round gets a call named
  after it, owned by its facilitator; its topics move to that call).
  **Upgrade:** archive the database and quiesce web and workers. Copy, in order
  and each after the host's explicit previous leaf: the `r1_schema` templates for
  storage, messaging (after storage's), posts, projects, tags and proposals; the
  `r1_cutover` templates for storage, projects and proposals, each of storage's
  and proposals' followed by its `r1_cutover_schema` (the schema step runs in its
  own transaction after the data step commits); then the eight
  `parent_link` templates as below. Then run `makemigrations`, which authors the
  rest (audience, role deletions, workflow columns), and `migrate`. Each cutover
  refuses, naming the rows, data R1 has no equivalent for: file attachments,
  file visibility other than `inherited`, verified files of one drive and hash
  that disagree on bytes, rounds holding clarification state, and tasks holding
  an activity type, subject or clarification. `projects/r1_cutover` is
  generated from a host composing proposals; without proposals, drop its
  clarification removals.
- **Access links are named `parent`.** Generic links on threads, files, message
  family rows, post metrics, activities, tag assignments, extraction rows
  (including the private lineage carrier), checklist results/evidence, portfolio
  updates and project links now use `parent_content_type` / `parent_object_id`.
  Message replies use `reply_to`; MIME ancestry uses `parent_part`. Related names
  `replies` and `children` stay intact. `ParentAccessMixin` and its parent APIs
  replace the old access API without aliases. Update downstream Python, GraphQL
  documents and web consumers in lockstep. Typed policy relations keep their
  Django backing fields; tree container relations are type-named and lineage
  remains unchanged.
  **GraphQL upgrade:** project links and portfolio updates rename `target_model`
  / `target_id` to `parent_model` / `parent_id`;
  `attach_link(target: ProjectLinkTargetInput!)` becomes
  `attach_link(parent: ProjectLinkParentInput!)`; `compose_message(parent:)`
  becomes `compose_message(reply_to:)`. `RecordMessageParentType` becomes
  `RecordMessageSummaryType`, shared by reply previews and notification messages.
  **Upgrade:** before automatic `makemigrations` or provision, copy every
  applicable `src/angee/<addon>/compose_migrations/<app_label>/parent_link.py`
  into the host's `runtime/<app_label>/migrations/<next>_parent_link.py` for
  messaging, storage, posts, projects, tags, extraction, checklists and portfolio.
  Replace each `0000_<app_label>_leaf` placeholder with that host's explicit
  previous migration; where the host still needs an earlier template that uses the
  same placeholder (messaging `r1_schema`, `participants_to_recipients`), place
  `parent_link` after it. The host's history must be clean on the pre-parent
  release first: `RenameIndex` needs the old index names to exist. The migration
  package is the host's `MIGRATION_MODULES` entry (`runtime/<app_label>/migrations`
  by default). Python renames include `HomedModelMixin` → `ParentAccessMixin`
  and `ThreadRootMixin` → `ThreadParentMixin`. Keep these histories, run `makemigrations --check`, migrate,
  rebuild SDL and synchronize the renamed policy. Never replace these renames
  with remove/add field operations or bypass the populated-column drop guard.
  Fresh hosts generate their initial history directly. Retain the templates
  until every host with the pre-parent field names has crossed this upgrade.

- **Notes activity policy:** an activity's assignee may write it when they can
  read its parent note. The `example.notes` contribution now matches the other
  activity parent types and satisfies the composed parent-permission check.

- IAM adds `User.audience` (`member` / `guest`, default `guest`) without changing
  permission declarations. R1 keeps audience out of public output. **Upgrade:**
  IAM's native `makemigrations` extension automatically includes the existing-account
  backfill, including the stack's automatic `makemigrations --adopt` job before
  provision. Fresh initial migrations record classification on the empty account
  table too. No template copy is required. `angee.iam.E007` refuses provisioning
  when active person accounts exist but none is a member, the skipped-backfill
  signature. Copied templates and re-adopted histories remain valid when active
  members exist. On refusal, verify and repair only accounts that should be members;
  preserve legitimate guests and never rerun the blanket backfill on a classified
  deployment. The initial backfill makes existing accounts members
  except usernames explicitly listed in `ANGEE_IAM_INITIAL_GUESTS` (default empty).
  Retain the classification callable while any host migration imports it.
  Generate native migrations for OAuth clients' `login_audience` and channels'
  `intake_member_domains`. All three columns have persistent database defaults,
  permitting pre-R1 inserts after a code rollback. Set the deployment's own identity
  provider to `login_audience="member"`; other clients default to guest.
  `create_user()` without audience creates a guest unless `is_superuser=True`,
  which defaults to member. Explicit guest superusers are refused. Consumer seeds
  and fixtures that grant member-only roles must explicitly pass `audience="member"`.
  System person factories require `audience=`; internal imports (including the
  external Odoo bridge) must pass `"member"`. Intake's three creation paths create
  guests unless the channel explicitly lists their email domain as a member domain.
  Existing accounts keep their tier. Consumer overrides of `grant_record_access`
  and `revoke_record_access` must accept and forward the `origin=` keyword.
  Grant writers keep today's authorization checks, use the write database, and
  record one event with its origin per grant or actual revocation. Guests cannot
  be superusers or hold member-only roles, and unrelated guests never block grants.

- `@angee/app`, `@angee/ui`: **A deployment has one remote-image choice for
  rendered Markdown and mail.** `ANGEE_UI.shell.remoteImages` left unset keeps
  Markdown loading and mail withholding cross-origin images; `false` withholds
  both behind one per-document reader action, and `true` loads both from the
  start. Same-origin images remain local, compact Markdown keeps a silent text
  placeholder, and the reader action is asked again when the content changes.
- `angee.knowledge`, `angee.workflows_knowledge`: vaults gain the direct
  `contributor` role and `contribute` permission. A two-ended
  `VaultContribution` edge now owns standing source-vault access for active
  person writers of a destination; source sharers and destination writers can
  end it. `PageManager.offer_contribution`,
  `PageManager.copy_contribution`, and `create_markdown_pages` own the
  all-or-none contribution and filing writes. Accepted copies retain their
  nullable, actor-scoped `Page.copied_from` source. The new workflow adapter
  installs `knowledge_research`, `knowledge_contribution`, Knowledge writer,
  and the steps that read, file, offer and accept pages. Planning uses one
  `agent_call`: it does not retry; `no_answer` records its reason and ends
  the run neutrally without writing pages. **Upgrade:** generate and apply the
  host migration for `VaultContribution` and `Page.copied_from`, then sync
  permissions for the contributor role, contribution edge and decision arm.
- Celery workflow delivery and periodic decision reminders are optional integrations.
  To retain them on an existing Celery host, enable `angee.workflows_celery` and
  `angee.decisions_celery`. Decision mail enables the reminder addon through its own
  requirements. See the [deployment steps](docs/stack.md#stack-serve-mode).

- `angee.mcp_integrate_tavily`: **A host can opt an agent into bounded web
  search.** The new addon registers `web_search`, sends a fixed Tavily REST
  request through `angee.integrate.http.HttpClient`, and returns only bounded
  titles, normalized HTTP(S) URLs and cleaned text extracts. One connected
  Tavily integration selects the encrypted static-token credential; operators
  create and rotate it through the shared Integrations surface. No fetch tool is
  added.
- `angee.agents`, `angee.mcp`: **The restricted in-process runtime refuses
  open-world tools.** A selected native tool is admitted only when its
  `openWorldHint` is explicitly false. The GraphQL compiler emits the hint,
  defaulting query tools to closed-world with an explicit open-world option, and
  an MCP system check names any hand-written actor tool missing either posture
  hint. **Upgrade:** addons that hand-write FastMCP tools must explicitly set
  both `readOnlyHint` and `openWorldHint`; `manage.py check` now refuses an
  incomplete declaration.
- `angee.integrate`: **DNS lookup obeys the outbound connect timeout.**
  `angee.integrate.http.HttpClient` passes its connect bound to the pinned
  transport's system resolver, so a stalled lookup cannot wait indefinitely.
- `angee.agents`: **Model-authored chat Markdown cannot load images.** The
  Streamdown composition keeps the default link policy, blocks HTTP(S),
  protocol-relative and data image sources with token-styled placeholders, and
  removes raw `picture`/`source` payloads before render.

- `angee.knowledge_graph_pgvector` retires derived graph storage and extends
  passage and embedding search to Messaging and Parties.
  **Upgrade:** archive the database and copy the native templates for your
  [retained schema](src/angee/knowledge_graph_pgvector/README.md#database-and-migration-ownership)
  before running the host's `makemigrations` and `migrate`.

- `@angee/decisions`: **A dependent narrows the decisions inbox and adds to
  its toolbar.** A mounted inbox took only its menu's static view, so an app
  could not scope it by a choice the person made on the page. The inbox now
  renders `decisions.inbox#toolbar` children beside its filter. It also combines
  each `decisions.inbox#scope` child's filter into its list's base filter: the
  child is a `DecisionInboxScope`, which takes the route search and returns a
  filter or nothing. A toolbar picker that writes a search key and a scope that
  reads it narrow every preset and the filter box.
- `angee.workflows`: **A record's timeline keeps a line per subject of a
  workflow.** Finished runs folded under the newest run of their workflow, so a
  mail read as two sources by one workflow showed one line, and its text's "No
  invoice found" hid its attachment's "found the bill". A finished run now folds
  under the newest run of its workflow on the same subject; subjectless runs
  still share one line.
- `@angee/messaging`, `@angee/ui`: **The Message form's sections are named and
  an attachment opens in the file panel.** The status, the tags, the reader, the
  Content pane and the Envelope pane are children of `messaging.Message#sections`
  (`messaging.status`, `messaging.tags`, `messaging.reader`, `messaging.content`,
  `messaging.envelope`; `messageSections`), so an app hides one under its
  condition as it adds its own; `messageRecordTabs` is gone with the Messages
  page's second copy of the Content tab. The reader opens an attachment where the
  page opens a file it references, through the new `useBesideOpener` (the
  chatter owner `useOpenBeside` now composes): the record's 45% File drill-in,
  else inline beside the body as before. **Consumer action:** a test or story
  that renders the Message form composes `messageSections` into its containers.
- `angee.resources`, `angee.workflows`, `angee.base.testing`, stack templates:
  **Declarations are refused before a load, without the database.** A workflow
  that its install refused (a map fed an untyped list; a step key no addon
  registers) was found only by provision, after the chain had stopped the
  services. The `resources` system check reads every installed addon's declared
  rows and hands each resource class its groups
  (`AngeeResource.check_declarations`, `DeclarationReading`); a query raises
  `DatabaseRequired` and becomes `resources.W001`. Workflow definitions run their
  publication path, with an awaited workflow's outcomes read from its declaration
  (`resolve_await_contracts`, now shared with publication): `workflows.E003` in
  the install's words, `workflows.W001`/`W002` for an await or a configuration row
  the addons do not declare. `python -m angee.base.testing.host <addon>
  --checks-only` runs it in a lane; framework stacks run it as the
  `declaration-check` job between `deps` and `py-sync`, skipped while a dependency
  or composition change is pending. **Consumer action:** an existing framework
  stack adds the job to its `angee.yaml` and points `py-sync` at it.
- `angee.integrate`, `angee.knowledge_integrate_notion`: **A child record link
  opens its root's page.** A mapping that keeps an aggregate's parts as child
  links (`RecordLink.objects.observe(stream, key, parent=root)`) gave them keys
  such as `<page id>:<part>`, which Notion's `source_url` read as a page id
  and failed on, so the Sources pane of a record bound through a child link
  could not render. `RecordLink.root_link` names the aggregate's root (its
  parent, or the link itself); Notion builds the URL from it, and the stream
  driver's re-read of due failures uses it instead of its own copy of the rule.
  A child link without a label of its own reads as its root's page.
- `angee.checklists`, `angee.workflows_checklists`, `@angee/checklists`: **A
  closed record keeps the checks it was decided on.** A posted bill's token
  moves on posting and the record is no longer checked, so every check read
  "This changed after it was checked … Not settled" for ever.
  `ChecklistMixin.checklist_closed_expression()` (default: no record is
  closed) marks a record whose results are history: the status rule reads
  them as recorded, not against its token, and the assessment and the
  GraphQL type say `closed`. The bridge defines it for its subjects as "not in
  `checklist_sweep_records()`", so a record its model no longer offers keeps
  its last results. The record section says "The checks it was decided on".
  **Consumer action:** a typed `ChecklistFields` fixture, and a row's
  `checklist` read by `checklistFromRow`, carries `closed`.
- `angee.tags`: **A reader who cannot tag sees only the tag categories that
  hold a tag.** The record tags widget showed every category's picker, empty
  ones included, also read-only, so a record shown to a reader opened on a
  block of empty headings. Without the right to tag (the read widget, no
  write, a view-as preview) it shows the categories that hold a tag, the
  uncategorised tags if any, and nothing when the record holds none.
- `angee.workflows_checklists`: **A record says whether its checks are under
  way.** `ChecklistRunSubject.checklist_in_flight()` and, for a page,
  `checklist_in_flight_page(records)` answer `running` while a check run is
  open, `pending` when none is but the record is offered and an item has no
  result at its token (the scheduled sweep starts that run within a
  minute), and nothing otherwise. A page costs two reads. Between one run
  and the next a reader is told the checks are being run, not that they are
  unsettled.
- `angee.decisions`, `angee.workflows`, `angee.workflows_checklists`: **An
  unchanged open question survives a new check run.** When a record's token
  moved, the bridge cancelled its run, which withdrew the open question, and
  the next run asked the same question again: the person lost the question
  they had open and got a new mail for it. `Decision.asks_the_same(request)`
  says whether an open question asks exactly what a request would; a step can
  take over an open question another step waits on (`ctx.ask(...,
  adopt=decision)`), and a run that ends no longer withdraws a question a
  step of another open run waits on. The bridge keeps an earlier run that
  waits on a question while a run at the current token is open or starting;
  that run's item takes the question over when it is unchanged, or withdraws
  it once when it asks something else or nothing, and the earlier run is then
  cancelled. Only the newest run waiting on a question applies its answer.
- `angee.workflows`: **A workflow can say a result is not a plain success.**
  A result entry of the declaration takes `reads_as`: `success` (the
  default), `neutral` when nothing came of the run, `attention` when it ended
  well but leaves something to look at. Publication freezes it beside the
  outcome labels (`outcome_reads_as` in the published document, only when not
  every result is a success), the run reads it as `outcome_reads_as`, and its
  badge takes the tone wherever a record's runs are shown: the timeline, the
  Links group and the run status cell (`runOutcomeTone`). A succeeded run that
  created nothing no longer shows green.
- `angee.workflows`: **A record's Links fold its replaced runs for every
  reader.** The Runs group folded a finished run under a newer one of the
  same workflow by the workflow's name, read through the run's version; a
  reader who may not read the workflow got nothing there, each run fell back
  to its own dated name and nothing folded ("Checks" five times on a bill).
  The run now carries its workflow's name as a fact of its own,
  `WorkflowRun.workflow_name` and `workflow_name` on its GraphQL type, which
  a reader of the run reads as its name already shows it; the group lists and
  folds by it.
- `angee.workflows`, `angee.workflows_checklists`: **A run its record starts
  by itself has its own origin.** `RunOrigin.RECORD` ("record") marks a run
  the subject record's own owner starts for it with no person asking;
  `WorkflowRun.objects.start(..., by_record=True)` sets it, takes a subject
  and no other cause, and the origin's check constraint holds it to that. The
  checklist bridge starts its runs so, where they read "Started manually by
  <the check workflow's user>"; the timeline says "Started automatically for
  this record". A continuation now reads "Continued from an earlier run" in
  place of naming the actor it runs as. **Host action:** the origin's choices
  and its check constraint change, so the host authors a migration.
- `angee.workflows`: **A map item no worker has claimed yet is named by its
  item.** A row gets its input when it is claimed, so a planned item row
  had none and read as its body's label and position ("Checklist item 2").
  It is now named from its map's admitted item, which is its input when its
  body takes the item as it is; execution is unchanged.
- `angee.workflows`: **A retryable database failure is told to a reader in
  the engine's words.** A step that failed on a canceled statement, a
  deadlock or an unavailable lock kept the driver's text as its
  reader-facing error, so a record's list of runs read "Failed: canceling
  statement due to statement timeout". The reader is now told "The database
  took too long to answer." or "Records this step needs were in use."
  (`RETRYABLE_REASONS`); the driver's text stays on the attempt, for whoever
  operates the run.
- `angee.workflows_checklists`: **A refresh of one record honours the
  records its model offers.** `checklist_sweep_records()` narrowed only the
  sweep; a refresh of one record started a run whatever it said, so a
  refresh asked for while a record was offered and run after it left (a
  draft since posted) checked it again. It now starts no run and records
  nothing for a record its model leaves out; a run open at another token is
  still ended.
- `angee.workflows`: **A run's name gives its start in the reader's time
  zone.** `WorkflowRun.__str__` printed the stored UTC instant ("Checks ·
  2026-12-03 14:12") beside local times on the same page; it now uses the
  active time zone.
- `angee.workflows`: **A step can say how long its DATABASE body waits for a
  row lock.** `Step.lock_timeout` sets PostgreSQL's `lock_timeout` for the
  body beside its statement limit; unset, a body waits as long as a
  statement may run, as before. A wait that runs out is a failure the step
  may retry (SQLSTATE 55P03), so a body that contends for a widely shared
  lock retries after a few seconds instead of spending its whole statement
  limit on every attempt.
- `angee.jobs`: **Every task body runs inside one evaluator scope.** A task
 had no REBAC evaluator scope unless its code opened one, so the permission
 reads of any task that forgot compiled the whole policy each time. The
 jobs addon now opens a scope around every task through Celery's
 `task_prerun` and `task_postrun`, eager application included, and keeps a
 scope that is already current. No task class changes, and jobs and
 provenance stay independent. A scope keeps what it decided until it ends:
 a task that walks many records or readers still opens a fresh one for
 each, as the trigger drain, the checklist sweep and the decision mail do.
- `angee.base`, `angee.workflows`, `angee.workflows_checklists`,
 `angee.decisions_messaging`, `angee.messaging`,
 `angee.knowledge_integrate_notion`: **A reader's work outside a request
 opens its evaluator scope.** A task has no REBAC
 evaluator scope, and an empty `contextvars.Context` drops the caller's, so
 each read there compiled the whole policy. A unit that reads as another
 actor than its caller now opens a fresh scope each time: a trigger's
 admission, a record's checklist refresh, each person's decision mail, a
 message's declared delivery admission and the Notion binding pass. Work
 that continues its caller's keeps the caller's scope through the new
 `angee.base.permissions.ensure_evaluator_scope`: enabling a trigger,
 revoking its grant, and a step body, where the runner uses it in place of
 its own copy of the rule. On the test policies a
 decision mail to two people takes a tenth fewer statements of a sixth less
 text, a checklist refresh's largest statement is less than half its size
 and a trigger admission's statements are a third smaller in total, for a
 few more small reads.
- `angee.workflows`: **A ready step is sent once, not again at every commit
 of its run.** Every release of a run's lock sent every ready row of that
 run, whether or not a copy was already queued, because a copy that finds
 its run at work elsewhere is dropped and relied on that re-send. A map of
 many items was therefore sent whole each time one item settled, and a
 slow queue filled with copies that found nothing to do: thousands of
 tasks for a few hundred steps, with every other task waiting behind them.
 A lock scope now notes its runs' ready rows as it takes the lock and
 sends, at commit, only the rows it made ready and the ones whose copy is
 older than the recovery interval. A copy that finds its run at work hands
 its delivery back on the row (`StepRunQuerySet.return_delivery`) and looks
 once more, so the holder's commit sends that row again. The tick's
 recovery and its allowance are unchanged.
- `angee.checklists`, `angee.workflows_checklists`: **A list of records
  reads its checklist details once per page.** The node projection read the
  page's statuses in one statement, but then resolved each row's cited
  records and asked each row what its items wait on, a handful of statements
  per row. Both are now read once for the page, and only when the query
  selects `items.evidence` or `items.waiting`; a list that shows statuses
  alone costs the one assessment statement. `ChecklistMixin` gains
  `checklist_waiting_page(records, actor=...)`, which the bridge answers for
  a whole page in a flat number of statements.
- `angee.workflows_checklists`, `angee.checklists`: **A check reads before
  it takes its record's lock.** The record's lock is its owner's and may be
  wider than the record. An asking item computed its question's basis after
  recording had taken that lock, an answering item took it before testing
  that the question still stands, and the recorder checked a finding's
  evidence under it. All three now read first. An answering item compares
  the record's content token under the lock with the one its test read and
  tests again there only if it moved, so an edit that lands while an answer
  is being tested wins and the answer ends `stale`, where it used to wait
  for the answer to be applied.
- `angee.workflows`, `angee.workflows_checklists`: **A check that only ran
  out of attempts is run again, not recorded.** A checklist item whose step
  timed out or could not take a lock three times was collected as a failed
  item like any other, recorded as "This item could not be checked." at the
  record's token, and never tried again. A step that fails for good on a
  failure it may retry now says so on its row (`StepRun.failed_transiently`)
  and a map passes it on (`MapItem.transient`). `checklist_unchecked`
  records nothing for such an item, so the next refresh of the record runs
  it again, and the starter's limit of runs still ends one that never gets
  through. A failed step's stored output gains `"transient": true` in that
  case only.
- `angee.checklists`: **The status rule checks each result's `read` and no
  longer states part of it itself.** It used to check the record's
  `target_read` once per record and, per result, `NOT EXISTS` over the
  `evidence_hidden` scope, after proving that the effective policy still
  read `target_read - evidence_hidden` (`read_decomposes`). Writing the
  exclusion itself hid from the REBAC library that the evidence's read sits
  under two exclusions, so the library compiled all of it for every result,
  and it put the rule outside the library's guarantee that a stale fact may
  deny and never grant. `read_decomposes`, the record gate and the
  `target_read` and `evidence_hidden` scopes are removed; the policy file is
  unchanged. Assessments, the checklist filters and the counts read the same
  statuses from a smaller statement.
- `angee.workflows_checklists`: **A completed checklist is announced again
  once its check run has ended.** The checklist owner announces when the
  last result commits, which in a check run is inside a step: receivers were
  told while the run was still open and what its workflow `blocks` was still
  blocked, and nothing told them again. The bridge now receives the engine's
  `run_state_changed` and, when the root run of a subject's check workflow
  ends, asks the owner to announce through `announce_completion`. A receiver
  whose work waits for the run returns the first time and acts the second; a
  run that ends with the checklist incomplete announces nothing.
- `angee.decisions`, `angee.workflows`, `angee.workflows_checklists`: **A
  declared decision method can say what its caller needs.** A model names a
  guard for a method in `DecisionTargetMixin.decision_guards`: a method with
  the same arguments that only reads, runs as the caller and refuses by
  raising with a sentence written for that person. `RecordActions.guard`
  asks it without doing the act; `apply_proposals` asks it before it writes
  anything, and the checklist bridge asks it when an answer is given, as the
  person answering. A checklist answer whose method would refuse that person
  is now refused with the guard's sentence and its question stays open,
  where it used to be taken, spent and left its item not checkable. Asking a
  question tests nobody. `decisions.E001` to `E003` check the declarations.
- `angee.workflows_checklists`, `angee.workflows`: **A check question about a
  record that extends another model's table can be answered.** The test made
  when an answer is given read the run's generic subject, which for such a
  record is the parent row and has no item rules, so every answer raised
  `AttributeError`. It now reads the record as the workflow's declared model,
  through the new `WorkflowRun.declared_subject()`, which reprocessing uses
  too. The bridge's tests gain a subject that extends a typed parent. The
  README states what an action that calls a declared method does when the
  method refuses the person who answered: the item fails and is recorded as
  not checkable.
- `angee.workflows_checklists`, `angee.checklists`: **A record outside its
  check workflow's reach is not checked, and the log says so.** Where the
  workflow's user could read a record but not record on it, every item of a
  run failed, the run failed, and a run a minute followed until the cap; the
  cap's own "could not be checked" result was refused too, so the record was
  logged with a traceback every minute and never got a result. A refresh now
  asks the checklist owner first, through the new
  `ChecklistResult.objects.can_record(record)`, and for a record outside reach
  starts nothing, records nothing and ends a run still open on it. The refresh
  task logs one warning line for its record and a sweep one line with the
  number of records it left out. `refresh_record` returns whether the record
  was within reach.
- `angee.checklists`: **A record's checks are one line on its timeline.** Each
  recorded result was a line of its own, so one round of twenty checks filled a
  timeline page and buried what else happened. The line is now the newest
  result its reader may read: it counts the round's statuses in words and names
  the checks that need attention, and every earlier result folds under it as a
  count. A round of one result reads as that result. `ChecklistStatus`'s labels
  are the words the checklist already shows a reader ("Worth a look", "Doesn't
  match", "Not settled", "Not checked yet"), so the line and the checklist say
  the same. The web fragment presents the kind as "Checks".
- `angee.workflows`, `angee.workflows_checklists`: **A run's Progress lists
  what was done, not its plumbing.** A mapping step whose items are listed is no
  row of its own; it keeps one while it has no items yet or holds an error, a
  note or a record itself. Every step row is named by `StepRun.label`, so a step
  can say what it did: the checklist bridge's collecting step reads "3 checks
  could not be completed" in place of its name.
- `angee.workflows`: **An operator's step configuration survives a re-applied
  declaration.** A changed workflow row used to install its draft over the stored
  one, so a value an operator had set on a step in the editor (which model
  reads, which agent answers) was gone at the next release, silently, and the
  step fell back to its default. `install_definition` now remembers the draft a
  declaration installed last (`Workflow.declared_draft`) and merges three ways
  (`keep_operator_config`): a configuration key the operator set or removed is
  kept on a step the declaration still has under the same key with the same
  step; the declaration wins a key only where it now gives it another value
  than before, and a key it stops setting goes. What was replaced, with a step
  that is gone or is now another, is logged and kept as
  `Workflow.declaration_notice` until a draft is next saved. Only configuration
  is kept: the graph stays the declaration's. **Upgrade:** a host authors the
  migration that adds the two columns to the workflow table. A workflow
  installed before has no remembered declaration; at its first changed row the
  stored keys the declaration does not set are kept, so choices made in the
  editor survive the upgrade.
- `angee.workflows_checklists`, `angee.checklists`: **A model's out-of-date
  checklists are found by one sweep.** A caller that changed a row a content
  token reads, and cannot say for which records, calls the class-level
  `Model.refresh_checklists()`. After its commit one sweep reads every record's
  token in one statement and refreshes only the records with a run open at
  another token, or with no run open and an item without a result at the
  current one. Requests made before a sweep begins share it (`ChecklistSweep`,
  one internal row per subject model); sweeps of one model run one at a time
  and stop at the worker's time budget. `checklist_sweep_records()` narrows the
  records a sweep considers. The same sweep runs for every subject model once a
  minute (`workflows_checklists.sweep_all`), which replaces a record owner's
  own recovery of a lost refresh. `refresh_record` returns after one statement
  when it has no run to end or start. Because the scheduled sweep starts runs
  unasked, an item that runs keep leaving without a result at an unchanged
  token (a run that fails as a whole, or is cancelled by hand) is recorded as
  not checkable at the cap that already bounded `advanced` items;
  `ANGEE_WORKFLOW_CHECKLIST_MAX_ADVANCES` is now
  `ANGEE_WORKFLOW_CHECKLIST_MAX_ATTEMPTS`. The checklist owner gains
  `checklist_completion(rows)`: each record's token and whether every declared
  item has a result at it, the token computed once per record. **Upgrade:** a
  host authors the migration that creates `workflows_checklists.ChecklistSweep`;
  an observer that refreshed every record on a change calls
  `refresh_checklists()` instead, and a recovery task that did the same goes.
- `angee.workflows`: **A record's Runs keep the current ones in sight.** The
  Links tab's Runs group lists the newest run of each workflow and any run
  still going; finished runs a newer one replaced fold under "N earlier runs",
  as the record's timeline folds them.
- `@angee/ui`, `angee.decisions`, `angee.provenance`: **A quoted field value
  reads as on its form.** `FieldValue` shows a model field's value as a person
  reads it: the related record by name as a link, a choice by its label, a date
  in the reader's locale, an amount through the field's own widget with the
  values beside it, a flag as yes or no. The decision card and History both use
  it, History for its statement lines and for the before and after of a change;
  the decisions fragment's `FactValue` and History's two formatters are gone,
  so History no longer prints public ids, stored tokens or ISO dates.
- `@angee/ui`: **A form places its lines tab.** A `lines` group may also be a
  pane: `<Group lines pane="lines" label=…>` makes the editable lines that pane,
  in the group's declared place among the form's pane groups, after the
  saved-record tabs. A form that declares no lines group keeps them as its
  first pane. The form surface reports the lines pane's id as `linesPane` in
  place of `linesTrailing`.
- `@angee/ui`, `angee.storage`: **A file opens beside the record.** Every
  record view has a File drill-in in its context aside, showing one file in the
  storage preview on the page the address names. A drill-in whose `target` sets
  `references` takes `RecordReference` links to its model: a plain click opens
  the record beside the view (`useOpenBeside`) and the link still names the
  record's page. `FileBesideControl`, declared under a model's `#chrome`, is a
  header control that opens the record's file and does so by itself on a first
  visit. Reference rows in a pane and the Files group's rows open beside the
  same way; `PaneRow` gains `onClick`, which runs before its link is followed.
  `ChatterTabContent` gains `fill` and `width`; `setActiveTab` gains
  `search` and `replace`; `CollapsiblePane` gains `size` and `resize`. A
  drill-in that declares `width` keeps a width of its own beside the strip's,
  each remembered in the browser as the person leaves it. The aside re-adopts
  the address only when the path or its own keys change, so a form's tab
  change no longer reopens a pane the person closed. `previewPage` is a
  record search key.
- `angee.workflows`, `angee.workflows_checklists`: **A run reads in words.**
  A step row is named by `StepRun.label`, and by it everywhere a row's name
  shows: what its step calls it from its input (the new `Step.row_label`), else
  its node's label, never its key; a map item no step names is its map's label
  and position. A checklist item's row is its check's own label, and its `done`
  outcome reads "Checked". A run's line on a record's timeline is its outcome,
  why it failed, or how far a mapped step is and what it waits on, such as
  "3 of 5 done · Waiting for Ana Novak: Owner known"; the run type serves it as
  `summary`. A finished run folds under the newest run of its workflow about
  the record, shown as a count. The run type's `permissions` carries `write`.
  **Upgrade:** a client or test that read a step row's `display_name` as its
  node key reads its label now; recompose and regenerate SDL and codegen.
- `angee.provenance`, `angee.workflows`: **An applied decision answer is its
  giver's statement and cites the decision.** `StatementsMixin.save` takes
  `statement_evidence`, cited by each statement the save asserts, and
  `state_unchanged`, which asserts the aspects of the saved fields whether or
  not a value changed. `apply_proposals` passes both, with the decision, when
  the record it writes keeps statements, so a person's applied statement that
  cites a decision is an override by that decision and one that cites nothing
  is an edit by hand. The rows are normal-rank, as an edit's are. An applying
  actor who is no person states nothing, as before. A reader who cannot read
  the decision sees the statement without its citation.
- `angee.decisions_messaging`, `angee.decisions`: **A decision mail prints a value
  as a value and says where it came from on its own line.** The suffixes
  "(correction)" and "(unverified)" are gone from values and table captions. Under
  the facts the question part prints one line per origin, naming its facts: "Set by
  a person: …" and "Not confirmed: …" (`fact_origins`, as `question.origins`;
  `FactPacket.origins` for a product's own packet). "Set by a person" also covers a
  value a person kept, which "correction" did not. `DecisionFact.authority_word` is
  now `authority_note` and returns these phrases; the stored and served authority
  values are unchanged. The card says the same words. The shipped samples describe
  a venue booking and name no product's records. **Upgrade:** an override of the
  question part or of a decision template shows the new lines once it prints
  `question.origins`; reload resources to take the shipped rows.
- `angee.workflows_checklists` (new), `angee.checklists`, `angee.decisions`, `angee.base`: **A record's
  checklist items can run in one workflow run per content token.** A model
  composes `ChecklistRunSubject`, names its check workflow and implements
  `checklist_finding` (declared on `ChecklistMixin`), with `checklist_resolve`
  and `checklist_question_basis` for items that settle themselves or ask a
  person. The workflow is the engine's `map` over the items with the
  `checklist_item` step as its body, and `checklist_unchecked` routed from the
  map's `failed` outcome; the run reports every item's outcome. Each finding is
  recorded against the token its run was started for through
  `checklist_record(..., revision=)`, which locks the record through its lock
  owner (`angee.base.models.persistence.lock_subject_of`), compares and raises
  `StaleChecklistRevision`. An answer is applied as the person who gave it, and
  refused when given if it changes a record that person may not write
  (`Decision.action_record` names the record a chosen action changes).
  `record.refresh_checklist()` starts a run for the items without a current
  result, unless one is open for the current token, and cancels a run still
  open at another one; refreshes of one record run one at a time. The checklist
  owner sends `checklist_completed`
  after commit when every declared item's latest result is at the current
  token. No workflow ships with the addon; each record type declares its own
  and grants its principal reach on its records.
- `angee.base`, `angee.graphql`, `@angee/metadata`, `@angee/app`, `@angee/ui`: **A share
  relation is labelled beside its grant.** A `rebac_grantable` value may be a
  `RecordGrant(permission, gettext_noop("Label"))` (`angee.base.permissions`); a bare
  permission still declares an unlabelled relation, which is named after itself
  (`free_busy` is "Free busy"). Each donor labels the relations it declares, and the
  composer refuses two different labels for one relation as it refuses two
  permissions. The label is the source-language message: the concrete model keeps it
  as declared, `AngeeModel.record_access_label(relation)` returns it, and the resource
  metadata's `grantable` entries carry it as `label`, which Share shows. Nothing
  translates it at composition, so the metadata is the same in every language. The app
  vocabulary's `relations`, which relabelled a relation for one app and let only one
  addon do it, is removed. **Upgrade:** a consumer that labelled relations through an
  app vocabulary's `relations` declares the labels in `rebac_grantable` instead, then
  recomposes and regenerates SDL and codegen.

- `angee.agents`, `angee.workflows`, `angee.workflows_extraction`,
  `angee.decisions`: **A workflow step chooses its inference model with a
  picker, and the approval setting is an optional lock written without row
  ids.**
  - A consumer states each inference role once, as an `InferenceRole`: a
    `StrEnum` member whose `accepted_model_uses` names the catalogue uses that
    may serve it, as `ExtractionRole` already does.
  - `inference_model_field(role)` declares a step's model for that role, in its
    config or its run input. The Studio and the start form render it as a
    picker of the catalogue models of the role's uses that are neither
    deprecated nor retired.
  - `InferenceModel.objects.choose(actor, role, model=..., configured=...)`
    decides in one order: the run's model, the step's configured model, then the
    catalogue default. A model given but unusable is refused with the
    `require_usable` reason, or as missing when it no longer exists, and is never
    replaced by the next choice; `choose` returns `None` when nothing is given and
    the catalogue has no model. `catalogue_default=False` keeps an empty choice
    empty. It reads two statements whatever the catalogue size.
  - `objects.usable(actor, role)` now takes the role and yields lazily: one
    actor-scoped read admits read access, uses and lifecycle, and the role's lock
    is validated once per call.
  - A person's workflow draft save and publication validate each node's config
    with `{"actor": actor}` as Pydantic validation context, so the picker field
    admits its configured model for that person; a refusal is a
    `config_reference` issue. `DecisionProposal`'s validator now resolves
    actions only for a context that names `records`, so a decision node's config
    validates under that context too. `Workflow.objects.published_step_config(key,
    step)` (over `Definition.step_config(step)`) answers a published step's parsed
    config, or `None`, for consumers that follow a step's configuration elsewhere.
  - `ANGEE_INFERENCE_APPROVED_DEPLOYMENTS` entries are
    `InferenceDeploymentApproval` (`angee.agents.constants`): `backend`,
    `native_model` and `endpoint` are required, and `model` and `provider`
    optionally pin catalogue rows; pin `provider` to bind one account. An entry
    matches when each of its keys equals the deployment's identity, with the
    endpoint in its canonical form. Unset still leaves every role unrestricted.
    The `agents.E001` system check refuses a malformed lock at startup, naming
    the role and entry it refuses (`mapping.0.native_model`).
  - `workflows_extraction`'s steps admit their models through
    `choose(..., catalogue_default=False)`, replacing the private `_model`
    loader. The models stay run input from the composing workflow, so the
    recorded evidence names the model the pages were recognized with; the input
    fields now carry the picker.

  **Upgrade:** entries carrying all five keys match as before; drop `model` and
  `provider` to approve a deployment by name. An entry with a key outside the
  grammar now invalidates its role at run time and fails `agents.E001` at
  startup. Code that took `objects.usable(...)[0]` composes `objects.choose`, and
  `usable` callers pass a role and iterate its result.

- Dev and staging stacks author their project history in one job,
  `manage.py makemigrations --adopt --no-header --wait-db 60` (django-compose
  0.1.0.dev15), between `compose` and `provision`. It writes every migration the
  composition needs: a fresh host's history, an installed addon's migrations,
  including those on the models it extends (such as `iam_integrate_oidc`,
  `workflows_messaging` or `webforms_messaging`), and model changes. A drop of
  stored data still stops it, with the drop guard's remedy. A database whose
  recorded history has no migration files is adopted once the tables its
  migrations create match it, compared through Django's introspection, and refused
  with each difference otherwise. `manage.py initial_history` and the dev
  `initial-history` job are deleted; staging's job gains `--adopt` and now waits for
  its bundled PostgreSQL. Addons require django-compose 0.1.0.dev15, the first
  release with `--adopt`. There is no compiler revision change, so hosts do not
  re-provision for it.
  **Upgrade:** on a stack rendered from v0.3.0 the chain stops first at `py-sync`,
  where `uv sync --locked` reports that the lockfile needs updating, since the
  framework's requirement moved past the locked django-compose; and once relocked,
  its `initial-history` job would fail on a command that is gone. Keep the operator
  running and, from the stack root:

  ```sh
  # angee.yaml: template.active: ang-ee/angee-django//templates/stacks/dev@<ref with the makemigrations job>
  angee --root "$ANGEE_ROOT" stack update --template
  angee --root "$ANGEE_ROOT" stop django celery-worker   # the services py-sync holds; no-op if already stopped
  uv lock                                                # never uv sync
  angee --root "$ANGEE_ROOT" job run deps --chained-restart
  ```

  For a full shutdown instead: `angee down`, then `uv lock`, then `angee dev`; `job
  run` cannot follow `down` in process mode
  ([dependency changes](docs/howto/getstarted.md#restart-the-running-stack)).
  [Project migration history](docs/composer.md#project-migration-history).

- Dev stacks render a loopback-only Mailpit inbox for outbound email at
  <http://localhost:8025>. The host uses Django's SMTP transport in both
  process and Docker modes. [Stack templates](templates/README.md#view-outbound-mail-in-development).

- A fresh `stacks/dev` stack has a user to sign in with: like staging, its first
  provision creates an administrator from the new `admin_username` (default
  `admin`) and `admin_email` inputs, with the generated `admin-password` secret;
  `angee secret reveal admin-password` prints it. Later provisions keep the
  account's password and email. Before, the only account was iam's demo `admin`,
  loaded only with `ANGEE_RESOURCE_INCLUDE_DEMO`. **Upgrade:** an existing dev
  stack gets the secret and the bootstrap with its next
  `angee stack update --template`; a host that already has an `admin` keeps its
  password.

- Rendering and updating the framework stack templates now requires Angee 0.29
  or later. The operator records the selected stack template and its answers
  file in the manifest. A render-only stack initialized from an explicit
  template path or pinned repository ref replays that template on update,
  including before its framework workspace exists.
  [Stack templates](templates/README.md#stacks-framework-dev-vs-local-instance).

- `stacks/dev` takes `repositories`, `extra_sources`, `roots` and `settings_file`
  as `stacks/staging` does, so a consumer product's dev stack renders from its
  repositories: `angee init <dir> --repository <repo> --input roots=<apps>`.
  Each repository gets a source with a `src` slot; the host requires its
  distribution from that slot, and its JS workspace reaches the repository's web
  fragments and, in dev, its `e2e` package. The JS workspace body moved to
  `stacks/_shared/pnpm-workspace.yaml.jinja`. A stack rendered without these
  inputs renders the same files as before; its stack answers record the new
  inputs.
  [Templates](templates/README.md#develop-a-consumer-product-in-one-command).
  **Upgrade:** a dev stack that wired a repository by hand renders it once with
  `angee stack update --template --repository <repo> --input roots=<apps>`;
  preview with `--dry-run`, and replace the hand-edited files with `--overwrite`.

- `angee.base.conf.configure(globals(), settings_file=...)` loads a YAML layer the
  host's settings module declares, relative to the deployment directory, after
  `settings.yaml` and before an explicit `YAMLCONF_CONFFILE`. `projects/web`
  renders it into `settings.py` from its new `settings_file` input, which both
  framework stacks pass, so every entrypoint, a hand-run `manage.py` included,
  loads a product's settings file; a declared file that does not exist is
  refused. The stacks no longer set `YAMLCONF_CONFFILE` on their processes.
  **Upgrade:** a staging host re-renders `settings.py` with its next
  `stack update --template`. If the update stops on a `settings.py` conflict,
  replace the file with `--overwrite`, or add `settings_file="<path>"` to your
  own `configure(...)` call: keeping your file with `--skip` and no such
  argument leaves the product's settings unloaded.

- A fresh `stacks/dev` stack comes up with one `angee dev`. Its chain runs an
  `initial-history` job at the place of staging's `makemigrations`, between
  `compose` and `provision`. It runs `angee.base`'s new
  `manage.py initial_history`, which asks the composed host for
  its history labels and their `MIGRATION_MODULES` packages, authors the history
  only when none of them holds a migration, and refuses a host whose database
  already records applied migrations for them. Later model changes are authored
  and reviewed by hand. [Project migration history](docs/composer.md#project-migration-history).
  The command's home is interim: initial authoring belongs to django-compose,
  beside `check_migrations`, `retire_history` and `reset_migration_history`;
  once django-compose has an initial-only authoring mode, the job calls it and
  the command is deleted.
  **Upgrade:** an existing dev stack gets the job with its next
  `angee stack update --template`; it changes nothing on a host that has history.

- A process-mode `stacks/dev` stack on localhost sets `ANGEE_PUBLIC_ORIGIN` to
  `http://localhost:<ui_port>`, valid under its host's `DEBUG`, for links built
  without a request. Docker, staging and local stacks on localhost set none;
  the public-host production settings still follow a public `ingress_domain`.

- `stacks/dev` with `postgres_mode: external` requires `db-password`, set once
  with `angee secret set db-password --stdin` before the first `angee dev`;
  automation pipes it from a secrets tool into the same command.
  [Templates](templates/README.md#connect-framework-dev-stacks-to-shared-postgresql-and-redis-servers).

- `angee.integrate`, `angee.integrate_google`, `angee.messaging_integrate_imap`: **An IMAP mailbox connects
  with an OAuth account and asks its provider for the mail scope.** A provider preset declares how its mailboxes
  are read over IMAP (`OAuthProviderType.imap_access`: the server and the scope its token needs); Google's is
  `imap.gmail.com` with `https://mail.google.com/`. Integrate reads a capability's scopes through
  `Integration.oauth_scopes_for(oauth_client)` (`OAuthConnectIntent.oauth_scopes_for`), which defaults to the
  static `oauth_scopes`; the IMAP backend answers its client's provider's IMAP scope, `()` for a password, or `None`
  for a provider that declares none. `Integration.served_by` is the one predicate on that `None`: the readiness
  projection offers no Connect and the connect gate admits none for such a client. **Connect with a Google
  account** on **Channels** lists the person's Google accounts that granted mail access, each by its email, and
  connects another through Google's account chooser asking for the scope; each account becomes its own channel,
  with the `google` vendor, whose client it connects through. A channel read with an account reads its provider's
  server at every sign-in (`ImapChannelBackend.server`); nothing is copied into its config, and a typed host stays
  there unread. One account reads one mailbox: an account another IMAP channel reads is refused "Already connected"
  under the credential's lock, by the rule a Google calendar source now shares
  (`IntegrationImpl.one_integration_per_account`, one read of the rows naming the credentials or accounts asked
  about, and one lock, which both backends declare; their copies are gone). **Sign in with a Google
  account** on an IMAP channel and **Update credential** switch it between a password and an account, both on the
  channel (`ImapChannel`, formerly `ImapChannelSampling`: `sign_in_with_account`, `sign_in_with_password`), on the
  row read under its lock, both only by its owner holding `write` (`Integration.can_choose_credential`, projected as
  `can_choose_credential`, which both record verbs wait for, and judged again on the locked row by
  `Integration.lock_for_credential_choice`, as OAuth Connect's reuse and completion now are through
  `attach_connection(chooser=)`, so an ownership transfer committed meanwhile stands and a person attaches only
  their own credential); the replaced username and password are retired. A
  new-mail starting point is rebound to the new sign-in when it reads the same mailbox (the same host and login
  name, `ImapChannelBackend.mailbox`); a switch to another mailbox stops the next sync until a new starting point is
  set. The switch's dialog lists the channel's own accounts (`imap_account_providers(id:)`), each one it cannot take
  with why: a channel stays bound to the account it was first connected as (`Integration.account_binding_blocker`,
  also after it signs in with a password, so that account stays its own; the bound identity is read narrowly,
  `Integration.bound_identity` over `ExternalAccount.identity_from`, never with its client's secret). A credential
  admission rule now lives on the capability's implementation alone (`OAuthConnectIntent.credential_blocker`, its
  own refusals, and `credential_blockers`, the batch answer), which `Integration` asks, the row's account binding first
  (`Integration.credential_blockers`, which the single `credential_blocker` derives from); the delegating copies on
  `CalendarSource`, `Directory` and `Channel` and their backend defaults are gone, and `Mount`'s rule moved to
  `MountBackend` (`Mount.reads_with` is gone). The account picker reads the person's accounts once, without their
  tokens or a client secret, and judges them in one pass (`Integration.readable_credentials`): a constant number of
  statements, and no audit row per account, for a mailbox and a calendar source alike. **Connect IMAP** with a
  typed host tests the
  unsaved channel and login outside any transaction, resolving the host within the backend's timeout, before
  anything is saved: a host that does not resolve or a refused login fails the connect with the backend's message.
  A name lookup that fails for now or outlasts the timeout is reported in IMAP's words. `validation_error` honours
  `raise … from None`, as `exception_text` does (one chain walk), so a public refusal raised that way keeps its
  words in GraphQL. `connect_integration_target` refuses a client handed to it that cannot serve the capability
  (`oauth_client_not_connectable`). Messaging's channel connects, typed and pairing, are `transient`; a further
  connect verb on the Channels toolbar is a child of its own (`connectActions`, on poll and live bridges alike; a
  colliding id fails). **Changed contract:** the
  `Integration.connection_oauth_scopes` property is replaced by `Integration.oauth_scopes_for(oauth_client)`;
  `Integration.connectable_credentials` returns a list ordered by id, not a queryset; `is_oauth_connectable` and
  `can_connect` take `ready`, the registrations by slug
  (`angee.integrate.oauth.registrations.operation_registrations`), for `ready_slugs`; `connect_imap_channel`
  refuses to run inside a transaction; `ChannelManager.create_disconnected` takes `vendor`; an implementation's
  `credential_blocker` is its own refusal, and a model-level override of `Integration.credential_blocker` is no
  longer consulted; `@angee/integrate`'s `ConnectWithAccountAction` and `useConnectWithAccountField` drop
  `returnRoute` (another account connects back to the page the connect started on, `useConnectReturnHref`), and
  `useConnectWithAccountQuery` takes `{ models }`.
  **Upgrade:** regenerate the console SDL and `@angee/gql` (`imap_account_providers(id:)`, `connect_imap_account`,
  `update_imap_channel_account`, `can_choose_credential`, `OAuthClientType.client_credential_problem`); a channel
  connected through Google before this offers **Connect** to add the mail scope. An OAuth-read channel that held a
  new-mail starting point under a typed port or a security mode other than `ssl` now binds it to its provider's
  server (`imap.gmail.com`, implicit TLS), so its next sync asks for the starting point again. No Microsoft preset
  ships yet, so Outlook mailboxes still sign in with a password.

- `angee.integrate`: **An OAuth client's id and secret hold printable ASCII only.** RFC 6749 defines both as
  `VSCHAR` (`%x20-7E`); `client_credential_problem` is the one rule. Their columns (`OAuthClientIdField`,
  `OAuthClientSecretField`) store a value written to them without the whitespace around it and refuse a list
  bullet, a non-breaking or zero-width space, a line break or any other character outside that range, naming the
  character and its position and never the value, on `full_clean` and on a save, an insert or `QuerySet.update`
  that sets them (the console, `ANGEE_INTEGRATE_OAUTH_CLIENTS` through `manage.py oauth_clients`, resource loads);
  an expression is refused. Other secrets keep any character. A row written before keeps what it held through
  writes that leave it unchanged (disabling or renaming it, endpoint discovery, which now saves only the endpoints
  it fills, a settings sync or resource load without a secret): a malformed client id reads `needs_client`; a
  malformed secret is refused where a flow starts (`OAuthClient.require_configured`) and before any token request
  (`OAuthClientProtocol`), so it never reaches the provider as `invalid_client`, and that refusal
  (`client_not_configured`) marks no user's grant failed. The console form shows `client_credential_problem`,
  which says which value to re-enter. Readiness still reads no secret.
  A write that leaves a value as loaded writes the column as itself: a settings sync without a secret neither
  re-encrypts nor audits it. The held-value mechanism is `ImplClassField`'s, lifted into `angee.base.fields`
  (`HeldValueMixin`, with its loaded-value memo, `ImplDefaultsMixin.loaded_value`, formerly `loaded_impl_key`) and
  composed by both columns; its stored-value read is structural, writing no audit row.
  **Upgrade:** nothing to run. The columns deconstruct to their former fields, so no migration is needed. Re-enter a
  secret the form reports.

- `@angee/ui`: **A password field can be shown.** `PasswordEdit` carries a labelled toggle button ("Show <label>",
  its state in `aria-pressed`) that shows the value as typed, so a person can check what they pasted. Every field
  starts masked, is masked again before a dialog form submits (a record form's Save sends no submit event, so a
  value shown there stays shown), keeps its autocomplete hint, and is never spell-checked,
  autocorrected or capitalised; pressing the toggle keeps focus in the field. The Email, URL, Phone and Password
  fallback labels are `ui` messages.

- Addons lock django-zed-rebac 0.39.4, a patch under the existing pin.

- `angee.iam`, `angee.pm`, `angee.proposals`, `angee.resources`: **Demo accounts are
  identified by the resource ledger, never adopted by username.** The demo user files
  no longer declare `adopt = "username"`; they list every seeded account field under
  `create_only`. A demo load refuses, and rolls back, when an unrelated account
  already holds a demo username or person email, instead of taking that account over
  with the demo's published password and flags; a reload keeps a recorded account's
  credentials, profile and flags. Deleting an account through Django, one instance or
  a queryset, unbinds its demo ledger rows in the same transaction
  (`ResourceManager.detach_demo_target`, which IAM connects to the user model's
  `post_delete`), so an account that later reuses the primary key never receives the
  demo's grants; the next demo load creates the account again.
  `move_seed_ledger(..., allow_same_target=True)` keeps both ledger rows of an xref
  that both addons already ledger to the same nonempty target instead of refusing
  the move; any other clash is still refused before anything moves.
  **Upgrade:** on a database that loaded the demo with username adoption, the ledger
  still names every account it adopted, including one that existed before the demo:
  review those `resources.Resource` rows and delete the ones that name a real
  account. Rename or remove an unrelated account that holds a demo username or email
  before loading the demo tier. A database restore bypasses the deletion receiver, so
  review demo ledger rows after restoring with reused account IDs.

- `@angee/app`, `angee.iam`: **No console route waits on the view-as picker's
  people.** The identity read every route gate waits on, `AngeeViewAsIdentity`,
  now asks only for the session or previewed user and the real user;
  `viewable_people`, whose admission statement cost about 23 ms of PostgreSQL
  planning on each load, is `AngeeViewablePeople`, a read of its own that the
  app sends once someone is signed in and that fills `RuntimeViewAs.viewablePeople`
  when it answers, so `ViewAsPicker` shows once its people arrive. With a console
  schema the app sends that console read alone: the public `AngeeCurrentUser`
  read it sent first only to learn whether a session existed is gone, because
  `viewable_people` now answers an empty list without a session, as `real_user`
  answers null. `AuthIdentity.viewablePeople` is removed. The console document
  budgets pin `AngeeViewAsIdentity` with one `requires` ref and with six: each
  ref is its own create-path check, which a batched check in django-zed-rebac
  would fold. **Upgrade:** nothing for an app built with `createApp`; code that
  read `viewablePeople` from the identity reads it from `useRuntimeViewAs()`.

- `angee.graphql`: **Each serving worker warms the console's REBAC read scopes at
  startup, so the first signed-in read of a resource no longer pays REBAC's first
  compile.** REBAC compiles a whole permission once per policy and actor shape to
  learn whether its constant arms hold outright; every signed-in user has one
  shape, so the first signed-in People read in each worker cost about half a
  second. GraphQL now contributes a `lifespans` entry to `angee.server.asgi`: a
  daemon thread compiles the read scope of every resource the console schema
  exposes through the backend's public `queryset_filter`, for a placeholder user
  subject (`angee.graphql.access.warm_read_scopes`), never running them, writing
  nothing and reading only the policy and the grants that name the placeholder,
  while the worker reports ready and serves. A failure is logged and leaves each
  read to compile its own scope; the thread closes its database connections when
  it ends. A policy published to a running stack (`rebac sync`) starts without
  the warm answers, and the statements compiled for each grant profile stay
  first-use. `ANGEE_GRAPHQL_WARM_READ_SCOPES` (on) switches it off; commands and
  Celery never enter the lifespan, and the test hosts set it off. It relies on
  django-zed-rebac 0.39.2, which keeps the constant arms for every grant profile
  of a shape, so the root, base and graphql manifests require it. **Upgrade:**
  relock (`uv lock --upgrade-package django-zed-rebac`) and run the chain.

- Addons lock django-zed-rebac 0.39.2, a patch under the existing pin: the first
  read of a broad actor in a process no longer recompiles every constant arm.
  **Upgrade:** relock (`uv lock --refresh --upgrade-package django-zed-rebac`)
  and run the chain.

- Addons lock django-zed-rebac 0.39.1, a patch under the existing pin.
  **Upgrade:** relock (`uv lock --refresh --upgrade-package django-zed-rebac`)
  and run the chain. `manage.py check` now warns `rebac.W017` for a `REBAC_*`
  setting the library does not read, including the five 0.39.1 removed
  (`REBAC_RELATIONSHIP_MODEL`, `REBAC_DEFAULT_CONSISTENCY`, `REBAC_CACHE_ALIAS`,
  `REBAC_LOOKUP_CACHE_TTL` and `REBAC_GC_INTERVAL_SECONDS`), which never had an
  effect.

- `angee.base`, `angee.server`: **A web process can keep its repeated PostgreSQL
  statements prepared, as a switch that is off by default.**
  `ANGEE_DB_PREPARED_STATEMENTS`, an environment variable or a project setting,
  sets Django's `server_side_binding` and `prepare_threshold` (1) on the
  database a `DATABASE_URL` builds
  (`angee.base.conf.enable_prepared_statements`), so psycopg prepares a statement
  from its second execution on a connection. It applies where `ANGEE_DB_POOL`
  applies: a URL of one of the four PostgreSQL engines django-environ selects,
  never a project-defined `DATABASES`. While the switch is on, a `DATABASE_URL`
  that names `server_side_binding` or `prepare_threshold` itself is refused
  when settings load (`ImproperlyConfigured`), also where a project-defined
  `DATABASES` takes precedence; while it is off, such a URL builds what it built
  before. `ANGEE_DB_PREPARED_STATEMENTS_MAX` (100, psycopg's own default) is a
  connection's `prepared_max` in psycopg: the cap past which psycopg drops the
  least recently used prepared statement, one each time the connection runs a
  statement new to it, so a connection can hold up to twice the cap.
  `angee.server` applies it to each connection the ASGI process opens that
  prepares statements, and the process refuses to start on a value that is not
  a whole number of at least 1, whether the switch is on or not. Processes that
  do not serve HTTP (Celery workers, `migrate`, other commands) keep psycopg's
  default. Keep the switch off behind a PgBouncer that cannot route named
  prepared statements or `DEALLOCATE ALL`.
  [Prepared statements](docs/stack.md#prepared-statements) names the PgBouncer
  and libpq versions, lists what server-side binding refuses that Django's
  default binding accepts, and says when the switch pays, what it costs in
  PostgreSQL memory for each connection, how schema changes are applied while
  it is on, and that server-side binding is verified on the `postgresql` engine
  only. **Upgrade:** nothing; with the switch unset, the database options are
  what they were.

- Web packages require `react-hook-form` 7.92.0 and `@base-ui/react` 1.9.0. The declared
  floors (`^7.80.0` or `^7.81.0`, and `^1.6.0`) admitted releases the framework's code does
  not work with, so a host whose install resolved one met the older behaviour.
  `react-hook-form` 7.92.0 replaces a field array's errors with its resolver's answer after a
  row operation ([#14008](https://github.com/react-hook-form/react-hook-form/pull/14008)); on
  7.91.0 a server's reasons under a record form's lines stayed marked on the cells after a
  line was added, duplicated, removed or moved. `@base-ui/react` 1.9.0 accepts a readonly
  array as a multiple combobox's value ([#5710](https://github.com/mui/base-ui/pull/5710)),
  which the resource search box passes; on 1.8.0 and earlier `@angee/ui` does not typecheck
  (TS4104 in `SearchBox.tsx`). `@angee/app`, `@angee/ui`, `@angee/storybook` and the
  `decisions` and `messaging_integrate_imap` web fragments declare `^7.92.0`; `@angee/ui`
  declares `^1.9.0`. **Upgrade:** a stack's `deps` job installs with `--frozen-lockfile`,
  which refuses a lock that still records the old ranges, so relock once at the stack root
  (`pnpm install --lockfile-only --no-frozen-lockfile`) and run the chain; its install then
  picks up both floors.

- `angee.scheduling`: **Changed behaviour. An occurrence read near year 9999 answers where its whole answer
  lies within Python's dates.** A recurrence ends with Python's dates (years 1 to 9999) in the rule's zone.
  Stepping a weekly rule's last week of 9999, dateutil builds that week's days in year 10000 and Python
  refuses them, which refused the read (`out_of_range`). For a single rule without `BYSETPOS`, a read bounded
  by an instant now answers from the occurrences before that point: `Recurrence.occurrences`,
  `occurrences_after` and `validate(through=…)`, and `get_occurrence_after` and `get_last_occurrence` of a
  series `UNTIL` ends. `get_occurrence_after` and `get_last_occurrence` answer too for a single rule whose
  whole `COUNT` lies within the dates (dateutil counts only what it yields). A weekly January rule whose weeks
  start on Tuesday, read across January 9999, gives its four occurrences. Still refused: a rule with
  `BYSETPOS` and a rule set read to the end of the dates (dateutil builds a `BYSETPOS` period whole and reads
  a rule set ahead, so the refusal can hide occurrences of 9999), the next occurrence of a series that runs
  on past the dates, the last of a `COUNT` rule that does, and any read needing a date before year 1.
  **Newly refused:** a `COUNT` rule dateutil stops at the end of 9999 with part of its count to come.
  `FREQ=YEARLY;COUNT=20` from 9990 answered 9999 as its last occurrence and `None` as its next after
  June 9999; both reads are refused. Its callers receive this as any `out_of_range` refusal, uncaught:
  `DueRule.resolve_next` passes it to `Task.resolve_due` and `Task.create_repetition`, so the save that
  completes such a task is refused; a workflow trigger's `next_occurrence` refuses its enablement, and the
  schedule tick logs it for that trigger and leaves its cursor, as it did for a weekly rule's refusal. Known
  gap: the next occurrence past the dates of an open-ended rule dateutil stops at them without failing still
  reads `None`. **Upgrade:** nothing to run.

- Addons require django-zed-rebac 0.39.0, which includes security fixes; versions
  before it are excluded. The library's changelog lists its changes under 0.39.0.
  The framework's own `REBAC_*` settings, relationship writes and permission
  backings meet its new refusals, and its statement ceilings and planner budgets
  measure as they did on 0.38.0.
  **Upgrade:** relock (`uv lock`) and run the chain; its provision syncs the
  policy. A host may meet three changes. A `REBAC_*` setting whose value is not
  one the library accepts is named by `manage.py check` (`rebac.E028`, or the
  setting's own check), and one with no safe reading raises
  `ImproperlyConfigured` when it is read; `REBAC_TRACKED_MODELS` raises at
  `django.setup()`. A value read from the environment is a string: convert it in
  the settings module (`"False"` is not `False`). A relationship write whose
  subject id is empty is refused, so write the subject's saved id;
  `manage.py rebac unset-ids` lists stored rows and subjects whose id is empty.
  A policy filter that names a database-generated column (`GeneratedField`) is
  refused when the checks run (`rebac.E009`). A renamed or removed permission
  backing no longer blocks `makemigrations` or `migrate` before `rebac sync`, so
  the manual `--skip-checks` procedure for a blocking `rebac.E009` ends: across a
  rename run `migrate`, then `rebac sync` (with `--prune-stale` to retire what no
  app declares any more), then `check`. Between the first two the checks judge
  what the apps declare and report `rebac.W016` for the relations the store still
  holds, so `check --fail-level WARNING` fails until the sync has run. This covers
  a backed relation whose managed record names that row and still holds what the
  sync wrote; a relation an administrator edited stays `rebac.E009`, the error
  for a backing that does not fit the models.

- `angee.parties`: **A key repair that cannot save says so.** `repair_keys`, the walk `renormalize_handles` and
  `renormalize_domains` share, counts a row as failed only for an error of its own data, an `IntegrityError` or a
  `DataError` (`REPAIR_ROW_ERRORS`, the two errors after which Django keeps the connection usable); any other error
  stops the run, the batch or fold in progress is rolled back and the next run resumes it. The `renormalize_handles` and
  `renormalize_organization_domains` commands raise `KeyRepairIncomplete` (a `CommandError`, in
  `angee.parties.management`) after their report when a row could not be saved, so a run by hand ends non-zero where
  it printed the count and ended 0. The provision hook catches that error alone for each key repair, writes it to the
  provision's error output and goes on to its other repairs, so a provision still completes and logs the count. A
  fold the merge refuses is never a failure. **Upgrade:** with provenance in strict mode (`REBAC_STRICT_MODE`), a key
  repair run with no changeset boundary open (a `manage.py` that does not call `angee.server.management.execute`, or
  a plain `call_command`) now stops at the first row with provenance's `ChangesetRequired`, and the host fixes its
  entrypoint (re-render `manage.py` from the project template); before, it counted every row as failed and reported
  success. Without strict mode such a run saves the rows, as before. A deadlock, a lock timeout or a lost connection
  inside a row's write or a deferred fold now stops the repair, where it was counted as a failed row and the run went
  on; one in a batch's own lock query stopped the run before too. A stopped run prints no report, only the error, so
  the next run's report says what is left. Run by hand, the command ends non-zero and the batch or fold in progress
  (a batch is up to `REPAIR_BATCH`, 500 rows) is resumed by the next run; in a provision, the provision fails and its
  readiness record stays in progress, so `serve --require-provisioned` and the Celery bootstep refuse to start until
  a provision completes.

- `angee.decisions`, `angee.messaging_templates`, `angee.decisions_messaging`: **A
  decision's fact can be a table, and decision mail shows its facts as tables.**
  - **New in decisions.** `DecisionFact.columns` names a fact's column headings,
    one or more; such a fact is a table (`DecisionFact.is_table`) whose value is a
    list of rows, each one string, finite number, boolean or null per heading. A
    table names no `widget` and no widget `row`, and the model refuses any other
    shape, saying why. A plain fact stores no `columns` key, so contexts stored
    before this change read unchanged. `fact_runs(facts)` is the one grouping rule
    facts are drawn by: each run of plain facts together, each table alone; the card
    keeps its web twin. `DecisionFact.as_text()` writes a table as its rows joined by
    `;`, their cells by ` · `, and a table with no rows as "—"; `text_rows()` gives a
    table's cells as text; an absent value reads "—" (`EMPTY_VALUE`, the card's
    placeholder; it read "-"). A table with no rows reads "—" under its headings in
    the card and the mails too.
    `DecisionFact.authority_word` is the word for a value that is not the source's,
    one per `FactAuthority` member, a gettext string with no catalog shipped. A table
    is one fact with one evidence list, so `facts_for` shows it whole or not at all.
    The console card draws a run as one grid and a table under its label through
    `@angee/ui`'s `Table`, in a `ScrollArea` that scrolls sideways and, when it
    overflows, takes keyboard focus with a ring and the table's name; a non-source
    value shows its word as text. A card whose context is invalid says so once, and
    the Related group reads the context the card reads.
  - **New in `@angee/ui`.** `ScrollArea` takes `viewportProps` and rings itself while
    its viewport has keyboard focus; `TableHead` and `TableCell` take `wrap`
    (top-aligned, multi-line, as tall as their text); `JsonScalarSchema` is the JSON
    scalar `JsonValueSchema` composes.
  - **New in message templates.** The shipped `table` block: an optional
    `caption` (the table's name, said once), `columns.*` headings as
    `th scope="col"` (no heading row without them) and `rows.*.*` cells, a data
    table as wide as the mail in the brand's colours and fonts, its columns as wide as
    their text asks, "—" under headings with no rows, and a plain-text form of the
    caption, then the headings and each row on a line, cells joined by ` | `. **New
    filter:** `wbr`, a markup filter beside `linebreaksbr`, escapes a value and writes
    `<wbr>` into each run of more than `WBR_RUN_LENGTH` (16) non-space characters,
    never before a combining mark or beside a zero-width joiner (`breakable`, which a
    caller cutting a value's text may use too), and leaves a literal as it is; the
    block's headings and cells use it, so a word of up to 16 characters stays whole
    and a longer word, link or code wraps instead of widening the mail.
    `DJANGO_FILTERS` names the Django filters a template may use. **Changed:** the
    walk's `LOOP_DEPTH_LIMIT` is four loops, counted through includes, where it was
    two; the deepest admitted row adds 259 frames (under 300). **Fixed:**
    `RenderBudget` charged a loop's output again in every loop around it, so nested
    output spent its budget several times over; each character is now charged once.
    `html_size` is the walker's one measure of a mail's size against Gmail's clip.
  - **Changed in decision mail.** Asked and reminder mails show a question's facts
    as tables, in `fact_runs` order: each run of plain facts is one two-column table,
    each table fact its own, captioned by its label, its first `TABLE_ROW_LIMIT` (20)
    rows within the question's `QUESTION_CELL_LIMIT` (200 headings, rows and cells),
    with "And N more rows in the app." for the rest and "And N more facts in the
    app." for a table whose headings and first row no longer fit. Every text is cut
    (`cut`) to what it prints in the HTML, escapes and combining marks counted, never
    parting a letter from its marks: plain values keep `FACT_TEXT_LIMIT`, and headings
    and cells share what the plain facts leave of the facts' half, the longest cut
    first. The digest keeps one line per fact, a table
    fact as its text form. A value that is not the source's is marked "(correction)"
    or "(unverified)" (it said "(corrected)"), now from `DecisionFact.authority_word`:
    English until a deployment ships a catalog, and an override of the question part
    can no longer reword it. A mail whose texts quoted-printable writes as themselves
    (printable ASCII but `=`) stays under Gmail's clip at every limit; long text heavy
    in `=` or outside ASCII (CJK above all) can pass it. The question part takes
    `question.facts.*` (`label`, `value`) and `question.tables.*`;
    `question.facts.*.authority` is gone.
  - **Deployments:** the install tier's reload adds the `table` block and changes the
    four decision mail rows, whose `must_print` now names the facts too
    (`question.tables.*.rows.*.*`, `questions.*.facts.*.value`). An override of a
    decision mail template that does not print them is refused at save, preview and
    send; an override of the question part is refused at the next send, each run
    failing once saying to edit the template row. An override written before this
    change meets one of these refusals, never a mail without its facts, until it is
    reset or rewritten from the new default.

- `angee.base`, `angee.parties`, `angee.iam`, `angee.messaging`, `angee.intake`: **One rule for how an email
  address is trimmed and how its local part compares.**
  - **New in base.** `angee.base.email_addresses` owns `ADDRESS_WHITESPACE` (an address is trimmed of the ASCII
    characters `str.isspace` holds, and no other) and `normalize_local_part` (the local part lower-cased, but for a
    non-ASCII character whose lower case would be ASCII or of another length, the Kelvin sign and `İ` today, which is
    kept as typed). Each run between kept characters is lower-cased as one string, so `ΟΔΟΣ@` keys as `οδος@`, with
    the final sigma `str.lower` gives, and `οδοσ@` stays an address of its own. A handle's spelling key and iam's
    account email key read both. `require_unpadded_address(value, key=...)` refuses (code `invalid`, "An email
    address has no space at either end.") an address any whitespace still pads once ASCII whitespace is trimmed: an
    account's email and a person's typed contact raise it, each under its own field.
  - **Parties: the handle rule is version 3.** `Handle.NORMALIZATION_VERSION` is 3, for the final sigma. The
    provision repair `renormalize_handles` writes every handle's keys again with the new version (one history
    version a row, no `updated_at`); only an email or iMessage address whose local part holds a capital sigma that
    `str.lower` makes final keys otherwise (measured on synthetic handles: 71 of 844 rows, each of them such an
    address, and a second run writes nothing), and one whose new key a live handle already holds is folded into the
    older of the two, as the repair folds any two live handles of one address. A redirect an earlier rule folded
    keeps its merge, and the repair counts nothing for it: version 2 folded `ΟΔΟΣ@` and `οδοσ@` into one handle,
    whichever way round, so both spellings are still attributed to it though version 3 reads them as two addresses.
    The effect is attribution only: no address whose local part is outside ASCII is delivered. A person's typed
    contact (`PartyManager.propose_manual_contact`) trims an email value of ASCII whitespace only and refuses on
    `value` one a non-ASCII space still pads, where it trimmed it onto the plain address's handle; a phone value keeps
    its trim. **Upgrade:** nothing to run. The next provision, while it holds the services, writes every handle stored
    at version 2 once, even one whose keys do not move: about 14 statements a handle that folds nothing, more for one
    it folds (measured once, on SQLite and on PostgreSQL alike: 400 email handles `person-N@example.test` made by one
    user and stamped at version 2, with nothing else to repair, took parties' provision step 5,615 statements against
    10 with nothing behind; the figure moves with the data). It happens once; the provision after it writes nothing.
    After that provision, which writes the keys this reads, list the redirects version 2 folded by a capital sigma,
    in either direction, with any merge a contact administrator made between such an address and another one (`Q`
    from `django.db.models`):
    `[h.pk for h in Handle._base_manager.filter(Q(value__contains="Σ") | Q(merged_into__value__contains="Σ"),
    platform="email", merged_into__isnull=False) if h.spelling_key != h.canonical().spelling_key]`.
  - **iam: changed behaviour.** `UserManager.normalize_email` trims ASCII whitespace only and cases the local part by
    `normalize_local_part`; the domain is still lower-cased, never read through IDNA as a handle's is. An address
    with the Kelvin sign is its own account, never `kate@`'s: with `link_on_email_match` on, a verified OIDC address
    spelling an existing account's address that way, or padding it with a non-ASCII space, is no longer linked to that
    account. `İ` stays `İ` (Django's validator admits it, where it refused the old `i` and combining dot), and
    `ΟΔΟΣ@` is `οδος@`'s account. A non-ASCII space at either end of an email stays in its key: `User.clean` names it
    as an `email` error, `User.save` refuses it whenever the email is written (a save whose `update_fields` leaves
    `email` out never refuses), and `person_for_email` and `sign_in_addresses` answer nobody for such a value. The
    person factories (`create_person`, `create_person_as_system`) refuse it first, as their one `email` error, so
    intake returns that alone in band; OIDC create-on-login turns it into its identity error
    (`identity_resolution_failed`, 403), and passes any other refusal of the new account on unchanged; and
    `bootstrap_admin` turns it into a `CommandError`. A full `save()` of a row a bulk writer (`bulk_create`, queryset
    `update()`) left so padded now raises, where it trimmed the row silently: it fails closed, and Django's own
    `SetPasswordForm.save()` is where it shows (a 500 in a Django view). Only a row a bulk writer left padded can
    hit it. `create_user_from_seed` looks for a free username in the NFKC form `normalize_username` stores, so an
    identity whose stored name another account holds (the Kelvin sign stores as `K`) gets the next numeric suffix,
    where its sign-in failed. **Upgrade:** no stored email changes: every address the old key stored is its own key
    under the new one, so neither the person-email constraint, a sign-in link's account digest nor a lockout key
    moves. The rows a full `save()` refuses, exactly:
    `[user.pk for user in User._base_manager.only("email") if (key := User.objects.normalize_email(user.email)) !=
    key.strip()]`. Check the admin email provision bootstraps (`ANGEE_BOOTSTRAP_ADMIN_EMAIL`, else
    `DJANGO_SUPERUSER_EMAIL`) for such a space too: `bootstrap_admin` now stops on it. The change stops new wrong
    links and removes none: an OIDC identity is found by its subject before its address, so one the released rule
    (`.strip().lower()`) linked to an account by a Kelvin-sign or padded address still signs in to it. After upgrading,
    a host counts the identities whose claimed address the released key made their owner's and the new key does not,
    reading the address as the resolver does, through the client's `email_claim`:
    `len([a.pk for a in ExternalAccount._base_manager.select_related("owner", "oauth_client").exclude(owner=None)
    if (email := a.oauth_client.email_from_claims(a.identity_claims or {})).strip().lower() == a.owner.email !=
    User.objects.normalize_email(email)])`. Beside the wrong links it counts every account the released rule created
    for its own identity from a Kelvin-sign, dotted-`İ` or padded address: the account stores the address as the
    released key made it (`kate@` for a Kelvin sign), so the rows cannot tell it from a wrong link. It never counts an
    identity whose address differs from its owner's only in ASCII case or whitespace, claims none, or was connected
    under another address. It cannot find a wrong link whose owner has changed address since, nor an account another
    writer created from such an address.
  - **messaging: changed behaviour.** A typed recipient (`MessageManager.clean_recipient`), a Reply-To entry
    (`Message.reply_addresses`), a recorded address (`Recipient`) and the stored value the delivery writes are
    trimmed with `ADDRESS_WHITESPACE`. A recipient a non-ASCII space pads is refused as typed (`invalid`) where it was
    trimmed onto the plain address, and so is a channel's `from_email` or `DEFAULT_FROM_EMAIL` so padded (under
    `channel`; the deployment then has no system mail) and a batch Django's mail API hands the system mailer with
    such a recipient. A stored handle value so padded, a handle of its own, fails delivery with the carry reason
    instead of going to another handle's mailbox. A lone Reply-To so padded, read from the transport's envelope, names
    no address, so the answer is refused (`reply_to_invalid`), or, when the domain rule reads the space as a letter,
    goes to that address of its own and fails delivery; a Reply-To that is only a non-ASCII space is carried and
    names no address, so it is refused too. Folding white space and comments are still removed by the mail parser.
    New: `Message.reply_addressees` (`ReplyAddressees`), whom an answer is addressed to, the one statement of
    "its Reply-To's addresses, else its sender only when it carries no Reply-To" that `reply_envelope` and intake
    compose; it reads the header once. The IMAP parser's
    hashed form is unchanged. **Upgrade:** check `DEFAULT_FROM_EMAIL` and each email channel's `from_email` for a
    non-ASCII space at either end; and, before upgrading, find the recipients of held or queued messages whose handle's
    value or recorded address still has one once `ADDRESS_WHITESPACE` is trimmed (its ten characters are spelled out,
    so the query runs on the version before this one):
    `[row.pk for row in Recipient._base_manager.filter(message__status__in=("draft", "queued")).select_related("handle")
    if any((v := value.strip("\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f ")) != v.strip() for value in (row.handle.value,
    row.address))]`. Their delivery fails with the carry reason, unless the padded value is only a recorded address
    that no longer names its handle (the merge it was written under has been reverted): a person's message is then
    mailed at the handle's own value, and system mail is refused. A contact administrator can re-address such a handle
    with `HandleManager.reidentify` before upgrading.
  - **intake: changed behaviour.** `Need.requester_address` gives no address for an emailed request whose Reply-To
    names none (`Message.reply_addressees`), and such a request has no requester to ask, where both fell back to its
    sender, which may be a relay: the relay's From is neither asked nor given an account. A sender's address is the
    value its handle stores, no longer trimmed of Unicode whitespace, so a request from a handle a non-ASCII space pads
    is never given the plain address's account; nor is one whose Reply-To such a space pads. Its requester address is
    then the padded value, which the account owner refuses with its one `email` error, or none where the space leaves
    no address (at the start, or a trailing U+00A0 or U+0085).

- `@angee/app`: A host that installs no theme package passes its web typecheck.
  `angee-web-codegen` emitted that host's installed theme list in
  `runtime/web/app.ts` as an untyped `[]`, which TypeScript reads as `never[]`,
  so the list's sort failed the host's typecheck. The list is now
  `Array.of<ThemeDefinition<unknown>>(...)`, its type imported from
  `@angee/ui/theme-runtime`, which a runtime module resolves as the generated
  GraphQL modules resolve `@angee/ui`. With theme packages installed only that
  line's spelling changes, and the export's type becomes
  `ThemeDefinition<unknown>[]`. A host with no addon package no longer emits the
  check of theme contributions, which had nothing to compare.

- `angee.messaging_templates`: **A shipped template declares what every mail of its key must print.**
  `MessageTemplate.must_print`, a list of declared paths, is stated by a shipped
  template's resource row and held for every row of the key, an override or a deployment's
  own row in any language: `MessageTemplate.key_must_print`, the union of the key's
  baselines', which `MessageTemplateQuerySet` reads in the statement that reads the row
  (`with_key_must_print()`; `effective_rows` does), and the console shows read-only under
  Variables. **Removed:** the `must_print` argument of `send_as_system` and
  `MessageTemplate.render` (and its bare-string `TypeError`): a sender's constant moves
  into its template's resource row (`must_print: [link]`), as `iam_messaging`'s sign-in
  mail and `decisions_messaging`'s three mails now do; their `must_print=` arguments and
  `QUESTION_LINK` and `DIGEST_LINKS` are gone. **New behaviour:** the send, the test send
  and the saved preview refuse a mail that does not print a path its key must print
  (`value_not_printed`) as a render refusal, and the preview of unsaved edits shows it as
  Save would refuse it (`SAVE_REFUSED`); a save refuses a template whose text does not
  declare or print such a path. A resource load checks every stored baseline of each key
  it loads, in every language, so a shipped row that cannot print what its key must print
  fails the load whichever load came last, the refusal naming its template and language;
  each other row of the key that cannot print it, or does not render, is logged. "Keep
  override" refuses such an override: its gate (`can_keep_override`, whose walks a list
  reads in one batch, the same statements at one row as at many) and the verb, which
  decides it on the stored row under its lock for every caller, system work among them. A
  later resource row that omits `must_print` leaves the stored value: a row that stops
  stating its paths states `[]`. The content hash fingerprints the column only when it
  states a path, so only the shipped rows that state one change hash. **A host:** run
  `makemigrations` (the column, and the baseline constraint
  `message_template_baseline_hash` replaced by `message_template_baseline_columns`), then
  run provision, which migrates and then reloads the resources, before serving. Do not
  serve between a bare `migrate` and the reload: until the reload no shipped row states a
  path, so an override that dropped the sign-in link would be sent. The reload marks every
  existing override of the five shipped rows (four keys) that now state paths "Default
  updated", not only those that cannot print them, because those rows' hashes now
  fingerprint `must_print`. Regenerate the SDL and `@angee/gql` (one read-only field,
  `MessageTemplateType.key_must_print`). No permission schema changes: the field projects
  a fact of a row its reader already reads, and only a resource load, as system work,
  writes the column.

- `angee.resources`: **A post-load hook's refusal names its file.** A `ValidationError`
  raised by `ResourceLoadMixin.after_resource_load` arrives as `ResourceLoadError`
  led by the resource file (`<addon>:<path>: …`), as a refused row's does.

- `angee.decisions`: **Disclosure fix: GraphQL's `context` is the question's
  context as the reader is shown it.** It returned the stored context whole to every
  reader of the question, so a reader whose read on a referenced record, or on a
  fact's evidence, was never granted or was revoked still read the record's stored
  label and the fact drawn from it. `DecisionType.context` now resolves
  `decision.context_for(reader)`: the references whose records the reader may read
  (`readable_evidence`), the facts whose evidence they may read, and the reason, in
  the stored shape, so the console card parses it unchanged. An entry naming a model
  the deployment no longer has is left out for every reader, in the answer's
  `answered_for` and `answer_evidence` too; a fact with an empty value stays, since a
  widget reads its `row`. A list reads every row's context in one batch
  (`Decision.contexts_prefetch`), and a list a caller reads itself, the record
  timeline's and the mails', takes its concern labels and contexts together
  (`Decision.reader_prefetches`), so `context` costs the same statements
  for one row or many. Console users see the change where a proposal
  names a record they may not read: its relation value shows without that record's
  stored label.

- `angee.graphql`: **`authorized_permission_target`'s `narrow` keyword is `shape`.** It
  shapes the lookup's queryset: keep rows another verb owns out (a row shaped away reads
  as not found), or read what the verb needs of the row in the same statement (an
  annotation). A caller passing `narrow=` passes `shape=`; the trash verb's caller moved.

- `angee.decisions`, `angee.decisions_messaging`: **Open decisions are mailed to
  the people they can be put to.**
  - **New in decisions.** `decision_asked` (`angee.decisions.signals`) fires once
    per admitted question, inside `Decision.objects.ask`'s transaction and outside
    decisions' own system context: a refused ask sends nothing, and a receiver error
    rolls the admission back. A supersede asks its replacement inside its own
    `decisions.supersede` system context, so there receivers run elevated.
    `Decision.get_absolute_url()` returns the question's console path,
    `/decisions/<public id>`, the decisions fragment's record route; a test reads
    the fragment's declaration so the two cannot drift.
    `Decision.objects.deciders()` maps each question to the active people who may
    both answer and read it, and `Decision.objects.put_to(person)` is the same rule
    from the person's side: the open questions put to them. Neither has the
    "assigned to me or unassigned" clause, so administrators are among the deciders
    of questions assigned to others. `decision.concern_labels(reader)` returns the
    labels of the concerned records `reader` reads, which the console's
    `concerns_label` now joins, and `decision.requester_name(reader)` the
    requester's name as `reader` reads that user. `decision.facts_for(reader)`
    returns the context's facts `reader` is shown, in stored order, for the caller
    to slice: one with an empty value is left out, as the card leaves it out, and so
    is one whose evidence names a record `reader` may not read or a model the
    deployment no longer has. `DecisionFact.as_text()` is a fact's one text form,
    the card's without a widget (object keys by `title_case`, the card's
    `titleCase`; a widget fact's bare value).
    `Decision.objects.administrators()` and `for_administrator(person)` read the
    platform administrators among a question's deciders from both sides, so an
    administrator whose `act` an owner's `owner_managed` takes away is not put it.
  - **New.** The bridge addon `angee.decisions_messaging` mails a question, after
    commit, to its kind's audience when it is asked and when its reminder is due.
    `ANGEE_DECISIONS_MESSAGING_AUDIENCES` maps decision kinds (`"*"` for every other
    kind) to `deciders`, the default (the administrator arm and owners'
    `owner_eligible` arms included; a holder of `act` who may not read the question,
    service users and inactive accounts left out), or `administrators`, the platform
    administrators among its deciders, whoever it is assigned to. A key is a
    `Decision.kind` exactly as asked, not its label; an invalid mapping fails
    start-up (`decisions_messaging.E001`), naming the entry. A deployment that sends
    its setup questions to its administrators sets `{"*": "administrators",
    "Approve posting": "deciders"}`, naming its sentence kinds as they are asked.
    Once a day at 07:00 UTC it mails each active person one digest of the open
    questions whose audience includes them, older ones
    included, each person's list read in their own scope: the ones no asked or
    reminder mail reached them about in the past day first, due first, at most ten
    with a count of the rest, and none for a person every waiting question was
    mailed to in the past day. Each mail is a shipped message template
    (`decisions_messaging.decision_asked`, `decision_reminder` and `decision_digest`,
    sharing the part `decisions_messaging.question`) sent with
    `MessageTemplate.objects.send_as_system` as named system work, with no causing
    actor, from values read in the recipient's own scope, so a mail never shows a
    record label, a fact or a name that person cannot read; it lists the question's
    facts that person is shown, at most fifteen, each in its text form cut to a
    length derived from the renderer's limits for the questions the mail lists
    (`FACT_TEXT_LIMIT` for one question, `DIGEST_FACT_TEXT_LIMIT` in the digest),
    with an authority mark, its reason cut the same way (`REASON_TEXT_LIMIT`,
    `DIGEST_REASON_TEXT_LIMIT`), its first choices with a count of the rest
    (`QUESTION_CHOICE_LIMIT`, `DIGEST_CHOICE_LIMIT`), and links the question's page
    in the app, where the person decides; no link decides anything.
    `DecisionNotice` records each person mailed per question and occasion, and
    `DigestNotice` per person and UTC day, each in the durable transaction of that
    one send, so a retried task mails nobody twice; the mail verbs therefore run
    outside any transaction. A notice's mail stands unless messaging recorded it as
    failed: then the occasion's next run mails the person again on their one notice
    (a digest that same day), and the digest's overlap counts the failed mail as never
    sent. An uncertain mail may have been delivered, so the addon never sends it
    again and never surfaces it: surfacing an uncertain system mail once is
    messaging's open item, and the addon has no "send again" act. Each send names
    the question's link as what the mail must show (`must_print`). A send's refusal
    is classified by its sources (`refusal_sources`): one of the deployment or a
    template row, or an unknown failure, fails the run once
    (`DecisionMailUnsendable`), never a person's skip, a template's winning over
    values it also refuses; one of the mail's values alone skips that question for
    that reader, logged, and mails the rest, and a run that skipped any question then
    fails once, naming them. A digest whose questions fail only together lists half
    as many until it sends. A row saved mid-run (`not_effective`) is retried, and
    each run checks for a default brand kit before any render. No refusal's own
    message leaves the addon: it reads codes and sources, and raises its own error
    after the refusal's handler. One person's failure is
    logged and counted and the others still go, and the task then fails; Celery's
    soft time limit stops the run at once. A
    permanent defect (no public origin, system mail not configured, a missing
    template row, a render or address refusal) is not retried; a system channel that
    is missing or not connected is, 5, 15 and 45 minutes later. A question a workflow
    step holds gets no reminder mail, since `remind_due` skips it.
  - **Upgrade.** Add `angee.decisions_messaging` to the host's `INSTALLED_APPS`
    (the full addons profile lists it), run `manage.py makemigrations
    decisions_messaging` after compose and commit the migration, which creates
    `DecisionNotice` and `DigestNotice`, then `manage.py provision`, which migrates,
    synchronizes permissions and loads the install tier with the mails. Set
    `ANGEE_PUBLIC_ORIGIN` and system mail (`MAILERS["transport"]`,
    `DEFAULT_FROM_EMAIL`), and keep a default brand kit: decision mail names none.
    Without the origin or system mail a task refuses before
    anyone is mailed, once per run. Only questions
    asked after the upgrade get an asked mail; the digest lists the open questions
    waiting on each person, older ones included.

- `angee.workflows`: **Runs read the records they are about.**
  - **New.** `WorkflowRunQuerySet.concerns(model, *, descendants=True)` is the
    inverse of `about`. It returns the `model` records the selected runs and their
    readable child runs are about: each run's subject, the declared input relations
    admission linked with no step, and the records its steps recorded, whatever the
    operation.
    - **Descendants.** `about(record)` walks up to a run's ancestors, so `concerns`
      walks down to every readable descendant: children, grandchildren and so on,
      owned and continuation alike. `descendants=False` keeps to the selected runs.
      `concerns` reads the child runs that exist when it is evaluated.
  - **Changed.** `about`'s ancestor walk and `concerns`' descendant walk are one
    recursive common table expression (`django-cte`) over the run's parent step,
    inside the read's one statement, REBAC's revision reads aside. No run id is
    loaded or bound, whatever the depth or the number of runs: `about` with
    ancestors no longer fails past the database's parameter limit (SQLite's 32,766),
    and its one query per generation is gone. `UNION` drops a run the walk reaches
    again, so even a cycle that admission never writes ends. The walk reads
    structure through the base manager; `about` and `concerns` scope its result to
    their reader once. That selects the same runs as scoping each step would,
    because a run's read includes its parent's, so an unreadable run has no
    readable ancestor. The queryset's own filters also select from everything the
    walk reaches rather than limiting the walk: for a chain `R0` (running) → `R1`
    (succeeded) → `R2` (running), `exclude(status__in=terminal).about(R2's record)`
    now returns `R0` and `R2`, where the earlier loop stopped at `R1` and returned
    `R2` alone.
    - **Reads.** It reads the records as the runs' reader may read them. A run the
      reader cannot read adds nothing, and a record the reader cannot read is
      absent. The records do not inherit a `system_queryset()` run set's scope:
      build and evaluate the result inside `system_context(...)`, since outside it
      such a run set raises `MissingActorError`.
    - **Shapes.** An MTI child model (a `Person` under its `Party`) reads the links
      its canonical parent keys. A sliced run set keeps its slice. A merged record
      answers as itself; `about(record.canonical())` reads back from its survivor.
    - **Subjects.** The subject column still counts beside the links, for runs
      admitted before run-input evidence (`32d9da84c8`) linked their subject.
  - **Unchanged, now stated.** Admission links each relation the workflow's input
    schema declares (`json_schema_extra={"relation": {"resource": ...}}`) in the
    admission transaction, so `about(record)` covers a run from admission,
    whatever step it waits on. Input links are reads: `working_on`, and so what a
    record's deletion cancels and what a merge guard refuses, still counts only
    the subject and created or changed records.
  - **Upgrade:** nothing. There is no migration (`makemigrations` finds no
    change) and no backfill, since admission has written these links for every
    run since run-input evidence landed.

- `@angee/messaging`, `@angee/nexus`: **The console writes a new email and
  answers one, and shows the delivery of what it wrote.**
  - **New.** `NewMessageAction` (exported from `@angee/messaging`), the inbox's
    results header beside Clear selection: a new email on a channel the viewer
    may send on (the channels filter `sendable`; with one channel it is fixed),
    to To, Cc and Bcc, with a subject, the message and Send later, through
    `compose_message`. It shows only to a viewer with such a channel; each
    refusal shows under the field it names, and the inbox opens what it wrote.
  - **New.** `ThreadTranscript`'s `reply` (`ThreadTranscriptReply`): a host's
    opt-in to Reply on every email of a channel the viewer may send on, a box
    docked under the conversation (Ctrl/Cmd+Enter sends), one draft per
    conversation whichever of its emails it answers; `leaves` names the
    route moves that abandon an unsent reply, which ask first. The inbox's
    conversation (`conversationLeaves`: another conversation, a message's reader
    or another page) and Messaging › Threads (`pathnameChanges`) opt in; Spaces
    and a record's Conversation aside do not.
  - Both send through the draft's idempotency key (`useIdempotencyKeys`): after
    a lost answer, sending again from this page writes it once; another message
    sent under a key an earlier, written one spent is told so ("A message you
    sent earlier from this page was already sent.") and is then sent as itself.
    While a draft may already have been sent, both say so, and Send later says
    the earlier attempt keeps its timing.
  - **Changed behaviour.** Every transcript shows, on each message written here
    and going out (`is_locally_written` and an outgoing `direction`), its status,
    when it is due to go out or be tried again, the attempts made, and for a
    failed or uncertain one Delivery details, its page; an outgoing message
    whose sender the viewer cannot read names its channel. Synced mail and
    internal notes show none of it. `TranscriptMessageFields` selects `status`,
    `is_locally_written`, `scheduled_at` and `delivery_attempts`.
  - **New.** A message's page shows Why delivery failed (`delivery_error`, for
    those holding `send_held`) and Delivery attempts. Draft (neutral), Queued,
    Sent and Uncertain take field-scoped tones (`MESSAGE_STATUS_TONES`) in the
    messaging and Nexus apps, which claim no global status word; a message's page
    keeps the default tones (a form field reads no field-scoped tone yet).
  - **Upgrade.** Regenerate `@angee/gql`; messaging's web package gains the dev
    dependency `@angee/storybook` (one `pnpm-lock.yaml` importer entry).

- `angee.messaging`: **A sender reads the plain refusal of a channel's sender
  address.** A send on an email channel whose sender address is not one valid
  address the transport can carry is refused under `channel` with "Configure a
  valid sender address for this email channel." alone, naming no field and no
  setting. Which address a channel sends from (its `from_email`, else
  `DEFAULT_FROM_EMAIL`) and what an operator fixes are in messaging's README,
  under Mailers.

- `angee.base`: **The deployment's public origin has one accessor.**
  `angee.base.origins.configured_public_origin()` returns
  `settings.ANGEE_PUBLIC_ORIGIN` as `public_origin` gives it under `DEBUG`, or
  raises `PublicOriginUnavailable` (a `DomainError` coded
  `PUBLIC_ORIGIN_UNAVAILABLE`, and an `ImproperlyConfigured`) when it is unset or
  not one. Code that builds or judges a link without a request calls it instead
  of reading the setting; the callers that read it today move onto it in their
  own changes.

- `angee.messaging_templates`: **A send's refusal says whose fault it is, and quotes no value.**
  Every refusal item a send returns from this addon carries `params["source"]`
  (`REFUSAL_SOURCE`), one of `RefusalSource` (`deployment`, `template`, `values`,
  `unknown`), set where it is raised; both are exported from the engine beside
  `SEND_CODES`, with `refusal_sources(error)`, which reads a refusal's sources, keyed
  or not, and gives none for messaging's own refusals. `subject_too_long` and
  `render_budget` are `values`: a subject or budget exceeded on every item of a run is
  a template that is too long. A path the row requires is `values` when this item's
  values hold null for it or above it, and `template` only when the values do not set
  it; an empty string or list is not missing. No refusal holds the exception it replaces
  (`render_failed`, values that are not JSON, a lone surrogate) as its `__cause__` or its
  `__context__`, so a caller that logs one with its traceback prints neither; `refusals_only`
  swallows the failure and its entry raises `guard.refused()` after the block. A
  `ValidationError` that a filter, a tag or a loader raises inside a render, any item of
  which carries no source (or a `source` param that is no `RefusalSource`, which
  `item_sources` reads as none, never raising), is refused whole as `render_failed`
  (`unknown`), so every item of every one a render raises carries a source.
  A value of the wrong shape covers the required paths under it, in that list item alone. No refusal's
  words or `params` quote a value, nor a key of the values the row does not declare
  (`A value is over 10000 characters.`). **Changed words, which
  no caller should match:** `render_failed` names the exception's type only
  (`The message template did not render: it raised RuntimeError.`), no longer its
  text; a date that is not one says what was given by kind and length (`it is
  text of 12 characters`, `it is a number`, `it is true or false`), no longer the
  value; `value_not_linkable` no longer names a link's host (`its host is neither a
  domain name of two labels or more, the last a name, with an optional port, nor this
  deployment's public origin`); values that are not JSON name the error's type. A
  value of the wrong shape is refused with each path the row requires that is not
  under it, never a path under it.

- `angee.messaging_templates`: **A sender reads the send codes and the limits from the engine.**
  `SEND_CODES` holds the eleven codes `send_as_system` can return from this addon, built
  from their constants, and a test fails when a raise site names a code outside it or
  retypes one. `VALUES_JSON_LIMIT`, `VALUE_STRING_LIMIT` and `VALUE_ITEMS_LIMIT` are
  defined in the engine (the walk imports them, so `walker.VALUE_ITEMS_LIMIT` still
  resolves), and `RENDER_ITERATION_LIMIT`, `RENDER_OUTPUT_LIMIT` and
  `RENDER_FILTER_INPUT_LIMIT` are `RenderBudget`'s defaults; no value changes. Tests make
  a render fail through `angee.messaging_templates.testing.faults` (`failing_filter`,
  `failing_render`) instead of patching the filter registry.

- `angee.messaging_templates`: **A failed render's log names the row and the exception's type, never the
  exception's text.** A render that fails unforeseen logs one error record naming the
  row (its kind, key and language) and the exception's type, without its message or
  traceback, which may quote a value the render was given, such as a sign-in link; the
  caller's `render_failed` refusal is as before.

- `angee.messaging_templates`: **A render never sends an empty link in place of a value it was given.**
  Before rendering, each value a row prints through `url` (a Markdown link's
  destination among them) that `url` would empty and that is not blank is
  refused, `value_not_linkable`, naming its path and why; a blank value still
  leaves an optional link empty, and `url` itself still gives no link for what it
  refuses. A host sees one change: a send, a test send or a render whose link
  value the rule refuses (a single-label host, a relative link, another scheme)
  used to go out with `href=""` and is now refused before anything is written;
  a preview of such a sample shows the refusal as its `render_error`.
  `MessageTemplate.objects.clean_link(value, *, path="link") -> str` asks the same
  rule before a run: the link a mail prints, `""` for a blank value, or the
  render's refusal in the same words, for a value as a render prepares it. A
  refusal names the link's host only when it is wholly a host and port, so no
  part of a link past its host (a token behind an encoded separator) reaches an
  answer, the preview or a log; `clean_link` and the send's two frames hide every
  local from an exception's report, the recipient's address among them. The walk
  records the paths each form prints through `url` (`TemplateWalk.link_paths`). The rule admits the
  deployment's own public origin, asked of base (`configured_public_origin`), with
  its port and whatever its host (a single label such as `localhost` under
  `DEBUG`, an address, an IPv6 address written in its brackets); other
  single-label hosts and addresses stay refused, now loudly. `must_print`
  follows: a path with no `*` must be shown by each body of this mail, as the
  render emits its value (itself or its link, escaped in the HTML; the stop-link
  warning's comparison, now one helper), so a value that is blank or not text,
  or left out by a false condition, is refused `value_not_printed` after the
  render and before anything is written; a path through a list stays held to
  the text, and an empty list passes. `must_print` given as one bare string is a
  `TypeError`, no longer read letter by letter.

- `angee.messaging_templates`: **A message template is sent as system work.**
  - **New.** `MessageTemplate.objects.send_as_system(row, *, reason, to, values,
    kit=None, must_print=())` renders one effective template (the caller picks it for its
    recipient with `effective("template", key, person=...)`) with the caller's
    values inside `system_context(reason=reason)`, and records it on messaging's
    system channel through `Message.objects.compose_as_system`, queued: one
    message per call, returned unbound, with no idempotency key. It is named
    system work, which a person's button may cause when the caller's own
    permission decided the send, the causing actor recorded in the caller's
    changeset. Call it only from system work whose own gate decided the send: a
    person's request reaches it only through such a gate, never from a resolver,
    an MCP tool or a view that hands it a person's choice of row, address or values
    unchecked. It checks no permission and decides nothing about the values, the
    links in them or who may be mailed; a test lists the modules that call it. The
    caller looks the row up inside its own `system_context(reason=...)`, under
    the reason it sends with (the README's recipe), and names in `must_print` the
    values the mail is useless without (a sign-in link's path):
    `MessageTemplate.render(values, *, kit=None, must_print=())` refuses
    (`value_not_printed`) before rendering when the HTML or the plain-text body
    does not print one, so an override that drops it is refused, not sent; the
    walk records what each form prints (`TemplateWalk.printed`). A blank `reason` is a `ValueError`; then
    `MessageTemplate.send_refusal()` (a layout, block or part, `not_a_template`;
    a row that is not what renders, `not_effective`), the render's codes, and what
    `compose_as_system` refuses, as its docstring says, an address the transport
    cannot carry among it; no message row is written before a refusal. Entering
    the system context writes its permission audit row at once, even when the
    render then refuses. What a send stores (the thread's title, the preview, the
    parts and their content-addressed fragments, which outlive the message) is
    read by the system channel's readers, whom messaging's README names.
  - **New: the test send.** `MessageTemplate.objects.send_test(row, *, actor,
    kit=None, idempotency_key=None)` sends a row with its `sample` to `actor`'s
    own account address on the system channel, the subject after `[Test] `
    (`TEST_SUBJECT_PREFIX`). The administrator presses and the system writes the
    mail: the pressing is decided by `preview` alone
    (`MessageTemplate.send_test_refusal()`, which then asks `send_refusal()`), an
    account with no address is refused (`no_test_address`), and the mail is named
    system work on `send_as_system`'s one path, the administrator recorded as who
    caused it. With an `idempotency_key` the request (the row and the kit) is
    claimed through provenance's `claim_created`: a retry returns the first
    message, sent once, and another request under the key raises
    `CreationKeyConflict`. The console gets
    `send_message_template_test(template, brand_kit, idempotency_key)`, an
    `ActionResult` naming the message (a signed-out caller gets the session's
    error, a caller who may not preview the row `PERMISSION_DENIED`, a key reused
    for another request `CREATION_KEY_CONFLICT`, the rest in band with its code), and
    `MessageTemplateType.can_send_test`, what it asks first, riding the list's
    statement. A test's thread and message are the system channel's, read as
    messaging's README says. **Upgrade:** regenerate the console schema and its
    codegen.
  - **Shipped rows.** The `signature` part ships in Spanish too
    (`part.signature.es`: "El equipo de {{ brand.name }}"), so every shipped part
    has its English and Spanish rows. **Upgrade:** load the install tier. A
    Spanish recipient of a template including `parts/signature` now reads the
    Spanish line; a deployment that wrote its own Spanish `signature` row finds
    it an override of the new default, with an updated default to keep or reset.
  - **Changed.** A row fact read on a row the list did not annotate
    (`is_effective`, `is_overridden`, `has_updated_default`,
    `overrides_default`) is a structural read through the base manager and writes
    no permission audit row. `render`'s documented codes include
    `values_too_large`, which it already raised.
  - **Dependencies.** `angee-messaging-templates` requires `angee-messaging`;
    messaging still never imports message templates. **Upgrade:** a host that
    lists `angee.messaging_templates` without `angee.messaging` now also enables
    messaging, since the composer turns on a component's required addons; the
    rest of messaging's requirements were already this addon's, and the new
    libraries are `django-anymail` and `requests`. Such a host migrates,
    synchronizes the permission schema and loads the install tier for messaging,
    whose mail settings then apply.

- `angee.messaging`, `angee.workflows_messaging`, `angee.iam_messaging`: **System mail: each email
  Django sends is recorded on a system channel and sent through one transport mailer.**
  - **Upgrade first:** stop the serving processes and workers through the operator
    before editing settings: with messaging installed, start-up refuses a
    deployment that states its own `MAILERS.default` until it is renamed
    `MAILERS.transport` (keeping its `BACKEND` and `OPTIONS`; remove it instead
    when a transport is stated), and the refusal names the edit; a process that
    reloads before the edit stops at settings load. Django itself refuses legacy
    `EMAIL_*` settings beside the `MAILERS` messaging states: move them into
    `MAILERS.transport` `OPTIONS`. Then provision: it loads the system channel's
    rows and runs `rebac sync` for schema revision 34. Without that load, every
    email Django sends raises `SystemChannelMissing` at the sender (a password
    reset answers with a server error). Regenerate the SDL and `@angee/gql`: the
    channel backend enums gain `SYSTEM`.
    A host that authors `LOGGING` restates the `django` logger with a
    `mail_admins` naming `using: transport` (messaging's README gives the block). Tests that observed
    delivery through `MAILERS={"default": ...}` override `transport`. With
    messaging installed, `"default" in mailers` and `MAILERS["default"]` no longer
    say mail can be sent: ask `Channel.objects.system_mail_configured()`.
  - **New.** `SystemMailer` (`angee.messaging.email`) is Django's default mailer
    wherever messaging is installed, contributed by messaging's autoconfig. It
    records each email (a password reset, `sendtestemail`, a link an addon mails)
    as one queued message on the system channel through the new
    `MessageManager.compose_as_system(*, reason, to, cc, bcc, subject, text, html)`,
    in the caller's transaction, and sends nothing itself. Its rows record the
    causing actor as `created_by`; the handles it lands have no creator, and their
    history is a changeset of their own under messaging's non-user attribution
    (`messaging/system:outgoing`), beside the caller's. The system channel is
    messaging's install row `messaging.system_channel` (backend `system`,
    `SystemChannelBackend`, vendor `messaging.email`), found through
    `ChannelManager.system_channel()`, which refuses with `SystemChannelMissing`
    (`SYSTEM_CHANNEL_MISSING`, under `channel`) when it is absent.
    `AnymailEmailChannelBackend.default_sender()` is the deployment's sender
    (`DEFAULT_FROM_EMAIL`) from settings alone, and
    `ChannelManager.system_mail_configured()` answers whether system mail can be
    sent, as the backend the registry binds to the system key decides.
    `MessageManager.clean_sendable_recipient(entry, key=...)` is the recipient
    rule every compose applies, which reads nothing. `require_carried(address, key=...)`
    (`angee.messaging.email`) is the one rule for what the transport can carry,
    refusing `cannot_carry`. With `DEBUG` off, an
    error report hides every local of the system write's frames, and of the
    shared writer's, the delivery path's and the operator's retry and
    acknowledge frames for any mail. A transport's error never leaves the delivery task: when recording its
    failure fails too, that failure is raised on its own and the transport's error is logged by its types;
    a database error's own text is not filtered. `ChannelBackend.system_only` (read
    through `Channel.system_only`) declares a backend that serves the system
    channel alone, which people never choose to send from or to watch. `messaging.E004`
    (`check --deploy`) reports a development-only transport mailer. Messaging
    contributes `LOGGING` when the host states none: Django's `DEFAULT_LOGGING`
    with `mail_admins` sending through `transport`. `messaging.W001` reports an
    `AdminEmailHandler` on any configured logger that would send through the
    system mailer, Django's own `mail_admins` included, which a host `LOGGING`
    that does not name the `django` logger keeps.
  - **Changed.** Messaging delivers through `MAILERS["transport"]`, never Django's
    default mailer; delivery is configured exactly when it is stated. System mail
    is queued, so mail sent in a transaction that rolls back is never sent; it
    goes from `DEFAULT_FROM_EMAIL`, a caller's `from_email` (`SERVER_EMAIL` on a
    direct `mail_admins` too) and `Message-ID` are not kept, and attachments,
    `reply_to`, extra headers, an empty body and a recipient the transport cannot
    carry (`cannot_carry`, under its role) are refused, so such a mail is never
    recorded as sent. A
    transport that hands a delivery back to the system mailer fails that delivery
    instead of recording it again. Administrators alone read, write, annotate
    and delete the system channel (schema revision 34), and nobody sends on it
    as a person, administrators included: `compose` and answering refuse it, as
    the framework writes it as named system work (`compose_as_system`). No channel,
    integration, team, project or ownership grant reaches it. No verb shares its
    threads or grants on its messages: nobody shares a system thread or writes a
    system message, administrators included, and none of messaging's own arms
    writes a system thread, so a group or project binding of one is refused;
    nobody retries or acknowledges a system mail whose delivery failed or is
    uncertain either (the release task sends a lost one again): it stays so,
    and the feature that sent it sends a new one.
    Without any verb, a `reader` or `editor` tuple written directly and the
    source-identity rule's principal read system mail, and another addon's arm on
    the thread's `read_granted`, `chatter_read` or `write` holds whenever a system
    thread carries what it keys on (messaging's README). `messaging.E003` refuses a fragment arm on the
    channel's `read`, `reply`, `write`, `annotate` or `delete`, the thread's
    `share`, `delete` or `annotate`, or the message's `write`, `delete` or
    `annotate`. Its threads show in administrators' inbox lists. A channel whose
    backend is system-only (the system channel) is never selected to send from
    (`ChannelQuerySet.outbound_email`), and enabling a `message_ingested` trigger
    on it is refused under `channel` (`system_only`) before any grant. A channel's
    default sender is checked by `MessageManager.clean_recipient`, the check every
    address messaging lands takes, and must be an address the transport carries,
    where it was Django's `validate_email`. Error mail goes through the transport,
    never the system channel. The sign-in link's mail is recorded on the system channel
    with the rest of Django's mail.
  - **Removed.** `ANGEE_EMAIL_DELIVERY_CONFIGURED`; `outbound_email_configured()`
    reads `MAILERS["transport"]` itself.

- `angee.messaging`, `angee.messaging_integrate_imap`, `angee.calendar`,
  `angee.intake`: **Changed behaviour.** Compose and answers land an address as
  given; inbound mail keeps the parser's lower-cased form.
  `Message.reply_addresses` returns each address its `Reply-To` names once, by
  its spelling key (`Handle.spelling_key_of`), as the header first spells it,
  with that entry's display name, where it lower-cased each. An answer to an
  address no handle holds yet stores and sends it in that spelling; an address a
  handle holds is sent as that handle stores it, with its display name, as every
  recipient written from a handle is. The IMAP parser still emits an address trimmed and lower-cased,
  the form every stored sync hash covers, so a message already synced hashes as
  it did. An IMAP account's own addresses (its `own_addresses`, its username and
  its external account's email) compare with a message's by spelling key, any
  configured display name dropped, so its own mail is outbound, or internal, in
  any letter case or domain spelling; a configured display name, or a domain
  spelled in Unicode against the header's punycode, left it inbound. The email
  backend's wire dedupe reads the spelling key instead of `casefold()`; every
  mailbox it writes has an ASCII part before the `@` and an ASCII domain, where
  the two agree, so nothing is sent differently.
  `angee.calendar.backends.normalized_address` is renamed `attendee_key`:
  calendar's one rule for which addresses are one attendee before a handle
  exists, still the person-matching key, so a provider's two aliases on one
  invitation stay one attendee. `organizer_first` finds the organizer in its
  list by it, so an organizer listed in another domain spelling carries the
  answer it is listed with. `Need.requester_address` returns an emailed
  request's sender as its handle stores it; requests are one requester when
  their addresses are one account email as iam keys it (`normalize_email`), as
  before. Statement counts are unchanged. **Upgrade:** nothing to run, and
  nothing is sent. A message an IMAP channel synced from the account's own
  address in another spelling keeps the direction it was stored with until the
  mailbox is fetched again in full (a new stream generation, which a changed
  `UIDVALIDITY` starts); that fetch rewrites the row in place once, with its
  direction corrected and its status still synced, and later syncs write
  nothing.

- `angee.messaging`: **Changed behaviour. A message is mailed at the address its
  writer was given, and from its channel's sender as configured.** A compose's
  own recipients, a person's and the system's (`compose`, `compose_as_system`,
  so Django's `send_mail`), still land on the one handle of any spelling of
  their address, and each recipient row now records the address it was given,
  as its recipient rule cleaned it (`Recipient.address`): mail goes to that
  spelling (`Recipient.envelope_address`), where it went to the spelling the
  handle was first stored in. Only an address the caller handed is recorded; a
  recipient no caller handed as an address records nothing and is mailed at the
  handle's `value`, as before: one a reply inherits from its parent, still
  answered as its handle stores it (a reply is handed no address of its own:
  To, Cc and Bcc on one are refused, `reply_addressed`), and an ingested one,
  whose raw envelope stays in the message's metadata. A recorded address is
  always, as written, a spelling of its handle's address or of a handle merged
  into it (`Handle.is_spelling_of(value, merged=True)`, which reads the merged
  handles once, only for an address that is not the handle's own). Who writes
  decides what a merge does: a person's compose to a merged handle's address
  (a contact administrator's merge of two addresses, an alias folded) records
  nothing and follows the merge to the kept handle's value, as before; system
  mail (`compose_as_system`, so `send_mail`) records it on the kept handle's row
  and is mailed exactly there, so a merge never redirects an account's or a
  workflow's mail.
  `Recipient.save` and `full_clean` refuse any other, or one with surrounding
  space, with a `ValidationError` on `address` (`not_its_handle`) before
  writing. The reader (`Recipient.envelope_address`) asks the message's channel
  what a recorded address the handle's merges no longer name means (a merge
  reverted after the row was written, a row written past those checks): the
  system channel's message is refused whole, settled failed with "A recipient of
  this message no longer names the address it was written for.", so system mail
  is exact or not sent, and the release does not hand it off again; a person's
  row is mailed at the handle's value with a warning naming the row; a message
  whose channel is gone is refused the same way. `require_carried` now also
  refuses a domain that is no host name in its IDNA form, or longer than
  `Handle.DOMAIN_NAME_LIMIT` (253 characters), and a person's compose applies
  it whole, as system mail and the sender rule do: a person's recipient, a
  system mail's and a sender the transport cannot carry are refused
  `cannot_carry` ("… its part before the @ is outside ASCII." or "… its domain
  is not a host name.") before anything is written. Only an address no compose
  was handed fails at delivery with that reason: a recipient a reply inherits
  from its parent, the kept handle a person's address was merged into, and a
  row written before the rule. `carries_address` is removed: `require_carried`
  is the one rule. `MessageManager.clean_system_recipient` is renamed
  `clean_sendable_recipient`, with no alias, as it is the rule of every
  compose, a person's too: a caller of `clean_system_recipient` changes the
  name. Before, a person's compose to an address whose part before the `@` is outside
  ASCII was written and its delivery refused; of the 19 non-ASCII spaces right
  after the `@`, 14 reached the wire as a mailbox with a space in it, one
  (U+1680) failed at delivery with "The email could not be rendered.", and 4
  were refused at compose as `invalid`; a space at the end of an entry was, and
  is, stripped by the recipient rule and the backend, and the mail goes to the
  address it pads.
  `HandleManager.find_identity_owners`
  returns the row owning each identity before its merge redirect;
  `find_identities` is it resolved to each survivor. From is written as the
  channel configures it (`AnymailEmailChannelBackend.outbound_sender`: its
  `from_email`, else `DEFAULT_FROM_EMAIL`) whenever the message's sender handle
  is that address, whatever spelling the handle keeps, and from the sender's own
  while the sender rule refuses the configured one. What a message shows and what
  search finds are unchanged: the handle; the GraphQL types and the resource
  metadata do not expose the column. The recorded address leaves with its row:
  with its handle, its message and its channel's purge.
  - **Upgrade:** after compose, run `uv run --no-sync python manage.py
    makemigrations messaging` and commit it: one added field on the recipients
    table, `address`, with no backfill, empty meaning the handle's own spelling.
    On PostgreSQL it is `ALTER TABLE "messaging_recipient" ADD COLUMN "address"
    varchar(512) DEFAULT '' NOT NULL;`, a catalogue change with no table rewrite
    (PostgreSQL 11 and later keep a constant default in the catalogue). Messages
    queued before it are mailed at their handle's spelling, as they would have
    been. Reversing it drops the column, which loses the given spellings and
    nothing else: the messages are then mailed at their handles' spellings.

- `angee.messaging`: **Changed behaviour. A recipient row is one mailbox of one
  handle in one role.** A system mail (`compose_as_system`, so `send_mail`) to
  two addresses merged into one handle, in one role, wrote one row on the kept
  handle, recorded the first address and mailed only it; the second was neither
  recorded nor failed. Now each is a row of its own on the kept handle,
  recording its address, and the mail goes to both, once each. The writer
  (`MessageManager._write_recipients`) keys a row by its handle, its role and
  its address's spelling (`Handle.spelling_key_of`), so two spellings of one
  address are still one row recording the first one handed, and a handed
  address still wins over the same handle inherited without one. A person's
  mail is unchanged: an address merged into the kept handle records nothing, so
  two typed addresses on one handle are one row and one mail to the kept
  address. A reader of such a system mail sees the kept handle twice in that
  role (the message's recipients, its Participants pane). Delivery stays all or
  nothing: when one of the merges is reverted before delivery, the whole message
  is refused with "A recipient of this message no longer names the address it
  was written for.", and neither address is mailed. The constraint follows the
  key: `uq_recipient_message_handle_role` becomes
  `uq_recipient_message_handle_role_address`, on `(message, handle, role,
  address)`, the backstop on the exact text.
  - **Upgrade:** after compose, run `uv run --no-sync python manage.py
    makemigrations messaging` and commit it: a `RemoveConstraint` and an
    `AddConstraint`, on PostgreSQL `ALTER TABLE "messaging_recipient" DROP
    CONSTRAINT "uq_recipient_message_handle_role";` and `ALTER TABLE
    "messaging_recipient" ADD CONSTRAINT
    "uq_recipient_message_handle_role_address" UNIQUE ("message_id",
    "handle_id", "role", "address");`. They run in one transaction that holds
    an `ACCESS EXCLUSIVE` lock on the recipients table, so its reads and writes
    wait while the new unique index is built, for a time that grows with the
    table. No existing row can violate it: it is wider than the constraint it
    replaces. A host whose history still has `Participant` copies
    `participants_to_recipients.py` unchanged, which ends at the old
    constraint, and the same `makemigrations` writes this change after it.
    Reversing it fails while a message has two rows of one handle in one role.

- `@angee/ui`, projects, workflows, messaging: **Changed contract.** An inline
  action form says a refused field's reason at that field and brings the person
  to the refusal. The option of `applyFormErrors` that lists the fields a
  surface shows is renamed `shownFieldNames` (on a descriptor form, the names of
  what `shownFields` returns); `useActionForm` takes it under the same name and
  requires it, so a form that shows no field a reason can sit under says `[]`
  and one that says nothing does not compile. `useDottedPathFieldErrors` names
  its parameter the same way, and `useController` is exported beside
  `useWatch`. The tasks pane passed no list: a refused schedule or log showed
  every reason on its banner as `key: reason` (`title: …`, `dueDate: …`),
  marked no field, left focus on its submit button and said a kind's reason
  twice, and its own checks of the day and the kind shared one banner line that
  showed only the first. Now it claims the fields it draws: the text, the note
  and the day, and the kind when the catalog lists one to choose. With none, a
  reason under the kind shows on the banner as `activityType: …`, and a schedule
  or a log goes out without a kind for the server to decide, a kind chosen
  before the catalog emptied included. `useActionForm` reads its list, and the
  line naming the refused fields, when the answer lands, so a kind drawn or
  gone while the submit was out is claimed, or left to the banner, as the pane
  shows it then. One table per mode names a field the verb does not take under
  the field's own name: the schedule takes the text
  as `title` and the day as `dueDate`, the log the text as `note`, with the
  form's note after it, so the log's one `note` reason lands on the text. The
  submit step sends the fields under those names and a refusal's reasons under
  them come back to the fields. The log takes the day as `occurredOn` but
  refuses it under `dueDate`, so the log's line holds the refusal's key and its
  submit step sends `occurredOn` itself until the verb names its own argument.
  Each field it draws says its reason once, under its control, which is marked
  and drawn invalid and described by it, and the pane's own `required` checks
  show the same way, two at once included; each hands the form its control
  (`register`'s ref, or `useController`'s `field.ref` for the kind's select and
  the day's popover trigger), so a refusal of fields only focuses the first
  refused one in the form's order and one with a reason no field shows focuses
  the banner. The assignee, which the pane shows no control for, stays on the
  banner as `assignee: …`. The kind and the day share their row's width:
  beside the kind's select, which took the whole row, the day's button was a
  sliver under the submit button and took no click, and a reason under it
  wrapped a word a line. The workflow studio (`shownFieldNames: []`) and a
  record thread's foot composer (its body argument) spread the hook's `banner`
  on their banner, so a refused post, and a save the studio refuses for anything
  but a stale revision, brings focus there; a stale revision shows the studio's
  conflict alert in place of that banner. `applyFormErrors` keeps its list
  optional: without one, every reason stays at its path and no field's reason
  reaches the banner, for a caller that knows no drawn fields (`createJsonSchemaResolver`'s
  errors, the studio's projection of its issues); the record form's lines
  conflict now passes `[linesField]`, which binds it as before.
  Upgrade: rename `fieldNames` to `shownFieldNames` on `applyFormErrors` and
  `useActionForm`; a `useActionForm` caller that passed none passes the fields
  its form shows, or `[]`. Not in this change: a line naming the refused fields
  on an inline form's banner (`fieldSummary`); the studio's own issue banner;
  the composer's body reason, which stays on its banner; and a log refused under
  `title`, a key no field of the log names, which shows on the banner as
  `title: …`.

- `@angee/ui`, `@angee/metadata`: **Changed contract.** A grouped list orders its
  groups by what it groups by. A list grouped by status lists blocked, closed,
  open, pending however its records are sorted; a list grouped by month lists
  its months in date order, newest first when it is sorted by the date
  descending; the group with no value comes last either way, and on two levels
  the inner groups under it are ordered as under any other. The grouping
  column's sort button and its arrow show which way the groups go, and pressing
  it turns them, on a server-grouped list too, where it changed nothing a
  person could see, and leaves the records inside them in their order;
  pressing another column sorts the records inside the groups and leaves the
  groups where they are. `aria-sort` stays on one header,
  the key the records follow, as before (`headerAriaSort`, beside `headerSort`
  in `list-body/cell-utils.tsx`): the grouping column's says "none". Before, a
  list grouped in the browser sorted its groups by its whole sort order (by the
  sum of a number column, by a group's first record, never by a month), so its
  groups followed their own key only when the order led with it, and a server
  list always asked for them ascending. Now one rule on the owner,
  `GroupAxis.direction` (the direction the list's order holds for a key the
  axis shares or for the field it buckets, else ascending), feeds both readers:
  the table state hands TanStack each axis's key ascending, ahead of the list's
  own keys, and the axis's column carries the direction in its comparator
  (`GroupAxis.compareGroups` over each row's `GroupAxis.groupKey`, read once
  per sort, its identity the table's cached grouping value;
  `BuildColumnsOptions.directions`), label then identity, a missing
  one last both ways and two of them tied, which TanStack's `sortUndefined`
  cannot do (`"last"` never ties two missing values, so an inner level under
  "No value" kept its first appearance, and a descending key turned a missing
  label first); the server's groups read takes the direction
  (`ResourceQuery.toGroupRead(group, filter, order)`; `GroupProjection.orderBy`
  widens to `"ASC" | "DESC"`; `groupBy()` stays ascending unless asked). Both
  ask the same order of keys; text compares in the list's natural order in the
  browser and by the database's collation on the server. The list's order is
  stored, linked and saved unchanged; the headers, the press and the Order
  select read it from the table's `meta.sorting`, beside `meta.groupAxes`.
  `pressedSorting` loses the level-join and keeps the held axis keys behind the
  pressed key instead of ahead of it (`title:asc,status:asc`); a grouping
  column's press is two-state and never removed, leads with its key and keeps
  every other key the order holds behind it, in their order, the records' and
  another level's (`status:desc,rank:asc`), dropping only the other keys its
  axis shares, and its button keeps the
  focus while the columns are built again for the turned groups (a header is a
  stable component). A date's months, quarters and weeks follow the date they
  bucket, while the date's own header keeps its sort and its three-state press,
  since a bucket's records do not share it. For the same reason a press on
  another column still drops that date with the records' other keys, so on a
  list grouped by month it turns the months back to ascending; keeping the date
  there is a later change. A list grouped by a field no read
  can sort by still orders its groups in the table: `buildColumns` sorts every
  axis's column there and keeps its header's press as `meta.pressable`, which
  only the sort button reads (`headerPresses`). Parties: a list's "Select all"
  Merge accepts a list whose groups were turned descending; the dialog's cursor
  (`groupCursor`, which replaces `cursorField`) pages a one-field order in
  either direction whose nulls are placed last explicitly, past the last
  listed key with `_gt` ascending and `_lt` descending, and its sets come in
  the list's order. Not in this change: an absent `groupStack` or
  `pageSize` in a saved view; the nexus inbox's own Order select; a client
  list in an inherited scope ignoring its `order`; the empty group's two labels
  ("No owner" from the server, "No value" in the browser).

- `@angee/ui`: a refused save on a record form now brings the person to its
  first refused field even where the form did not show it. A field in a pane
  group other than the selected pane (with another pane group, a saved-record
  tab, kept mounted or not, or the trailing lines selected, on a saved record
  or a create form) had no mounted control, or only the one of a pane opened
  earlier, so the banner took focus and the field stayed out of sight. The
  surface's `revealField` now selects the pane that holds the field and names
  it to the sheet's sections, in the same batch as the refusal's own focus
  (`useRefusalFocus`, unchanged), which then lands on the field; a record verb
  whose patch the form's own `submit` refuses (`applyPatch`) does the same.
  The form's own check does it too: a required field left empty in a pane that
  is not selected, where Save focused nothing, selected no pane and showed
  nothing, now has its pane selected and takes focus. With a reason no field
  shows as well, the banner takes focus and the pane stays. `focusField`
  composes `revealField`, the one owner of which pane holds a field and the
  only thing that selects a pane for a refused save. **Changed behaviour:**
  the trailing lines selected their own pane after any failed save that
  touched them, beside it; they no longer do. A line refused beside a reason
  no field shows, and a save refused because the lines changed elsewhere,
  leave the selected pane and say it on the banner; a pane group's field
  refused together with a line ends on that field, in its pane, the form's
  fields coming before its lines; and a pane the person picks after a refusal
  stays selected: when the pane strip goes and returns, and on a record whose
  caller holds its pane (a resource list's record panel), where every pane
  picked after a refused line was sent back to the lines. A form whose only
  pane is the lines, shown without a strip, writes no pane for its caller on a
  refusal (it wrote the lines' id to a routed page's address). The form's own
  check failing in a pane group's field and under a line at once selects that
  field's pane, where it selected the lines; the form library's own focus aims
  at the line's cell either way, which that pane now hides. The form's own
  check failing under a line alone selects the lines, as before. Left as they
  are: only the first refused field is revealed and no pane's tab marks that
  it holds one; the lines refused as a whole show
  their reason nowhere, the banner names them by their path and takes focus;
  `useFormViewSave` returns a new `form` every render; a refused member of a
  rows, object or list field; and the dialogs.
- `angee.base`: **Changed behaviour.** A row whose stored implementation key
  its `ImplClassField` no longer names (a key a later release retired, or one
  only another release's registry holds during a rolling deploy) loads, lists
  and filters: the key loads as its text, where a key the field names still
  loads as its member, and a filter on it finds the rows that store it. Loading
  one raised `ValidationError` ("Value '…' is not a valid choice."), so no
  query that read such a row could finish. Nothing writes such a key that the row
  does not already hold: every value the field prepares refuses one (a plain
  value in an insert, `QuerySet.update`, `bulk_update`, or a `Value`'s
  literal), except by a history copy or a migration's state model, which
  write the key their row stored; any other expression (`F`, `Subquery`,
  `Cast`, `Case`, or a `Value` inside one) is not checked. An update does not
  validate such a key it is not changing (`ImplClassField.holds` reads it from
  the stored row): a model `save()`, `full_clean`, a model form and the
  GraphQL update save the row's other fields and keep the key, so a person, a
  sync job or the other release of a rolling deploy goes on with it, and its
  config is written only as stored; choosing another key is validated as
  before. A write stores a key only as the registry spells it: the member's
  name (`"LOCAL"`) or a padded key (`" local "`) is refused, as before, by
  every field, except where a model or the GraphQL input normalises the key
  first (an `ImplDefaultsMixin` insert, a GraphQL input), though a lookup
  reads both as the key. A deserialized fixture, so a dump of such a row,
  history tables included, refuses it as before. Resolving its
  implementation (`get_<field>_impl()`, `resolve_class`, `resolve_for`) raises
  `ImproperlyConfigured` naming the field, the key and the registry's setting.
  `angee.graphql`: **Changed read contract.** Every field of a type that
  projects an implementation key is nullable on read, in every Angee schema
  (the column stays non-null in the database, and inputs, filters and
  ordering, already strings, are unchanged: `_eq: "retired"` still finds the
  row). Null there means the stored key is one the registry no longer names; a
  registered key reads its enum member as before. A list or a record holding
  such a row loads with no error, where the read failed with "Value '…' is not
  a valid choice." `AngeeSchema.get_fields` reads each such field through
  `angee.graphql.field_types.ImplementationKeyRead`, so no declaration changes
  (`auto` stays `auto`). The console labels such a value "Not registered" in a
  list cell and marks the field so on its record. A group's key is not such a field:
  `strawberry-django-aggregates` refuses a group key outside the column's
  choices (`ChoicesValueNotInEnumError`), so a list grouped, a board laned or a
  facet counted by the column still cannot be read for such a row. Every Angee
  schema answers that as a public refusal (`BAD_USER_INPUT`, which the console
  does not retry) naming the column, for every choices column that holds a
  value its choices no longer name: "A record holds an implementation that is
  not registered, so this list cannot be grouped by backend class until that
  is resolved.", or for any other choices column "A record holds a category
  that is no longer offered, so this list cannot be grouped by it until that
  is resolved." (a masked internal error before); the refusal is not logged: the
  library's message, which names the stored value, reaches neither the client
  nor a log record (`check --database`, `angee.E052`, names such rows). The console shows the words once on the grouped list and
  the board; a refused facet now says why, above the options its last read
  still holds, in the search panel and its shortcut, with no notice (each
  facet was already its own read, so the others kept counting before too). **Known gap:** no "Not registered" group, lane or
  facet bucket. Such a row's other fields save,
  through the generic update too (it runs `full_clean()` and saves the whole
  row), and it keeps its key; choosing an unregistered key is refused under the
  key's field with its own message. A `create_only` selector (`Channel`,
  `Feed`, `Directory`, `CalendarSource`, `Mount`, `VcsBridge`,
  `InferenceProvider`, `NotionConnection`) holding such a key may move, once,
  to a registered key, by a code-level save (`ImplDefaultsMixin.save`) or,
  through the API, by an update the create flow's admission admits (below): the config its implementations own is carried
  over by `ImplBase.carried_config`, valid by construction, since choosing a
  class chooses its config's shape: **kept**, a stored value the new class reads
  and accepts; **reset to the class's default**, a value it refuses, and every
  value (the defaults alone) where a rule across keys refuses them together, so a
  feed stored with `quota_limit: 5` repairs to `quota_limit: 10000` and a
  wrong-typed `local_root` to the bridge class's default; **dropped**, a key it
  does not read, extras included. Nothing reports what changed beyond the result:
  the repair read shows the carried config before the save; a config sent with
  the selector is validated and saved as sent; the new key is written only
  while the row still holds the old one, so of two repairs at once one wins and
  the other is refused as create-only; afterwards the selector is create-only
  again ("Implementation selection is create-only."). `check --database`
  (`angee.E052`) names such rows with the remedy an addon states in
  `ANGEE_IMPL_KEY_REMEDIES`. An update that is not changing such a key writes
  the column as itself, so a stale save never restores a retired key over one
  committed since. A repair saved with `update_fields` must name the config
  too, and a stale row that would write another config is refused as stale
  (code `stale`). A save of a row that holds such a key reads the stored key and
  config under the row's lock (`row_lock_queryset`) in its own transaction, so a
  stale save racing a repair waits for it and is refused as stale; any other save
  opens no transaction. `angee.graphql`: every update input carries its model's
  create-only selectors (`create_only_selectors`, derived once in
  `hasura_model_resource`), so `channels_set_input`,
  `notion_connections_set_input`, `feeds_set_input` (both selectors) and any
  consumer resource over such a model gain the column, and
  `inference_providers_set_input` and `vcs_bridges_set_input` list it last; a
  resource field's metadata gains `createOnly` (the model refuses a change once a
  registered value is stored), published only where the resource writes the
  field (`creatable` or `updatable`), so a read-only exposure says `false`; it
  implies no create path, which `creatable` alone states. A resource whose update
  root meets a create-only selector generates its repair read,
  `<res>_repair_choices(id: ID!, field: String!): [ImplChoice!]!` (the console's
  `inference_providers`, `vcs_bridges`, `notion_connections`, `channels`, `feeds`;
  the resource metadata names it `roots.repairChoices`), whose `defaults` per choice
  are what choosing it sets on that record, the config it carries over
  (`ImplDefaultsMixin.repair_impl_defaults`). Its gate, in order: the create flow's
  admission for the choices (`impl_choices_admitted`: the
  `ANGEE_IMPL_CHOICES_ADMISSION` hook, which IAM points at `is_platform_admin`, or
  the model's `can_read_impl_choices`; closed when no hook is set), so a repair
  offers only what its reader could choose when creating such a record and grants
  no new power; the resource's own `write_permission_classes`; the update's own
  decision on the record (`authorize_update`); then the model ("Implementation
  selection is create-only.", or "<label>.<field> has no repair." for a name that
  is not a create-only selector). An update that names a create-only selector
  asks the same admission (`AngeeHasuraWriteBackend.require_selectors_admitted`),
  after the root's `write_permission_classes` and before `authorize_update` and
  the model, so under IAM a non-administrator owner of a channel, a Notion
  connection or a feed is refused the selector on update as on the read; an
  update naming none asks nothing more and costs what it did. The admission's
  one refusal, for a read and a write alike, is now "This actor may not choose an
  implementation." (it was "Implementation choices are not readable by this
  actor.", the `impl_choices` root's included). A schema that would expose the read without the
  update root fails composition. `impl_choices(model, field)` is the create flow's
  read only, as before. `hasura_model_resource` takes `write_permission_classes`,
  asked on its insert, update and save roots, and a write backend's
  `authorize_update(info, pk)` is the update's own decision before it writes. `@angee/ui`: the record form
  offers a create-only selector (one the model's metadata makes create-only,
  never a page's own flag) once more while the record its draft was made
  against stores a key that is not registered, sets the config the chosen
  implementation carries over, and saves the selector with that config, never
  the config alone; afterwards the selector is locked again. A resource with no update root
  (calendar sources, directories, mounts) or a selector a connect flow chose is
  repaired by installing the implementation's addon again or by connecting the
  record again.
  **Upgrade:** a consumer with generated types takes
  `| null` on these fields (one in the framework's own documents:
  `ChannelBackendImpl` in messaging's overview); code that reads a selector's
  value as a member (`.label`, `.value`) takes `field.key_for(value)` instead;
  none in the framework does.
- `@angee/ui`, parties, IAM: a refused field now takes and keeps the focus its
  refusal brings, on the record form and in every dialog, except a refused
  member, a record form's rows field refused as a whole, and the controls left
  as they are below. The `ownerCell` and
  `progressBar` widgets, the parties fragment's registered party picker, the
  IAM subject control and the group member field now hand the form their
  control (`controlRef`); a refusal of any of them focused nothing and the
  banner took focus. The group member field also marks its picker invalid. The
  party picker widget is now the form field's control only: it no longer wraps
  itself in a second field with its own label, which also left its trigger
  unmarked when the field was refused, and it passes on the field's control
  props; it is named as the framework's relation widgets are, by a group's
  label, else the field's text label, else "Party" (so a label that is not
  text and labels no group is not its name yet, for this widget as for
  `many2one`). `PartyPicker` itself, for
  a page outside a form, keeps its field and label. `useRefusalFocus` counts
  focus anywhere inside a field shown invalid, so a composite field refused as
  a whole (its first member focused) and an absent value (its "Set value"
  button) keep it. Left as they are: the platform source dialog's repository
  field (`RepositoryPicker` takes no ref for its search input) and the storage
  mount dialog's source browser (no single control to focus), each needing
  more than a forwarded ref; integrate's account picker
  (`ConnectWithAccountAction`) and the `statusbar` and `visibility` widgets,
  which hand the form no focus target either; and a refused member of a rows,
  object or list field.
- `@angee/metadata`, `@angee/refine`, `@angee/ui`, storage, knowledge:
  **Changed contract.** A list's order reaches the server as an ordered list,
  so a list ordered by two keys or more reads in the priority it shows. A
  GraphQL server rebuilds an input object in its type's own field order, so a
  read's `order_by: { due: "desc", title: "asc" }` sorted by whichever of the
  two the resource declares sortable first; only a list of single-key objects
  keeps the priority asked. And the read's key, the list batch hash and a
  grouped list's scope comparison serialize an object with its keys sorted, so
  `due desc, title asc` and `title asc, due desc` were one request: a pure
  priority swap from a saved view, a link or back and forward read nothing
  again, flat or grouped. `ResourceQuery.toOrderBy` returns one single-key
  object per key, in priority order (`[{ due: "desc" }, { title: "asc" }]`),
  and an empty list for no order; `@angee/refine` names the shape
  `ListOrderBy` and takes it where a list's order goes (`listQueryMeta`,
  `GroupRowsRequest.orderBy` and so `rows_order_by`,
  `AngeeListBatchScope.orderBy`), where an object no longer type-checks.
  `@refinedev/hasura` 7.0.1 merges a read's `sorters` into one object; the
  install policy now patches it
  (`packages/scripts/patches/refinedev-hasura-7.0.1.patch`), so its
  `generateSorting` returns one object per sorter in the order given, a dotted
  field nested as before, with or without a document of the read's own, and
  the proposals comparison reads its topics by position, then key, and its
  proposals by state, then age, with no caller of `sorters` changing. The
  record pager's captured scope and the navigation scope a list publishes
  compare their order in its priority (`navigationScopeKey`), as a gantt's bar
  order now does, so they follow a swap too. Storage's folder and knowledge's
  page sources pass `toOrderBy`'s list on as it is. Upgrade: pass
  `toOrderBy`'s result on as it is; a caller that wrapped it in a list unwraps
  it, since the server refuses a list inside a list. A project that installs
  through Angee's pnpm policy gets the library patch; one that does not keeps
  the stock merge, so its reads of several `sorters` are ordered by the
  server's field order. The server's
  side is pinned by a contract test (`tests/test_hasura_order_contract.py`): a
  list read and a group's page of rows order by their keys in the priority
  their list gives, whichever order the resource declares its sortable
  columns in. Not in this change: the server refusing an order object of
  several keys; a declared `order={{…}}` stays an object, read in its written
  key order.
- `@angee/ui`: **Changed API.** A record form's lines read the form's own
  errors: a line's cell shows the error the form holds at its path
  (`lines.1.label`), as a record field does, whether the server refused it or
  the form's own check failed there. A line's cell holding a draft its widget
  cannot read, a JSON cell whose text does not parse, now stops Save at that
  cell: it is marked invalid, says the check's reason ("Enter a valid value.")
  under it, takes focus, and the lines' pane is selected; nothing is sent until
  the draft parses. Before, the check held the draft against the column's bare
  name (`payload`), where no control is, so Save sent nothing and showed
  nothing, or, on a record with a field of that name, marked and focused that
  field instead; and the record form handed a line's cells only the server's
  reasons, projected into a second list. `EditableLines` now names each cell's
  control by its path in the form, as a rows field names its cells and an
  object or list field its members, so the form's own check follows the line
  as lines are added, duplicated, removed or reordered. A server reason under
  the lines does not: on any such operation after a refused save the form
  drops every server reason under the lines, as it did before, while the
  form's own check runs again and its reasons return at each line's new index.
  Each cell reads its reasons from the form's errors under its line, worded by
  the same walker of an error tree a record field's reasons go through
  (`fieldErrorMessages`, narrowed to the cell's path by
  `messagesForDottedPath`), so a reason of the line itself (`lines.1`) is no
  cell's, whatever its columns are named, and a reason under a member of a
  cell's value (`lines.1.payload.inner`) keeps its path, as an object field's
  member's does; a server reason shows once under its cell, except in a
  column named `ref`, where that walker never looks (a recorded defect, the
  same as a record field's member of that name); several under one cell show
  as one line, as a record field's do, and the reason describes the cell's
  control (`aria-describedby`); a column with a reason on any line, the
  server's or the check's, cannot be hidden. A `BoundDescriptorField` with a `scope` named its control
  by the scope-relative name in the same way; it now names it by its whole
  path (`settings.payload`), where the check's reason is marked and shown, and
  its record field mark and relation draft read that path too. **Upgrade:**
  `EditableLines` takes no `rowErrors`; set a cell's reasons in its form at
  the cell's path (`setError`, or `useForm`'s `errors`).
  `lineRowErrorsFromDottedPaths`, `FormViewSurface.lineRowErrors` and the
  record form's `serverFieldErrors` are removed; read a field's errors from the
  form (`getFieldState(path).error`, `formState.errors`). Not in this change:
  a line's own reason (under `lines.1`, no cell) and a reason of the lines as a
  whole (`lines`) still show nowhere but in the banner's line naming the
  refused fields.
- `@angee/ui`: **Changed contract.** A refusal's focus reaches the refused
  field whatever control draws it. In a `MutationDialog` and an
  `ActionFormDialog`, typed or schema-driven, a refused select, combobox, date,
  time, tag input, relation picker or calendar picker took no focus and the
  banner took it, because the form library was asked to focus the field from
  inside the submit, while the dialog's fields are locked (a disabled trigger,
  a read view in place of the editor, or the disabled fieldset that holds every
  field of a schema-driven or definition `ActionFormDialog`, which a browser
  does not focus into). Now
  `useRefusalFocus` alone decides field or banner and waits: it takes the form
  and a `ready` flag (`useRefusalFocus(messages, { form, ready })`), waits until
  the surface reports its controls ready, then asks the form's own deferred
  `setFocus` for the field, and gives the banner focus only when the field took
  none; not asked, the banner takes focus once for a list, never again for the
  same list still showing. `applyFormErrors` hands it the field
  (`focus(field)`) instead of passing `shouldFocus`, and `formErrorsFromForm`
  reads one error object as one list. The dialogs still lock their fields
  while they submit; the record form, which never locks them, focuses where it
  did. `recordFocusCalls` (`@angee/ui/testing`) records each `focus()` call with
  whether its target could take focus by what the test DOM shows (disabled, in
  a disabled fieldset outside its first legend, inside `[hidden]`, `[inert]` or
  a closed `details`, computed `display: none`, `visibility: hidden` or
  `collapse`, not
  focusable at all; a host hidden by an app stylesheet is a browser's to
  judge), and the tests skill now says a focus assertion on a
  control inside a disabled fieldset, a non-editable editor or a hidden host is
  not proven by the test DOM (the measured table is in the skill's web
  pitfalls). Not in this change: a refused member of a rows, object or list
  field, a markdown editor holding text (its source is hidden while it
  previews), and the controls that hand the form no focus target, five of
  which the entry above gives one.

- `angee.graphql`: **Changed behaviour.** An unexpected GraphQL error is one log
  record, `AngeeSchema`'s own (class, response path and frames), and no record the
  schema writes quotes the request. Strawberry's logger also wrote each such error
  to `strawberry.execution`, and printing a `GraphQLError` quotes the document at
  its location, so a secret written inline (`redeemSignInLink(token: "…")` instead
  of a `$token` variable) reached the application log with any mutation that
  failed. `AngeeSchema.process_errors` replaces Strawberry's logging instead of
  extending it; refusals, document validation and request coercion errors stay
  unlogged, and variables are never logged. A resolver that raises a
  `GraphQLError` already carrying a `path` now meets the same sanitizer as one
  without: it is logged once, and the client gets `INTERNAL` and the generic
  message unless its code is an expected one, where its message and exception
  value used to reach the client and only Strawberry's record logged it.
  graphql-core's own field errors, such as a non-null field resolved to `None`, are
  not that case: graphql-core wraps the `TypeError` it raises, so the client got
  `INTERNAL` and the generic message before and still does, and only their second
  record, which quoted the request, is gone. `GraphQLConfig`'s own
  `ignore_logger("strawberry.execution")` is deleted: the schema writes nothing
  there, and Sentry's Strawberry integration module, which GraphQL's autoconfig
  imports to disable it, ignores that logger on import.
  **Upgrade:** nothing, unless a log pipeline read `strawberry.execution` for
  GraphQL failures; it reads `angee.graphql.schema`.

- `angee.workflows`: **Changed behaviour.** A trigger row a resource load re-applies
  without a change to the trigger's rule keeps its state: enabled or disabled, its
  reason, the workflow principal's grant, its schedule cursor and its pending
  occurrences. It was disabled, with an empty reason, its grant released and its
  pending occurrences skipped. A rule change still disables it, with "Trigger
  configuration changed; enable it again."; a new row still installs disabled. The
  rule's fields are named once, `Trigger.rule_fields`, and `Trigger.changes_rule_of`
  compares them, for `Trigger.clean` and the adapter. The adapter reads the activation
  it keeps through `TriggerManager.lock_stored`, the trigger's committed row under its
  workflow's lock, then its own: the one place that order is written, which
  `Trigger.save`, `enable`, `disable` and `revoke_grant` now call too. An operator's
  enable or disable and the load serialize; a row the load leaves unchanged is never
  locked. The workflows
  README names the open gap: a changed workflow row installs
  its declared `draft` over a draft staff saved, whatever `publish` says.
  **Upgrade:** at the next load a re-applied trigger an operator enabled stays
  enabled; nothing migrates.
- `angee.provenance`: **Changed behaviour.** A record's Activity history no longer
  offers a revert the verb refuses for a later change to a row the changeset wrote, or
  for an earlier state no longer recorded: `ModelHistory.revert_blockers` is the one
  rule, asked by `HistoryMixin.revertable_changesets` (so `can_revert`) for a whole page
  in one statement per touched table, two where a merge can originate, and
  by the verb under its row locks. Both read a row's earlier versions through the
  historical queryset's `versions_of` and `dated_versions_of` (an MTI descendant's,
  dated), the builders the verb fetches the restored state with and the history page's
  deltas read, and a merge's unchanged survivor through `ModelHistory.merge_survivors`.
  `revert_changeset` first refuses a changeset whose complete write boundary is not
  the record's, with its message as before, then answers with the verb's refusal in
  band, now worded for a person and naming no model label or primary
  key: "A later change to this record prevents this revert." (code `later_change`) or
  "The state before this change is no longer recorded, so it cannot be reverted."
  (code `earlier_state_unavailable`); the label and changeset go to the
  `angee.provenance.contrib.angee.history` logger. The list still offers a revert the
  verb refuses for its other reasons: a row the reader may not revert, a statement's
  own write check, a missing retained row or MTI parent, restoration order.
  **Deliberate cost, for the capability that the list offers only reverts the verb
  performs:** a history page costs more per touched table, one statement, two for a
  table whose lineage holds a mergeable model, the same at any page size. A party's page
  (party and statement tables) goes from 29 statements to 32 at 1 and at 25 entries
  (`test_history_page_query_count_does_not_grow_per_entry`); a project's page whose
  changesets each edit the project and a line goes from 18 to 20
  (`test_a_document_history_page_costs_the_same_at_any_size_for_the_tables_it_touches`).
  **Removed:** `Changeset.revertable(record, actor=...)`, which only forwarded to the
  record. **Upgrade:** call `changeset.pk in record.revertable_changesets((changeset,),
  actor=...)`; code matching the old messages ("a later write prevents revert", "the
  pre-boundary state is unavailable") matches the codes instead.
- `angee.resources`, `angee.webforms`, `angee.workflows`: **Changed contract.** A
  resource adapter names, in `AngeeResource.never_create_only`, the columns whose
  omission its owner verb does not treat as keeping what is stored (it publishes the
  stored value or applies a default instead), each with why; a subclass adds to its
  parents'. The load refuses an entry listing one under `create_only`, by field or
  column name, before any row of that entry, and rolls back, as for any entry
  configuration error. Web forms' refusal of
  `publish` moved there with its message. A workflow entry may no longer list `draft`
  or `publish`: under `create_only: [draft]` a changed row (a rename, or the entry
  newly gaining it) published the draft staff held, with no publisher, so a run as
  the workflow principal was admitted on staff's content, and a stored draft that
  could not be published failed every load; under `create_only: [publish]` a changed
  row published although the entry declared `publish: false`. **Upgrade:** remove
  `draft` and `publish` from a workflow entry's `create_only`; no shipped entry lists
  either.
- `@angee/ui`: **Changed API.** A list resolves its group axes once:
  `buildColumns` takes them as `BuildColumnsOptions.axes` from the table state
  (`useResourceViewTableState`), which also gives them to the table's grouping
  and its headers, instead of resolving `groupStack` a second time from the
  same inputs. Nothing a list renders or reads changes.

- `@angee/ui`: **Changed API.** A pane list's Order select shows what the
  headers show and chooses through the header's press rule. It read the first
  key of the list's state, so a grouped list's select checked the grouping key
  and an inherited order checked nothing, and a choice set its column alone.
  `listOrderChoice` (beside `pressedSorting` in `list-body/cell-utils.tsx`,
  exported with `ListOrderChoice` from `@angee/ui/views/resource-view-list-body`)
  gives it the first key the rows follow, chooses through `pressedSorting` with
  the chosen direction on the column the header presses, offers only columns
  their header can sort whose key no group shares, and changes nothing when the
  choice is what it shows. `ResourceToolbarProps.sorting` and `onSortingChange`
  are replaced by `order` (`order={listOrderChoice(table)}`), which the list
  view's and the collection tree's panes feed from their table.

- `@angee/ui`: one rule for every press on a list header: it never drops the
  keys a group of the list shares that the order holds. A press on a
  tie-breaker, on the shown key
  when it is not the order's last, or on a column the order does not hold set
  that column alone, so a list grouped in the browser lost its grouping key and
  reordered its groups. Now `pressedSorting` (the `headerSort` owner in
  `list-body/cell-utils.tsx`) keeps those keys behind the pressed column
  (`title:asc,status:asc`) and, for the pressed column, is the table's single-sort
  toggle over the keys the rows follow, a tie-breaker still sorting in its first
  direction; the groups keep their order, in the browser and on the server,
  since they follow their own axis whatever a press sets (the entry at the top
  of this section), a grouping chosen in the toolbar included. The URL and a
  reload keep the order. A grouping
  column's press turns its groups, ascending and descending in turn, never
  removing its key, and keeps the keys the rows follow and other grouping
  levels' keys. `breaksTies` is no longer
  exported from the module.

- `@angee/ui`: a saved or shipped view with no `sort` of its own keeps the
  order the list declares, and only an explicit `sort: null` clears it.
  Applying such a view cleared the order, opening the same shipped view as a
  route default kept it, and the view showed active under any order. Now
  applying it sets the order the collection declares under the view's preset
  (`inheritedResourceViewSorting`: the shipped view's own `sort`, else the
  list's declared order), opening its preset gives the same, and it shows
  active only while the list holds that order (`inheritedSorting` on the view
  context, read by the search model's active items), so a view of the
  inherited order and an unordered one are never active together. A view saved
  while the list's view holds no order of its own stores no `sort` and keeps
  inheriting; a list mounted by `ListView` or `ResourceList` seeds its declared
  order, so a view saved there stores it; one saved over a cleared order stores
  `null`. Upgrade, no code needed: a shipped
  view without a `sort`, picked in the switcher, keeps the list's declared
  order; a view saved from a cleared order stores `sort: null`; a view without
  a `sort` is active only on the inherited order; and a view saved before this
  change from a cleared list now restores the declared order (clear the order
  and save it again to keep it unordered).

- `@angee/ui`: **Changed contract.** A list keeps its whole sort order in the
  URL and in a saved view. Both kept only the first key, so on a list grouped
  by status and ordered by status then rank, a press on Rank turned it
  descending and the URL cut the order back to status alone: Rank showed "not
  sorted" and the order was lost on reload, on a shared link and in a saved
  view. The URL's `sort` now holds every key as a comma list (an order of
  status, then rank descending, is `sort=status:asc,rank:desc`); on that
  grouped list a press on Rank now writes the pressed key first and the group
  key behind it (`sort=rank:desc,status:asc`), and a reload reads both back. A
  one-key link reads as before, and a link
  whose order cannot be read (an empty or three-part key, a field the resource
  cannot sort by, or one named twice) reads nothing and offers the reset. A
  saved view's `sort`, a shipped view's and `ResourceViewInitialState.sort` are
  one `{ field, dir }` or a list of them; a list is written only for several
  keys, so a one-key view is stored byte for byte as before, and a view saved
  over several keys shows active right after saving and restores them all. The
  grouping keys stay in the stored order where the list's order holds them, and
  their direction orders the groups, in the browser and on the server. The favorites document
  (`resource-view.favorites`) is version 2: a version 1 document reads and is
  written as version 2 at its next change, and a tab on an earlier bundle reads
  a version 2 document as unknown once it receives it (a live update or a
  reload), so it then shows no saved views and writes none rather than dropping
  a view whose order it cannot read.

- `@angee/ui`: **Changed contract.** An action or mutation dialog the server
  refuses says each reason once, where the reason is (a `content` editor's
  reason excepted). The server joins every reason into the outcome's message (a
  refused target's message is the verb's summary), and the dialog showed that
  message on its banner beside the reasons it joins. Now, in a `MutationDialog`
  fed an action
  outcome and in an `ActionFormDialog`, typed or schema-driven:
  a refusal of one field shows its sentence under the field only and the banner
  names the field ("Please fix the highlighted fields: To.") without repeating
  it. Focus goes to that field (with several, the first in the dialog's order;
  the entry "A refusal's focus reaches the refused field" says how it gets
  there). A refusal of a field and a reason
  about the whole action shows that
  reason on the banner, without the `__all__:` prefix it carried, beside the
  line naming the field, and the banner takes focus; a reason about the whole
  action alone shows once; a refused
  target shows its reason ("You are not allowed to modify this task.") instead
  of the verb's summary ("Send failed."); a refusal that carries only a
  message, a domain refusal in band included, still shows that message. A
  reason under a field the dialog does not render (a hidden field, a field its
  `showWhen` hides for the values, a field of another schema branch than the
  one chosen) shows on the banner once, as `key: reason`; before, an
  `ActionFormDialog` bound it to the field nobody saw, so only the server's
  joined message told it, and a `MutationDialog` said it twice. A reason under
  a name only an `ActionFormDialog`'s `content` editor holds shows under that
  editor and on the banner. A row's direct submit (`useDescriptorRowActions`
  with `valuesFromRow`) refused for its fields only toasts under the verb's
  label, not its id (the id still stands in when the label is not text). The
  adapter, `actionOutcomeSubmitResult`, keeps field
  reasons under their keys,
  moves the `__all__` reasons to the form level as they are, and uses the
  message only when the outcome carries no reason, the rule `runActionResult`
  applies; `ActionFormDialog` tells the binder the fields it renders when the
  answer lands. `ActionFormDefinition.fieldNames` is removed and
  `jsonSchemaActionArgs` no longer returns it; `UseActionFormOptions.shownFieldNames`
  also takes a function of the form's values. Unchanged: a record form's save
  refusal, which the server already splits into field and form reasons and
  which never passes through the adapter, and the record bar's toast for a
  refused verb, titled by the verb's label, whose body is the outcome's
  reasons, or its message when it carries none.
  Not in this change: focus reaching a field that is disabled or replaced while
  the submit runs, which is the entry "A refusal's focus reaches the refused
  field"; where a field's control still
  takes no focus (a member of a rows, object or list field, say) the banner
  takes it, and it names the field but no longer repeats its reason.
  Nor a raised domain error reading "Request failed." or its code; inline
  action forms are the entry at the top of this section.
- `angee.iam_messaging`: **Changed behaviour.** The emailed sign-in link is mailed
  from a message template, as system mail. The addon ships the template
  `iam_messaging.sign_in_link` in English and Spanish (`install` resources, in the
  template library's `base` layout), and `SignInLinkManager.issue` picks the row
  for the person's languages and sends it through
  `MessageTemplate.objects.send_as_system` under the reason
  `iam_messaging.sign_in_link.send`: recorded on messaging's system channel and
  queued in the action's transaction, then the link is stored with `sent_at`.
  Nothing is written before the last refusal, and the token is held by no
  on-commit callback: the hard-coded English body, `SIGN_IN_LINK_SUBJECT` and the
  send after commit (`SignInLink.send`) are removed, and `SignInLinkManager.issue`
  returns the link alone; it sends and saves in one atomic block of its own, and
  asks the send to show the link (`must_print=["link"]`), so a template override
  that drops the link from either body, or shows it only under a condition false
  for the person, is refused in band (`link_not_shown`, "…edit or delete the
  deployment's version of the template, or of a block or part it includes."),
  nothing written, the earlier link still current, and a warning names the
  template, its language, its row's public id and the refusal's code. Every other
  refusal of the render is answered the same way in the addon's words
  (`link_not_rendered`, "…could not be rendered for this mail…"), never the
  render's, which can quote a value, and no default brand kit in words of its own
  (`brand_kit_missing`, "This deployment has no default brand kit…"); the system
  channel's and compose's refusals pass as they are. The action answers "Sign-in
  link queued for the account's email." (it said "sent"), and so do the
  cooldown's refusal and the log: its mail's delivery is the recorded message's
  to show on the system channel. A missing template's refusal names no command
  ("This deployment has not installed the sign-in link's email template; its
  operator loads its resources (provision does)."). Whether an account's address can
  receive its link is messaging's `Message.objects.clean_sendable_recipient`, no
  longer Django's `validate_email`: an administrator sees the account's own
  refusal for an address outside ASCII before the @ (as before) and now also for
  one messaging refuses that Django admits (a quoted local part with an escaped space),
  which used to be offered and refused at the send in messaging's words. The mail
  goes to the account's own spelling of its address, which the recipient row
  records, whatever spelling or merge its handle has, or is not sent at all
  when a merge it was written under is reverted before its delivery.
  `SignInLinkManager.issue` and `redeem` and the backend's `authenticate` hide
  their locals from an error report (bare `sensitive_variables`); the mutations
  carry no mark, since the schema logs their unexpected errors with no
  traceback. The addon now requires `angee-messaging`,
  `angee-messaging-templates` and `angee-parties`, so a host that enables it
  enables them and what they require, the brand kit among it. A link is offered
  where base's `configured_public_origin()` gives an origin and
  `Channel.objects.system_mail_configured()` holds (messaging's System mail), no
  longer wherever a default mailer exists, and its refusal names no setting;
  a system channel missing or paused, or the template missing, is refused in band
  with nothing written (`SYSTEM_CHANNEL_MISSING`, `OUTBOUND_EMAIL_CHANNEL_MISSING`,
  `template_missing`). `sent_at` means recorded and queued: a link whose delivery
  later fails, or drops mid-send and stays uncertain, still replaces the link
  before it. The fragment's comment now says the action's holders read the
  recorded link on the system channel (revision 3). **Upgrade:** provision loads
  the template rows (the `install` tier of `resources load`) and syncs the
  fragment at revision 3; links are offered once system mail is configured
  (messaging's README, System mail). No migration.
- `@angee/ui`, `@angee/app`: **Changed contract.** The keyboard focus ring is
  Tailwind's ring layer, and forced-colours mode shows it. `focus-ring` and
  `focus-ring-danger` (`styles/index.css`) write Tailwind's ring variable, so
  the one composed `box-shadow` holds the ring beside the element's own
  `shadow-*` elevation: a focused pill tab, pressed segmented toggle, drawer
  rail tab, toast, block-card link, interactive card or collection card frame
  keeps its elevation and shows the ring. In forced-colours mode, where the
  browser drops every `box-shadow` and in the last release no control that
  draws the ring showed focus (controls with their own outline or border, such
  as the calendar's buttons, did), every control that draws the ring shows a
  2px outline in the system's colour; the outline is declared for that mode
  only. An open tab panel shows the ring on keyboard focus. The ring's colour,
  width and offset are the theme's `--ring` and `--ring-danger`, unchanged.
  An elevation token is a shadow, never `none`: a layer that is not a shadow
  voids the composed `box-shadow`, ring included, so "no elevation" is
  `0 0 #0000` (Ledger and the flat elevation choice). The theme contract
  (`theme/runtime.mjs`) holds elevations, `--ring` and `--ring-danger` to fixed
  shadow forms with one exported judge, `isShadowList`, which the theme matrix
  test also uses, and the composer refuses a theme stylesheet whose text
  declares an `--elevation-*` property, names one in `@property`, or holds a backslash.
  `shadow-none` clears an element's own shadow, never the ring: a ring is
  removed with `ring-0` and `outline-none` under a selector that outranks the
  ring's state variant, as the form's editable fields do for an input,
  textarea or button directly inside them and the data-attribute read-only
  path does. The public token-name list (`@angee/ui/tokens`) leaves out
  Tailwind's own `--tw-*` variables, so it is unchanged.
- **Testing.** Framework and consumer pull requests select pytest files from
  their checked checkout. The selector uses native app dependencies and retains
  shared test inputs, profile readers and conservative fallbacks. Framework addons
  can declare an isolated host with an addon-local `pytest.ini`.
  `python -m angee.base.testing.host angee.<addon>` emits concrete models for the
  addon's native closure and runs its tests with native pytest discovery. Uom has
  moved to this host, and its test-only concrete model copies are removed.
  `angee.iam.testing.create_user` owns the shared user helper and
  `tests.conftest` re-exports it. See [checks](docs/checks.md#what-ci-actually-runs).
- `angee.iam`: **Changed behaviour.** `angee.iam.permissions.is_platform_admin(user)`
  answers for `user`. It checked the ambient REBAC actor instead, so asking about
  someone else returned the current actor's answer, and asking outside any actor
  (a worker, a mail bridge) returned `False` even for an administrator. It now
  checks `user`'s own effective membership of the platform-admin role
  (`REBAC_UNIVERSAL_ADMIN_ROLE`), under any actor and inside a system context; an
  anonymous user or `None` is still never an administrator. The framework's
  callers (the platform-admin GraphQL gate, IAM's role and grant catalogues,
  integrate's implementation choices and the profiling hook) pass the request's
  own user, so their answers are unchanged. New
  `angee.iam.roles.platform_admin_holders()` lists the user ids holding the role
  in the shape of `protected_account_holders()`: every path REBAC's subject lookup
  follows, `None` when every user holds it, empty when no role is configured.
  **Upgrade:** a caller that passed one user while relying on the answer for the
  ambient actor now gets that user's answer; pass the actor it means
  (`get_current_user(info)` in a resolver), or ask
  `angee.iam.permissions.current_actor_has_role(role)` about the ambient actor.
  Code that spelled `platform_admin_role()` with `subject_has_role` or a subject
  lookup to read someone else's membership or the role's holders can call
  `is_platform_admin` or `platform_admin_holders()`.

- Framework images: `django-angee-base` and `django-angee` build on the CPython
  release `.python-version` pins, `python:3.14.9-slim`. The Dockerfile's
  `PYTHON_VERSION` default stayed `3.14`, a tag that now carries 3.14.10, while the
  dependency stage's `uv sync` reads the pin and never downloads an interpreter, so
  every image build since the pin failed with `No interpreter found for Python
  3.14.9` and no framework image was published. The default names the pin, and the
  static tier's runtime image tests refuse a Dockerfile whose default differs from
  `.python-version`: a pin change edits both. Docker rebuilds only the current
  patch release's tags, so the base stage first upgrades the Debian packages of
  `python:3.14.9-slim`'s last build (2026-10-21) when it builds.

- CI: a pull request that changes `.python-version` runs the whole SQLite suite on
  the interpreter it pins. The changed-path selection did not count the pin among
  the inputs every test reads, so a pin change alone started no SQLite shard,
  although the pin exists for the SQLite library that suite needs.

- **Message templates render, on Django's template engine.**
  - **What renders.** `MessageTemplate.render(values, *, kit=None)` returns a
    `RenderedMessage` (`subject`, `preheader`, `html`, `plain_text`,
    `language`, and `direction`, a `TextDirection` the HTML's `dir` says, for
    showing the text outside the HTML): the subject and preheader on one line each, the
    HTML body with every value escaped, and the plain-text body rendered from
    the rows' text forms, never scraped from the HTML. Rows render on a
    standalone, restricted
    Django engine (`MessageTemplateEngine` in `angee.messaging_templates.engine`)
    whose one library allows the tags `if`, `for`, `with`, `comment`, `block`,
    `include`, `extends` and `templatetag` and fourteen filters, `url` among them;
    anything else fails to compile. A template names its layout in its `layout`
    column and never writes `extends` or `block`; blocks and parts are included
    by name with `{% include "…" with … only %}`. A Markdown row goes through
    markdown-it first, with raw HTML off, its template code kept whole. Each pass
    runs in the row's language, with `dir` from Django's
    `translation.get_language_bidi()`, and inside a `RenderBudget` (500 loop or
    include renders, 200,000 characters of loop output, 500,000 characters of
    filter input; a tenth of that for the subject and preheader). The walk
    renders itself (`TemplateWalk.render`); the result types
    (`RenderedMessage`, `TemplatePreview`, `TemplateWarning`) live in
    `angee.messaging_templates.walker`.
  - **What is refused.** `TemplateWalker` (`angee.messaging_templates.walker`)
    walks a row and every row it reaches and refuses what may not render safely:
    oversized sources and lines, literals holding `<`, `>` or `"`, costly or
    unsafe filter use, template code the Markdown pass would not keep whole, HTML
    a mail may not carry, reads no row declares, include cycles and the walk's
    bounds. Every list a row or a value varies along is closed, and the addon
    README's table names each with its owner and test: the tags and filters; a
    markup filter (`linebreaksbr`) as the last filter of a printed value, no
    other filter's result marked safe; one strict HTML spelling every reader
    tokenises alike (`SpellingRule` in `angee.messaging_templates.html_checks`);
    the elements (`MAIL_ELEMENTS`) and attributes (`MAIL_ATTRIBUTES`) a mail is
    written with, Office's settings inside a layout's Outlook comment alone; the
    places a value sits; a link `url` gives (an absolute `https`, `http`,
    `mailto` or `tel` link, an `https` or `http` one to a named host with no
    userinfo) and one an author writes (that, a `#fragment`, a `cid:` image, an
    `sms:` or `webcal:` link); the one character set, `utf-8`; no control
    character in a row's text, a carriage return written as a newline by
    every save, and none in a value, which drops them with the bidirectional
    overrides and isolates; `dir` and `lang` set by the engine alone; a `<title>`
    holding outputs and notes, no tag; end tags held to the element list; link
    attributes on the elements they link on; at most ten operators in a
    condition, each a node; every form capped straight after the Markdown pass,
    and the walk stopped at the tree's caps as it gathers rows. A rendered subject
    and preheader break every encoded-word opener (`=?charset?b?` or `?q?`), so a
    mail library stores the subject exactly as rendered. `clean()` refuses
    with a `ValidationError` whatever a column cannot store: a lone surrogate,
    a NUL, a value nested over 64 levels, NaN, an infinity, a number over 4,300
    digits, `None` where the column is not null; and a template with no layout,
    under `layout`. A walk also stops once what its rows' checks read passes
    600,000 characters of forms or 4,000 spans, comments included, fetches no
    row past the include depth a tree reaches, counts each level from its rows'
    lengths before it reads their text and their `variables` (never their
    description or sample), the variables against 100,000 characters, and
    on a save resolves a level's include targets in one query. A Markdown row's
    link and image labels may
    make the pass scan at most 50,000 characters, and no row holds an opener
    that opens no template code. A layout alone
    writes the doctype and Outlook's conditional comments, static and balanced,
    their markup checked. A Markdown link takes its label and its target from
    values (`[{{ label }}]({{ link }})`). It runs from `clean()` when what a row
    renders changed (`MessageTemplate.validate_source()`), after every resource
    load, and before every render. `TemplateWalk.prepare(values)` drops
    undeclared keys, refuses a required value missing or null, fills every
    declared path and parses ISO dates read through `date`; a path printed with a
    time takes an aware `datetime`. It costs a constant per declared path per
    value, and drops the control characters from every string. A render raises
    `ValidationError` and nothing else, every item carrying its code in
    `error_list` (`invalid_values`, `message_template_refused`,
    `render_budget`, `subject_too_long`, `no_brand_kit`, and `render_failed`
    for a failure nobody foresaw, logged with its traceback first).
  - **Preview.** `MessageTemplate.preview(*, kit=None, patch=None)` renders a
    row's `sample` (a layout around a fixed body, a block or part alone) and
    returns a `TemplatePreview` with `TemplateWarning`s: the subject or preheader
    length, unused variables, a missing stop link, an empty plain-text body, the
    size, or a render error, one for each refusal, naming its column
    (`TemplateWarning.field`). With a `patch` of edited columns it previews the row
    as that patch would save: `write` is asked as well as `preview`, and what the
    save's gates ask of the columns it edits (`write__<field>` included), before
    anything is copied or walked; the copy is validated as the save validates it,
    refused for what the save refuses (`save_refused`, apart from the render's
    `render_error`), and never saved. The console's
    `message_template_preview(template, brand_kit, patch)` read returns it to
    callers holding the new `preview` permission (platform admins;
    `messaging_templates/message_template` revision 2); `patch` is the resource's
    `message_templates_set_input`, decoded as the update decodes it
    (`MessageTemplateWriteBackend.patch_values`), and a warning's `field` is the
    column the update reports a refusal under.
  - **Shipped rows.** The addon's install tier ships the `base` layout, the
    `header`, `footer`, `button`, `quote` and `record_card` blocks and the
    `greeting`, `ignore_notice` and `signature` parts; the layout carries the
    Outlook DPI setting, font override and 600-wide ghost table. A block or part
    other rows include can no longer be deleted while its key would stop
    resolving. A baseline is walked among shipped rows, so a shipped defect fails
    its load; a refusal reached only through a deployment's override or own row
    is logged as a warning on `angee.messaging_templates.models`, the load
    completes, and that shipped row refuses at render until the deployment's row
    is fixed.
  - **Dependencies.** `angee-messaging-templates` requires `angee-brandkit` and
    `markdown-it-py` below 5. The dev group gains `html5lib`, a test-only reader
    of HTML as a browser reads it.
  - **Upgrade.** Synchronize the permission schema (`rebac sync`), load the
    install tier (`resources load`), and regenerate the console schema and its
    codegen. No migration: no column changed. Existing rows are walked when they
    render, and when their source, forms, variables or layout are next edited.
- `@angee/ui`, `@angee/metadata`: **Changed API.** A list header shows a sort
  only for the key its rows visibly follow, the first of the order's keys that
  its groups do not share. A declared or default order's later keys only break
  ties, and each of them that has a column showed as sorted: a list grouped by
  kind and ordered by kind, key and language showed "Language, ascending" over
  rows not in language order, and the first press on that header sorted it
  descending. That header now shows "not sorted", and its first press sorts it
  in its first direction as the only key the rows then follow, decided from the
  list's live order when pressed. A key a group's records share shows its groups' direction
  instead (the entry at the top of this section):
  the field grouped by its whole value (a `Date` by day included) and a
  grouped relation's members, which the new `GroupAxis.shares` in
  `@angee/metadata` answers; each list's table carries its group axes as
  `meta.groupAxes`. A grouping column's press turns its groups, in the browser
  and on the server, and keeps the order their records follow.
  The list's order still holds every key: every read asks for each key and a
  list sorted in the browser keeps its tie-breakers. A tie-breaker press keeps
  the grouping key behind the pressed one and drops the rest, and the groups
  keep their order (the entry "one rule for every press").
  `ariaSortForColumn` is removed from
  `@angee/ui/views/resource-view-list-body`; a custom header renders its cells
  with `ListHeaderCell` from the same entry, which sets `aria-sort` on the one
  header of the key the rows follow, "none" on a grouping column, whose sort
  button shows its groups' direction (on a table of your own, set
  `meta.groupAxes` for it). `@angee/ui` augments TanStack's
  `TableMeta` with the optional `groupAxes`: a program that passes `meta` to a
  table of its own declares its keys by augmenting `TableMeta` too.
- `@angee/ui`: A relation field's `relationEdit: null`, and a related row held
  as its value, are honoured by every relation control a descriptor field
  renders through. The dialogs' own relation control passed the picker
  neither the opt-out nor a known option, so a dialog still offered Edit and
  read a record it had been given. An action's relation argument
  (`ActionRelationArg`) can declare the opt-out; it still holds a bare id, so
  its record is read for its label. A registered widget's `field` now carries
  `relationEdit` (declared on `FieldPresentation`) from a form, a dialog and a
  line's cell, and the party picker and the calendar picker pass it on.
  `relationSelectedOption` returns `undefined` when the row's label path reads
  `undefined`, so a relation value such as `{ id }` is read for its label
  instead of showing its raw id; a member held as `null` or blank still labels
  the option by its id. A form spec cannot declare the opt-out.
- `@angee/ui`, `@angee/refine`, `@angee/app`: **Changed API.** A write from a
  dialog or a composer is safe to retry. `useIdempotencyKeys()` (beside
  `createClientKey`) keeps one idempotency key per draft, named by its scope,
  for the app runtime: minted at the draft's first attempt and kept, whatever
  an error says, until a confirmed answer ends it; the server replays the same
  content, and answers `CREATION_KEY_CONFLICT` for other content under the
  spent key, after which the draft's next send starts a new draft and the
  caller only says what happened. A draft with an attempt lost or on its way is
  never given up. Forgotten on a change of signed-in person, never persisted
  (a retry writes once from this page only). The record form's create (its ref
  is gone), chatter's post, knowledge's note and vault clone, the project from
  a template, the dashboards' create and duplicate (which minted a new key per
  attempt, so a retried lost answer made two) and the workflow start sit on it;
  `MutationDialog` and actions take `idempotencyScope`, and a keyed dialog's
  submission takes its key as a required `string`. One draft scope belongs to
  one surface at a time (`useIdempotencyDraftOwner`, failing in development
  when two hold one), and a create form names its draft under the form or
  relation dialog hosting it (`useDraftScope`), so a create opened from another
  form never shares its key.
  `errorFromAuthoredEnvelope` throws an `AuthoredEnvelopeError` with the
  envelope's `code`, and a bounded transport error keeps `response.errors` only
  when the server answered with a GraphQL errors list. `DialogForm` takes `pending` (no dismissal while a submission runs) and
  `dirty` (a dismissal asks first, with the shared unsaved-changes question),
  and it asks before a route move while it holds either (saying it is still
  sending while it is), with `holdsWork` saying no once an accepted submit
  moves on; Close and Cancel stay focusable and say why while it sends.
  `ActionFormDialog` drops its own guard for it, and every `MutationDialog` and
  typed-args action dialog behaves so. An answer that lands after a dialog went
  away is still reported (`useLateAnswerReport`, reading refine's
  `failedWriteOutcome`, exported for any surface whose answer can land after
  it is gone). `MessageActions` shows on a coarse pointer. The
  unsaved-changes guard takes `leaves` in place of `allowSearchChanges`.
  **Upgrade:** `allowSearchChanges: true` becomes `leaves: pathnameChanges`;
  every surface the unsaved-changes guard protects (a `DialogForm` given
  `dirty` as it opens, so both form dialogs; `FormView`; a page guarding its
  own edits) renders under the app's router and `ModalsHost`, and without the
  router throws at render
  `useUnsavedChangesNavigationGuard must be used under the app's router.`, so a
  test or a story provides both through the shared providers below;
  `createUiTestProviders` and `ShellPageTestProviders` render
  one app shell (`AppShellTestProviders`, from the runner-free
  `@angee/ui/testing/shell`), which provides `ModalsHost`;
  `ShellPageTestProviders` renders under a memory router unless one is already
  above, and `createUiTestProviders` takes `router`; a keyed dialog's
  submission drops any assertion of its key.
- `angee.workflows`: **Changed behaviour.** A start that reuses a request key
  for a different request (a manual start, or a step's child or continuation
  start) raises `CreationKeyConflict`, as the other keyed creates do, rather
  than a `ValidationError`: the GraphQL start answers `CREATION_KEY_CONFLICT`,
  so a client holding the spent key starts a new request. A trigger admission
  still records the refusal on its event. **Upgrade:** code that catches
  `ValidationError` around a workflow start, to settle a concurrent first start
  under one request key, catches `CreationKeyConflict`
  (`angee.provenance.contrib.angee.exceptions`) instead.
- `angee.base`, `angee.graphql`, `angee.webforms`: **Changed behaviour.** A
  JSON value Angee accepts keeps two bounds, `MAX_JSON_DEPTH` (64) and
  `MAX_JSON_MEMBERS` (1,000,000) in `angee.base.serialization`, and no setting
  raises them. The depth bound counts how many arrays and objects enclose a
  member, an object's value or an array's item. The member bound counts every
  member at every level as an expanding walk meets them, so a container reached
  through several references, such as a variable a literal repeats, counts once
  for each. `json_bound_violation` measures both with an explicit stack and
  measures each distinct container once, so neither nesting nor shared
  references make it recurse or repeat its work.
  - Every schema `GraphQLSchemas` builds maps Strawberry's `JSON` scalar to
    `JSON_SCALAR`, which refuses a variable or literal past either bound as
    `BAD_USER_INPUT` while the request is coerced, before any resolver,
    permission check or query runs; a literal's refusal names its location.
    Output and the printed SDL are Strawberry's own.
  - A JSON literal cannot embed a variable: `view: [$v]` or `config: {a: $v}`
    at a `JSON` position is refused as `BAD_USER_INPUT`, located at the
    variable, with "pass the whole value as a variable". A literal is coerced
    once for each field that carries it, so an embedded variable was measured
    (and later expanded) once per aliased field; a whole `$v` is coerced once
    per operation, however many fields carry it. No document the framework,
    its packages, examples, arp, the bridges or the MCP tools write embeds one.
  - `validation_issues` refuses a value past either bound under `__all__`, and
    `validate` raises its `ValidationError`, before a JSON Schema keyword walks
    the value, so a public web form submission whose answers nest too deeply is
    refused as `invalid_submission`.
  - `validate` holds values the server produces to the same bounds: a step
    output checked against its schema (an `await_run` step's child output) and
    an extraction result checked against its retained schema. Such a value past
    either bound now fails validation, where it used to validate, or to crash
    with `RecursionError` past about 600 levels. The largest they produce sit far
    inside: an awaited child in a shipped workflow returns a review, decision
    or identity step's typed output of tens of members, and an extraction result
    is capped by its inference's output limit of 32,768 tokens, at most about
    33,000 members.
  - What it closes: a caller who was not signed in could fail a GraphQL save
    with an `INTERNAL` error, before its permission check, by sending a value
    nested about a thousand levels deep (strawberry-django-hasura's input
    reduction recursed through nested arrays, and Django's `JSONField` check
    through nested objects, deeper still), or keep it busy for seconds by
    repeating one large variable inside a literal; and a 4 KB web form
    submission with answers nested about 600 levels deep failed in JSON
    Schema's `uniqueItems`.
  - The margins: the deepest value an addon accepts, a dashboard snapshot whose
    widget filter uses all ten of its logical levels, nests 28. The largest an
    addon's own caps admit, a web form definition of 200 questions with 200
    two-language choices each, holds about 200,000 members and fills Django's
    default 2.5 MiB request body, in which a tree holds at most 1,310,720. A
    host that raises `DATA_UPLOAD_MAX_MEMORY_SIZE` meets the member bound all
    the same, and no setting raises it. A resource condition keeps its own
    depth bound of 12, measured by the same walk.
  - A request body, WebSocket message or ACP record nested deeper than
    `MAX_JSON_DOCUMENT_DEPTH` (128) is malformed JSON on every machine,
    through `decode_json` in `angee.base.serialization`: the GraphQL view
    answers Strawberry's own 400, a refused view-as preview still answers its
    403, the GraphQL WebSocket closes with Strawberry's 4400, anonymous
    ingress refuses it as `invalid_request`, and an agent's ACP WebSocket
    skips the record as invalid JSON. Before, only the decoder's own limit
    stood in the way, and on Python 3.14 it follows the thread's C stack (some
    60,000 levels on a macOS main thread, 100,000 and more on GitHub's Linux
    runners): past it, the decoder raised an uncaught `RecursionError`; within
    it, the document reached the recursive walks behind the decoder. A
    document too deep for a small thread's stack is malformed JSON too.
  - The document bound admits every value the value bound admits. The deepest
    envelope, a graphql-transport-ws message carrying a nested insert's line
    field, encloses a value in 7 arrays and objects, so 71 is the least such
    bound; a GraphQL HTTP body encloses one in 6, an ACP record its view
    context in 4, and an ingress body its fields in 1. The rest of 128 leaves
    an envelope room to grow and keeps graphql-core's input coercion and
    strawberry-django-hasura's input reduction far inside Python's recursion
    limit. `json_bound_violation` measures it, without the member bound.
  - `angee.integrate` decodes a pasted key file and a vendor's error body
    through `decode_json` as well: a key file nested past the document bound
    is refused as "Paste the provider's JSON key file.", and a refusal keeps
    no body nested past it.
  - Follow-up: strawberry-django-hasura's `input_to_dict` still recurses
    through nested lists and expands shared references; bounding it belongs to
    that library's own release.
- `angee.appearance_integrate`: **Changed behaviour.** Website appearance
  analysis refuses a caller who is not signed in with `UNAUTHENTICATED`, as its
  signed-in contract states. It refused only a request with no actor at all, so
  the anonymous actor REBAC gives an unauthenticated request was admitted: it
  could make the server fetch outside URLs, and every anonymous caller spent
  one shared rate window. It now spends neither the rate window nor a request,
  and the refusal is REBAC's `MissingActorError`, which the GraphQL schema
  answers as it answers any missing actor: `Authentication required.` with
  `UNAUTHENTICATED`.
- **Emailed sign-in links: the new addon `angee.iam_messaging`.** The emailed,
  single-use sign-in link leaves base IAM for its own addon, with everything
  about it: `SignInLink` and its manager, the `UserSignInLinks` donor that adds
  `issue_sign_in_link` to IAM's account actions, `SignInLinkBackend` and
  `sign_in_credentials` (`angee.iam_messaging.auth`), the `redeem_sign_in_link`
  and `issue_user_sign_in_link` mutations (names and arguments kept), the public
  `/sign-in-link` route (now `iam_messaging.sign-in-link`, path and fragment key
  kept), the Send sign-in link action, its copy (namespace `iam_messaging`) and
  the document, now `IamMessagingRedeemSignInLink`. The permission
  `auth/user#issue_sign_in_link` is the addon's own declaration
  (`permissions.extends.zed`); IAM's Zed (revision 32) names no link action.
  Platform administrators send links, and for now no other role can be given the
  action: the permission merge lets other fragments add arms only to the
  permissions a resource type's owner declares, so a consumer's
  `issue_sign_in_link` arm is refused, where on main it could join IAM's. The
  addon joins the template's `full` profile; a host without it, the `base`
  profile included, offers and redeems no sign-in link. A link's session records
  IAM's `SESSION_BACKEND`, so it survives the addon being removed. Settings are
  `ANGEE_IAM_MESSAGING_SIGN_IN_LINK_TTL` and
  `ANGEE_IAM_MESSAGING_SIGN_IN_LINK_COOLDOWN`, and the digests are keyed by new
  salts. `angee.iam.events.sign_in_link_sent`, which had no receiver, is removed.
  **Upgrade:** `SignInLink` moves to `angee.iam_messaging` with its own table
  (`iam_messaging_signinlink`) and was in no release, so no migration template
  ships.
  - Every host that tracks main deletes the old rows, whether or not it keeps
    emailed sign-in links; one that keeps them adds `angee.iam_messaging` to
    `INSTALLED_APPS` and composes first. Before it runs `makemigrations`, and
    before it runs `migrate` with what that writes, it deletes them on every
    database it deploys to: `DELETE FROM iam_signinlink;` in `manage.py dbshell`
    (`--database <alias>` for each other alias), the same statement on SQLite
    and PostgreSQL. `makemigrations` then writes IAM's `DeleteModel("SignInLink")`
    and, with the addon, its initial migration. After migrating, the host
    provisions, which syncs the permissions: IAM's schema at revision 32 and,
    with the addon, its fragment at revision 3.
  - Until the rows are gone, both commands refuse, on django-compose
    0.1.0.dev14, which the framework requires since the composer upgrade below:
    - `makemigrations`, on the databases of the environment that authors the
      migration: "unsafe autodetected drop: iam.signinlink: iam_signinlink.*
      holds data in N rows on 'default'. To proceed, declare a reviewed cutover
      migration before native makemigrations." (0.1.0.dev13 said the same, its
      last sentence "Declare a reviewed cutover migration before native
      makemigrations.")
    - `migrate`, and so `provision`, on a database that still holds links when a
      migration authored where none were drops their table: "unsafe migration
      drop: iam.0002_delete_signinlink (Delete model SignInLink): iam.signinlink:
      iam_signinlink.* holds data in N rows on 'default'. Nothing was migrated.
      To proceed, keep the storage, or move its data and declare the drop in
      that migration of the project's history with
      django_compose.operations.IntendedRemoveField or IntendedDeleteModel."
      Nothing was applied, the addon's initial migration included. Delete the
      rows on that database and run `migrate` (or `provision`) again; the links
      cannot move, so declaring the drop loses them the same way. On a stack, a
      refused `provision` holds Django stopped until the rows are deleted. Under
      0.1.0.dev13 that `migrate` dropped the table without a word.
  - This move and the composer upgrade to django-compose 0.1.0.dev14 are both
    under this heading, so the framework release that brings either brings both.
  - Such a host loses the links already sent (they stop working; send them
    again), the record of who was sent a link, and every session a link opened
    (it named `angee.iam.auth.SignInLinkBackend`, which no longer exists; those
    people sign in again).
  - The stale `iam.signinlink` content type can be removed with
    `manage.py remove_stale_contenttypes`, which also deletes that model's
    `auth.Permission` rows; it lists what it deletes and asks first.
  - Projects that author `AUTHENTICATION_BACKENDS` replace
    `angee.iam.auth.SignInLinkBackend` with
    `angee.iam_messaging.auth.SignInLinkBackend`. Until they do, every sign-in
    raises, a password's included, as does every request that carries a
    session a link opened before the upgrade; start-up reports
    `angee.iam.E006`, which names the entry.
  - Settings `ANGEE_IAM_SIGN_IN_LINK_*` become `ANGEE_IAM_MESSAGING_SIGN_IN_LINK_*`.
- `angee.base`: `check_sealed_permissions(app_label, seals, check_id, hint)` takes the
  seal's own remedy, which a refused fragment's error carries; it no longer gives every
  seal one hint that names a record's own read. Messaging's `messaging.E003` and
  storage's `storage.E001` keep that hint, `angee.iam.E004` names its two union points,
  and `angee.iam.E001`, `angee.iam.E003` and `integrate.E001` say their arm is dropped.
  **Upgrade:** an owner that binds the check with `functools.partial` passes its hint.
- `angee.iam`, `@angee/iam`: **Changed behaviour.** IAM's account actions are an
  open set another addon extends: `User.account_actions()` names the actions
  `account_actions` offers, in offer order, and it and
  `User.account_action_blockers` (now a classmethod) are extended through
  `super()`; a contributed action runs under `User.lock_for_account_action`, the
  private `_lock_for_account_action` made public, and meets IAM's person-kind
  and protected-account blockers before its own, whatever its hook returns:
  `angee.iam.models.account_action_refusals` puts them first, and no override
  drops them. `account_actions` is
  typed by one enum of the composed actions, built when the schema is by the
  permissions builder (`angee.graphql.capabilities.permission_enum`, the private
  `_permission_enum` made public beside `permissions_field`)
  and named after its members (`Permissions_10_set_active_…`): its values are the
  actions' Zed permission names (`issue_password`), where the fixed
  `UserAccountAction` enum serialized member names (`ISSUE_PASSWORD`). That enum
  leaves the console and public schemas, and the web's TypeScript type
  `UserAccountAction` goes. `offersAccountAction` compares
  names exactly, and `@angee/iam` exports `AccountActionBar` and
  `ACCOUNT_ACTION_FIELDS` for a contributed action's `iam.User#actions-menu` child;
  `useIssueSignInLinkAction` is no longer exported. The disclosures
  `auth/user#active_account` and `#nonstaff_account` derive from the union points
  `active_account_granted` and `nonstaff_account_granted`, which a fragment's
  action extends; IAM seals the disclosures (`angee.iam.E004`). Start-up refuses
  a composed account action offered twice or not declared on `auth/user`
  (`angee.iam.E005`), and one whose `AUTHENTICATION_BACKENDS` lists a path that
  does not import or leaves out `SESSION_BACKEND` (`angee.iam.E006`). A credential
  backend names the account it signs in under `angee.iam.auth.SIGN_IN_ACCOUNT`
  (`sign_in_account`) and marks a genuine but spent credential with
  `angee.iam.auth.mark_spent_credential`; `AXES_WHITELIST_CALLABLE` is
  `angee.iam.auth.spent_credential`, which replaces `spent_sign_in_link`.
  `angee.iam.auth.SESSION_BACKEND` names the backend every session records; the
  OIDC addon binds it, and `angee.iam_integrate_oidc.identity.SESSION_AUTH_BACKEND`
  is removed. **Upgrade:** an enum stays, now composed from the open set: a client
  that compares `account_actions` values with the old enum's upper-case names
  compares the permission names, and one typed by `UserAccountAction` reads the
  field's composed type; a host regenerates its schemas and `@angee/gql`. A project that sets `AXES_WHITELIST_CALLABLE` to
  `angee.iam.auth.spent_sign_in_link` names `spent_credential`.
- `angee.base`: **Changed behaviour.** A `DATABASE_URL` whose libpq `options`
  carry other server settings now connects with JIT off too:
  `angee.base.conf.disable_jit` puts `-c jit=off` before those options, where
  the URL's options used to replace it and leave JIT at the server's default.
  For example, `-c lock_timeout=1234` becomes `-c jit=off -c lock_timeout=1234`.
  PostgreSQL applies the last setting, so a `jit` the URL sets itself still
  wins, and a URL with no options still connects with `-c jit=off`. PostGIS URLs
  (`postgis://`, `prometheus_postgis://`) now get the JIT setting and
  `ANGEE_DB_POOL` too: one set of the PostgreSQL engines django-environ selects
  replaces two `"postgresql" in ENGINE` checks. The test settings compose the
  same rule, so the PostgreSQL CI lane's sessions now run with JIT off, as
  deployed ones do. A hand-written `DATABASES` entry opts in by calling
  `disable_jit`, which recognises only those four engines; a custom backend
  path gets no setting. `PGOPTIONS` stays ignored on the connections built from
  `DATABASE_URL`, because they always pass `options`; a hand-written `DATABASES`
  entry without `options` still uses it. A direct client such as psql or
  `dbshell` still gets the server's default; a diagnostic runs `SET jit = off`
  first, or `PGOPTIONS='-c jit=off' manage.py dbshell`. **Upgrade:** nothing,
  unless a deployment relied on URL options to leave JIT on; it now adds
  `-c jit=on` to them. A PostGIS deployment with `ANGEE_DB_POOL` set now gets
  the pool.
- `angee.base`: an implementation key, the value an `ImplClassField` holds,
  pickles. Its choices enum is built at run time, so no module holds it by name
  and pickle refused it (`PicklingError: Can't pickle <enum '…Impl'>`): Django's
  query pickling failed for any filter on such a field, and so did a REBAC
  permission whose compiled statement filters on one; so did any row loaded from
  the database, which holds its key as that member. A key now pickles as its
  registry setting, its key set and its value, and unpickles without reading
  settings: as that very member in any process with the same key set; elsewhere
  as a member that equals its key, which the field maps onto its own. Upgrade:
  nothing.
- `angee.parties`: **Changed behaviour.** An email handle is one address whatever
  its letter case or domain spelling. A handle has a spelling key,
  `Handle.spelling_key` (`Handle.spelling_key_of(platform, value)`: an email
  address trimmed of ASCII whitespace, its local part lower-cased but for a
  non-ASCII character whose lower case would be ASCII or of another length,
  which is kept (`normalize_local_part` in `angee.base.email_addresses`), not case-folded, its domain in one
  Unicode spelling of those the email backend sends as one, so a punycode label and its Unicode,
  NFD and NFC, full-width letters and their ASCII, and `ß` and `ss` are one
  domain (`Handle.normalize_email_domain` takes each label through the
  standard library's IDNA 2003 codec and keeps one it cannot read, such as
  `xn--strae-oqa`, as typed); `""` on every other platform, where the value
  itself is the address, and for a value with no `@`, which is no address), and a live
  email handle is unique by it (`uq_handle_spelling_key`;
  `ix_handle_spelling_key` serves the lookup of merged-away rows).
  `HandleManager.find_identities`, and so `find_identity`, `upsert`,
  `claim_control` and every compose, calendar and sync lookup, lands an email
  address on the row owning its exact value, else on the live handle owning its
  spelling key, else on the survivor of the oldest merged-away row owning it;
  the handle keeps the spelling first written as its `value`, what a message to
  it shows (a compose's recipient is mailed at the spelling it was given, above). A save that would keep a second live handle of an address
  (an insert, a history revert, a resource load, a rewrite behind an
  `external_id`) is refused before it writes with
  `angee.parties.managers.ValueOwned`, a `ValidationError` on `value`
  (`Handle.value_owner`); `upsert` and `reidentify` land where that owner is.
  `upsert` no longer writes a key on a hit, and behind a matched `external_id`
  it no longer rewrites `value` for another letter case or domain spelling of
  the row's own address (`Handle.is_spelling_of`). The person-matching key
  (`Handle.normalize_value`, stored as `normalized_value`) finds and suggests a
  person; a provider's alias (a Gmail dot or plus-tag) stays a handle of its
  own, though that key still picks the handle an alias lands on at two sites
  open for a ruling (a directory adoption's through-handle, a claimant's email
  handle). Its outputs change only for an email value whose domain carries
  surrounding whitespace (`a.b@ gmail.com` is now `ab@gmail.com`) and for the
  domain spellings above. A person's merge of handles (`Handle.validate_merge`)
  compares that key as the rule computes it from each value, so a row the key
  repair has not reached compares as it will, and two phone handles whose
  numbers the rule reads only as their digits (`Handle.is_fallback_key`:
  `1-800-FLOWERS` and `1-800-COLLECT` are both `1800`) are two addresses, which
  only a contact administrator merges. `Handle.NORMALIZATION_VERSION` is 3: this rule,
  with three amendments made before any release carries it (a domain whose spelling would
  be longer than a domain name can be kept as typed, an email local part lower-cased
  but for a non-ASCII character whose lower case would be ASCII or of another length,
  and an address and its domain trimmed of ASCII whitespace only), and version 3's
  final sigma (above). A consumer rule
  bound to an email handle now meets that handle for mail from every letter
  case and domain spelling of its address, and an account signing in with
  another letter case of a contact's address takes that handle as its own, as
  it already did for the exact spelling.
  `HandleManager.clean_identity` returns `None`; nothing read the key it
  returned.
  `renormalize_handles` folds each live email handle that spells the address
  of an older one into it (`KeyRepair.folded`) and reports a fold the merge
  refuses (`KeyRepair.refused`); its log lines are "Saved the keys of N
  handle(s) again.", "Folded N handle(s) into the older handle of the same
  address; each is kept as a redirect.", "N handle(s) spell an address another
  handle owns and could not be folded; the log names each and why." and "The
  keys of N handle(s) could not be saved; ...". **Upgrade:**
  - A host whose own resource files seed two spellings of one email address
    changes them first: that load is now refused and the provision stops.
  - After compose, run `uv run --no-sync python manage.py makemigrations
    parties` and commit it: it adds `spelling_key` with a database default of
    `""` to the handle and its history table, the constraint and the index.
  - Before provisioning, count what will fold, on the new code, in
    `uv run --no-sync python manage.py shell` (it reads only `value`, so it
    runs before the column exists); it is an upper bound, since a refused fold
    cannot be predicted:

    ```python
    from collections import Counter
    from django.apps import apps
    Handle = apps.get_model("parties", "Handle")
    live = Handle._base_manager.filter(platform="email", merged_into__isnull=True)
    groups = Counter(Handle.spelling_key_of("email", value) for value in live.values_list("value", flat=True).iterator())
    print(sum(count - 1 for count in groups.values() if count > 1), "handle(s) will fold at most")
    ```

  - Provision with services held. The repair saves every handle once
    (`updated_at` stamped, one history version each) and folds each live
    email handle that spells the address of an older one into it, kept as a
    redirect. Afterwards there is one handle per address; messages and
    recipients stay on the handle they used, so a held message keeps its
    spelling; a contact's statements, calendar attendees and reactions on a
    folded handle move to the survivor; where two contacts held two
    spellings, one now holds the address and the same-person review proposes
    the two; a rule that confers nothing on a merge survivor stops applying
    to the folded handle; a two-way directory contact whose handle was folded
    is written back with the survivor's spelling on its next push. A fold the
    merge refuses (a seeded row, a row under an unfinished workflow run) is
    logged once per provision, its row left live and unkeyed and still found
    by its exact spelling.
  - A host that loaded the workflows demo keeps its former pair of spellings
    (`Directory-Contact@example.test` beside `directory-contact@example.test`;
    the demo now seeds a pair of phone spellings instead): both rows stay in
    the resource ledger, so the seeded-record merge guard refuses their fold,
    and each provision logs one warning naming both handles and reports
    `remaining` above zero. It ends when the resources owner's change for a
    removed row's ledger entry lands; nothing here works around it.
  - A step skipped: with no migration, every handle read and save fails, since
    each selects the missing column, the provision's key repair included; only
    the count above runs. Migrated but not provisioned, an exact spelling still
    lands on its old row, but a new spelling of an old, unkeyed address makes a
    second, keyed row of its own, which the next provision folds into the old
    one.
  - Rollback: deploy the older code; the column's database default admits its
    inserts, which stay unkeyed until this code's next provision keys and
    folds them. Leaving for good removes the column and the constraint with a
    reviewed migration.
  - No `rebac sync` and no SDL change.
- `angee.parties`, `angee.provenance`: **New field and reads; changed behaviour.**
  - **An organization's domain key.** `Organization.domain_key` is its domain in
    the one spelling the domain-spelling rule gives (`Handle.normalize_email_domain`,
    the rule a handle's keys read), written by the organization's save whenever
    the domain is (a save naming the key without the domain keys the domain the
    row stores), `""` for no domain, indexed once (`Meta.indexes`, none on
    history), and versioned in history beside the domain. The bulk paths write no
    key: a queryset `update` of the domain and a `bulk_update` naming it leave it
    until the provision repair. `Organization.domain_filter(domain)` is a `Q` for the
    organizations whose domain is `domain` in any spelling the rule joins;
    several may share one. The organization-domain suggestion
    (`PartyManager.suggest_for`) reads it, so an organization typed
    `straße.example` is suggested for `ada@strasse.example`, and one typed in
    NFD, in full-width letters or as `BÜCHER.example` for the plain spelling, on
    both databases; its pre-filter by the rule's spelling, its punycode and the
    address's own spelling is removed. A consumer that compared
    `Organization.domain` (`domain__iexact`) asks `Organization.domain_filter`.
    Matching by domain goes through the key; the `organizations` resource's
    filter, sort and group axes stay on the typed `Organization.domain`.
  - **Organizations sharing a domain are each suggested for review.** When an
    address's domain matches several organizations, `PartyManager.suggest_for`
    suggests each at `0.3`, the twins' weight for a competing party (below
    `Party.REVIEW_CONFIDENCE`), in primary-key order, where it suggested one at
    `0.4`, the most recently updated (`.first()` over the model's `-updated_at`).
    One matching organization is suggested at `0.4` as before. Each further
    organization costs one suggestion's statements.
  - **The handle rule's amendments.** The domain-spelling rule keeps as typed
    a name whose spelling would be longer than a domain name can be
    (`Handle.DOMAIN_NAME_LIMIT`, 253 characters: RFC 1034, as Django's
    `URLValidator` bounds a host name). A name of ligatures that each read as many
    letters (U+FDFA reads as 18) could otherwise key past the 512-character
    columns: an organization's save raised `DataError` on PostgreSQL, and a handle
    of such an address could not be stored. An email address's local part is
    lower-cased run by run (`normalize_local_part`, now in `angee.base.email_addresses`), but a
    non-ASCII character whose lower case would be ASCII or of another length is
    kept as typed, so no non-ASCII character turns into another mailbox's ASCII
    letter: the Kelvin sign (U+212A) is no `k`, so its address is never `kate@`'s
    handle, and `İ` stays `İ`, while `JOSÉ@` and `josé@`, `MÜLLER@` and
    `müller@` stay one handle each and the Angstrom and Ohm signs still fold onto
    `å` and `ω`. The kept characters are computed from `str.lower`, and a test
    pins today's two. `ΟΔΟΣ@` is `οδος@`, with the final sigma `str.lower` gives
    (version 3, above). An address and its domain are trimmed of ASCII whitespace
    only (`ADDRESS_WHITESPACE`, beside it, the one rule on both sides of the `@`): a
    value padded with a no-break or another non-ASCII space, at either end of the
    local part or of the domain, keeps the space in its spelling key and is a handle
    of its own, never the plain address's. Before the `@` it is no address
    (`Handle.is_email_address`); after it, it is one exactly when Django's domain
    rule reads the space as a letter (U+00A1 to U+FFFF), and an organization's domain
    padded so keys apart from the plain one too. The spelling key,
    and through it the person-matching key and `Handle.is_spelling_of`, read a
    local part only through `normalize_local_part`.
  - **An address's domain and the handles at a domain.** `Handle.domain_of(platform,
    value)` is an email address's domain in the rule's spelling (`""` off email
    or with no `@`); `HandleQuerySet.at_domain(domain)` is the email handles at a
    domain in any spelling. A consumer that split a stored key at its `@` asks them.
  - **Who is confirmed on an address.** `StatementQuerySet.confirmed()` is the
    applied statements whose stance is a confirmation (`Statement.CONFIRMED_STANCE`:
    a person's or a seed's preferred statement with a value). The mapping is the
    one statement of the stance: `confirm_statement` writes it and
    `Statement.is_confirmed` checks it of a row, which checks no status, so a
    confirmation that is not applied (a withdrawn one, say) is one as a row and
    is not in the scope.
    `Statement.DISMISSED_STANCE` does the same for a dismissal
    (`dismiss_statement`, `Statement.is_dismissed`, and parties' same-person read).
    `PartyQuerySet.confirmed_on(handles)` is the canonical parties confirmed on
    any of the handles: every confirmation, not only the party a handle
    resolves to, plus each handle's own confirmed party, in one query. It reads
    the confirmations structurally; the caller passes handles it may read and
    calls it on parties scoped as it needs.
  - **One walk for the key repairs.** `repair_keys` takes a key repair's rows in
    batches of `REPAIR_BATCH` (500), one transaction each, re-reads each under its
    row lock (`FOR NO KEY UPDATE`: neither repair writes a column a foreign key
    references, so a writer adding an address to a locked party no longer waits
    on the batch) and writes it in a savepoint of its own: a row whose write
    raises is rolled back, logged and counted in `failed`, and the rest are
    written. A repair is no edit: each writes its key columns alone, by a
    queryset update that records one version of the row in the run's changeset,
    and `updated_at`, which orders lists, no longer moves. The handle repair
    writes what the handle derives (`Handle.derived_keys`, what its save writes)
    and asks `Handle.value_owner` before it writes. A run that finds nothing
    stale writes nothing, not even its system elevation's audit row.
    `renormalize_handles` walks through it; `HandleManager.REPAIR_LIMIT`
    is now only the holder repair's default cap. The new provision repair
    `renormalize_organization_domains` (`OrganizationManager.renormalize_domains` on
    `Organization.objects`, a `PartyManager` of its own, so a host model
    inheriting `Organization` that declares its own manager derives it from
    `OrganizationManager`, where one from `PartyManager` fails the type check;
    also a command) walks through it too, reading every organization's domain and
    key and writing the key of each one whose key is not its domain's, on its
    most derived row; it returns a `KeyRepair`. It reads the whole table at every
    provision, which is what catches a queryset `update` of the domain: about
    2.5 seconds for 50,000 keyed organizations on PostgreSQL 17.
  - **Upgrade:** run `makemigrations` and commit it before the first
    provision: a host that provisions first fails on the missing column. It
    authors an `AddField` of `domain_key` on `organization` and on
    `historicalorganization` (and on the history model of any host model
    inheriting `Organization` with history), each with a database default of
    `""`, one `AddIndex` on the organization table (history tables get no
    index), and an `AlterModelManagers` on `organization` that runs no SQL
    (`Organization.objects` is an `OrganizationManager`). On PostgreSQL the column is added without a table rewrite, and the
    index is a plain `CREATE INDEX` in the migration's transaction, after the
    column's `ALTER TABLE`, so organizations are locked against writes (and,
    under that `ALTER TABLE`'s lock, reads) while it builds. Between the
    migration and the next provision every existing organization's key is `""`,
    so neither the suggestion nor a consumer's `domain_filter` finds an
    organization by domain; provision keys them all, writing one history version
    per organization and no `updated_at`, at about 14 statements a row (5,000
    rows took 446 seconds on a machine under load 44 to 51). The handle rule moves
    to version 3 (above), so a host already keyed at 2, by the unamended rule or
    not (one tracking main), has every handle's keys written again at its next
    provision, and an email handle whose domain reads to 254 to 512 characters, or
    whose local part holds a Kelvin sign, an `İ`, a leading non-ASCII space or a
    final capital sigma, keyed as the rule gives it now. No `rebac sync` and no SDL
    change: the key is in no GraphQL type.
    **Rollback:** older code runs beside the column (its database default fills
    an insert); a host leaving this code for good removes the column and its
    indexes with a reviewed migration.
- `angee.messaging`: **The console reads where one may send a new message, which
  messages were written here, and the recipient bound.**
  - **New.** The channels filter `sendable`
    (`channels(where: {sendable: {_eq: true}})`): the channels the reader may send
    a new email on, their `reply` on a channel that can send email now.
    `ChannelQuerySet.outbound_email_rule` is that condition (connected, on a
    backend whose outbound email is configured), which `outbound_email` filters by.
    The channel's sender is checked when a message is sent, not by the filter: a
    listed channel whose configured sender is not an address refuses the message
    under `channel`.
  - **New.** `MessageType.is_locally_written` (`Message.is_locally_written`):
    whether the message was written here rather than synced from its source, a
    function of its status alone. An internal note is written here and has no
    delivery: a reader showing delivery status also requires an outgoing
    `direction`.
  - **New.** The console root `message_recipient_limit`, the most addresses
    `compose_message` takes, read with `compose` and an answer's `Reply-To`
    bound (`Message.reply_envelope`) from `MessageManager.recipient_limit()`,
    the one reader of `ANGEE_MESSAGING_MAX_RECIPIENTS`.
  - **Upgrade.** Regenerate the console SDL and `@angee/gql`; no migration and no
    `rebac sync`.
- `angee.parties`: **Changed behaviour.** A person's merge of handles
  (`merge_records` on `parties/handle`, `Handle.merge`) admits two different
  addresses only for a contact administrator, an effective member of
  `parties/role:contact_admin` (platform administrators are). Every later message
  to a merged handle's address goes to the kept one, so whoever had created two
  handles (the person who first typed each address) could merge a contact into
  their own address and receive other people's later mail to it. Anyone else
  merging two different addresses is refused with a `ValidationError` that names
  who can and says to merge their contacts instead, which moves no address.
  Merging another spelling or alias of an address (the same platform and person-matching key)
  is unchanged for whoever holds the merge's permissions, messages already
  written keep their addresses, and the system's `fold` (`HandleManager.reidentify`)
  is unchanged. A contact administrator can now complete a handle merge at all:
  the merge wrote the redirect after resolving the merged handle's party, which
  had cleared the party the administrator's write on that handle came through.
  The redirect is now written first; the rows a merge ends in are unchanged, and
  only the merged handle's history between differs. A contact administrator's
  merge leaves the merged handle on no contact, so that administrator cannot
  revert it: a platform administrator can, as can the handles' creator when they
  may also write the contact. **Upgrade:** a person who
  merged two addresses of one contact merges the contacts, or is granted the
  contact administrator role.
- `angee.base`: **Changed behaviour.** A refused write of a write-once field
  (`ImmutableFieldsMixin`) is keyed by the field's name, as model validation and
  `form.add_error` key a field: a relation changed through its attname is refused
  under the relation as before (`recipient` for `recipient_id`), and any other
  field under its own name. A plain field whose name ends in `_id` was keyed by
  that name less the suffix, which names no field, so no form showed the refusal
  beside it: `Handle.external_id` was refused under `external` and portfolio's
  `Update.object_id` under `object`. **Upgrade:** a consumer that matched the old
  key for a plain `..._id` field reads the field's own name.
- `angee.parties`: **Changed behaviour.** A handle's ingestion keys, `platform`,
  `value` and `external_id`, are written once (`Handle.immutable_fields`, through
  the foundation's `ImmutableFieldsMixin`). A message reads its addresses from its
  handles when it is sent, and whoever held `write` on a handle (the person who
  first typed a contact's address holds it) could re-address it with a field
  write: another person's held message to that contact was then sent to the new
  address. A save that changes a key is now refused with the foundation's
  write-once refusal, whoever saves it, system work included. Only the handle
  owner's verbs change one: `HandleManager.upsert` rewrites `value` when a
  source's `external_id` matched and the account behind it moved, and
  `HandleManager.reidentify` rewrites or folds a handle; history's revert restores
  earlier keys as they were. `upsert` no longer rewrites the value onto an address
  another row holds (a spelling merged into the row the account id names), which
  raised `IntegrityError` on every later message from that account: the call lands
  on that row, which keeps its address. An `external_id` given as a number is
  matched and stored as its text. Display fields stay writable as before. A resource
  row that names another address under an xref a load already wrote is refused
  (`ResourceLoadError`). **Upgrade:** a caller that set `platform`, `value` or
  `external_id` on an existing handle and saved it lands the new address as its
  own handle (`HandleManager.upsert`), or, as admitted system work, rewrites the
  handle with `HandleManager.reidentify`; a seed gives a new address its own row.
  No migration and no `rebac sync`.
- `angee.messaging`: **The console composes a message and reads back its
  delivery.**
  - **New.** The console mutation `compose_message`, a keyed verb over
    `Message.objects.compose` that answers a message or sends a new email.
  - **New.** `MessageType.delivery_attempts` (`Message.delivery_attempts`) and
    `MessageType.delivery_error` (`Message.delivery_error(permissions)`, read
    only with `send_held`): what delivery made of a message. `Message.local_fact`
    and `Message.local_metadata_annotation` read a local fact on a row and in SQL.
  - **New.** `ChannelType.permissions`, answering `reply`.
  - **Changed.** On SQLite, `delivery_actions` no longer reads a delivery conflict
    whose stored provider id looks like JSON (`"0"`, `"null"`) as no conflict.
  - **Upgrade.** Regenerate the console SDL and `@angee/gql`; no migration and no
    `rebac sync`.
- `angee.messaging`, `angee.parties`, `angee.posts`, `angee.intake`: **One owner
  writes an outgoing message.**
  - **New.** `Message.objects.compose(*, actor, ...)` writes a reply (`parent=`),
    a new email on a channel (`channel=`), or a new email on a record's chatter
    (`channel=` with `record=`): its row, parts, recipients, sender, thread,
    idempotency and delivery hand-off, decided under the actor by `reply` on the
    channel (and posting on the record) before anything is claimed or written.
    A new message takes `to`, `cc` and `bcc` entries, each one recipient as
    `Message.objects.clean_recipient(entry, *, key="to")` reads it: a bare
    address read as itself or one explicit `Name <address>`, returned as
    `(name, address)` exactly as `compose` lands it, or refused (`invalid`). An
    entry a mail library would read as another address or as several (a
    comment, a group, a list, trailing text), or whose name or address a mail
    header would not carry as read (a NUL byte, which failed the write on
    PostgreSQL after it began, a control character, or an encoded-word opener,
    which a mail library decodes into another address or name), is refused,
    never re-read. A caller
    asks `clean_recipient` before expensive work. A message takes at most
    `ANGEE_MESSAGING_MAX_RECIPIENTS` addresses across `to`, `cc` and `bcc`
    (default 50, the strictest common provider's per-message limit) and
    `ANGEE_MESSAGING_MAX_ATTACHMENTS` attachments (default 20), each setting's
    comment saying what one more costs; more is refused (`too_many`) under the argument that
    crosses the bound, before anything is read. An answer is bound the same way
    by the addresses its parent's `Reply-To` names: over the bound it is refused
    under `reply_to` (`too_many`), which `Message.reply_error` reports. A `scheduled_at` without an
    offset is refused (`naive_datetime`, as scheduling, calendar and workflows
    refuse one) instead of being read in the server's zone. A new message also
    takes a one-line `subject`,
    `text`, `html` and readable `attachments`, and starts a thread of its own
    through the new `ThreadManager.open_thread`, which `resolve` now shares.
    `Message.require_reply(actor)` decides who may answer a message and returns
    its channel; `Message.reply_envelope(*, actor=None, channel=None)` returns
    whom an answer goes to (a `ReplyEnvelope`) or refuses, and
    `Message.reply_error` is that refusal, without side effects.
    `ThreadedModelMixin.require_post(*, actor=None)` is chatter's post gate,
    which `compose` shares. `Channel.reply_permission` (`"reply"`) is the one
    name of the channel permission to send, which `require_reply` and `compose`
    decide. `HandleManager.clean_identity` validates a handle
    identity without writing, `HandleManager.upsert(fill_only=...)` names display
    fields it only fills while blank (a fill locks and reads the row again, so
    it never overwrites a value another transaction has just written). `PartManager.attach_files` attaches
    several files under one message lock. `HandleManager.find_identities` (and so
    `find_identity`, `upsert` and every compose lookup) names the platform in each
    arm of its one statement, so the `(platform, value)` key's index serves it; it
    was a sequential scan on PostgreSQL for every upsert. Matching is unchanged.
  - **Changed.** An inbound email that its own threading headers place on a
    record's chatter (the customer's answer to a mail sent from the record) is
    ingested as an `email`, no longer a `comment`, so `compose(parent=...)`
    answers it by email; before, the answer was refused for want of a sender.
    A stored message keeps the kind it was ingested with through every re-sync,
    identical or edited, so replies received before the upgrade stay comments
    and cannot be answered by email; new ones can. No data migration.
    Anyone who has seen a chatter mail's Message-ID can answer onto the record,
    so a message received on a record's chatter, email or comment, is one its
    moderator may trash; mail sent from the record, system notes, and mail in a
    mailbox conversation an earlier version merged into the record (a
    colleague's own thread, still in the chatter's group) stay retained, that
    last its owner's to remove, and that refusal is now a coded `ValidationError` (`retained`,
    "Only comments and received messages can be removed.") where it was a bare
    `ValueError`. Whether such mail should land on the record at all is open.
  - **Changed.** A record's chatter thread is never folded with a mailbox thread.
    The copy of a chatter mail (or of an answer to one) that reaches a
    colleague's own connected mailbox still folds as a message, but the
    colleague's thread stays theirs: it was merged into the chatter, dropped out
    of their inbox, and took their later mail on that conversation onto the
    record. Threads already folded this way are left as they are; a person
    keeps them separate through the source-copy decision.
  - **Removed.** `Message.objects.compose_reply`. Use
    `compose(parent=..., text=..., actor=..., ...)`: `body=` is `text=`, `admit`
    takes no argument, and an email reply takes no `sender`.
  - **Superseded.** An outgoing message written by hand (its row, recipients and
    parts, then `deliver()`) is superseded by `compose`, which is now its one
    writer.
  - **Changed.** `compose` runs as its actor: an elevated call is refused
    (`RuntimeError`), as a workflow step body refuses one. An email reply is
    sent from its channel's default sender, so a held or queued email reply on a
    channel whose delivery is not configured, that is not connected, or whose
    default sender is invalid is refused; a keyed retry still returns its
    original. A reply to a message whose `Reply-To` names no address the handle
    owner accepts is refused (`reply_to`) rather than sent to the sender, which
    may be a relay; the sender an answer falls back to is checked the same way,
    so one stored with an address the handle owner does not take (a control or
    an invisible character in it) is refused (`parent`, `reply_unaddressed`)
    instead of being written and failing at delivery. Idempotency keys claimed through `compose_reply` (scope
    `messaging.reply:`) do not replay through `compose` (scope
    `messaging.compose:`): a posts workflow reply retried across the upgrade
    does not replay, and if its original was trashed or failed, which the
    comment's answered check does not count, a second reply is written. A reply's
    preview is 280 characters, like every message's, and chatter posts and edits
    preview through the same rule as ingest. An HTML-only email is sent without a
    text part; it was made by stripping the HTML's tags. An outgoing subject, typed
    or derived from a conversation's title, has each control character and line
    break written as a space and each RFC 2047 encoded-word opener broken (`= ?`),
    so no mail library, client or provider decodes anything out of it: the subject
    stored, sent and read back are one string (`angee.messaging.email.header_text`,
    the one rule for text a mail header carries, which every display name the
    email backend writes also takes, so a sender name inbound mail stored with a
    literal encoded word no longer makes an answer to that sender fail); a typed
    line break is still refused. An address with an internationalised domain,
    typed or taken from inbound mail, is now delivered: the backend writes its
    domain in ASCII (IDNA) form and the stored address keeps what was typed.
    **Known limit:** an address whose local part is outside ASCII is still
    admitted and written, and its delivery fails, as no transport here speaks
    SMTPUTF8; the stored reason names the address and says so, where it said
    "The email could not be rendered.". A rendering failure the backend states
    itself (an attachment that is unavailable) keeps its own reason too. A channel's own sender handle is landed with no
    creator, under a non-user attribution (`messaging/system:outgoing`): the
    first person to compose on a channel no longer holds read, write and delete
    on it, so cannot rename, re-address or delete the desk's sender. A recipient
    a person types keeps that person as its creator, as the handle owner rules.
    A sender handle created before the upgrade keeps the creator it was given; a
    deployment can clear `created_by` on its channels' sender handles. A recipient row's thread
    is its message's, set by the model on insert (`Recipient.save`), which
    refuses a different one. `Message.reply_addresses` keeps only what
    `Handle.is_email_address` accepts, one entry per address as the header
    first spells it. A channel's default sender lands on the handle its
    configured address names.
    A recipient address no handle holds yet is stored and sent as first typed,
    and every other letter case or domain spelling of it lands on that handle.
    A name typed with a recipient address fills only a handle that has none.
    Inbound mail joins a thread by its subject only when the thread was grouped
    by subject: a conversation a person composed is joined through its threading
    headers alone. Intake asks a requester by email when their request has only
    a `Reply-To`. A reviewer who may not reply on the request's channel is
    refused with that permission refusal, as before, when the email is the only
    way to ask; a requester who may post on the task is now asked on chatter
    alone instead of the whole question being refused. Creating a
    message part (`messaging/part#create`) requires `write` on its message or
    the administrators (schema revision 28), and creating a message
    (`messaging/message#create`) requires `write` on its channel or the
    administrators (schema revision 29); every framework and consumer writer of
    both runs as system work.
  - **Upgrade:** `rebac sync` (provision runs it). No migration.
- `@angee/ui`: A relation field can decline inline edit of its selected
  record with `relationEdit: null` (a form's field, a dialog's field, an
  authored line field; `edit={null}` on `RelationFieldWidget`, beside
  `create={null}`); it is otherwise offered whenever the related resource has
  editable fields. `SURFACE_RENDERS_FAILURE`, the call options of a surface
  that shows a submission's failure itself, is exported.
- `@angee/app`: The app's rule for retrying a failed read is exported as
  `retryAppQuery` (three retries, for a failure a retry can fix; a refusal is
  not retried). The workshop's shared runtime fixture passes it to its query
  client, so a story about a refused read shows its error at once, where the
  data library's default retried the refusal three times. The fixture's
  other query defaults are still the data library's.
- `@angee/ui`: **Changed API.** A record pane can name a field as the form
  does. `RecordPanelContext` gains `fieldLabel(name)` beside `focusField`, the
  label the form's save banner names a refused field by. `RecordIssues` gains
  an optional `fieldLabel` prop: an issue that names a field is titled by the
  label and the control that focuses the field is described by it, so two
  reports with the same words under two fields read apart on screen and to a
  screen reader. It also gains an optional `polite` prop, for issues about
  edits not yet submitted: one polite live region that stays in the page with
  no issues too, in place of an alert per danger issue. In the save banner's
  field line, a field whose label is not text is named by its name, where the
  line printed `[object Object]`. Code that builds a `RecordPanelContext` by
  hand adds `fieldLabel`.
- `@angee/ui`: **Changed API.** A keyboard user sees when a mail in
  `MessageHtmlFrame` has focus. Focus inside the sandboxed frame matches
  neither the frame's `:focus-visible` nor its wrapper's `:focus-within`, so
  the page cannot draw a ring, and nothing on screen showed that a mail had
  keyboard focus. The framed document draws it. Its body is a tab stop of its
  own, whether or not the mail scrolls, so a mail with links gains one stop:
  the mail itself, before its first link. While the body or anything in the
  mail has keyboard focus, a ring fixed to the frame's edges stays as the
  arrow, page, space and end keys scroll the mail, and stays beside a link's
  own ring, also in a mail that removes its links' outline. The ring has three
  tones, 2px each: the theme's `--border-focus` outside, then a black line,
  then a white one, so one of them holds contrast on any mail, whatever it
  paints and whatever the theme's color is (at least 4.6:1 on any grey). A
  click on
  the mail's text or on a link shows no ring until the next key press; a
  click into a field of the mail shows it, as the field shows its own. The
  ring is the root's own
  `::after`, in an unnamed cascade layer, starting from `all: initial`, every
  declaration important: a mail's CSS on `body`, `body::after` or `*::after`,
  a transform, filter or containment on the body, and an important rule on
  `html::after` at any specificity leave it in place. A mail that makes the
  root itself a containing block for fixed boxes (on `html`: a transform or
  one of its single properties, `perspective`, `will-change: transform`,
  layout or paint containment, `content-visibility`; from a style sheet or
  the mail's own `<html style>`) still detaches it: the ring then follows
  the document, and its bottom edge scrolls out of view; a `clip-path` on
  the root clips it, and a mail's own popover or modal dialog covers it. A
  mail's own `html::after` is not shown while the frame has focus. The theme's
  color is used only if the browser parses it as a color and its functions
  are closed; otherwise the framed document's own accent. The framed document
  carries the frame's title, which the accessibility tree gives it as its
  name. The ring's color is read from the page when the document is
  assembled: a theme, brand or light/dark switch reloads an open mail, which
  returns to its top and shows no ring until the next Tab; an ordinary render
  keeps it. A browser without `:has()` (before Chrome 105, Safari 15.4,
  Firefox 121) draws no ring, as before this change; the ring needs nothing
  newer.
  `@angee/ui/lib/use-motion-tokens` is removed and
  `@angee/ui/lib/use-root-tokens` is added: `useMotionTokens` lives there now,
  beside `useRootTokens`, the one reader of the root's resolved tokens, which
  keeps its record while no value changes. **Upgrade:** import
  `useMotionTokens` from `@angee/ui/lib/use-root-tokens`.
- `@angee/ui`: The toast region is named in the app's language. `ToastProvider`
  passed no label to the toast library's viewport, so the region was always
  the library's English default, "Notifications"; it now reads the `ui`
  namespace's new `toast.region` key.
- `@angee/ui`: A failed request of a verb bound with `useRecordActionMutation`,
  or settled through `useActionResultMutation` or
  `useRecordChromeActionMutation`, is told once. These hooks toast a failed
  request themselves, and the data layer raised its own "Something went wrong"
  beside it. They now turn the data layer's own error notice off for their
  verb. `useActionOutcomeMutation`, which leaves the outcome to its caller, is
  unchanged: a caller of it that shows the failure itself and does not turn
  the notice off still tells a failed request twice.
- `@angee/ui`: A number shown as a percentage or a progress bar holds `null`
  when it holds nothing, where it held the empty text. `percent` and
  `progressBar` join the number widgets (`NUMBER_WIDGETS`) in the one rule for
  a form field's empty value (`emptyValueForField`) and in every reader of
  that set, so they behave as `integer` and `float` do. Declared by one of
  them alone, an untouched field reaches an action's `submit` and a
  `MutationDialog`'s `parseValues` as `null` where it was `""`; a record
  form's create leaves it out, and its edit sends a stored empty text, or a
  member the record lacks, as `null`; the presence control treats it as a
  number, with its own control and no "Set value". No control of theirs writes
  the empty text. The number and date widget rows are read before the kinds,
  so under these two widgets a `boolean`, `switch`, `object` or `array` kind
  now holds `null`, as it already did under `integer` and `float`; a `string`
  kind keeps `""` but its empty text is left out of a create and sent as
  `null` on an edit. No declared descriptor has such a pair, and no declared
  form changes on screen or in what it sends. Not changed: a progress bar
  shows `0` while it holds `null`; the `boolean`, `booleanToggle` and
  `booleanBadge` widgets with no kind hold `""` until a field's type reaches
  its descriptor, and the `money` widget, which the money addon's fragment
  registers, holds `""` until a widget can declare the kind of value it holds.
  **Upgrade:** code that tested a field declared by `percent` or `progressBar`
  alone for the empty text tests for `null`.
- `@angee/ui`: A form no longer refuses its own seed. An optional field with a
  bound whose empty value is `null` and whose declared type does not refuse
  that `null` (a field declared by a number, date or time widget alone, or of
  kind `any`) was seeded with it and then refused as "This field is
  required.": on a record form's create and on its edit of a record that lacks
  the field, in a `MutationDialog`, and for such a member of an object field.
  The rule that judges a held value (`structuredFieldErrors`, at the field's
  own path and each member's) now composes the seed rule: the `null` a form
  gives a field that holds nothing is not held against it for holding the key.
  A required field and a presence-required one answer for a `null` as before
  (refused, unless the field may be null); a value outside its bound is
  refused; a typed number that is not nullable is not seeded with `null` and
  is unchanged; a list item that holds nothing is still refused. At a field's
  own path no declared form has the shape; an untyped member of an object
  field, which the server's form projection emits for a JSON field, has it
  without a bound. Known limit: an edit of a
  record that lacks such a field as a member of a JSON value sends the member
  as `null`, as it already does without a bound, which a server member typed
  as a plain number with a default refuses.
- `@angee/refine`: A caller's write cancels a refetch that no enabled observer
  watches. `invalidateAuthoredQueries` cancelled only reads with no data and
  refetched only active reads, so a read that had data and was still
  refetching after its last observer had left, or whose observers are all
  disabled, committed its pre-write answer after the write and cleared the
  invalid mark; returning within the stale time showed that answer with no
  refetch. The refetch is now cancelled: the read keeps the data it had, stays
  invalid and refetches when an enabled observer mounts. A refresh asked of an
  on-demand read just before the write is dropped with it.
- `@angee/ui`: A form section that holds only hidden fields shows nothing. A
  `hidden` field keeps its value and renders no control, but a group whose
  fields were all hidden still counted as having something to show: the sheet
  drew its heading over an empty grid, and a pane group listed an empty pane.
  It is now empty, as a section with no field is; its values are saved as
  before.
- `@angee/ui`: **Changed API.** A refused save that carries a reason no field
  shows brings the person to the banner. A refusal naming a shown field and
  also carrying a form-level reason focused the field and left the banner,
  with the form-level reason, out of view. With a reason no field shows (a
  form-level one, or one of a field the form does not display) the banner now
  takes focus and also carries the line naming the refused fields, which it
  showed only without a form-level reason; with field reasons only, the first
  shown field takes focus. `applyFormErrors` decides which, for a
  surface that passes it `focus` and a `fieldSummary` (the record form,
  `MutationDialog` and the typed-args action dialog). Its `focus` option,
  added in this release as `true`, is now a function, the surface's way of
  bringing the person to the first refused field or to its banner: the `focus`
  of the new `useRefusalFocus(messages, { form, ready })`, exported with
  `formErrorsFromForm`; the record form exposes the banner's props as
  `saveBanner`. **Upgrade:** replace
  `focus: true` with that hook's `focus`, given the surface's form (and
  `ready: false` while its controls are locked), and spread its `banner` on the
  surface's `ErrorBanner`.
- `angee.brandkit`, `@angee/app`, `@angee/ui`, `angee.appearance`, `angee.theme_fyltr`,
  `angee.theme_ledger`: **Changed behaviour.**
  The default brand kit's colours dress the app at run time, on every page inside
  it, signed in or not, unless its theme declines them.
  - `@angee/app` gains the install-one manifest key `hostAppearance`, a
    `HostAppearanceSource` whose `useOptions(theme, build)` hook `createApp` calls once
    per render of its session frame; two providers fail composition, as two dashboard
    stores do. `@angee/ui`'s `HostAppearanceDefaults` gains `pending`, which keeps each
    person's first paint, and the boot cache, where they wear the host's options, until
    the source's first read answers, fails or pauses; a person's own saved theme or
    customisation is painted at once, and after the first paint every choice applies
    at once, a draft's included. Only the session frame sets it, and
    `CreateAppInput.appearance` takes none.
    Where the source's options rank: `docs/frontend/appearance.md`, "Host and user
    precedence".
  - A customisable theme declines the source with
    `createThemeCustomizationOptions(defaults, { version, acceptsHostAppearanceSource: false })`,
    `@angee/ui`'s new optional `ThemeOptionsDefinition.acceptsHostAppearanceSource`
    (default true; `defineTheme` refuses a non-boolean). `createApp` then asks the source
    about no theme and no build options and wears none of its answer, as it wears none
    for a theme without options, so the build's options for its own theme apply whole,
    unheld. The flag is not in the options envelope: no options version changes. Fyltr
    and Ledger decline; Default and Angee accept.
  - `angee.brandkit` is that source; its mapping is the brand kit README, "The app's
    colours". The ten colour names are declared once, `BrandKit.THEME_COLORS`.
  - Everyone, signed in or not, reads the default kit's ten colours, and nothing else
    of any kit, through the new public root `default_brand_kit_colors`
    (`BrandKitColors`), under `read_colors`, a deliberate disclosure on the kit's own
    `is_default` column (`brandkit/brand_kit` at schema revision 2; no tuple). Console
    reads stay signed-in.
  - The Appearance page's customisation editor starts from the options the person
    wears, so customising while following the app default keeps its other choices.
  - **Upgrade:** the console root `default_brand_kit` is removed; read
    `default_brand_kit_colors` on the public schema, or `BrandKit.objects.default()` in
    Python. Provision applies the permission revision through `rebac sync`; until it
    has, the public root answers `null` with no error and the app wears the build's
    colours. Once the addon is provisioned a default kit always exists, so on a host with
    `angee.brandkit`: a project on the stock theme (the full profile's default) wears
    the shipped Angee kit's colours; a project on another customisable theme that
    accepts the source, as one that says nothing does, wears the kit's palette in place
    of its own; on such a theme, colours a build states in `appearance_options` show
    only on a device's first visit, before the read answers; and every app of a
    deployment with per-app themes wears the kit's palette on its own theme when that
    theme accepts the source, locked apps too. Unchanged: the Angee theme under the
    shipped kit, fixed themes, hosts without the addon, a theme that ships its own
    default kit stating its own colours, and the Fyltr and Ledger themes, which decline
    the source: a project or app on either sends no read and wears its own palette, or,
    on the build's own theme, the build's `appearance_options` whole. To keep other
    colours, edit the default kit in Settings > Brand kits.
  - A full-product workshop answers none of the source's reads: `ComposedRuntimeFixture`
    (`@angee/storybook/testing`) leaves the composed addons' host appearance source out,
    because the workshop's toolbar is the host's appearance there; a story about the
    source passes `hostAppearanceSource`.

- `@angee/ui`: **Changed behaviour.** A customised theme's link, and each tone's text
  (`--brand-soft-text`, `--accent-soft-text` and the four status texts), read at 4.5:1
  on their own fills and on every surface of their scheme (canvas, sheets, popover and
  inset), in light and dark, wherever any colour can; where the surfaces pull opposite
  ways and none can, the text is the colour that comes nearest. The link was worked out
  against plain white and the dark ink and fell under that on a kit's sheets, most in
  dark. Texts move toward the ink in hundredths, as the mail palette's do. A surface left
  at its default counts as the theme's definition states it, else as its defaults derive
  it, with a 1% margin; `ThemeOptionsDefinition.resolve(value, base?)` receives the
  definition's own token layers from `resolveThemeOptions`. A text is worked out only
  when its own input changes, so changing only surfaces keeps the theme's own link and
  tone texts. A customisation may therefore show a darker link and tone text in light
  and a lighter one in dark; a theme's own colours are unchanged. The theme runtime
  feeds the theme catalogue's fingerprint, so each device drops its first-paint cache
  once, on its first visit after the upgrade.

- `@angee/ui`: The Links pane says it is empty when it is. A related group
  with neither rows nor a verb is left out, and the pane showed its empty
  state only when no group was eligible; a record whose eligible groups were
  all left out showed "Links 0" over a blank panel. Each group now tells the
  pane whether it has rows or a verb, and the pane shows the empty state when
  none does. A group still counting is taken to show something, so the empty
  state does not flash while counts load.
- `@angee/ui`: **Changed API.** A record action bound with
  `useRecordActionMutation` is toasted by one owner, the action bar. The
  hook's second path (taken with `settle` or `linkTo`), which handed the
  outcome to the shared settle owner and toasted it under the server's
  message, is removed with the `settle` option. For the verbs that took it: a
  refusal is titled by the verb's label with the server's reasons as the body,
  as every record action projected through `runActionResult` already was; a
  transport failure is titled by the label with the error's message as the
  body; an answer with no outcome reads the shared no-result text under the
  label (a `noResultTitle` given through `settle` is no longer read); the
  success toast follows the navigation to the created record, the refresh and
  `afterSuccess`. For every verb bound with the hook, an answer with no
  outcome is now a danger toast and neither refreshes nor runs `afterSuccess`
  (it was silent and did both; with `defaultMessage` it was told as a
  success), and `useRecordAction` applies `defaultMessage` to an empty success
  message too, for every runner.
  `linkTo` still follows the created record, through one implementation shared
  with `useActionResultRun`. Not changed: a record action whose own `run`
  calls `useActionResultRun`, `useActionResultMutation` or
  `useRecordChromeActionMutation` is still toasted there, under the server's
  message (the proposal ceremony, project lifecycle, task promotion, trash and
  restore, account access, message delivery, triage, contributed conditional
  verbs and others); a transport failure still also raises the data layer's
  own notification. **Upgrade:** remove `settle` from
  `useRecordActionMutation` options; an inline one is a type error, one passed
  through a variable still compiles and is ignored.
- `@angee/refine`, `@angee/ui`: A record action the server refuses tells the
  person why. For a target refused before the verb runs (not found, not
  allowed) the server's message is only the verb's summary and the reason
  arrives in-band; `runActionResult` threw only the message, so the action
  bar's toast read "Confirm / Confirm failed." and the reason was lost. It now
  throws the reasons, and the message when there are none. Every record
  action projected through `runActionResult` shows the reason without an edit;
  no toast title changes. Other refusals (a transition not allowed, a missing
  object) still read the verb's summary: the server sends no reason for them.
  `@angee/refine` exports `actionOutcomeReasons` (a
  refusal's in-band reasons, each once, as one line), which
  `useActionResultRun` composes instead of its own copy, as does a refused row
  of a bulk trash or restore (it showed only the first). **Upgrade:** code
  that matched the thrown error's text against the outcome's `message` finds
  the reasons there when the refusal carries any.
- `@angee/ui`: `SplitPane`'s recipe drops `overflow-hidden`, a class that never
  applied: the panel library (react-resizable-panels) sets `overflow: auto`
  inline on the element that takes a pane's class, and an inline style wins
  over any class that is not `!important`, so a pane scrolls its content.
  Nothing computed changes. A record in the document presentation that a list
  opens in its split placement scrolls in the content pane of the list's own
  workbench, as one opened inline scrolls in the list's record sheet; a record
  in the workspace presentation, or with a full-bleed pane active, scrolls
  inside the form in either placement. The pane's docstring says so; the
  frontend guide's `Workbench` rule names what composes it (the console body
  and a list's split placement), and its explorer-page rule covers the pages
  that publish their navigator with `PrimaryPanePublisher`. A test holds, for
  both placements, which element is the open record's nearest overflow rule
  and the classes that size it and the list's root; it computes no layout, so
  `Views/ResourceList`, the first story of a split list, shows a tall record
  split and inline for a browser to measure the rest. Known, not changed:
  `Workbench`'s `scrollMode` does nothing (both values compute the same
  layout, since the library's inline styles override the class it adds); its
  docstring says so, the console layout no longer passes its default, and
  removing the prop waits on callers outside the framework.
- `@angee/refine`: A write's refresh no longer leaves an unanswered first read
  idle before replacing it. `invalidateAuthoredQueries` cancels such a read, so
  that a request sent before the write cannot commit after it, and awaited the
  cancellation before the resend; in between the read was neither answered nor
  on its way (`isFetching` and `isLoading` false with no data), and a reader
  that waits for a first answer takes that for one that will not come. A record
  form's confirmation, which used to come after this refresh, renders in that
  gap. The cancellation and the resend now happen in one synchronous call: the
  request is rejected synchronously, so the resend is a new request, and the
  read is reverted synchronously, so nothing overwrites the resend's state.
  `useSetAuthoredQueryData` is changed the same way, and cancels nothing when
  its updater accepts nothing (it left such a read idle with no data). Two
  writes whose refreshes start within a few microtasks of each other during one
  unanswered first read now each restart it.
- `@angee/ui`: A refused save brings the person to its reason. With the
  record's sheet scrolled down to the field being edited, the banner at its
  top was out of view, and focus fell to the page because Save was disabled
  while it ran. The answer now moves focus to the first shown field it names,
  in the form's order (`applyFormErrors` takes `focus`; the record form's
  save passes it); a refusal that
  names no shown field focuses the banner; and Save stays focusable while a
  save runs (`aria-disabled`). The form's own required check already behaved
  so. Not changed: an owner that projects issues while the person edits
  elsewhere moves no focus. **Upgrade:** a test that expected
  a pending Save to carry `disabled` finds `aria-disabled="true"`.
- `@angee/ui`: **Changed API.** A refusal's form-level messages stay several.
  `applyFormErrors` (`validation-errors.ts`) joined the form-level messages
  and each message no rendered field claims with a space into the one
  `root.server` text, so a save refused for three reasons read as one run-on
  sentence on the record form's banner and in both dialogs, to the eye and to
  a screen reader. The form-level error now holds a list (`formErrorsFromForm`
  reads it), and `ErrorBanner` takes `messages`: one is the banner's body,
  several are a list, one item each. `FormViewSaveSurface.saveErrors` replaces
  `saveError`, and an action form's `formErrors` replaces `formError`; the
  three addons that read it follow (the tasks pane, the thread composer, the
  workflow studio's action banner). Known, not changed: the workflow studio's
  own issue summary still sets its lines in one text, and
  `useDottedPathFieldErrors.formSummary`, which nothing reads, still joins.
  **Upgrade:** read `saveErrors` or `formErrors` and pass them to
  `<ErrorBanner messages={…} />`; a test that matched a refusal's reasons as
  one sentence finds one list item per reason.
- `@angee/ui`: A record form confirms a save as soon as the write answers.
  The save awaited the refresh of every dependent resource and of every
  authored read registered on the saved model, among them the reads a record's
  own chrome mounts on every saved form; a slow one delayed "Changes saved", a
  failing one held it through the query's retries (about seven seconds under
  the app's defaults), and one that never answered held it for ever while Save
  sent no further write. The save (`use-form-view-save.ts`) now starts those
  refreshes and does not wait for them: the form shows its own record, which
  the write's answer carries, and a failing read reports through its own
  query. A list of a dependent model, or an authored read of the saved model,
  may therefore show the saved state a moment after the confirmation where it
  showed it just before; the saved model's own lists already did. A save that
  writes lines still waits for its own model's lists, and a record action or
  a dialog still waits for its refreshes (`useAuthoredMutation`).
- `@angee/ui`: A record form tells what its Save would write before a save.
  The save surface a pane (`RecordPanelContext.form`) and a toolbar
  (`RecordToolbarContext.form`) receive has `nextSave(): FormNextSave`,
  `{ data, lines }`: the record's input and the lines diff that Save hands the
  native create or update, the resource save or the form's own submit owner.
  Save and `nextSave` build it with one function (`use-form-view-save.ts`),
  from the values, the baseline and the changed fields the form holds when it
  is called, so a reader that keeps `nextSave` across edits, saves and
  discards reads what Save then sends, and a pane that previews unsaved edits
  does not rebuild the save's mapping. Each reads its own copy of the values
  (Save the form library's submit copy, `nextSave` a `structuredClone`), which
  hold the same for a record form's plain values, and each call returns a new
  object, to compare by value. Reading it validates, writes and requests
  nothing, and promises no more than what the save would build: a form that
  takes no edit, a save in flight, the rule check, a registered validation,
  lines another save changed, a running "view as" preview, a revision that is
  not available or the server may still stop that save. Save itself now reads
  the changed fields when it runs, where it read those of the render that made
  its handler, so within one record a `submitForm` kept across edits, saves
  and discards builds from the current ones. Everything else it reads (the
  mode, the fields it saves, whether the form takes an edit, the record) is
  still that render's. The form's own Save, Enter and submit never kept one.
- `@angee/ui`: A record form's save no longer writes into the values it
  reads: `mutationData` (`form-view-model.ts`) copies what it takes from them,
  as its hidden-reset branch already did. Before, a structured field saved
  together with a dotted member it sends as another value (a cleared number as
  `null`, a picked record as its id) had that wire value written into the
  values the save had read, so the form stayed marked as changed after a
  successful save, with Save and Discard still showing, and a form's own
  submit owner received the wire value in `context.values`. Now the form is
  clean after such a save and the owner receives what the form held. What a
  form sends is unchanged for a record form's values, which are plain data:
  the copy is `structuredClone`'s, as the form's undo history already makes on
  every change. A class instance would now be sent as a plain copy without its
  methods, and a value holding a function would throw. No widget or form holds
  such a value, and no declared form saves such a pair today.
- Every addon, `angee.messaging`, `angee.parties`, `angee.projects`: **Changed
  behaviour.** The framework requires django-compose 0.1.0.dev14. Its drop guard,
  which judged only what `makemigrations` autodetects, now also judges the plan
  `migrate`, and so `provision`, is about to run, before any operation and also
  under `--skip-checks`: a pending removal in the project's own history is refused
  where it would destroy stored data, delete a table another model still owns, or
  where the guard cannot prove that it would not. A migration declares a drop it
  intends with `django_compose.operations.IntendedRemoveField` or
  `IntendedDeleteModel`. The migration templates that drop data now declare it:
  `joined_at` and `left_at` in messaging's `participants_to_recipients.py`,
  `Folder.source_href` in parties' `addressbook_links.py`, and `recurrence` on the
  task and its history in projects' `task_recurrence_due_rule.py`.
  **Upgrade:**
  - A host needs no action unless a pending migration drops data. Where one does,
    `migrate` and `provision` stop before anything is migrated with `unsafe
    migration drop:` (or `cannot prove migration drop safe:`), naming each
    migration, operation, column or table and its row count, then the remedy;
    `provision` stays `in_progress`. Review each named removal: keep the storage,
    or move its data and write the removal as
    `IntendedRemoveField(model_name=..., name=...)` or `IntendedDeleteModel(name=...)`
    in that migration, then run `provision` again. A table another model still
    owns is refused even when declared: keep it, or change that owner first.
  - A copy of one of the three templates above that is not applied yet and was
    taken before this change removes those columns undeclared, and is refused
    while they hold data: copy the template again, keeping its dependencies. The
    two copies differ only in the class that declares each drop, so their state
    and operations are the same and a database that applied the earlier copy
    needs nothing. A copy that subclasses the template's `Migration` inherits the
    declarations. No framework code wrote messaging's `joined_at` or `left_at`, so
    a copy of that template is refused only where something else did. A copy
    already applied needs nothing; the guard judges only pending migrations.
  - Before any database work, `provision` refuses an installed app's own `migrate`
    command, which would run without the guard, and any unsilenced failure of the
    `commands` system checks, such as `django_compose.E002` for an app's own
    `makemigrations`: remove that command, or make it subclass django-compose's
    command of the same name.
- `@angee/ui`: **The keyboard focus ring is drawn.** `focus-ring` and
  `focus-ring-danger` (`styles/index.css`) were plain classes inside
  `@layer utilities`; Tailwind gives a variant to a registered utility only,
  so `focus-visible:focus-ring`, `focus:focus-ring`, `focus-within:focus-ring`
  and `data-[popup-open]:focus-ring` compiled to nothing, and no link, button,
  input or other control that asks for a ring showed a focus indicator. Both
  are declared with `@utility` now, as `selected` is. A visible change
  everywhere the stylesheet is used: the 3px ring (`--ring`, `--ring-danger`
  on an invalid control) appears on every control that asked for one. A test
  compiles the workshop's stylesheet entry with Tailwind and holds a rule for
  each variant the packages spell (`packages/storybook/scripts/styles.test.mjs`).
  No other plain class of the framework or its products is composed through a
  variant. Known, not changed: a ring is cut where its control touches the
  edge of a container that clips (tabs in a tab list, the path buttons of a
  breadcrumb, a pane's resize handle); a control with its own ring inside a
  field that rings on focus within shows two; a tab panel and the code editor
  take focus with no indicator; and the stock ring is the brand colour at 30
  percent, about 1.5 to 1 against its surface. **Upgrade:** check your own
  screens with the keyboard; a class of your own composed through a variant
  needs `@utility` too.
- `@angee/ui`, `angee.base`: A field descriptor carries the declared format of
  a value held as text: `FieldDescriptor.format`, one of `"date"`,
  `"date-time"` or `"time"`, the JSON Schema `format` of a string. It is the
  value's type, never its presentation, which stays the widget's. The
  backend's form spec (`config_form_spec`) keeps a `date` or `date-time`
  member's `format` beside the widget that presents it, the date widget it
  selects or the one its author declared (an authored `json` widget renders
  raw JSON, with no `format`); what it does with every other format is
  unchanged (refused, or under `json_fields` the untyped JSON member, with no
  `format`). Nothing asserts the `format` on that projected spec, which no
  validator is handed: a record form and a `MutationDialog` check a
  descriptor's own rules, and typed parsing validates the value and may accept
  a date and time with no offset, which the format's grammar refuses. A schema
  that is itself handed to a validator (a workflow's input, at admission and
  in its schema dialog) has its formats asserted as before. The form spec's
  parser carries the three formats on a `string` and no other, and an action
  argument carries it.
  `emptyValueForField` reads it first: a field that declares a format holds
  `null` when it holds nothing, whatever its kind and widget, and an explicit
  `string` kind without one still holds `""`. That removes the step back of
  the entry below for a date that declares its format. For a member as the
  backend emits it: "Set value" no longer writes `""` on a nullable one, and
  "Add item" on a list of them keeps a `MutationDialog`'s submit disabled with
  "This field is required." under the item, while a schema dialog treats the
  list as it treats a list of integers. For a member a hand-written or raw
  schema declares without the backend's presence marks: a record form's edit
  that changed a sibling member sends `null`, and a create draft holds `null`
  for a nullable one with no default and leaves out one that is neither
  required nor nullable (the backend's members are unchanged there: a nullable
  one already seeded its `null` default, and one the record lacks is neither
  seeded nor sent). A `string`
  with only a date or time widget and no declared format keeps `""`, and a
  date drawn as a text input (a raw schema's with no authored widget, or one
  under an authored `text` widget) still writes `""` when cleared. No declared
  form has such a member, and no composed
  artifact changes. **Upgrade:** a hand-written descriptor that
  carries a date, a date and time or a time as text declares its `format`; a
  test that pins a projected date member whole finds `format` beside `widget`.
- `angee.graphql`, `angee.base`, `angee.integrate`, `angee.projects`, `angee.knowledge`,
  `angee.portfolio`, `angee.intake`, `angee.dashboards`, `angee.provenance`, `angee.storage`,
  `angee.calendar`: **Changed behaviour.**
  A generic GraphQL insert, and the verbs that validate a row before saving it (an
  integration's creation, a scheduled record task, a page title saved with its body,
  a product promoted from a project, a project or initiative report, a captured need),
  now ask REBAC whether the caller may make that save before validating the row
  (`angee.base.permissions.require_save_allowed`, over REBAC's `check_save`); a caller
  it refuses gets the save's `PermissionDenied` text, and no field validator, `clean()`,
  uniqueness check or constraint check runs for them. A dashboard snapshot validates its
  widget queries only once its write is decided.
  - The rule's limit: validation a model performs in its own `save()`, before the save
    gate, runs before the decision and still answers a refused caller. A model that
    needs the guarantee moves that validation to `clean()`. REBAC deciding a save before
    validating and writing it will close the limit and retire the rehearsal.
  - For a caller who may save, a `ValidationError` a model's `save()` raises now comes
    before the field errors `full_clean` reports, and an admitted insert rehearses its
    save once more.
  - An implementation key outside its field's choices is refused when a new row is
    validated or inserted, as a field error naming the key; a stored row saves its key
    as before. An integration's creation decides its caller before it reports a seeded
    default whose catalogue row is missing.
  - An idempotency key's earlier creation is still replayed while the caller can read
    it, looked up before the create is decided again; a first attempt is decided before
    its key is claimed. The key's content is the request's input as sent, which the
    provenance adapter no longer decodes, so a backend that fills values before it
    inserts still replays its retry. `AngeeHasuraWriteBackend.creation_values` is
    removed, and a key an Angee backend claimed before the upgrade answers its retry
    with `CREATION_KEY_CONFLICT`. An anonymous caller's key is refused as a field error
    on `idempotency_key`: anonymous callers share one actor.
  - **Upgrade:** a write backend that overrides `insert` or `_create_row` accepts
    `*, claim=None` and, where it decides, asks `claim()` before it writes, returning
    the row it returns as the earlier creation. Otherwise a keyed insert into it raises
    `TypeError`, or `RuntimeError` when the override accepts `claim` but never asks it;
    either way nothing is kept, and a keyless insert is served as before.

- `angee.messaging`, `angee.nexus`: **Renamed and removed.** A message has a
  sender, `Message.sender`, and recipients: what was left of `messaging.Participant`
  is `messaging.Recipient`, one row per handle a message is addressed to, in its
  envelope role `to`, `cc` or `bcc`. The `from` role, the row without a message
  (a thread membership nothing wrote or read) with its constraint
  `uq_participant_thread_handle_role`, and `joined_at` and `left_at` are gone;
  `message` is required, the one unique constraint is
  `uq_recipient_message_handle_role`, and public ids take the prefix `rcp_`
  (were `ptp_`), so a stored `ptp_` id no longer resolves. Renamed with it:
  `ParticipantRole` to `Recipient.RecipientRole`; the reverse names
  `Message.participants` and `Thread.participants` to `recipients`, and
  `Handle.participations` to `recipient_rows`; `MessageInbox.participants` to
  `recipients`; the `participants=` keyword of `MessageQuerySet.ids_involving_handles`
  and `ids_involving_parties` to `recipients=`; the model label in resource
  metadata and live invalidation to `messaging.Recipient`; the REBAC type
  `messaging/participant` to `messaging/recipient` (schema revision 27), without
  the `membership_thread`, `editor` and `reader` relations, so a recipient row is
  read through its message or thread and created and changed through its message:
  creating one is no longer open to every signed-in user. In the
  console GraphQL schema, `ParticipantType` is `RecipientType`, without
  `joined_at` and `left_at`; the `participants`, `participants_by_pk` and
  `participants_aggregate` roots and their inputs are `recipients…`;
  `MessageType.participants` is `recipients`; the subscription
  `participantChanged` is `recipientChanged`; the role enum is `RecipientRole`,
  without `FROM`; and `ThreadType.participants` is removed. The inbox
  Participants pane keeps its name and lists the sender, labelled From, then the
  recipients, each labelled by its role. `InboxConnection.role` holds one
  vocabulary, a recipient's role or `sender` for the message's sender: a Handles
  row's is now empty, its platform being its `handle.platform`.
  **Upgrade:** copy the migration template
  `src/angee/messaging/compose_migrations/messaging/participants_to_recipients.py`
  into `runtime/messaging/migrations/` as its docstring says, run `makemigrations
  messaging` until it reports no changes, then migrate with the services stopped,
  as provision does: the migration locks the recipient table for its whole run and
  the message table for its last moments, and the previous release reads the old
  table. Allow on the order of ten seconds per million messages, most of it one
  rewrite of the recipient table. The template first refuses, changing nothing,
  while a row without a message exists, and names the statement that deletes those
  rows; then it renames the model with its table and rows, gives a message without
  a sender the handle of its `from` row, logs how many `from` rows named someone
  other than their message's sender (each message's source keeps its `From`
  header) and deletes the `from` rows. A migration `makemigrations` writes without
  the template deletes `Participant` and creates `Recipient`, which would drop the
  recipient rows, a projection of each message's stored envelope: the drop guard
  refuses it where the participant table holds rows, at `makemigrations` and, for
  one generated on an empty database, at `migrate`. Provision prunes the
  retired REBAC type `messaging/participant`; grants written directly on its
  `editor` or `reader` relations, which no framework surface wrote, are not
  carried over. On a stack whose `operator-schema` job does not wait for
  `provision`, the first chained restart after this upgrade can fail `rebac.E009`
  on the retired `messaging/participant` type until provision's sync has run; run
  the chain once more. If a provision run stops before its sync (for example at
  its migration check, when a newly enabled addon has no migrations yet), the same
  check stops every management command, `makemigrations` included; author the
  pending migrations with `--skip-checks` until provision has synced. Upgrade
  cutoff: the template ships through the 3.x releases and is removed in 4.0, and
  `angee.base.querysets.MergeableQuerySet.survivor_id` stays while retained
  migrations import it; a host upgrading from an earlier release applies the
  template through a 3.x release first.
- `@angee/ui`: A record form's create no longer displays a field its save
  cannot write that holds an empty object. What a record form displays reads
  its own fact, `holdsNothingToDisplay` (`form-view-model.ts`: no value, a
  text of blanks, an empty list or an empty object), where it read the rule
  check's `isEmptyFieldValue`, for which an empty object is a value. The
  read-only `{}` rows of a feed, a Notion connection, a version-control bridge
  and a box office create are no longer shown, and a group left with nothing
  to show is left out; an edit displays every field, and what the form checks
  and what a create sends are unchanged.
- `@angee/ui`: **Changed behaviour.** What a form field holds when it holds
  nothing has one owner, `emptyValueForField` (`field-values.ts`), read by the
  record form's draft and seeds, `ActionFormDialog`'s arguments,
  `MutationDialog`'s and a schema dialog's seeds and the presence control; the
  record form's own rule is deleted. A lines editor's new cell keeps its own
  rule (`emptyCellValue`). First match wins, after a declared `format` (the
  entry above): an explicit `string` kind holds
  `""` whatever its widget; the number widgets (`integer`, `float`, and
  since then `percent` and `progressBar`) and the date and
  time widgets hold `null`; the list widgets and a relation list `[]`; the
  `switch` widget `false`, the `object` widget `{}`, the `json` widget `[]`
  for an `array` kind, `null` for an untyped value and `{}` otherwise; then
  the kind decides. An untouched field seeds and sends its new empty value
  wherever that changed. On a record form (a create, or an edit that changed a
  sibling member of the same structured field, for a member the record lacks):
  a form-spec boolean is `false` where it was `""`; an array under `json` `[]`
  where `{}`; an untyped value under `json` left out of a create and `null` on
  such an edit, where `{}`; a number kind under a widget that is not a
  number's left out of a create and `null` on such an edit, where `""`. At an
  action dialog's `submit` and a `MutationDialog`'s `parseValues`: a date,
  time, `integer` or `float` widget with no kind is `null`, and a `json`
  widget `{}`, where `""`. A field whose empty value is `null` has no "present
  but empty" state: holding `null` it shows its own control with its hint, and
  "Set value" no longer writes a `0` nobody chose for a number; two step
  configurations show it, the extraction steps' `thinking` and the
  start-conversation step's `timeout`. A member that may be left out is not
  seeded with a value its own declared type refuses (`refusesSeed`, read by a
  schema dialog's and `MutationDialog`'s seeding and by the record form's
  create draft, not by its edit seeding): a number that is neither required
  nor nullable, and an optional integer choice, stay absent; the seeding
  policies otherwise keep their differences. Of the declared forms measured,
  one payload changes: an action that passes an untouched optional date on as
  it is sends `null`, which a date parameter accepts, where it sent `""`. A
  date, a time or a date and time carried as text with no declared `format` (a
  `string` kind with only its widget to tell it from text) seeds `""`, so a
  record form's edit that changed a sibling member sends `""` for it where it
  sent `null`; one that declares its format holds `null` (the entry above),
  and no form declares such a member today. Not changed, and known: the
  `boolean`, `booleanToggle`, `booleanBadge` and `money` widgets with no kind
  still hold `""` (`percent` and `progressBar` have changed since). **Upgrade:** a
  `submit` or a `parseValues` that tested an untouched date, time or number
  field declared by its widget alone for the empty text tests for `null`, or
  `{}` for a `json` one; a test that pressed "Set value" on a number and
  expected `0` finds the number's own control.
- **Message templates: the new addon `angee.messaging_templates`.**
  - **What it holds.** A message template (`MessageTemplate`) is one row of one
    kind for one key and one language: a message template of the kind `template`
    (a mail, with its `subject`, `preheader` and the `layout` it sits in), a
    message template layout (HTML that wraps templates), a message template block
    or a message template part (pieces rows include). The kind is written once
    (`MessageTemplateKind`); what differs by kind is its handler's
    (`MessageTemplateKind.handler`, a `MessageTemplateKindHandler`) or a
    declarative constraint naming the kind. A row's `source` is Markdown or HTML
    (`MessageTemplateFormat`); an HTML row also has its plain-text form,
    `text_source`. `language` is an ISO 639 code as parties stores one
    (`LanguageCodeField`), any language parties knows, `zh` included.
    `variables` declares the values a row reads as dotted paths to descriptions,
    at most 50 paths of at most 8 names, a path of at most 200 characters and a
    description of at most 1,000, checked by `validate_variables`;
    `sample` holds preview values.
  - **Shipped defaults and overrides.** Addons ship rows in their `install`
    resources as baselines (`BaselineResource`), which only loads write.
    `MessageTemplate.objects.override(baseline)` starts the deployment's override,
    copying the baseline; deleting the override resets to the default, and
    reverting that delete brings it back as it was. `content_hash` fingerprints a
    row's kind and what it renders as stored, on every save, a partial save
    reading the hashed columns it omits under a lock; rows are written one at a
    time, so the querysets refuse `update()`, `bulk_update()` and `bulk_create()`.
    When a release changes a baseline, its override has an updated default until
    `MessageTemplate.objects.keep_override(override)` keeps its text. Each row
    reports `is_effective`, `is_overridden`, `overrides_default` and
    `has_updated_default`, as fields and as console filters.
  - **Languages.** `effective_rows(kinds, keys=..., language=..., person=...)` and
    `effective(kind, key, ...)` pick the row a recipient reads: the language asked
    for or the person's languages, then the default language (`LANGUAGE_CODE`'s
    primary subtag), an override before its baseline; else the language of a
    baseline, English first. A template's layout must resolve when it is set or
    changed, judged through the reader's own scope, and a row other rows use
    cannot be deleted while its key would stop resolving without it.
  - **Access.** Every signed-in actor reads message templates; platform admins
    create, edit and delete the deployment's own rows and overrides and read
    every sample (`messaging_templates/message_template`). The console gets the
    `message_templates` resource and the `override_message_template` and
    `keep_message_template_override` mutations. The resource's insert takes
    `kind`, `key`, `language` and `name`: `MessageTemplate.objects.create_own`
    decides `create` on the candidate before any work of its own (a keyed insert
    is claimed first, as every factory insert is, and a refusal rolls the claim
    back), refuses a shipped default's identity (`shipped_default`) and an
    existing one, and seeds the row from its key's content: what that language
    reads for the key today, else the key's row in another language; only a key
    with no row starts from the kind's `defaults`.
    Each row projects `permissions` (`delete`, `preview`, `write`),
    `carries_message_fields` and, to a reader who may preview it, `backlinks`:
    the rows naming its kind and key, a read for one record's page. Each verb
    asks one predicate first (`MessageTemplate.override_refusal()`,
    `keep_override_refusal()`), and a row projects its answers for the reader as
    `can_override` and `can_keep_override`. The console's preview returns the
    rendered `direction` (`MessageTemplateTextDirection`: `RTL` or `LTR`) for
    the subject, preheader and plain text a page shows outside the mail's frame.
    The mutations refuse as the framework's actions do: a signed-out caller gets
    the session's GraphQL error,
    a caller who may not create or write the override a `PERMISSION_DENIED`
    GraphQL error, and a row that is not a shipped default (`not_a_baseline`) or
    overrides none (`no_baseline`) an in-band `ok: false`.
  - **Console.** The addon's first web fragment, `@angee/messaging-templates`,
    adds **Message templates** to Settings for whoever holds
    `messaging_templates.MessageTemplate#preview` (`MessageTemplatesPage`): one
    library grouped by kind, each row opening in its registered form, the
    presets `messaging_templates.default-updated` and
    `messaging_templates.effective`, New over the four insertable fields,
    Override and Keep override where the record's `can_override` and
    `can_keep_override` admit the reader, Delete, a notice saying what the row
    is, a Preview pane in the framework's sandboxed message frame with a brand
    kit select, showing the saved row or, while the form holds unsaved edits,
    those edits as Save would write them (what Save would refuse, titled so),
    and a Backlinks group in the record's Links tab for whoever may preview
    message templates.
    `angee-messaging-templates` now requires `angee-web`. Upgrade: install the
    stack's JS dependencies, which links the new fragment, then regenerate the
    web codegen.
  - **New projects.** A project rendered from the web project template with the
    `full` addons profile lists `angee.messaging_templates` in its `settings.yaml`
    `INSTALLED_APPS`; the default profile does not. The `angee` meta-distribution
    requires `angee-messaging-templates`. `angee.messaging` never imports it.
  - **Upgrade.** An existing project adds `angee.messaging_templates` to its
    roster (`INSTALLED_APPS` in `settings.yaml`), writes its migration with
    `makemigrations messaging_templates`, and provisions, which migrates and
    synchronizes the permission schema.
- `angee.parties`: `LanguageCodeField` stores one language as parties stores a
  person's languages, and `normalize_language_code()` is its one rule;
  `normalize_language_codes()` and `LanguageCodesField` spell each entry through
  it and behave as before.
- `angee.resources`: `BaselineResource` installs every row a load creates as a
  baseline and refuses a row that states the flag or a column the model derives.
  `Dashboard` loads through it, storing the same rows and ledger entries as
  before; `angee.dashboards.resources` and its `DashboardResource` are removed.
  Upgrade: nothing, unless code imported `DashboardResource`; it imports
  `BaselineResource` from `angee.resources.loader` instead. A row that states an
  auto-managed stamp (`created_at`) now loads into a model whose queryset closes
  collection edits (`ClosedUpdateQuerySet`): the loader restores the stamp
  through `owner_update`.
- `@angee/ui`: A record form mounts a pane the same way whether it has one
  pane or several (`FormView`: every pane is a panel of the form's one `Tabs`
  root, keyed by its id; a lone pane's panel renders the plain region through
  the panel's `render`), so a pane that stays selected, or is kept mounted
  (`keepMounted`), is no longer rebuilt when another pane comes or goes: a
  field being typed in keeps its node and focus, and a component in the pane
  keeps its state. Before, a lone pane was a plain `div` and several were tab
  panels, so crossing between one and several (a value giving a pane its first
  field or taking its last, a record tab's `visibleWhen` after a save or a
  fresh read) mounted the remaining pane again. A lone pane keeps its markup
  and has no tab role; several panes stay tab panels labelled by their tabs.
  Which pane is active is unchanged: a pane that appears ahead of a lone pane
  the person had not chosen takes the selection; a chosen pane that is dropped
  gives way to the first pane and is selected again when it returns; a pane
  that loses the selection and is not kept mounted is unmounted, as any
  inactive pane is. A create that is saved still mounts its form again, as
  before.
- `angee.messaging`, `angee.webforms_messaging`: the move of forms out of
  messaging channels is removed: the bridge's migration template
  (`compose_migrations/messaging/webform_channels_to_forms.py`), its
  `check_webform_channels` command, and messaging's guard that refused a
  removal of the channel's form columns ahead of the move
  (`angee.messaging.webform_columns`, its `pre_migrate` receiver and its database
  check). This changes the earlier statement in this file that "the template
  ships through the 3.x releases and is removed in 4.0": it is removed now. The
  move landed on main after `v0.2.0` and was in no release. The guard's planned
  replacement by django-compose's `IntendedRemoveField` is retired with it; a
  host's `makemigrations` still refuses an autodetected removal of a table or
  column that holds data. `angee.messaging.webforms` keeps `default_webform_schema` alone,
  because every initial messaging migration authored while the channel's form
  columns existed imports it at each `migrate`; `FORM_COLUMNS`, `holds_form`,
  `channels_holding_forms`, `channel_public_id` and `is_move` are gone.
  Check ids: `angee.E054` is retired and is never reused.
  Upgrade:
  - A host on `v0.2.0` or earlier, or on a commit from before the move, whose
    messaging channels still hold forms upgrades first through the marker tag
    `forms-on-channels-move-last`, commit
    `fc5a0fce49a54d545f5a621ef7244bed61514b9c` (a marker, not a release; it
    publishes nothing), and moves its forms there as that commit's notes say.
  - A host that applied its own copy of the template edits that copy once: its
    imports of `FORM_COLUMNS`, `channel_public_id`, `channels_holding_forms` and
    `holds_form` no longer resolve (`default_webform_schema` and the
    `validate_publishable` and `validate_version` it imports from
    `angee.webforms.validators` still do). Keep the file's name and its
    `dependencies` exactly as they are, and make the rest:

    ```python
    from django.db import migrations


    class Migration(migrations.Migration):
        # The move of webform channels to forms, applied: its data step is retired, its schema steps stay.
        dependencies = [...]  # unchanged
        operations = [
            migrations.RemoveConstraint("channel", "uq_messaging_channel_webform_slug"),
            migrations.RemoveField("channel", "slug"),
            migrations.RemoveField("channel", "is_published"),
            migrations.RemoveField("channel", "form_schema_version"),
            migrations.RemoveField("channel", "form_schema"),
            migrations.RemoveField("channel", "max_body_bytes"),
            migrations.RemoveField("channel", "max_field_bytes"),
        ]
    ```

    This is the one case where an applied migration is edited, and it is safe:
    the file keeps the same schema operations, so the migration state is the
    same and no database operation changes. A database that applied it runs
    nothing again, `makemigrations messaging` reports no changes, and a fresh
    database replays it as the removal of the columns its initial migration
    created. Emptying the file instead would leave those columns in the state,
    and `makemigrations` would author their removal again.
  - Every other host needs nothing.
- `angee.messaging`, `angee.nexus`: **Changed behaviour.** A message's sender is
  read from `Message.sender` alone. Ingest no longer writes a `from` participant
  row beside it, so a message's participant rows are its recipients (`to`, `cc`,
  `bcc`) and the GraphQL `participants` of a message ingested from now on no
  longer lists its sender; a message ingested before still lists its `from` row
  until the follow-up that renames recipients deletes those rows. Every read that
  found a sender through that row reads the message instead: a party's and a
  circle's correspondence timeline (`CorrespondenceKind`) and its invalidation,
  untitled thread labels (`ThreadQuerySet.conversation_labels`), the inbox
  Participants pane, which lists the sender first and then the recipients, and the
  email envelope's `From`. Mail sent from here, whose messages never had a `from`
  row, now appears on the sender's timeline and in their party reads. A trashed
  inbound message no longer names an untitled thread, for any reader.
  **Upgrade:** `MessageQuerySet.involving_parties` is removed; select
  `pk__in=MessageQuerySet.ids_involving_parties(parties, handles=..., messages=...,
  recipients=...)`, the ids of the messages given parties sent or received, built
  on `MessageQuerySet.ids_involving_handles` (the same for given handles), or test
  `.exists()` on it with the eligibility inside `messages`.
  `MessageQuerySet.involving_parties_filter(parties, handles=..., participants=...)`
  is removed too; filter with `pk__in=MessageQuerySet.ids_involving_parties(parties,
  handles=..., messages=..., recipients=...)` instead.
  `MessageQuerySet.involved_handle_ids` is the reverse, the handles that sent or
  received given messages. Read a message's sender from `Message.sender`, never
  from its recipients.
- `angee.base`: `MergeableQuerySet.redirect_groups` given a subquery selects
  `pk IN` the `UNION ALL` of its two indexed arms, the survivors and the rows
  redirecting to them, where it compiled to `pk IN (…) OR merged_into_id IN (…)`.
  PostgreSQL cannot estimate that disjunction and planned it as a scan of most of
  the table, under every party-membership read (a party's correspondence timeline,
  the inbox's sender and handle scopes). A performance fix: the rows selected are
  the same for every input, and values keep the disjunction, which the indexes
  serve.
- **Brand kits: the new addon `angee.brandkit`.**
  - **What it holds.** A brand kit (`BrandKit`) states one brand: its name; ten
    colours, one per hex input of theme customisation and named as the theme
    runtime names them (`brand`, `accent`, `neutral`, `canvas`, `surface`,
    `rail`, `success`, `warning`, `danger`, `info`), as light values; a heading
    and a body font stack (`font_heading`, `font_body`); a logo for light and one
    for dark backgrounds; the organization and postal address a mail footer shows
    (`footer_organization`, `footer_address`); and a voice note for people and AI
    drafts. Every signed-in actor reads kits; platform admins create, edit and
    delete them (`brandkit/brand_kit`).
  - **Font stacks** are a field, `FontStackField`, that checks every write
    reaching the database: a value written by `save`, `bulk_create` or
    `update()`, of any type, is checked, and an expression (`F()`, `Value()`, a
    function, and `bulk_update`, which writes through `Case`) is refused with a
    `FieldError`, since the database computes its result past the check. It
    admits family names of letters, digits, spaces and hyphens, bare or
    single-quoted, closed by an unquoted generic family. A bare family with a
    word that starts with a digit, a lone hyphen or a hyphen and a digit, or a
    CSS-wide keyword is refused. Double quotes are stored as single quotes.
  - **Logos** are images storage's `FileManager.ingest_image` put on its image
    drive; `BrandKit.clean` refuses any other file when a logo changes. The
    console reads the logos and writes neither.
  - **Exactly one default kit.** Once any kit exists, writes through `save()` and
    `clean()` keep one: the first kit saved becomes the default, saving another
    kit as the default takes the flag from the previous one, and the default can
    be neither unticked nor deleted, on any delete path. Changes of default made
    at once take turns: every kit is locked, in key order
    (`BrandKitManager.lock_default`), before any kit row by a save that can move
    the default, every console write and changeset revert of a kit, every delete,
    and a resource load that writes kits (once, before its first row), so the
    second change waits and then takes the default from the first. A save that
    marks a stored kit not the default rereads its flag under the kit's row lock,
    so an edit cleaned before its kit became the default is refused, as `clean()`
    refuses it, instead of leaving no default. A changeset revert restores the
    kit that was the default before the changeset ahead of every other kit, so
    reverting a change of default does not meet that refusal, unless the previous
    default points at a row the same changeset deleted (a purged file it showed as
    a logo or dark logo): the revert restores that row first, and another kit can
    then go ahead of the previous default and be refused. Two writers take kit
    rows without the lock: a file purge that clears the logo or dark logo of two
    or more kits, which can deadlock with a change of default (one of the two
    fails with a database error); and the
    second of two first kits created at once into an empty table, which fails on
    the conditional unique constraint with a database error (provisioning loads
    the first kit, so a person does not reach it). The same constraint refuses a
    second default written past the save.
    `BrandKit.objects.default()` returns it, or `None` before any kit exists,
    after a write past `save()` and `clean()`, and for an actor who reads no kit.
  - **The mail palette.** `BrandKit.mail_palette()` works out the colours a mail
    layout paints with (`canvas`, `surface`, `text`, `muted`, `border`,
    `primary`, `on_primary`, `link`) for a light and a dark scheme from the kit's
    seeds, as the theme runtime derives the app's tokens, with at least 4.5:1 for
    every text pair in both schemes; every colour is a lower-case `#rrggbb`.
    `BrandKit.contrast_warnings()` names the roles it had to move far from their
    seeds; they are advice about mail, shown on the kit form, and never refuse a
    save. The derivation also lives in `packages/ui/src/theme/runtime.mjs`; tests
    read the runtime's colour names, inks and mix weights and fail on drift.
  - **The shipped kit.** The install tier ships one kit stating the Angee brand:
    the Angee theme's customisation defaults and its sans stack. It states no
    default, so on a fresh install it becomes the default by being the first kit
    saved, and every seeded field is `create_only`. A shipped kit that is not the
    default may be deleted; the next load recreates it as an ordinary kit.
  - **Console.** Settings gains a Brand kits page, shown to those who may create
    kits: the list of kits and the registered kit form, whose contrast warnings
    focus the colour they name.
  - **New projects.** A project rendered from the web project template with the
    `full` addons profile lists `angee.brandkit` in its `settings.yaml`
    `INSTALLED_APPS`; the default profile does not. The `angee` meta-distribution
    requires `angee-brandkit`.
  - **Upgrade.** An existing project adds `angee.brandkit` to its roster
    (`INSTALLED_APPS` in `settings.yaml`), writes its migration with
    `makemigrations brandkit`, and provisions, which migrates, synchronizes the
    permission schema and loads the install tier with the Angee kit.
- `angee.webforms_messaging`: a form's channel is never blank and is stored
  without the spaces around its id. A whitespace-only channel is refused under
  `target_config.channel`, for an acting user before anyone asks whether they may
  write on it (it was a permission refusal) and for system work (it was stored);
  a padded id is stored stripped, so a second form on the same channel and slug is
  refused even when its id was given with spaces. The configuration's JSON
  schema is unchanged. Upgrade: no migration; a form stored with a blank channel
  is refused at delivery as `config_invalid` (it was `channel_missing`) until its
  channel is set.
- `angee.webforms`: a form stores its target's configuration as the target's
  `config_model` validates it. `Form` composes `ImplDefaultsMixin` with
  `target_config` as its configuration column: every save normalizes it, system
  work and a declared form's resource row included, so a configuration the model
  refuses is not stored, and `Form.clean` leaves the validated value on the form
  before it compares it with the stored one or the target's own `clean` reads it.
  A refusal is reported under the member it is about (`target_config.slug`), from
  `clean`, `save` and a resource load alike, where `clean` used to put every
  message under `target_config`. A form made with no configuration for a target
  whose `config_model` has defaults now stores those defaults, where it stored
  `{}`. A response whose form's stored configuration no longer validates (its
  target's `config_model` tightened since the form was saved) is refused as
  `config_invalid`, for every target: kept by its code alone and not tried
  again; staff correct the form's target configuration, then deliver it again.
  Upgrade: no migration. A form whose stored configuration its target's model
  refuses is refused at delivery as `config_invalid`, and an edit that saves its
  configuration must correct it; a save of other fields with `update_fields`
  leaves it alone. From the release that carries the declared form (the entry
  "An addon declares a web form as one resource row" below): a consumer whose
  resource files already declare a `webforms.Form` row, with its versions and
  aliases in files of their own, moves the served version's content into the
  row's `version`, its aliases into `aliases`, lists `retention_days` under the
  entry's `create_only`, and deletes the other files; until then the load
  refuses the form's file. The row keeps its xref and path, so the form is not
  made again: when the declared content equals what the form serves, no new
  version is made, and a published form stays published.
- `angee.base`: a model composing `ImplDefaultsMixin` names its configuration
  column in `impl_config_field` (default `config`). Every save stores the
  selected implementation's validated configuration in that column, system work
  included; a refusal is reported under the column's name, with the same path
  below it (`settings.retries` for a column named `settings`); the configuration
  defaults seed that column; the model check (`angee.E046`) looks for it. Models
  that name none keep `config` and behave as before. Upgrade: nothing.
- `@angee/ui`: **Changed behaviour.** A record form decides in one place
  whether its save can write a field, and its check, its controls and what a
  create displays read that. `pathWritable` (`form-view-model.ts`) holds the
  rule: the paths the save writes (`formWritablePaths`) are, of the record's
  form fields, those the form's mode writes (the model's updatable fields on
  an edit, its create fields on a create), or every path under the form's own
  submit owner, which receives the whole values. The save's fields are the
  record's form fields it can write, which the payload reads, its resets of
  hidden fields included. Whether the record redacts a field is a second fact
  with one owner, `fieldIsRedacted`, which the body's locks and the save both
  read; the body's copy is deleted. The check, the member marks and the
  banner's claim read the save's fields the record does not redact, so the
  check never asks a field the save cannot write or the record redacts,
  whatever its widget; a redacted field the form itself wrote (a preset's
  write, a hidden reset) is still sent, and a flat one it only loaded is not.
  `fieldControlReadOnly` decides whether a control takes edits: a field
  read-only as declared and resolved, one the record redacts whatever its
  widget declares, or one the save cannot write (a path no form field declares
  included, a page-rendered `BoundDescriptorField` among them) is read-only,
  the last unless on a saved record its widget declares `writesOwnValue`.
  `formDisplaysField` decides whether a create displays a field: not one the
  save cannot write that holds no value (`isEmptyFieldValue`), in the sheet,
  its panes, the status and the body, read from the form's live values; the
  body's own rule for an empty read-only status on a create is folded into it,
  keeping the one part it decided alone, a read-only status the save could
  write. A section with nothing to show (`isEmptySection`) renders nothing and
  is no pane, so a pane left with no field is no longer listed, on a create
  and on an edit where a condition leaves it none. The record rail's rule that
  a row's field must be one the metadata reads moved into
  `displayedRailGroups`, so the save's fields leave such a row out as the
  rail's display already did. The form's own lock still reads the declared
  read-only of its fields, and what a form sends is unchanged. Before, a field
  the model did not update kept an editable control on an edit, as a field
  outside the create fields did on a create, and the save dropped what was
  typed there; a required one left empty blocked the save; a create showed a
  field it could not write, when it held no value, with that editable control
  or, declared read-only, as a bare label; a redacted required field left
  empty blocked the save with its message under the lock; a page-rendered
  control for a path no form field declares took typing the save dropped; and
  a required rail row whose field the metadata did not read blocked the save
  with nothing on screen. `WidgetDefinition.writesOwnValue` marks a widget
  that, on a saved record, commits through its own action, or not at all, and
  decides its own editability; on a create it changes nothing. It is read from
  the registered definition, so such a widget is registered eagerly, not
  through `lazyWidget`. The shared `visibility` widget, `projects.phase` and
  `angee.tags.recordTags` declare it. Limits: a page-rendered control for a
  path the record redacts is read-only but shows no lock, since
  `LabeledDescriptorField` shows the field's marks without the restricted one
  the form's rows render; a structured field still goes whole once one of its
  members changed, so where the record redacts it and a preset writes one
  member, the untouched members go as the placeholders the form loaded, as
  before. A pane the person had chosen that is dropped gives way to the first
  pane, and is selected again when it returns. **Upgrade:** a registered
  widget that writes by itself on a saved record must declare `writesOwnValue:
  true`, or its control turns read-only on an edit where the save cannot write
  its field; a component a form renders directly is outside the rule. A
  control a page renders for a path no form field declares is read-only unless
  the form's own submit owner saves it: declare the field, hidden if need be.
  A create no longer displays the empty read-only rows of fields outside the
  model's create input, nor a pane that holds only such rows; a `defaultValue`
  or a create seed keeps one displayed.
- `@angee/ui`: **Changed behaviour.** A record form decides in one place which of
  its declared groups it displays for a record, and its fields are its own and
  those groups' fields. `formDisplaysGroup` (`form-view-model.ts`) holds the three
  conditions: a `savedOnly` group is no part of a create form; a group carrying a
  contribution's `permission` shows on a record that holds it, so never on a
  create; a group of a row-decided container child shows on the records that
  admit the child. The sheet's sections, its pane groups and the fields the form
  checks and saves (`displayedFormFields`) read it; a contribution's tabs ask it
  for their child's permission and admission, and its actions for their child's
  admission alone, since a contribution's permission does not gate the actions it
  contributes. The section filter that decided the permission and the admission a
  second time and the save's own admission filter are deleted, and `formSections`
  takes the predicate where it took `isCreate`. The record rail has its own,
  `displayedRailGroups` (`form-view-rail.tsx`): the child's admission, the group's
  and the child's permission and each row's permission, read by the rail's
  display and by the save, which both also leave out a row whose field the
  metadata does not read. The record's fields are the form's field list less the fields of
  the page's own groups it does not display (a page's field list also lists its
  groups' fields), then the fields of the groups it displays, the first
  declaration of a name winning: where every group is displayed they are the
  fields the form had, declaration for declaration, and a field the page declares
  outside its own groups stays, with the page's declaration, whatever a
  contribution re-declares. A field only undisplayed groups declare is no longer
  one of them: a required one left empty no longer blocks the save with nothing
  on screen, nothing is sent for it (no create seed, no `defaultValue`), and a
  server refusal of it is still named in the banner with its own text but called
  highlighted nowhere, and marked invalid only on a control a page renders for it
  itself. Before, a required field left empty in a `savedOnly` group on a create,
  in a contributed section whose permission the record lacked, or in a rail row
  behind such a permission blocked the save silently, and a `savedOnly` group's
  field was sent on a create. The ungrouped section holds the form's fields that
  neither a page's own group nor a displayed contribution declares, so a page's
  own field that only an undisplayed contribution re-declares now shows there,
  with its message when it fails a rule; before, it showed nowhere unless it was
  the title, status or body, though it was checked and saved, so a required one
  left empty blocked the save silently. Every group's section keeps its key, order
  and sequence, and where that field is the page's only ungrouped one the
  ungrouped section now comes in front of them; the
  title, status and body are chosen among the record's form fields, so a field
  only an undisplayed group declares is no longer one on a create (a `savedOnly`
  group), on a record lacking a section's permission, or on an edit while its
  record loads. A control a page renders itself for a field only an undisplayed
  group declares is read-only and sends nothing, unless the form's own submit
  owner saves it (before, what was typed there was sent: a `savedOnly` group's
  field on a create, a permission-gated section's field on a create or on a
  record lacking the permission). Limits: a rail row
  sharing its name with a field only an undisplayed section declares decides its
  own visibility. `formFields` still registers every candidate, so any record's
  values load.
- Addons require django-zed-rebac 0.38.0, a security release (advisory
  GHSA-r4c4-cvfj-jgcf); versions before it are excluded. A queryset evaluated
  under two decisions, evaluated again after its scope raised, or embedded in a
  statement built under one actor and read under another, could read with a
  permission scope other than the one in force, or with none; a prefetched
  related manager streamed with `iterator()` read every row of the relation; and
  a queryset could hold rows before their redaction and guards had run. Each
  statement now carries the scope decided for that evaluation. A queryset built
  and read under one decision sends the statements it sent before.
  **Upgrade:** a consumer may meet three changes. Embedding a queryset that pins
  no actor, with no actor and no `sudo()` block in force, raises
  `MissingActorError` in strict mode, as reading it does. A queryset embedded
  inside a `sudo()` block no longer carries the bypass outside it: make it eager
  with `scoped()` inside the block, or give it its own `sudo(reason=...)`. A
  prefetched related manager's `iterator()`, `aiterator()` and `aggregate()`
  need an actor. The library's changelog lists all seven under 0.38.0.
- `@angee/ui`: **Changed behaviour.** A form dialog opens with focus on its first
  field. Before, every dialog built on `DialogForm`, every `MutationDialog` and
  `ActionFormDialog` among them, opened with focus on its Close button: `DialogForm`
  set no initial focus, so Base UI focused the first tabbable element in the popup,
  the header's Close, and a person who opened a dialog and typed at once wrote
  nothing. `DialogForm` now gives Base UI's `initialFocus` the first field in the
  dialog's body that a person can change: a control that holds a value (a native
  `input` other than a button, image or hidden one, a `textarea` or a `select`, an
  element with one of ARIA's input roles, or an editing host, the element that
  carries `contenteditable`), in the tab order and shown, and neither disabled
  (natively or with a reason), read-only, hidden nor inert; of a named radio group,
  the checked radio, else the first, as Base UI's own tabbable query picks. Whether
  a field shows is Base UI's own test: its `visibility`, then `checkVisibility`
  where the platform has it, else its `display`. A control that only performs an
  action, a button, a link or a menu trigger, is never a field, so a dialog whose
  body holds only text and buttons (a list of verbs, an error banner with Retry, a
  person's Remove access) keeps focus on Close, as does a dialog with no field: with
  none, `DialogForm` returns `null` and Base UI's own choice stands. A field whose
  control is a plain button with no input role is passed over too: the `date` and
  `datetime` widgets' pickers, the `statusbar` widget's stage buttons and an empty
  `list` widget, whose only control adds an item. Opened by touch through its
  trigger, the dialog focuses itself, as Base UI does for touch, so no on-screen
  keyboard rises over it. Base UI learns how a dialog was opened only from its
  trigger, so a dialog opened through its `open` prop cannot tell a touch, and the
  platform answers instead: where the primary pointer is coarse
  (`(pointer: coarse)`, read through `useMediaQuery`), every opening focuses the
  dialog itself, one from the keyboard through its trigger included. A tablet with a
  hardware keyboard therefore never gets the field at the opening, while on a touch
  laptop, whose primary pointer is fine, a dialog gets its field unless a touch on
  its trigger opened it. The choice is made once, as the dialog opens: a field whose
  widget's code is still loading then is passed over, and focus stays where it went
  once the field shows. With focus in a text field, Enter submits the form when its
  submit is enabled, as it always did once a person had clicked into the field;
  before, Enter at the opening pressed Close; it shows in a dialog whose submit is
  enabled as it opens, such as one that asks only for an optional reference before
  marking something done. A key that is already down when the dialog opens does
  nothing in its form: until a fresh keydown (one that is not a repeat) reaches the
  form, `DialogForm` stops each repeated keydown and each keyup in the form's
  capture phase, before any control sees it, so the held Enter or the released Space
  that opened the dialog neither submits it nor flips, checks or picks its first
  field; from the first fresh keydown on, keys act as before, and each opening
  starts over. Where focus is on the dialog itself (opened by touch, or with a
  coarse pointer), keys do not pass through its form: a held Enter or Space does
  nothing there, but a held Escape closes the dialog. Focusing a field shows no
  message, since the dialogs that check their own rules check at a change, and opens
  no picker. Where focus goes when the dialog closes (`finalFocus`,
  `DialogReturnFocusContext`) is unchanged, and no caller passes anything new.
- `@angee/ui`: **Changed behaviour.** A record form and a dialog decide which
  rules a field fails through one owner, `fieldRuleErrors` beside
  `structuredFieldErrors` in `field-values.ts`, and whether a plain field's value
  is empty through one predicate there, `isEmptyFieldValue`; the record form's
  private emptiness test and the dialog's `emptyDialogValue` are deleted, with the
  per-field decision each surface wrote. Each surface keeps only its own facts:
  which fields it asks (a record form the fields its save writes for the record,
  `formFieldsFor`, whose descriptor is neither hidden, nor read-only as resolved
  for its values, nor excluded by its condition; a dialog the fields shown, neither
  `readOnly` nor `readOnlyWhen`), how it reads a value (a dotted path or one flat
  key; both read a top-level key holding `undefined` as absent), which fields
  count as required (a record form adds the model's required-on-create names on
  a create), and whether constraints are checked (a dialog with a schema
  resolver leaves them to it). Inside a structured field `required` means
  presence, at every depth: a required field with a presence flag, a template or
  a bound, and a required member, are now refused with "This field is required."
  when left out (absent, or a `null` they do not allow) where only a
  presence-required one was; a list item is always present, so no item's verdict
  changes. A blank text, a text of blanks, an empty list and an empty object stay
  values that the field's own bounds judge (an empty text under a minimum length
  of one in a field neither omittable nor nullable still reads as required). The
  backend's FormSpec projections mark every required property presence-required,
  so forms built from them refuse nothing new; a hand-written FormSpec object
  whose `required` names a member no longer lets a `MutationDialog` submit
  without it. At the opening a `MutationDialog` keeps Save enabled while a
  required member of an object field that is not itself required is left out,
  and shows the message when Save is pressed; it disables Save silently while
  such a member of a required object field, or a required `omittable` field, is
  left out. An `ActionFormDialog` without a resolver disables its submit silently:
  a missing member's message shows once another member of its object field is
  edited, and a submission that reaches the form anyway shows each message; a
  record form shows the message at the save. A plain field outside the
  structured walk still fails `required` when empty, `null` included. The client
  no longer checks values a person cannot see or change, and the server answers
  for them with its own message: a record form skips a field whose descriptor is
  hidden, a field read-only as resolved (its flag, its `resolve`, `createOnly` on
  an edit, `editOnly` on a create), and a field outside the fields its save
  writes (a section the record's implementation does not admit); where one held a
  value the check refused, the save used to stop, with nothing on screen for a
  hidden field or one outside those fields, though a structured field required
  without a presence flag was not refused when left out or blank. Below the top
  level, on every surface, a member or list item that is hidden or read-only is
  not checked, nor anything under it, as the object and list widgets show no
  control for a hidden member and a read-only control for a read-only one. A
  dialog reads a top-level key holding `undefined` as absent; a member holding
  one still fails `required` (a recorded defect). Where the record form still
  checks, or no longer checks, a field against that rule: a field declared
  hidden whose control the page renders itself (`BoundDescriptorField`) is no
  longer checked on the client, and a server refusal of it shows under that
  control and in the banner; and a control a page renders for a field outside
  the fields the save writes is no longer checked, and is read-only unless the
  form's own submit owner saves it, which receives what is typed there. A
  server refusal of a record-form field whose descriptor is hidden, that lies
  outside the fields the save writes, or that its condition hides now shows in
  the banner with its own text, as `name: message` under the field's raw name,
  as an undeclared field's does: "Please fix the highlighted fields" now names
  only the fields the save writes whose descriptor is neither hidden nor excluded
  by its condition, while every refused field's error is still set at its path,
  so a control the page renders itself shows it. What a form saves or sends, the
  messages' texts,
  `markMemberErrors` and how each submit gate is built are unchanged.
  `structuredFieldErrors` returns `required` for a required field or member left
  out that is not presence-required, returns nothing at or under a hidden or
  read-only member or list item, and takes the field's own required verdict as a
  new last parameter, `required`, which defaults to the field's flag.
- `angee.webforms`, `angee.webforms_messaging`, `angee.messaging`, `angee.resources`,
  `@angee/webforms`: **Changed behaviour.** **An addon declares a web form as
  one resource row**, published or left for a person to publish, and a form
  that names a channel no response could be posted on is refused when it is
  validated. `webforms.Form` composes
  `ResourceLoadMixin` with the adapter `FormResource`
  (`angee.webforms.resources`), as `Workflow` does with its definitions. A row of
  a `<NNN>_webforms.form.yaml` file names the form's fields, `version` (the
  content of the version it serves: `definition`, `languages`,
  `default_language`, `personal_questions`, `contact_question`), optionally
  `publish: false`, and `aliases` (the slugs it answers at, each a slug or
  `{slug, language}`). What a load does:
  - The row's ledger xref is the form's identity, never an alias, so staff may
    rename or delete an alias and the next load neither fails nor makes a second
    form.
  - Every row states its `version`; a row without one is refused, whether it
    would make the form or change it.
  - The first load makes the form, publishes its version through
    `FormVersion.publish` (unless the row declares `publish: false`) and adds
    its aliases. An unchanged row is skipped, so a form staff closed, a version
    they published and an alias they renamed stand.
  - A changed row that publishes applies the form fields it names and serves
    its content with the new `Form.serve`: the version served now when it holds
    exactly that content, otherwise the newest version when it is an unpublished
    one holding it, otherwise a new version, held to the version's fields and
    rules; either is published in the load's transaction. Content the form
    served before is published again as a new version. Missing aliases are
    added with the new `Form.ensure_aliases`, which takes each alias as a slug
    or a mapping of `FormAlias.ADDRESS_FIELDS` (`slug`, `language`), never
    removes or changes an alias the form has, reports every alias it refuses
    under `aliases` naming it (a slug given twice among them), and refuses a
    slug another form holds, also one it takes at the same moment. A closed
    form stays closed.
  - Any change of a row that publishes serves the declared content again: a row
    that changes only `name` or `theme_id`, reorders `aliases`, or whose entry
    gains a `create_only` field other than `version` replaces a version staff
    published since. An entry that leaves the questions to staff once the form exists
    lists `version` under `create_only`: the form is made serving it, and no
    later load serves it again.
  - A row that declares `publish: false` leaves the publication to a person:
    `Form.serve(content, publish=False)` prepares the declared content as an
    unpublished version, so the first load makes a draft form that answers no
    one, and publishes and opens nothing. A changed row makes a new unpublished
    version only when neither the version served nor the newest version holds
    the declared content, so a version staff published, a form they closed and
    a draft they prepared since stand. The publication judges the version when
    a person publishes it. A row that turns `publish` back on publishes the
    version it prepared, or serves its content as any published row does. A
    file that declares the form's `status`, or an entry that lists `publish`
    under `create_only`, is refused: the form's state follows its verbs, and
    under `create_only` a changed row would drop `publish: false`.
  - A version the publication refuses or its fields cannot hold, an alias
    another form holds, or a `target_config` the target refuses fails the load
    and leaves nothing; the ledger keeps the declaration that last applied.
  - `retention_days` is the deployment's once the form exists, since a changed
    retention removes responses: a file that declares it lists it under the
    entry's `create_only`, and the load refuses one that does not.
  - `target_config` names records by xref where the target's `config_model`
    declares a relation, and the load stores each one's public id. The `message`
    target already declares `channel` a relation to `messaging.Channel`, so a
    consumer names the webform channel its resources declare
    (`channel: acme.intake`); web forms reads only the target's schema.
    `Resource.objects.resolve`, `resolve_config_references` and
    `resolve_config_reference` take an optional `addon_aliases`, which the
    adapter passes so a reference resolves among the load's own addons, as the
    row's relation columns do. `AngeeResource.is_unchanged(row)` is the public
    form of the loader's hash skip.
  - `FormTarget.clean()` is new: a target refuses a configuration its owner will
    never take. `Form.clean` asks it, under `target_config`, when the target or
    its configuration changes and the form is validated (`full_clean`), as the
    console and the resource loader do, for an acting user and for system work
    alike; a plain `save()` does not ask it. The `message` target refuses a
    channel that is gone or has another backend. Until now only `permits`
    refused one, for an acting user, while system work saved such a form and
    every response was then refused `channel_missing`. Staff who choose such a
    channel in the console now get that `target_config` error instead of a
    `permits` denial. For an acting user the channel is read through their own
    access, so a channel they cannot read is refused exactly as a missing one;
    system work reads it elevated. `Channel.objects.require_backend_target`
    takes an optional `actor` for that read.
  - The writes are the load's: one transaction and its seed changeset. A load
    runs as system work; `Resource.objects.load_xref(…, actor=…)` saves the row as
    its named actor, so choosing the target asks the target's `permits`.
  `@angee/webforms` exports `publicAddress(slug)`, where a form answers, so a
  consumer links to its form without spelling `/forms/<slug>`.
  Upgrade: no migration (`ResourceLoadMixin` adds no column). A consumer that
  installs a form through code of its own declares the row instead, with the
  channel's file in `depends_on`, and deletes that code. A form that already
  posts on the declared channel and slug, made by that code or by the
  `webforms_messaging` migration template, refuses the declared one (one channel
  and slug take one form) and is not adopted by itself: bind it to the row's
  xref once, after it exists and before any load that carries the row, with
  `Resource.objects.bind_instance(addon=<the addon's app config>, xref=<the row's
  xref>, instance=<the form>, source="resources/<the entry's manifest path>")`
  under `system_context`, in `manage.py shell`. `provision` runs
  `resources load` right after `migrate`, so the bind needs a release boundary:
  when the move template makes the earlier form, ship the template in one
  release, bind once it has applied, and ship the row in a later release; a form
  the addon's code made is bound before deploying the release that ships the
  row. That load then applies the declared fields (not a create-only
  `retention_days`), serves the declared content (unless the entry lists
  `version` under `create_only`) and keeps the form's aliases. A form a staff
  member made on another channel or slug needs nothing, unless it holds a
  declared alias, which refuses the load until staff rename or delete it.
- `@angee/ui`: a member of an object field (a FormSpec `object` widget) named
  `type` shows its message. Before, a value that broke such a member's rule showed
  nothing on screen: a `MutationDialog` disabled Save, and a record form and an
  `ActionFormDialog` built with `jsonSchemaActionArgs` refused the submit, with no
  message and the member not marked invalid. On an error React Hook Form keeps,
  `type` is the library's own attribute, a string, and `fieldErrorMessages`
  skipped that key at every depth, also where it held a member's error. It now
  decides by the value: any value under `type` that is not an object
  (`MEMBER_ERRORS` among them) is skipped, and an object is walked as any member's
  error, so the message shows under the member, stays through an edit that still
  fails, and goes when the value is corrected. A bare value is a message only
  where the library puts message text: as an error given to `fieldErrorMessages`,
  or inside a `types` subtree; anywhere else a child that is not an object is
  skipped. `ref` is still never walked: the library keeps the registered control
  there, as a DOM element, a `Controller`'s object of functions, a plain
  `{ name }` for a control that attached no element, `{ type, name }` for a radio
  or checkbox group, or `undefined` for a path that is not registered, so a
  member named `ref` still shows no message, and `serverErrorsFromForm` still
  drops a server refusal of a member named `ref`. When the server refuses the
  object field and its member named `type` together, the field's own `type` and
  the member's error meet at one key: applied member first, the library's
  `setError` drops the member's error, so only the field's message shows; applied
  field first, both messages show, but `serverErrorsFromForm` returns only the
  member's. Which rules fail and what a form saves or sends are unchanged.
- `@angee/ui`: **Changed behaviour.** An `ActionFormDialog` that checks its own
  rules (its arguments are declared as `args`, or its definition brings no
  resolver) shows a failing value's message as the value changes. Before, it
  checked nothing before the first submit while its submit button was disabled as
  soon as a rule failed, so a value too short, in a top-level field or in a member
  of an object field, or a required argument typed and then cleared, disabled the
  button with no message on screen, and a person could not submit to see one. Now
  the form validates in React Hook Form's `onChange` mode, as a `MutationDialog`
  does: the message shows under its field at the change, while the button is
  disabled, and goes when the value is corrected. A value that already breaks a
  rule when the dialog opens, a required field left empty or a prefilled text
  shorter than its minimum, still disables the button with no message until the
  person edits that field. Editing one member of an object field checks the whole
  field, so it also shows the messages of the field's other members that break a
  rule, though the person has not touched them, while a failing field outside it
  that the person has not touched stays silent. A dialog whose definition brings a
  resolver, such as the one `jsonSchemaActionArgs` returns, still checks from the
  first submit, its gate counting presence only. `useActionForm` takes React Hook
  Form's `mode` as the new `UseActionFormOptions.mode` and hands it to `useForm`
  only when it is given, so a caller that passes none makes the call it made
  before and keeps `onSubmit`; a mode changed while the form is open applies from
  the next render, and a message shown under the old one stays.
- `@angee/ui`: **Changed behaviour.** A member of an object field (a FormSpec
  `object` widget) keeps its message. In a `MutationDialog`, which checks every
  change, a value that broke a member's rule disabled Save with no message on
  screen; in an `ActionFormDialog` and a record form, which check from the first
  submit on, the member's message showed after a refused submit and went at the
  next edit, though the value still failed. A list item's message stayed. Now, in
  a record form, a `MutationDialog` and an `ActionFormDialog` (unless its
  definition brings a resolver other than the one `jsonSchemaActionArgs` returns),
  a member's message behaves as a top-level field's: a `MutationDialog` shows it
  as soon as the value fails, and these forms keep it through an edit that still
  fails and remove it when the value is corrected; correcting one of two failing
  members removes only that member's message, and a member of an object inside the
  object behaves the same. A form whose resolver is another one an action form
  definition brings, or `createJsonSchemaResolver` used directly, still loses a
  member's message at the next edit, and a member named `ref` shows no message in
  any form, since `fieldErrorMessages` skips that key. Which rules
  fail and what a form saves or sends are unchanged. React Hook Form keeps a
  changed field's error only when it has a `type` or a `message`, or is a list's
  array, and an object field is one registered control whose members' errors sit
  under its own node, which had neither. `markMemberErrors`
  (`@angee/ui/views/validation-errors`) gives that node the `type` `MEMBER_ERRORS`
  (`"memberErrors"`), exported beside it, and no message, at the node of each
  object field (a field with an `objectTemplate`) the form shows for the values
  checked; a field without a template (a `json` field, a root of dotted fields, a
  scalar) is never marked. The record form's, `MutationDialog`'s and
  `ActionFormDialog`'s resolvers and the one `jsonSchemaActionArgs` returns run it
  on the tree they return, with the fields they show; `createJsonSchemaResolver`,
  which knows no fields, does not, and neither does any other resolver an action
  form definition brings. Code that compares such an error tree deeply expects
  that `type`.
- `@angee/ui`: **Changed behaviour.** A value that breaks one of a field's rules now
  says which, in a record form and in a dialog without a schema resolver: too short,
  too long, out of range, too few or too many items, or the wrong type ("Enter no
  more than 64 characters.", "Enter a valid whole number."). Before, each of them
  said "This field is required.". A cleared number field that is `omittable`,
  presence-required or bounded, and not nullable, now says "Enter a valid whole
  number." ("Enter a valid number." where its type is `number`) where it said the
  field was required; a required number field with no presence flag or bound still
  says the field is required. A missing value, or a `null` the field does not allow,
  still says the field is required, and so does an empty text under a minimum length
  of one character (a cleared slug) in a field that is neither `omittable` nor
  nullable; in a field that is either, it says "Enter at least 1 character.". A
  dialog with a schema resolver says "Enter at least 1 character." in each case, and
  for a text declared nullable with `anyOf` also "Enter a valid empty value. Enter a
  valid value.". The messages are the ones a dialog with a schema resolver already
  shows, and a count of one reads in the singular ("Keep no more than 1 item."): the
  bundle's `form.validation.minLength`, `maxLength`, `minItems` and `maxItems` now
  have `_one` and `_other` forms that interpolate `{count}`, not `{limit}`. The
  error's `type` is the rule's keyword (`maxLength`, `minimum`, `type`, ...); a
  missing value's stays `required`.
  `structuredFieldErrorPaths` is renamed `structuredFieldErrors` and returns, for each
  failing path, the rule it fails with its parameters (`FieldRuleError`,
  `{ path, keyword, params }`, exported beside it) instead of the bare path.
  `@angee/ui/views/validation-errors` newly exports `jsonSchemaErrorMessage`, the
  message function that was private to `@angee/ui/views/json-schema`, with
  `JsonSchemaRule`, the failed rule it takes, and `fieldErrorsFromRules`, which
  turns failed rules into a form's errors; a record form and a dialog use them
  without loading Ajv. `FormViewSurface.requiredMessage`, which nothing read, is
  removed.
- `@angee/ui`: **Changed behaviour.** Edits made in a record form's lines are now
  undo steps of their own; before, they were not: after a title step and then a
  cell edit, an undo reverted the cell edit together with the title, and a redo
  brought both back. One user intention is one step: adding a line is one step,
  typing in one of its cells another, and removing, duplicating or reordering a
  line is one step each. A widget's row patch is written inside its cell's group
  and ends it: a row patch sent after its cell's change in the same interaction
  joins that change's step, and one sent first, or alone, is a step of its own (a
  change sent after it starts another). Since a cell's group is named by its row's
  position, the lines editor ends the cell groups it started when their control
  commits, when a row patch for the cell is written, when the editor unmounts,
  before its own row operations, and right after the rows change under it
  otherwise (code that performs a row operation, or an undo, redo or discard); the
  history itself records a cell's step when another field starts. After a row
  operation by other code the steps are still one per intention and the interaction
  callbacks stay paired, but that late commit's path names whichever row then sits
  at that position, if any. `EditableLines` takes an optional `history` with the
  form's `perform`, `start` and `commit`; the record form passes it, so its
  `onFieldInteractionStart` and `onFieldInteractionCommit` now also receive a line
  cell's path (`lines.2.label`), a row patch's included. Without it the lines
  record nothing, as before.
  `useFormHistory`'s `perform` now reads the form's values after its action, so a
  change that sends no values notification, such as a field-array append, is still
  recorded. `emptyLineRow` and `duplicateLineRow` now return the row with a client
  key of its own (`duplicateLineRow` still drops the source row's id and key): a
  line added by code is built with one of them and then performed, so each undo
  back through it changes what the form shows. A row built by hand without a client
  key and performed while another field is being edited is a step undo cannot get
  past.
- `@angee/ui`: **Changed behaviour.** A record form's `object`, `list` or `rows`
  field showed its loading placeholder for good in a create form, and in an edit
  form once the widget's code was loaded. Those widgets refuse the empty string
  the form gave the field in a create form, in an edit form before the record's
  values arrived, and for a record that lacks the field. The form now gives an
  `object` field an empty object and a `list` or `rows` field an empty list, as
  it gives a `json` field an empty object. An untouched `object`, `list` or
  `rows` field is therefore sent as an empty container (`{}` or `[]`) when a
  record is created, as untouched `json`, `tagInput` and `many2many` fields
  already are. Before, such a field was left out of the create (or sent as an
  empty string when the model's metadata does not describe it), so the server's
  default or NULL applied: a form that declares one of these widgets on a
  nullable or defaulted column now writes the empty container instead.
- `@angee/ui`: a field's `resolve` no longer returns `name`, since the field
  keeps its declared name whatever `resolve` returns. A field type's `resolve`
  returns that type without `name` (`Omit<this, "name"> & { name?: never }` on
  `FieldDescriptor`), so a dialog (`DescriptorField`) or FormSpec
  (`FormSpecFieldDescriptor`) producer may return only its own members, and a
  subtype's own required members are returned with it; a type derived from a
  descriptor by `Omit` or `Pick`, the `<Field>` element's props among them,
  returns the base descriptor's. A returned value whose type carries a string
  `name` (a literal giving one, a spread of a whole descriptor, a value typed as
  a descriptor) is a compile error; a value typed without `name` or loosely
  (`Record`, `object`, `any`), a cast or JavaScript still reaches `resolveField`,
  which keeps the declared name. The fields `useImplConfigFields` returns have a
  `resolve` whose result no longer carries `name` (it carried the prefixed name
  before); what a form resolves a field to (`resolveField`) is unchanged, and
  nothing else changes at runtime. `resolveField` and `visibleFields`, internal
  to the package, now return the caller's descriptor type, so the dialog
  surfaces no longer cast their results. Upgrade: a TypeScript consumer deletes
  `name` from what its `resolve` returns; takes it out of a whole field it
  spreads there first (`const { name: _name, ...rest } = field`); annotates a
  helper that returned a descriptor type with that type's own result,
  `ReturnType<NonNullable<DescriptorField["resolve"]>>` for a dialog field's
  (TS2741 or TS2353 otherwise); no longer casts a `resolve` result to a
  descriptor type or passes one where a descriptor is expected (TS2352, TS2345,
  TS2322 otherwise), and lays it over the field instead
  (`{ ...field, ...field.resolve(values) }`); returns, from the `resolve` of a
  descriptor subtype with required members of its own, those members too; and
  reads a `useImplConfigFields` field's `name` from the field, not from its
  `resolve`.
- `angee.parties`: **Changed behaviour.** A person's and an organization's record
  form follows what the reader may do on that record. Their types project
  `permissions` (`delete`, `merge_away`, `share` and `write`), which the form
  reads, and each changes one thing:
  a reader without `write` (a contact reader, a directory's contact reader, a
  person a record was shared with to read) sees the person and organization
  forms read-only, where the form used to take edits the server then refused;
  Trash and Restore show only to a reader with `delete`;
  Share shows only to someone who may share the record;
  the list of who reads the record now appears for someone who may share it
  (it never did, since no person or organization read carried `share`);
  and "Merge into…" shows only with `merge_away`, so a contact manager, who
  writes a person but merges none away, no longer sees a verb the merge then
  refused. A list's selection of one record still opens "Merge into…": its
  rows carry no projection, and the compare page refuses whoever may not merge.
  Who may write, delete, share or merge is unchanged. `parties/person` and
  `parties/organization` gain `share`, their party's, delegated whole because
  sharing one writes the grant on its party. Only reads that select
  `permissions` pay for it, and no budgeted read does; the person read with
  it selected takes the same statements and, on PostgreSQL, the same planner
  memory as without it, for a reader in no contact role. Revision 42.
  Upgrade: nothing by hand; the provision chain's `rebac sync` applies it.
- `angee.parties_integrate_hubspot`: a HubSpot object record (a deal, a note)
  follows the person its contact landed on. When that person is merged into
  another, the merge moves the contact to the survivor, and the record is
  stated again on the survivor at its next read: the stream's daily sweep, or
  at once on a resync of the stream. Only the records of that contact are
  stated again; HubSpot need not change them. Each record's link keeps a
  dependency digest, the record's contacts, sorted, each with the key of the
  party its link points at (none for a contact without one), read for a whole
  page at once, and integrate's driver compares it as it compares a mapping's
  version. A mapping writes nothing new, but its `apply_record` must be safe to
  run again, as a version change already required. Upgrade: no migration. After
  the upgrade every object record that names a contact is stated once more at
  its next read, because no link holds a digest yet (a record naming none is
  not); that covers merges made before the change, and replaces moving a
  mapping's version by hand after a merge.
- `@angee/ui`: **Changed behaviour.** A dialog submits only the fields it shows:
  a field a `showWhen` hides, when the dialog opens or after a value was typed
  into it, is not submitted, and shows its initial value when it shows again,
  as a record form's draft holds only the fields it shows. `DescriptorFieldList`
  takes `unregisterHidden` with its declared `fields`, which `MutationDialog`
  and `ActionFormDialog` set: a field the list declares or showed and does not
  show leaves the form's values and keeps its default (a path a shown field
  still holds or lives under stays), and a returning field takes that default
  back before its control renders. A list showing part of a larger form (the
  workflow studio's inspector) leaves it off, so a field it stops listing keeps
  its value. `DescriptorFieldList` no longer takes `resolvedFields`; pass
  `fields`. `DescriptorField.branchReset` stays and its docstring says what it
  is: the quiet re-initialization of the fields that depend on a choice, which
  a preset (`prefill`, validated and dirty) is not. The storage mount dialog no
  longer checks the file handling before it sends the copy target, and the
  operator's workspace dialog's template preset seeds only the chosen
  template's inputs.
- `@angee/ui`: dialog descriptor fields (`DescriptorFieldList`, under
  `MutationDialog`, `ActionFormDialog` and the workflow studio) use the record
  form's owners. Which fields a set of values shows is `visibleFields`, and a
  `resolve` never renames a field's value path, in a dialog or a record form
  (`resolveField` keeps the declared `name`). What a changed preset writes is one
  decision, `seedPreset`, over one `PresetMemory` per form: a dialog now honours
  `prefillPreserveDirty` and `prefillReplace` as the record form does. With
  `prefillPreserveDirty`, a target whose value is the person's own (they changed
  it, or it is dirty and no longer the seed written there) is kept unless
  `prefillReplace` names it, a named target is replaced and marked dirty, and any
  other target is written without marking it dirty; without it, every seed
  replaces its target and marks it dirty. `createOnly` never withholds a dialog's
  preset, since a dialog has no edit mode that locks a `createOnly` field.
  `DescriptorFieldList` now requires an `ActionFormProvider`, which holds the
  form's memory for as long as it is mounted (a dialog mounts a fresh one for
  each session); a host with its own form takes both from `useActionForm`. A
  record rail field the sheet also declares is visible by the sheet's
  declaration (`showWhen`, `resolve`); its rail row decides only how it
  presents, and one rail row never decides another's. The module-level
  `resolveDescriptorFields`, never exported from `@angee/ui`, is removed.
- `angee.base`, `angee.integrate`, `angee.parties`, `angee.knowledge`, `angee.parties_integrate_hubspot`:
  a record a bridge creates carries its source's creation date. `created_at` is a
  `CreatedAtField` (`angee.base.models.timestamps`): Django's `auto_now_add`, except
  that an insert keeps a time its creating owner stated for it with
  `TimestampMixin.stamp_created_at` (a future one clamped to now), once. Every other
  insert stamps now, whatever the attribute holds, a cloned or re-inserted row's
  included, and fixtures loaded raw keep their values, as before. It deconstructs as
  Django's `DateTimeField`, so no host migrates, and its column types as one in
  expressions. What changes, in plain words:
  - A person a directory contact makes is dated by the source (HubSpot's
    `createdAt`), and a party's date is the earliest its provenance states: a
    contact landing on a younger person, or a merge folding an older record into a
    younger survivor, moves it earlier, never later (`Party.backdate_creation`). A
    contact re-read unchanged moves its person the same way: an adapter's
    `on_revalidated` may now project, from the payload just stored, a fact its change
    comparison leaves out, idempotently and without applying the record.
  - A batch merge's "oldest record survives" now means the record its sources have
    known longest, not the one imported here first.
  - The People and Organizations lists' Created column, its sort and its grouping
    by month show the sources' dates for imported records; a record made here
    shows when it was made here.
  - History's `+` snapshot carries the stated date, while its `history_date` stays
    the moment the row was recorded here.
  - A note page a mapping makes from a source's text carries the text's own time
    when the mapping passes it (`Page.objects.create_in(..., created_at=)`,
    `RecordBinding.objects.write_sourced_page(..., created_at=)`).
  - Handles, statements and record links keep the moment they were recorded;
    registrations and orders state no date until their owner reads an arrival
    stamp of its own.
  Upgrade: no migration. A contact read before this release has no time in its
  stored payload: its next read from the source stores it and moves its person,
  changed or not. The daily sweep re-reads every contact, so within a day of the
  deploy, while the directory syncs, every person carries the earliest time its
  sources state; a Resync of the contacts stream, or a change at the source, reads
  a contact sooner. Every provision also runs `backdate_parties_from_sources`, the
  catch-up for payloads already holding a time; its line gives the counts (moved,
  already as old, records stating no time) and, when it moved any, the earliest and
  latest new time, never a name or an id, so it is not the total of what moved.
  Requires
  `strawberry-django-aggregates` 0.15.0 (the GraphQL manifest's floor), which
  aggregates the created-time field as the `DateTimeField` it stores: with
  0.14.1 a grouping by `created_at` loses its type and date buckets.

- `angee.parties`: roles of its own, `parties/role` (`PartiesRole`):
  `contact_reader`, `contact_manager` and `contact_admin` hold on every party,
  and on the handles, addresses, relationships and circle memberships it holds
  (through the party: a handle no party holds is no role's), and on every folder
  and circle, what a per-record `reader`, `editor` and owner hold on one, but
  for what a role's side effects would lend: a party merge takes the new
  `merge_away` (`Party.MERGED_PERMISSION`) and a per-record read grant the new
  `share` (`rebac_grantable` on parties and handles), which a contact admin
  holds and a manager does not; no role writes a record task about a party;
  and of an account's own person the roles read the identity alone. A contact
  admin also reads every directory and shares its contacts
  (`parties/directory#share`, which now manages `contact_reader`), and
  connecting a directory stays with platform admins. Each choice is one line in
  `parties/party`: `role_private` (a contact reader reads private fields: yes),
  `role_delete` (a contact manager trashes a party, person or organization,
  which is `delete`: no), `role_write_as_subject` (the roles read record tasks
  about a party and write none), `role_merge_away` and `role_share` (merging a
  party away and granting per-record reads are a contact admin's) and
  `role_withheld` (of an account's own person the roles read the identity
  alone). The batch merge's gate becomes
  `batch_merge = merge_away & person->active_member`, so a contact manager, who
  merges no party away, is offered no set. A deployment that grants the platform
  admins' set onto a contact role makes every directory adopt, as documented and
  tested. An actor who holds no contact role plans exactly as before; a contact
  role holder plans one more `EXISTS` (on its role membership) in four of the five
  planner-gate documents and the account exclusion once in each person, party and
  organization statement, and stays within the gate's one-block allowance on every
  document: cheaper than an `editor` grant on every party row for the person and
  selected documents, a few percent dearer for connections and related. Revision 41.
  `angee.knowledge`: the people vault takes the roles by install grant rows on
  `knowledge/vault` relations named for them (`contact_reader`,
  `contact_manager`, `contact_admin`); a contact admin removes the vault's
  pages through the new `knowledge/vault#page_delete`, never the vault.
  Knowledge revision 11, extends revision 9. Nobody holds a role until
  a deployment grants it. Upgrade: a host generates one state-only `CreateModel`
  for `PartiesRole` with `makemigrations parties` (the anchor is
  `managed = False`, so Django issues no SQL), runs `rebac sync` for the raised
  revisions and loads the install tier.
- `angee.parties`: the batch dialog lists every group a list's "Select all N"
  matched by key, not by offset. It forwards the list's own groups read as the
  list sent it, order included (`AllMatchingGroups.read.orderBy`, the group's
  own key, nulls last, in the list's direction), and each next page is that read with
  its `where` narrowed to the groups past the last listed key, so a group added
  or removed while the list is read neither repeats nor skips another. The
  listing ends on a short page, not on the list's count, and says so when the
  number of groups it listed differs from that count. The reader takes the named
  `AllMatching` types from `@angee/ui` and refuses an order of more than the
  grouped field, which has no one-field cursor, and an order with nulls first
  (one rule, `groupCursor`, shared by the reader and the dialog). A
  page that ends on a key no cursor can step past (null, or not text) ends the
  listing rather than starting it again from the first page. A paged dialog says
  how far it has read ("Loaded N of M …", with the loading indicator) from its
  first render until every page is listed and previewed, and every dialog uses a
  preview only as it read it itself, fetched since it opened and not being read
  again: a reopened dialog reads its previews again rather than ticking from
  cached ones. A preview read's error shows only while that read is enabled, as
  the listing's does, so a disabled read never shows another reader's error.
- `@angee/ui`: a record form's rail shows a field exactly when the sheet would:
  visible for the form's current values (`showWhen`, resolved through
  `resolve`) and not `hidden`, decided by the same `visibleFields` the draft
  uses; a rail group left with no field and no content is dropped.
  `visibleRecordRailGroups` takes the form's values after the record.
- `@angee/ui`: in a record form, the targets a preset hides are dropped from
  the draft, and on save each preset field whose value changed writes its
  preset's value for every target that is hidden now and was loaded with a
  different value. `prefill` is now also called when the form is saved, so it
  must be pure. Choosing another kind and then the stored one again is
  therefore clean instead of dirty with nothing to save. `prefillReplace` is
  documented as what it is: the fields `prefillPreserveDirty` still replaces.
- `@angee/ui`: `AppearanceState` has `drafting`, whether a draft is open. The
  Appearance settings page keeps a draft open by it; it used to rely on `openDraft`
  being a new function on every render, which re-ran its effect after a Discard.
- `@angee/ui`: `AppearanceProvider` resolves the appearance once per input (the
  saved preferences, the catalogue, the host defaults, the system scheme, the lock
  and the draft), so a render that changes none of them no longer re-applies the
  token layers to the document or reads and encodes the boot cache.
- `angee.base`, `angee.resources`, `angee.workflows`: a merge refusal's reason
  names the record by its public id ("This record (tag_…) is loaded from
  angee.tags resources, which would recreate it; keep it instead.", "Workflow
  runs still working on this record (…) must finish or be canceled first.", and
  the merge's own refusals of a shared, still-referred-to or vanished record),
  never by its display name, which is personal data in any log or response that
  carries the reason. The merge module's docstring states the rule for every
  `ANGEE_MERGE_GUARDS` guard, and a test triggers each registered guard on a
  named record and fails for a guard it does not yet trigger.
- `angee.base`: `mute_changes(collect=MutedChanges())` is a collecting mode of
  the mute. The block also keeps the `(concrete model label, pk)` key of every
  row it suppressed, deduplicated and never the row itself, joining as the
  write's transaction commits, so a block or savepoint that rolled back
  contributes nothing. `MutedChanges.publish()` then observes each row once, as
  a full update in `(model label, pk)` order, through `transaction.on_commit` of
  the outermost scope, so each passes every adapter's own read gate. A row
  deleted inside the block, or a write that asked for no transport, is not
  observed. An ordinary mute is unchanged, including one nested inside a
  collecting mute, so the callers that mute on purpose and publish their own
  summary (workflows settlement, decisions, messaging teardown and fan-out) are
  untouched; `publish_bulk_update` coalesces under a collecting mute only.
- `angee.base.testing.fixtures`: `relationship_storage(mode)` runs a block on the
  other REBAC relationship storage with the session baseline carried there (copied
  with `rebac migrate-storage`), restoring the setting and that table on exit. A
  test that sets `REBAC_LOCAL_BACKEND_STORAGE` alone reads a table without the
  baseline's grants and is refused what they grant; storage-parametrized tests
  switch through it. Parties claims through a rule source are covered in both
  storages.
- Stack templates `dev`, `local` and `staging`: `serve_workers` defaults to 2
  instead of CPU count. Each production Django worker loads the whole
  application, about 550 MiB with nothing shared, so the CPU-count default
  took 33 processes and 15.6 GiB on a 32-core host. `0` still opts into CPU
  count. A stack keeps the value its answers file records;
  `angee stack update --template --input serve_workers=<n>` changes it.
- Addons require django-zed-rebac 0.37.0. On PostgreSQL, where an actor's grant profile
  folds constant arms, each id set keeps one planner bound instead of one per arm, so a
  role an actor does not hold costs it nothing; rows, decisions and statement counts are
  unchanged. The member planner-memory ceilings are lowered to the new costs: person
  351 to 327 MiB, selected 711 to 695 MiB (projects, connections and related keep theirs).
- `@angee/ui`: a person's color scheme has one writer and a first-paint cache
  that follows it. Under an appearance provider the user menu no longer mounts
  the browser-local scheme (`useColorSchemePreference`), which wrote its own
  preference (`system` there) over the saved one when the shell mounted, on an
  OS scheme change and on a storage event; the menu's toggle reads and sets the
  provider's scheme, and the browser-local scheme is read, applied and followed
  only in a tree without a provider, as before. A locked app now writes the
  boot cache (`angee:appearance:3`) with the person's own theme, options and
  scheme, resolved as if the app were not locked, so a scheme chosen there
  paints on the next load instead of only once React applies the saved
  preference.
- **Public web forms: the new addon `angee.webforms`, and its bridge to
  messaging, `angee.webforms_messaging`.**
  - **What it holds.** A form (`Form`) is what staff manage: whether it takes
    submissions, which version the public answers, and what a response becomes.
    A version (`FormVersion`) holds the questions in every language the form is
    written in, as a checked subset of a SurveyJS definition. An address
    (`FormAlias`) is a public slug of a form, optionally in one language. A
    response (`Response`) is one submission, kept as received before anything is
    made from it, once per form and `submission_id`. A target (`FormTarget`,
    `ANGEE_WEBFORM_TARGET_CLASSES`) turns a response into a record of the addon
    that owns it; `store`, the default, keeps the response as the record. A
    target's addon declares the type its target makes, as a relation on
    `webforms/response_record` in its `permissions.extends.zed`; a delivery
    that returns a record of a type nobody declared fails. Forms
    are managed by platform admins and the `webforms_admin` role, from the
    console's forms, versions, addresses and responses.
  - **The public address** of a form is `forms/<alias>`, and it answers by what
    the request accepts. A browser, whose first `Accept` type is `text/html`,
    gets the public page from the ingress. Every other request reaches Django:
    `GET` describes the version the form serves, and `POST` keeps one submission
    (`{submission_id, version, language, answers}`) and answers
    `202 {"submission_id"}`, and only that again for a resend, even after the
    form closed. The shared guard (`angee.server.ingress`) runs before anything
    is read, within the `ANGEE_WEBFORM_*` bounds the addon declares (body bytes,
    rate-limit burst and window, honeypot field, token hook).
  - **The public page** is a standalone page: the addon's web package declares
    it (`angee.pages` in `web/package.json`), the web build emits it and the
    ingress serves it. It loads nothing of the application, reads the JSON
    description from the same address and posts the submission to it.
  - **The rules.**
    - A published version never changes; a change is a new version, and a
      response pins the version it answered.
    - Stored markup (`html` blocks and `completedHtml`) is an allowlist of simple
      tags in one plain spelling, and anything else is refused when the version
      is saved.
    - A failed delivery keeps its failure's class and never its message, which
      could quote an answer.
    - Delivery is retried by `webforms.redeliver_responses`, eight attempts in
      all, and a response its target's owner refused (`DeliveryRefused`) is not
      retried.
    - Retention removes every response once its form's `retention_days` since
      receipt have passed, delivered or not, and before that the console shows
      what is undelivered and when it expires.
    - Erasing is per response, or by the record a response became
      (`Response.objects.erase_for_record`, and automatically when that record
      is deleted), and a person's responses are found by their contact through
      the console's filter.
    - A target is chosen only by someone its owner lets make its records
      (`FormTarget.permits`).
    - Known gaps: who chose a form's target is not recorded, and it is not
      checked again at delivery. The staff form does not prefill a target's
      default configuration: `ImplBase.effective_defaults` writes defaults under
      `config` only, and a form's field is `target_config`; a follow-up at base.
      A form that posts on a messaging channel keeps a copy of the answers in
      messaging (the message's envelope and body, with the claimed address),
      which erasing the response does not reach, because messaging has no verb
      that redacts an ingested message; the fix, a target erase hook and a
      messaging redaction verb, is a follow-up. Messaging's refusal of a
      removal of the channel's form columns at `migrate` (below), with its
      check `angee.E054`, is interim: deleted once the framework pins
      django-compose 0.1.0.dev14, whose drop guard judges pending removals at
      migrate time. With that pin the bridge's template keeps its `RunPython`
      and its `RemoveConstraint`, writes each of its six removals as
      django-compose's `IntendedRemoveField`, and can drop
      `moves_webform_channels`; the template's update ships with the pin,
      because an unapplied host copy that still uses plain `RemoveField` is
      then refused at `migrate` (it fails safe) and must be copied again.
  - **A response posted as a message** is the bridge `angee.webforms_messaging`,
    which requires both addons; neither depends on the other. Its `message`
    target posts a response on a `webform` channel through
    `Message.objects.ingest`, as the message `webform:<slug>:<submission id>`,
    with the `webform` envelope `Message.webform_submission()` reads, so
    `angee.intake` captures it. The claimed address in the envelope is the
    answer to the version's contact question when that question asks for an
    email. The bridge declares `messaging/message` as a type a response can
    become (`permissions.extends.zed`). Someone may point a form at a channel
    only if they may write on it, and one channel and slug take one form: a
    second is refused when it is configured, and by the table when two are
    saved at once.
    A response is refused, and not tried again, as `channel_missing`,
    `message_exists` (the channel already holds a message under that
    submission's id which the response did not make) or `message_refused`. The
    `webform` channel backend is the bridge's,
    under the registry key channel rows already store.
  - **Messaging holds no form.** Removed from `angee.messaging`:
    `views.public_webform` and `urls.py`; `ChannelWebform` with `Channel.slug`,
    `is_published`, `form_schema`, `form_schema_version`, `max_body_bytes`,
    `max_field_bytes`, `uq_messaging_channel_webform_slug`, `webform_spec`,
    `webform_message` and `submit_webform`; `Channel.validate_webform_answers`;
    `ChannelQuerySet.published_webforms`; those columns on GraphQL
    `ChannelType`; `WebformChannelBackend` (now
    `angee.webforms_messaging.backends`); the `ANGEE_WEBFORM_*` settings and the
    token-hook check (now `angee.webforms`, with the same names and defaults);
    and from `messaging.webforms` `WebformSpec`, `WebformField`,
    `WebformUnavailable`, `WebformChanged`, `validate_submission_id` and the
    schema constants. The module keeps what projects' retained migrations
    import: `default_webform_schema`, and what the bridge's template reads of a
    channel's form (`FORM_COLUMNS`, `holds_form`, `channels_holding_forms`,
    `channel_public_id`). Removed from
    `@angee/messaging`: `PublicWebform`, `PublicWebformPage`, the
    `/public/forms` routes, the channel form's "Public form" group and their
    translations. A client of the earlier `forms/<slug>` JSON contract follows
    the new one.
  - `angee.intake` reads only the message's envelope: `intake_field_map` is held
    to its shape and to the fields intake fills, and a name a submission does
    not carry maps nothing, as an answer the field refuses already did. The
    checks against a channel's form schema are gone with the schema.
  - **Upgrade.** Back up the database first: the move has no reverse, so going
    back means restoring that backup and running the previous code.
    - Every host that composes `angee.webforms` runs `makemigrations webforms`.
    - A host that holds channels with the `webform` backend adds
      `angee.webforms_messaging` to its roots. Until it does, the database check
      `angee.E052` names those rows under `check --database`, which a plain
      `migrate` runs first and `provision` runs only after its migrations.
    - A host whose webform channels hold a form (a slug, a published flag or a
      schema) moves them with the bridge's migration template, in this order:
      delete any autodetected migration that removes `Channel.slug`,
      `is_published`, `form_schema`, `form_schema_version`, `max_body_bytes`,
      `max_field_bytes` or `uq_messaging_channel_webform_slug`; copy
      `src/angee/webforms_messaging/compose_migrations/messaging/webform_channels_to_forms.py`
      into `runtime/messaging/migrations/`, pinned after the host's current
      messaging leaf and its webforms initial migration; run
      `makemigrations messaging`, which must report no changes; run
      `manage.py check_webform_channels`, which prints what the move would
      refuse and leave out and changes nothing; then `migrate` and `rebac sync`.
    - `migrate` refuses the wrong order by itself, also under `provision`,
      which skips system checks, and on a host that has not installed the
      bridge: the columns are messaging's, so messaging listens to
      `pre_migrate`
      (`angee.messaging.webform_columns.refuse_removal_ahead_of_the_move`). A
      run whose plan removes those columns with a migration that neither is the
      move nor follows it is stopped before anything is applied, while a webform
      channel of that database holds a form. The refusal names the migration,
      counts the channels and names a few by public id, and gives the remedy;
      `check --database` says the same beforehand as `angee.E054`. Until now
      nothing did: the composer's drop guard judges authoring only, at
      `makemigrations` and on the database that command runs on, so a removal
      authored where no channel held a form was applied where channels did, and
      dropped their forms. What is read from a plan is `RemoveField` on the
      channel, also inside `SeparateDatabaseAndState`; a column dropped by
      `RunSQL`, or renamed and then removed, is not seen. The order above stays
      the instruction.
    - The move is known by what its migration declares
      (`moves_webform_channels = True`), under whatever name a host gave its
      copy. A copy of the template taken before that mark existed lacks it and
      must be copied again: it fails safe, since `migrate` refuses it as a
      removal that is not the move.
    - A copy taken before the template carried a date field (a `string` field
      shown as `widget: date`) refuses every channel whose form holds one, at
      `check_webform_channels` and at `migrate`, and applies nothing: copy the
      template again. A copy that applied held no such channel and needs
      nothing.
    - A host whose channels hold no form anywhere needs no template:
      `makemigrations messaging` removes the empty columns and nothing refuses
      that. `check_webform_channels` says which case a database is in: the
      columns are gone, or no webform channel holds a form (both: nothing to
      move), or channels hold a form and the project has no copy of the
      template (copy it), or the copy is there (the dry run).
    - The template makes one form per channel, named after it, with the
      channel's slug as its address and as the slug of its `message` target, so
      its conversation continues. The FormSpec becomes the form's first version
      in the project's `LANGUAGE_CODE`; the email field becomes the contact
      question; a field shown as a date becomes a date question
      (`inputType: date`); a field without a label shows its name. A published channel
      becomes a published form whose version states every question personal, to
      be narrowed in a new version, and is judged by the rule publishing applies
      (`validate_publishable`); an unpublished one becomes a draft that states
      nothing yet. It makes no response: the submissions a channel received stay
      the messages they are.
    - The template refuses, with every such channel named and before any column
      goes: a schema it cannot turn into questions (an `integer`, a read-only,
      hidden or defaulted field, a pattern), a version the web forms' rules
      refuse (a choice whose value is not a code, a field named `submission_id`,
      `version`, `language` or `answers`, a curly bracket in the success text),
      a slug that cannot be an address, an address a form already has, and a
      form without a slug. Change the channel on the previous release and apply
      again. Without the check command a refusal first appears at `migrate`,
      and holds the services that wait on it until the channel is changed.
    - Not carried over, each reported in the log with its channel's public id:
      a channel's `max_body_bytes` and `max_field_bytes` (a form's limits are
      its definition's and the `ANGEE_WEBFORM_*` bounds), a field's `title`
      beside its `label`, a disabled option, and form columns on a channel of
      another backend.
    - A link to `/public/forms/<slug>` stops working and nothing redirects it:
      publish the new address, `/forms/<slug>`, or add a redirect at the
      ingress. A webform channel authored as a resource row needs its resource
      file changed, since the row no longer takes `slug`, `is_published` or
      `form_schema`; that is the consumer's companion change.
    - Upgrade cutoff: the template ships through the 3.x releases and is removed
      in 4.0, and `messaging.webforms.default_webform_schema` stays while
      retained migrations import it; a host upgrading from an earlier release
      applies the template through a 3.x release first.
  - Check ids: `angee.E052` is new (`check_stored_impl_keys`: stored rows whose
    implementation key nothing registers, with the remedy an addon states in
    `ANGEE_IMPL_KEY_REMEDIES`). `angee.E054` is new and interim (messaging's
    `check_form_columns_leave_with_the_move`: a pending migration that removes
    the form columns of webform channels that hold a form and is not the move).
    Provenance's merge-history check is now
    `angee.E053`; it shared `angee.E051` with base's `ANGEE_PUBLIC_ORIGIN`
    check, which keeps that id. A host that silences the merge-history check
    silences `angee.E053`.
- Stack templates: the static ingress answers with `Cache-Control: public,
  max-age=31536000, immutable` for an existing file the build names by its
  content, `/assets/<name>-<hash>.<ext>`: Vite's emitted scripts, stylesheets,
  locale and metadata files and the emission of a deployment's selected named
  asset. A repeat visit no longer transfers them. The rule reads the hash in
  the file name, never the directory alone. Documents are revalidated,
  content-hashed assets are kept: the app document however it is reached, a
  missing asset's fallback to it included, and each standalone page answer
  `Cache-Control: no-cache`, stored but checked by ETag before each use, so no
  visitor holds a document naming hashed files a deploy has deleted. The
  build's `.vite/` manifests and every file kept or rewritten under a stable
  name carry no cache header.
  The ingress serves precompressed sidecars when a build provides them: a
  `<file>.br`, `.zst` or `.gz` beside a file answers a client that accepts it,
  brotli first, for the app's files and the standalone pages; without one the
  file is compressed on the fly as before.
- `angee.web`: an addon's web package declares **standalone pages**, static HTML
  entries of the web build that load none of the app, in `web/package.json`:
  `"angee": {"pages": {"<id>": {"entry": "./src/standalone/form.html", "paths":
  ["/forms/*"], "accept": "text/html"}}}`. `WebRuntime` validates the
  declaration beside `angee.assets` (a dotted lower-case id unique across
  packages, an existing entry file inside the package, absolute path prefixes
  ending in `/*` that overlap no other page's and sit under a prefix the ingress
  sends to Django for pages, today `/forms/*`) and projects it twice: on the
  package's entry in `runtime/web/manifest.json`, with the one `Accept` rule as
  `pageAccept`, and as Caddy routes in `runtime/web/pages.caddy`, published with
  the other `runtime/web` outputs and holding only its sentinel when no page is
  declared. Page `<id>` is the build output's `<id>.html`. A page answers `GET`
  and `HEAD` on its paths only when `text/html` is the first media type of the
  request's `Accept` header, however the header is folded into field lines, so
  every other request reaches Django, and carries
  one fixed content security policy (no inline script, never framed), owned by
  `PAGE_CSP` and published as the manifest's `pageCsp`. The stack
  templates' static ingress declares its site root once and imports the snippet
  by glob ahead of its Django routes: an ingress whose composer emits no snippet
  still starts, and those paths stay Django's. The ingress reads the snippet
  when it starts, so a recomposed one takes effect when that service restarts.
  The paths the static ingress sends to Django are declared once
  (`INGRESS_DJANGO_PATHS`); the stack template's `@django` matcher is pinned to
  them, and a page claiming any other of them, or a path Django never receives,
  is refused. The manifest publishes the list as `ingressDjangoPaths`.
  Follow-up: the dev server's proxy still keeps its own, narrower list of these
  paths (`packages/app/config/vite.ts`); it is to read `ingressDjangoPaths`
  instead, which needs a check on a running dev server because it widens what
  the dev server proxies.
- `@angee/ui`: `FormView` (and so `Form` and every registered form) takes an
  optional `renderUnavailable(id, unavailable)`: what a saved record's form
  shows when its id reads no record, given the default "Record unavailable"
  state to render when it has nothing else; omitted, the default shows as
  before. `angee.parties`: the person's and organization's own pages pass it,
  so a direct link to a merged-away person or organization opens the survivor's
  page for someone who reads both records (through `party_record`, keeping the
  app they are in) and shows "Record unavailable" to anyone else. Debt:
  following a merged-away record to its survivor (`merged_into`) is the shared
  merge owner's fact, used beyond parties, yet `party_record` keeps it under
  parties. Its fix is a generic survivor-of-an-id root beside `merge_records`
  (`src/angee/graphql/merge.py`) with the same authorization, which the shared
  record form asks whenever a resource its metadata marks `mergeable` misses, so
  no form passes a hook and parties keeps only its concrete page
  (`party_record`'s `concrete_kind`).
- `angee.parties`: one verb makes the person of a contact an integration's
  record carried (a name, an email address, a phone number),
  `Party.objects.claimant_as_system`. Each source creates its own people: the
  caller hands over the record that carried the contact (`evidence`) and its
  rule of which records are its own, as a queryset of them (`own`: the record
  links of its integration). The email decides, and a contact without one is
  decided by its number: the person found again is one whose standing claim on
  a handle of that address has a row of `own` behind it, never a person
  another source, a user or a person made, whoever holds or claims the
  address. A trashed person is nobody's answer, a merged one is found as its
  survivor, of several the earliest. An email that cannot be an address at
  all is no address and a number the handle owner reads nothing in, or
  refuses, is no number: each is left out and makes no handle, so two contacts
  that gave the same non-address are never one person for it. What can be an
  email address is one predicate on the handle owner,
  `Handle.is_email_address`: exactly one `@`, a non-empty name part in any
  script with no whitespace, control or format character, a domain that
  passes the domain rule of Django's `EmailValidator`, and no longer than an
  address may be or the handle's value holds. Both spellings of an
  internationalised domain are one address: `Handle.normalize_value` reads a
  domain's punycode labels (`xn--`) as Unicode in the person-matching key, while
  `value` keeps what was typed. The rule for a domain is one function,
  `Handle.normalize_email_domain`, and the organization-domain suggestion
  reads the handle's domain and `Organization.domain` (stored as typed)
  through it on both sides, so either spelling of either suggests the
  organization. What the person does not hold
  is recorded as a claim for review with the record behind it
  (`propose_claimed_handle_as_system`) and moves nothing; a person found again
  has nothing new stated of them and carries a handle only when they hold it
  or a record of the caller stands behind their claim on it. The rows of the
  address and of the number are locked in one call before any claim is read,
  and which claims are the caller's own is one read of its records by key, in
  batches within the database's parameter budget. The verb proposes no pair: a
  claim links its person to the address, so the pairing job proposes them.
  Which claims still stand is one scope, `PartyStatementQuerySet.standing()`
  (each party's strongest current stance on a handle, where it asserts a
  value), which `people_for_emails` and the party graph's identity lens now
  read instead of spelling the rule. The read behind the verb,
  `standing_claims()`, adds to each standing claim the records its evidence
  names, those of a claim a merge superseded under it included: two sources'
  claimants of one address, once merged, are each found as the survivor, where
  a read of current stances alone had one of the two sources make a new person
  after every merge. `angee.provenance`: `EvidenceReference.named_record` is
  the one comparison of which record a reference names (the model's label
  without case and the public id, the pointer aside); the verb reads it, and a
  consumer compares the references `standing_claims()` returns with its own
  the same way. No resource or permission change. Upgrade: a handle stores
  the key its rule gave when it was last saved, so a change of the
  rule leaves stored keys behind. The rule now has a version,
  `Handle.NORMALIZATION_VERSION`, to bump whenever `Handle.normalize_value` or
  `Handle.normalize_email_domain` returns something else (a test pins the
  rule's outputs for a fixed sample beside the number), and each handle
  carries the version its key was computed under in a new column,
  `Handle.normalized_version` (a small indexed integer, default 0, not
  editable, not shown in GraphQL), which the handle's save writes together
  with the key. A host runs `uv run --no-sync python manage.py makemigrations
  parties` after compose, which authors one migration adding the column to
  the handle and to its history table, commits it, and provisions. Existing
  rows are then at version 0, so the provision repair `renormalize_handles`
  (`HandleManager.renormalize_handles`), which every provision runs, selects
  them by the column's index and writes each one's keys again as the handle
  derives them (`Handle.derived_keys`). It takes the whole backlog in that provision, because a row left with
  a stale key is one the lookups that read keys miss, and a writer that
  misses it makes a second row. So the first provision after the migration
  keys every existing handle once (its key columns alone, one history version
  each, `updated_at` unmoved); its time grows with the table: about 65 rows per second on
  PostgreSQL 17 in a local container, measured twice with 10,000 handles
  (155 and 149 seconds) on an 18-core development machine that other work
  kept under heavy load (load average 75 to 87). The repair saves in batches
  of `REPAIR_BATCH` (500) rows (`repair_keys`), each in its own transaction, so
  an interrupted provision keeps what it saved and the next one resumes. The
  provision log prints "Saved the keys of N handle(s) again." A row
  whose save raises is rolled back alone, logged with its error, counted in
  "The keys of N handle(s) could not be saved; ..." and tried again
  by the next run, while the rest are saved. `manage.py renormalize_handles
  --limit N` saves a share instead, and only then prints "Stopped at the cap
  of N handle(s); M more await the next provision or renormalize_handles
  run". Once no row is behind, the repair is one indexed query per provision
  and prints "Saved the keys of 0 handle(s) again." A handle stored
  with a punycode-domain key is found by its Unicode spelling after that
  first provision. A row newer code stamped with a later version is selected
  too, so a rollback keys it again by the older rule. The PostgreSQL lane
  runs the repair's two lock races
  (`tests/test_parties_handle_keys_concurrency.py`): a row another process
  deletes, and one it saves, after the repair selected its key and before
  the repair holds its lock.
  Limits: a number that is no valid international
  number is read as its digits (an email address's letter case and domain
  spelling are one handle since the spelling key, above). The
  domain codec is the standard library's, IDNA 2003: a punycode label that
  carries `ß`, `ς` or a joiner does not read back and stays as typed.
- `angee.parties`: a merged-away party is no longer a row. The `people`,
  `organizations` and `parties` resources read `canonical()` parties, as
  handles, addresses and relationships already did, so a party merged into
  another (or trashed) leaves the lists, their counts and groups, the
  repeated-values groups and the pickers, and the People list's pager agrees
  with the workbench's "All people" count. The new `party_record(id)` root
  resolves a party id, a merged-away one included, to the live party it names
  now; the record redirect (`/parties/records/<id>`, where references to a
  party link) and the Party form read it, so such a link to a merged-away
  record opens its survivor. Fixes the merged record appearing beside its
  survivor (and the batch merge refusing that group). Limits: a party that was
  trashed but never merged leaves the lists and cannot be found in the
  interface to restore until the framework has a trash surface (the shared
  `restore_record` verb still restores it by its id); a party that every one
  of its sources has withdrawn leaves the lists too.
- `angee.parties`: a list's Merge reads the list's grouping
  (`collection.selectedGroups`). One ticked record opens "Merge into…" and two
  open the compare page, whatever the grouping. Three or more on an ungrouped
  list are one set; on a grouped list, one set per group of two or more ticked
  records with a value, never one set across groups, each headed by its group and
  marking a member that no longer matches it; a group of one or without a value is
  left out and the batch dialog says how many. A grouped list that cannot place a
  ticked record offers no batch, and neither does a grouping that yields no set:
  the verb is disabled with its reason. A batch takes the first 50 sets in the
  list's order and the dialog says how many remain.

- Grouped lists find repeated values. People group by `display_name`,
  `given_name` and `family_name`, Organizations by `display_name` and
  `legal_name`, beside their existing axes (`people_groups` and
  `organizations_groups` gain those group-by values). A group level's
  `repeated` (`GroupSpec`, "Repeated values only", `?group=display_name:repeated`)
  makes the server group read keep only groups of more than one record the actor
  reads (`having: {count_gt: 1}`) and leave out the records with no value (null,
  and blank text), so counts and group pages are the repeated groups'. The switch
  is offered per level, where the level's axis at its granularity can tell its
  empty group apart. A view switch or a URL that leaves the flag on a view grouping
  without the native server read (client row model, authored `source`,
  `RowsListView`, a gantt or contributed kind) drops it and keeps the grouping;
  only an authored default asking for it is refused. A repeated grouping shows no
  footer totals. `ResourceQuery.toGroupRead` assembles a level's read;
  `groupAxisId` and `groupSpecsFrom` (`@angee/metadata`) own a level's axis
  identity and the stack decoder. A page's `bulkActions` receives
  `collection.selectedGroups`, the only read of the split: absent on an ungrouped
  list, `null` when a selected row cannot be placed (selected without its group,
  shown now under another group or several, missing from a page that listed it or
  its groups and shows again, or on such a page before its first answer, a page
  that refetches keeping its last one; or on a surface that places no rows:
  browser grouping, lane boards), else the selection split by its innermost groups
  with their parents; a hint the server never trusts.
  `Button` and `SelectionBarAction` take a `disabledReason`: the verb's tooltip
  and accessible description, focusable while disabled, dimmed through
  `data-disabled`, without an `href` on a link it renders, and one element tree as
  the reason comes and goes; an empty reason is no reason (`PaneRow` too). The
  record action bar's band verbs compose it.

- A list's selection can be everything its read matches, opt-in: a list that
  passes `selectAllMatching` (`ListView`/`List`) offers "Select all N" where its
  pager counts what a verb acts on (a flat list's records, or the groups of a list
  grouped by one server level), and once the person chooses it a page's
  `bulkActions` receives `collection.allMatching` (`AllMatching`, exported with
  its arms beside `SelectedGroup`), a readonly copy of the pager's unit and exact
  total and the list's own read:
  `{ unit: "records", total, read: { where } }` (`AllMatchingRecords`), or
  `{ unit: "groups", total, read: { where, dimensions, having, orderBy } }`
  (`AllMatchingGroups`; refine's `GroupByRequestOptions`, which a page turns into
  the variables, the groups' order included, with `groupByVariables`). Opting in
  asserts that every page verb honours it or refuses it. The selected ids stay the
  only ids; the generic Archive, Trash/Restore and Delete, and the Share utility,
  refuse with their reason while it is on, on every list sharing the selection,
  and the list utilities receive no `selectedIds` then; a list reading otherwise
  renders no page verbs and only the list that chose the mode moves its total and
  ends it by leaving. Unselecting a row or an expanded group leaves it for what
  shows selected, the loaded rows less those unselected; a collapsed group shows
  selected and cannot change, its checkbox saying to expand it, as a collapsed
  group's checkbox outside the mode does. Its entry and exit rules are the
  `bulkActions` docstring's. A native leaf page (`AngeeListBatchEntry`) states
  when it last settled (`updatedAt`, required), which a grouped selection's split
  reads instead of the page's total.
  `Checkbox` takes a `disabledReason`, as `Button` does: the box's tooltip and
  accessible description, `aria-disabled` and still in the tab order, with one
  element tree as the reason comes and goes.
  `@angee/ui/views/resource-view-list-body`: `ListSelectionBar` takes an optional
  `matching` (`ListSelectionMatching`: "Select all N" and "All N selected") and
  `deleteDisabledReason`, and `SelectionToggle` a `disabledReason`, which it gives
  its `Checkbox`. `@angee/ui/views/resource-view-context` no longer exports the
  lists' internal selection channel (`useSelectionPlaces`, `SelectionPlaces`).

- `@angee/refine`: a batch of reads keeps its identity while nothing its callers
  read changes. Callers of `useAuthoredQueryBatch`: its entries are now
  `QueryBatchEntry` (exported), the native result's `data`, `dataUpdatedAt`,
  `error`, `isFetching` and `refetch`, readonly, no longer the whole
  `UseQueryResult`; a caller needing another property (`status`, `isStale`…) reads
  it from its own `useQuery`. It and `useAngeeListBatch` give `useQueries` one
  projection as `combine`, fresh each render, so Query runs it on that render's
  results (enabling a read shows it fetching at once), keyed by each request's
  query hash, which Query's structural sharing matches by key: the Map and each
  entry keep their identity until one of those five or a label's request changes,
  and a change replaces only the entries it touched, wherever a request is
  inserted, removed or moved in the batch. A read going stale or a failed attempt
  Query retries no longer renders the batch's owner. A label without a result
  fails, naming the hook. `useDerivedBatch` (new) maps a batch, reusing each output
  while its entry is the same object and its inputs are unchanged:
  `useAngeeGroupByBatch`, `useAngeeFacets`, `useAngeeListBatch`, `@angee/ui`'s
  `useCollectionQueryBatch` and the grouped surface's source results derive
  through it, so a read that settles decodes only itself and opening a group
  decodes no other. A group payload the decoder refuses is that read's `error`, in
  a batch and in the facets as in `useAngeeGroupBy`, never a render that throws,
  and is reported as a failed read is (refine's auth check and error
  notification), once per settle of the read across its consumers.
  `useAngeeGroupBy` and `useAngeeAggregate` decode once per read,
  `useAngeeListBatch` keys its requests on the target's and scopes' contents and
  shares one request among the labels on it, and a
  resource's operations (`useGroupOperation`, `useAggregateOperation`,
  `useDeletePreviewOperation`) keep their target across renders, so a grouped
  list's render that changes nothing it reads (a scroll frame) rebuilds no group
  model; it still corrects a group page set past its last.

- `@angee/ui`: a list's range change (a scroll frame, and the virtualizer's report
  that the scroll ended) renders the rows that enter its window and none that
  stay. The flat body hands every row the same props across such a render: the
  list's `rowHref` under its navigation scope is one function per scope (the
  gallery's and board's card links too), the empty trailing cell a module
  function, and each reorderable row's `reorder` is built once per row set. The
  grouped body's item and header rows are memoised as `RecordRow` is, and a
  header takes its group's records and selected count, so ticking a record
  renders only its own groups' headers. `RecordRow` takes `cells`, the row's
  visible cells, which both bodies pass: its memo kept stale cells when only the
  shown columns changed, which the flat body's churning props had hidden and a
  grouped row whose item stayed the same showed. The search box hands Base UI's
  combobox the search's active items as they are, its items and item callbacks
  stable, so a re-render with the search unchanged no longer renders its input
  and chips a second time.

- `@angee/ui`: `RecordRow`'s `cells` is required. A caller hands the row the
  visible cells it draws (`row.getVisibleCells()`, which TanStack Table keeps per
  row until a column is shown, hidden, moved or pinned); the row no longer reads
  them itself as it renders, so no caller can bring back the stale cells its memo
  held.

- `@angee/ui`: a resource view hands its surfaces the same filter, grouping and
  sorting until they change. Its validation, and a routed view's decode of its
  search, built them anew on every change to the view, so showing or hiding a
  field gave every surface a new group stack and filter and a grouped list
  rebuilt its group model and items with no read; the view keeps each one while
  its value holds (`useValueStable`).

- `@angee/ui`: one owner for a list's virtual window options. The flat and
  grouped surfaces give the same virtualizer their item count and size estimate,
  and `useVirtualWindow`'s count and estimate are optional, defaulting to the
  virtualizer's own, so a list body repeats neither. Debt: a surface whose
  presentation attaches no scroll element (a board, a gallery, the pane list, a
  collection tree) still creates that virtualizer, since every surface result
  carries one and a hook cannot be skipped; with no element it stays idle,
  observing and measuring nothing. Removing it needs the rows body to own the
  virtualizer, the held move of the virtual window into the body.

- `@angee/ui`: a list's range change no longer renders its table header. The flat
  and grouped header rows are memoised and take the table's header groups, its
  sorting, the selection state, the group chevron's groups and the visible fields,
  each stable across a scroll; a sort, a field shown or hidden and a selection
  still render them. The measure footer still renders with the body: it reads the
  visible columns through the table, whose identity never changes.

- `@angee/refine`, `@angee/ui`: a payload a collection source's `select` refuses
  no longer throws in render. It is that read's error, reported as a failed read
  is, once per settle of the read, through `useReportRefusedReads`, which
  `@angee/refine` now exports beside `useDerivedBatch` and its facets and group
  reads already use; a request whose `variables` throw takes its error through
  `errorFromUnknown`, the one normaliser.

- `@angee/refine`: `groupByVariables` returns a named shape, `GroupByVariables`,
  in place of a plain record: `group_by`, `where`, `having`, `order_by`, `limit`,
  `offset` and the `rows` members, as the builder sets them. A page handing them
  to a generated groups document narrows `group_by` to its resource's own spec at
  that one member and no longer casts the whole object; every other member is
  assignable as it is. The built values are unchanged.

- `angee.parties`: one owner proposes same-person pairs. A pull-only
  directory's contact that may only claim an address another live party is
  linked to proposes them through `Party.objects.propose_same_person_as_system`
  (reason `parties.directory.contact_claim`), citing the handle that links them,
  once the page commits, instead of through the directory's own rule. The
  `parties.directory_match` rule stays for what no address links, which the
  verb cannot cite and its job would withdraw: the people of the records a merge
  at the source replaced, and an account whose sign-in address no handle of
  theirs carries. Its earlier proposals of address pairs stay in review as they
  are, the pairing job states no second proposal beside one, and merging the two
  withdraws it. A contact's phone number another live party is linked to is now
  only claimed, like an email (`PartyManager._contested_addresses`, through the
  pairing's read `same_person_links(addresses=, every_address=True)`): before, it
  was stated in full and its holder moved to the contact's person. A number four
  or more parties are linked to is still only claimed and pairs nobody. Changes
  in what is proposed: a pair of a person later trashed or merged leaves the
  review at once and is withdrawn by the next pairing run; two records of one
  directory that share an address, and a party linked only by a name
  suggester's claim, are no longer proposed. Upgrade: no migration, resource or
  permission change. A number a directory already took this way keeps its holder
  until a person merges or decides the pair, or the number is restated: an
  unchanged record is not applied again, and a changed one finds the contact's
  person holding the number and states it in full again.

- `angee.parties`: the read of a directory's contacts is a stored grant alone.
  `parties/directory#contact_read` is `contact_reader` (revision 31); the
  integration owner's column arm is gone, because a column arm is never folded
  away by an actor's grant profile and kept the chain from a party to a
  directory in every read of a party, for every actor (a member's person
  document planned about 17.9 MiB more). `Directory.objects.connect` grants the
  connecting owner `contact_reader` (`Directory.grant_owner_contact_read`, the
  one writer), and provision grants each existing directory's owner where
  missing (`grant_directory_owner_contact_reads`, beside
  `resolve_stale_owners`). A transfer moves no grant: a person grants a later
  owner. Upgrade: `rebac sync`; provision runs the repair.

- `angee.messaging`, `angee.workflows_integrate`: a send and a workflow step ask
  about discovery again once they hold their lock. Both asked before taking
  `delivery_lock()` or `sync_lock()`, so a secret re-entered while they waited
  for it sent one reply, or ran one step's IO, on the new secret. Under the lock
  they now ask the channel or bridge to re-read its own readiness columns
  (`Integration.require_stored_discovery_ready`): a send defers as for a pending
  discovery, and a step waits as for contention.

- `angee.integrate`: the discovery checks cost no more than they need. A push
  asked about discovery for each candidate before its pinned, held, unchanged and
  released skips, each time reading the whole integration row; it now asks once
  per write, after the skips, reading only the columns
  `Integration.require_discovery_ready` uses (`Integration.discovery_readiness_fields`),
  and every stream lock (`SyncStreamManager.lock_current`) joins only those
  columns of its integration instead of the whole row. The exemption from the stream lock's discovery check is a module-level context,
  `angee.integrate.states.exempt_from_discovery()`, instead of a stream manager
  method that ignored its manager, so pinning a record and dismissing a failure
  no longer read the stream row only to reach it.

- `angee.integrate`: re-entering exactly what is stored changes nothing, even
  beside a transient answer. `CredentialManager.reenter_secret` compared the
  whole decrypted material, so the identical secret re-entered while a pairing
  answer was stored (`Credential.update_material`) sent the integrations to
  discover again. It now compares the kind and its own secret fields
  (`CredentialKindHandler.secret_material_fields`), and holds only a keyed
  digest of them across the caller's write, not the decrypted material in the
  generator's frame, which an error reporter keeps.

- `angee.integrate`: a disconnected integration waits for the discovery its
  reconnect runs. A secret re-entered on a disconnected integration leaves
  discovery unsettled until `connect` awaits it, but
  `Integration.require_discovery_ready` took that for a discovery that failed
  and refused permanently, so a queued reply failed for good. It now refuses
  transiently ("Connection discovery runs when this integration is connected
  again."), and delivery defers the send as it does for a pending discovery.

- `angee.integrate`: one rule says which credential is derived. Once a source
  grant was removed by a path that skips its disconnect, `Integration.derived_credential_id`
  still called the attached credential derived while the manager's own query did
  not: `CredentialManager.store_derived` refused an overwrite its contract allows,
  and `reenter_secret` accepted re-entry of that credential into a discovery that
  could only fail for want of its grant. The query is gone; the re-entry refusal
  reads the property on the locked rows the credential serves, and `store_derived`
  on the rows it serves. The refusal now also says to connect the integration
  again when the grant is gone.

- `angee.knowledge_integrate_notion`: a token of another workspace fails
  discovery. Notion's discovery called `GET /v1/users/me` and recorded nothing,
  so an internal token of another workspace, re-entered on a connection, passed
  rediscovery, and the sync resumed on the old cursor and links and mixed two
  workspaces into one vault. Discovery now reads the workspace the token's bot
  belongs to (`bot.workspace_id`, which Notion's answer requires), and
  `NotionBackend.apply_discovery` keeps the first one in
  `Bridge.subscription_state`. Another workspace fails discovery with "This
  connection belongs to another Notion workspace; create a separate connection.",
  and an answer that names no workspace is refused rather than matched. A
  connection discovered before it kept a workspace is checked against the
  workspace its Notion account was authorized for (the OAuth token answer that
  connect keeps in `ExternalAccount.identity_claims`); only one with no such
  account, made with an API token, records the workspace its next discovery reads.

- A deployment declares its static page head in `ANGEE_UI.shell.site` (`title`,
  `description`, `icon`, `touchIcon`, `image`), selecting files addons name in
  their `web/package.json` `angee.assets`; Vite emits them and writes the title,
  description, Open Graph, `twitter:card` and icon tags. Behaviour change: a
  deployment with `shell.brand` now gets the brand's name as its static
  `<title>`, and nothing else without `shell.site`. Absolute preview URLs use the
  stack's `ANGEE_PUBLIC_ORIGIN` environment variable, the only origin the web
  build reads: one authored only in a settings file leaves `og:url` out and
  `og:image` relative.

- Addons require django-zed-rebac 0.36.1. With none of its new settings set,
  statements, statement counts and decisions are 0.35.2's, so nothing changes for a
  host. (0.36.0 cannot be imported before app population, which Angee's pytest
  plugins and permission modules need; 0.36.1 restores it, and the floor keeps hosts
  off 0.36.0.) It adds `REBAC_ENABLED` (default `True`): a private single-user
  project may set `REBAC_ENABLED: false` in `settings.yaml` to enforce nothing,
  which is also the baseline for profiling a document's own queries without REBAC.
  The library still stores relationships and syncs the policy, so `rebac sync` and
  provisioning are unchanged, and it emits the system check `rebac.W011` and one
  startup warning while unenforced. Its experimental read settings stay unset here.

- Parties: two people selected in the people list (or two organizations in theirs)
  offer Merge… in the selection bar, which opens the existing compare-and-merge
  page for that pair; one, or more than two, show it disabled with the reason. The
  merge page's Cancel and Keep separate now go back to where the comparison was
  opened (a list, a person, the review queue, in whichever app mounts the list)
  instead of always to the review queue, which stays the fallback for a
  comparison opened directly.

- New addon `angee.parties_integrate_hubspot` (`angee-parties-integrate-hubspot`)
  registers the `hubspot` directory backend: one HubSpot account's contacts read
  one way into parties over HubSpot's `2026-09` REST paths, with no HubSpot SDK.
  Its requests are integrate's pinned request (`HttpClient.request`), sent
  through the backend's own client (`HubSpotClient(http, headers)`), whose
  refusal rule (`HttpRefusal`) it shares; it adds a 423 as transient (at least two seconds), a
  429 without `Retry-After` waits for its policy's window (ten seconds, or an
  hour for the daily limit, which its message names), and HubSpot's rejection of
  a key that lacks a service key's usual shape says to check it for extra or
  missing characters. Its `credential_blocker` admits only a static-token
  credential holding a service key with `crm.objects.contacts.read` that does not
  need reconnecting, judging the key as the request sends it (only an empty one
  is refused), and it declares no OAuth client. Connection discovery
  (`requires_connection_discovery`) learns the account's hub id, and its web host
  when HubSpot states one, into the directory's `subscription_state`, so a
  directory syncs only after discovery and its source links open each contact in
  HubSpot; a later discovery that finds another account refuses the key. The
  connection test keeps the base's check, refusing a credential that needs
  reconnecting without a request, then is one one-contact read. A baseline lists contacts by record id;
  a delta searches by modified time without an offset, reaching back five minutes
  for HubSpot's lagging search index only until a pass that started that long
  after the newest change read has completed, so a quiet account costs one search
  per poll; every pass keeps HubSpot's time (the `Date` of its first answer),
  never the local clock; an unreadable stored cursor
  starts a new baseline, and a transient refusal inside one page keeps what that
  page read. A merge's survivor lands on a replaced record's person. A contact
  that leaves HubSpot's id walk (archived, deleted or merged away) is withdrawn by
  the second absence sweep; a read of the contact withdraws it at once only when
  HubSpot names it not found or a survivor names it replaced, and an id HubSpot
  merely leaves unanswered is a transient refusal; an empty id walk is believed
  only when HubSpot's search counts no contact either. Each record of an answer is
  validated alone: one HubSpot states unreadably is quarantined under its id
  (`unreadable_record`) while its page lands, and one without a usable id is
  logged and skipped. A platform admin connects an account
  from the console: `@angee/parties-integrate-hubspot` adds a "HubSpot account"
  entry to `parties.directories#toolbar`, whose dialog sends a name and the
  service key (masked, trimmed) to `connect_hubspot_directory(name, service_key)`, which runs
  `Directory.objects.connect`; discovery then arms the first sync. The `full`
  project profile enables the addon. A consumer's `DirectoryMapping` of the
  `hubspot` backend names contact properties by their internal names: while one
  does, every read of contacts asks HubSpot for them beside the backend's own and
  hands their values to the base, and a property the account does not define,
  which HubSpot leaves out, reaches the mapping as not sent. `parse_string`,
  `parse_options`, `parse_number`, `parse_bool`, `parse_datetime` and
  `parse_date` (`angee.parties_integrate_hubspot.client`) read HubSpot's string
  values by property type for mapping authors; each raises `ValueError` for a
  value not of its type, which refuses that contact alone. A consumer reads
  another HubSpot object type (deals, notes) as plain records with a
  `HubSpotObjectMapping` registered under
  `ANGEE_HUBSPOT_OBJECT_MAPPING_CLASSES.<key>` and checked at startup: each adds
  one pull-only stream (`objects`, partitioned by the key) with the contacts
  stream's pass, sweep and per-record refusals, on the type's own modified
  property (`hs_lastmodifieddate`), asking for exactly the mapping's properties
  and, when it names `contacts`, each record's associated contacts in one
  association read per page (`HubSpotClient.associations`). Its `apply_record`
  receives a `HubSpotObjectRecord` (id, properties as sent, contact ids, and
  `person(contact_id)`) and states through the record's link as the integration;
  `ContactNotLanded` makes a record wait for its contact on the driver's
  missing-dependency refusal; `withdraw_record` runs when HubSpot says the record
  is gone; its `version` is the stream's mapping, so a change replays every record
  once. An optional `project(record)` turns the record as HubSpot sent it into the
  values the link keeps and compares (by default the requested properties as
  sent), so a note's body can be kept as its digest and a change the projection
  hides applies nothing; `apply_record` receives those `values` and, held in
  memory from the read that applies it and never stored or logged, the
  `properties` HubSpot sent, so it can write the full text. Without them (an apply
  that did not follow its own read, which no driver path makes today), reading
  `properties` raises `PropertiesNotRead`, a missing-dependency refusal the rescan
  answers with a new read. An association read
  takes an id HubSpot names in its `NO_ASSOCIATIONS_FOUND` error as having no
  contacts, and refuses any other error or an id neither answered nor named, for a
  later retry. A directory declares its object streams only once it has read its
  contacts in full, so a first sync lands the contacts and the next the objects,
  and no record waits for a contact HubSpot already held. With no object mapping a
  directory reads only contacts. Operator messages
  never repeat HubSpot's message text or error category. The scripted account
  (`angee.parties_integrate_hubspot.testing.server`) builds its invented keys at
  runtime (`service_key`), so no literal in the repository has a real key's shape.

- `angee.parties`' web fragment owns the connect ceremony of a contacts
  directory: `ConnectDirectoryAction` (`@angee/parties`) renders the menu trigger
  and the typed mutation dialog with the shared submit and failure wording, and a
  vendor declares only its connect mutation, its fields, its message range in the
  parties namespace (`<prefix>.button`, `.title` and `.description`) and how raw
  values become the mutation's variables. CardDAV and HubSpot are reduced to those
  declarations: their copied dialogs and their own i18n namespaces are deleted,
  and their words join the parties namespace under `directory.carddav` and
  `directory.hubspot`. A connect now refreshes the directories list, which is a
  resource view (`useAuthoredResourceMutation`; before, only the live
  subscription updated it), and its entered key or password leaves the mutation
  cache once the connect settles (`transient`, whose `@angee/refine`
  documentation now names secret inputs). The fragment exports the toolbar as
  `DIRECTORIES_TOOLBAR`, and each connect entry `requires` `DIRECTORY_CREATE`
  (`parties.Directory#create`, the permission `Directory.objects.connect`
  checks), so the Connect menu is absent for an identity the mutation refuses.

- `@angee/ui`: the `password` widget is the masked entry of a secret that is not
  the person's own sign-in password, and tells the browser so
  (`autocomplete="new-password"` when the field declares no hint of its own):
  a vendor key after a name field no longer
  reads as a login form the browser fills with the console's saved sign-in. The
  sign-in form keeps its own `current-password` hint. The widget's read form
  shows nothing for an empty value instead of a mask. The `textarea` widget shows
  the field's placeholder, and its label only when the field declares none.

- `angee.integrate`'s console credential form enters a static token's key in the
  `password` widget (it was a plain text input) and drops the entered material
  from the mutation cache once the create settles (`transient`). A private key
  and a service-account key file are multi-line, so they stay in text areas,
  which now show their placeholders.

- `angee.knowledge`: a source's text about a person, as a note in their folder:
  `RecordBindingManager.write_sourced_page(party, vault=, role=, folder_title=,
  title=, body=, written=)` finds the note by its binding to the party under
  `role` (a slug of the consumer's; knowledge's `related` and `folder` are
  refused), the oldest live one, so a renamed or moved note stays the source's,
  and makes one titled `title` under the folder only when there is none (a
  taken title refuses it, saying so). It writes nothing for the same text, replaces a note
  that still holds what the source last wrote (compare-and-set on its hash),
  and appends the newer text, quoted under a marker line, below a person's
  edit, never over it (`SourcedWrite`). `angee.parties`:
  `DirectoryMapping.applied(link)` returns what the mapping's projection was
  when the link last applied, which a mapping passes as `written`.
- `angee.knowledge`: one vault for people. Knowledge's install tier provisions
  `Vault.PEOPLE` (`knowledge.vault_people`), unowned and administered by
  platform admins and knowledge's vault roles; a deployment grants it with a
  vault's ordinary grants (viewers through its share surface, editors
  administratively). Whoever reads it reads every person's pages, people they
  cannot read in parties included; finer control is a later version.
  `RecordBindingManager.party_folder(party, vault=, title=)` finds or makes a
  party's folder page bound under the new `FOLDER_ROLE` (`folder`), locking the
  party first, and returns the oldest when a merge left several.
  `PageManager.create_in` without an actor, inside a system context, creates
  the page as system work. Nothing changes in knowledge's permission schema.
  Upgrade: load the install tier (provision does).
- `angee.parties`: a directory mapping's refinement may set the preferred flag
  of an email or phone the source sent (`REFINABLE_FIELDS` gains `emails` and
  `phones`, `POINT_FIELDS`); a refinement changing an address's value, label or
  order fails the extract. The mark on the contact's own address is then stated
  by the ingest once and goes with the mapping; a handle the contact does not
  bring keeps `Handle.objects.upsert(..., is_preferred=True)`.
- `angee.parties`: a person's nickname is identity, like the name parts:
  whoever reads the person reads it, a directory's contact readers, identity
  readers and thread or task readers included. `parties/person` drops
  `read__nickname` (revision 28), and `PersonType.nickname` is a non-null
  `String`. The notes, the first-met note, the handle count, the birthday and
  the anniversary stay private (`read_private`). Upgrade: `rebac sync`; clients
  regenerate the nickname's type.
- `angee.parties`: a directory mapping refines the neutral contact before the
  ingest states it (`DirectoryMapping.refine` and `refines`, among
  `REFINABLE_FIELDS`: the name parts, the dates, the employment), so a source
  field that belongs in a group the ingest states, a house's name for a person
  as the `nickname`, is compared, versioned and stated by the ingest's own
  statement, and goes with it when the mapping is removed. A mapping may declare
  no statement group: one that only refines, or writes tags
  (`TagAssignment.objects.attach`) or a handle's preferred mark
  (`Handle.objects.upsert(..., is_preferred=True)`) in its `apply_record`, which
  now writes nothing by default. Tags and marks are not taken back when the
  mapping or the link goes; the ingest keeps an address the contact itself lands
  as preferred as its source says. `parties.E003` refuses only a group the
  person has not; `parties.E005` a refined field outside `REFINABLE_FIELDS`;
  `parties.E006` two mappings of one backend refining one field.
- `angee.knowledge`: a party (a person or an organization) is a record-binding
  target, read through the party's `read` and written through its `write`.
  Parties cannot name knowledge (knowledge depends on messaging, which depends
  on parties), so knowledge declares the arm in its own
  `permissions.extends.zed` (revision 4) and now requires `angee-parties`
  directly; a person's and an organization's records list
  `knowledge.RecordBinding` and show knowledge's Pages group. A merge moves the
  merged party's bindings to the survivor, collapsing one page bound to both
  under one role. Upgrade: `rebac sync`.
- `angee.parties`: a person has `languages`, the ISO 639 codes they use with
  us, most preferred first (`LanguageCodesField`: a JSON list that stores a
  two-letter code where one exists and refuses a region subtag), and
  `occupation`, free text apart from an employment's title. Each is a statement
  group of its own on the person, ranked person, system of record, directory,
  import; no neutral contact carries them (`Person.MAPPED_ASPECTS`), so
  `Person.contact_aspects()` leaves them out and a directory mapping states them.
  The people resource reads and writes both and the person form shows them.
  Upgrade: the host generates the parties migration (two person columns, the
  same two on the person statement table, its aspect choices and per-group
  constraints) and applies it.
- `angee.parties`: each source creates its own people, and a merge joins them;
  adoption is an option of a pull-only directory, off by default. A directory's
  configuration has a model of its own, `DirectoryConfig`
  (`angee.parties.backends`, the base backend's `config_model`, which a
  backend's own model extends, as `CardDavConfig` now does), whose
  `adopt_existing_people` turns adoption on; every save and
  `Directory.objects.connect` validate it, and a directory that writes back
  refuses it. Off, a contact lands on the person its own link names (through a
  tombstone too), on the person a replaced record of its stream hands over, or on
  a new person, which only claims an address someone else holds, claims or signs
  in with and proposes that person as its same person;
  `PartyManager.ingest_contact` refuses any other person a caller hands it. On,
  adoption works as before, with every limit and `parties/person#adopt`, and its
  known limit (an adopted person's values no statement holds) stands.
  `DirectoryBackend.adopts_existing_people()` is the one predicate, asked by the
  target decision before it enters adoption. Upgrade: an existing pull-only
  directory adopts nobody until its configuration turns the option on; a link
  already bound to an adopted person keeps it. A vendor backend implements
  nothing new; one that declares its own config model extends `DirectoryConfig`
  to offer the option. The permission schema is unchanged (revision 27).

- `angee.parties`: taking control of an address never refuses.
  `HandleManager.claim_control`, which OIDC login, `Directory.objects.connect`
  and the attribution of a user's own messages (`HandleManager.for_user`) call,
  states the address for the user's person as a claim for review at
  `Party.CLAIM_CONFIDENCE` where someone holds it whom the user may not take it
  from (`PartyManager.holding_blocker`), and leaves control and the holding as
  they are. A login whose provider address another party holds signs in and
  logs no error, and a connect whose account address another party holds
  connects; both raised the holding rule's refusal since it moved to the handle's
  resolution. Neither contested path (another controller, another holder)
  rewrites the handle's display fields any more. The holding rule itself still
  refuses a person's winning stance.

- `angee.parties`, `angee.parties_integrate_carddav`, `angee.iam`: smaller
  findings of the third adoption review. A directory's configuration is
  validated strictly where a person edits it, `Directory.objects.connect`
  (each vendor's connect mutation hands it its configuration): a setting the
  backend's config model does not know is a `ValidationError` naming it, before
  the connection test. A save that edits nothing keeps what is stored, so
  CardDAV's configuration (`CardDavConfig`, `CardDavStreams`, `ContactsPolicy`)
  keeps unknown keys at every level instead of dropping them on every save, and
  its reader ignores them. `connect` resolves the backend once, before anything
  else, and checks its vendor row before building, so an unknown backend is
  refused as itself, never inside the handling of another error. An
  organization link returning from a tombstone keeps its own organization
  (`ingest_organization` refused it when handed it, and minted a second when
  handed none). `UserManager.sign_in_addresses(emails, *, key=None)` also
  compares by a caller's key, read among the person accounts at the given
  addresses' domains in the same one query; parties passes the handle's
  person-matching key, so an account address spelled the provider's other way, which
  neither the contact nor any handle uses, still counts. `Party.CLAIM_CONFIDENCE`
  names the confidence of a claim for review (0.4), and a test holds the
  schema's `stating_directory` threshold to `Party.REVIEW_CONFIDENCE`.

- `angee.parties`: the directory mapping seam's loose ends. A mapping refuses a
  record by raising `ValueError` only: a `TypeError` (or any other error) from
  `project` or `apply_record` is a bug and fails the page with its traceback,
  where it refused every record with no trace. A refusal is logged as a warning
  with the mapping's key and the record's key, never the value. A refused record
  is retried by the stream's rescan on its backoff, so a mapping fixed in code
  applies it without a source change (it was documented as applying once its
  source changes). A mapping may not declare a group the contact ingest states
  (`parties.E004`, which would overwrite the ingest's statement); a mapping that
  states a group no registered mapping declares fails the page with
  `ImproperlyConfigured` (it used to be stated and withdrawn at once). The
  ingest's groups are read from parties' own declarations,
  `Person.contact_aspects()`, which replaces the hand-kept
  `PartyManager.contact_aspects`; the base withdraws the groups nobody states
  before the mappings apply.

- `angee.parties`: locks and stale reads. `DirectoryBackend.prepare_page`'s one
  lock call also takes the people its tombstones' links name and the person of
  an account a page address signs in with (the new
  `PartyManager.account_people(emails)`, the account rule `people_for_emails`
  already answered by), with their handles, which a tombstone's withdrawal and a
  proposal with such a person used to lock after the page's parties. A party
  merge locks every participant's handles, then the participants, in one call
  (`Party.lock_merge_records`, the base's own hook; `Party.lock_for_merge`, which
  locked one participant's handles after another participant, is deleted). A
  tombstone's withdrawal marks the addresses it stated changed in the page's
  lookup (the new `PartyManager.withdraw_contact`), so a later contact of the
  page with that address no longer claims an address nobody holds. The
  PostgreSQL lane runs the directory backend's lock tests by node (a page
  against mail ingestion, a merge, a confirmation and an account's adoption);
  the module's strict expected failure would read as a skip
  in that lane's zero-skip gate.

- `angee.parties`: the confirm rule is keyed on the address, at the owner of the
  effect. Every person's stance that wins a handle for a party (a confirmation,
  taking control with `HandleManager.claim_control`, a confirmation a history
  revert restores) is checked in the handle's resolution (`Party.apply_handle`),
  where its author needs write on every other holder of the address as the page
  lookup reads them (the new `PartyManager.holding_blocker(party, handle, *,
  author)`): each live party any spelling of the address resolves to, an
  organization included, each lapsed holder, and the person of the account whose
  sign-in address it is. An account takes its own sign-in address whoever holds
  it, and nobody may while the account has no person. A refusal raises
  `PermissionDenied("This address cannot be given to this party.")` whoever the
  holder, and the whole write rolls back. The `Party.confirm_statement` override,
  which read only the exact handle row's live holder, is deleted; a merge's own
  maintenance is admitted.

- `angee.parties`: a lapsed holder is still the holder. A trashed person whose
  applied statement of an address is still current (the new
  `PartyManager.lapsed_holders(platform, values)`) keeps the address for what a
  pull-only contact may state: the contact only claims it, and a claim names
  nobody to adopt by it, so trashing the holder before the contact first states
  the address, while the source dropped it, or while another source only claims
  it no longer hands the address to the directory's person for good once the
  holder is restored. `EmailLookup.lapsed` carries them;
  `PartyManager.people_for_emails` answers exactly as before. A contact link
  leaving a person reads the addresses it withdrew again before the contact's
  are judged.

- `angee.parties`: every adoption limit is checked on rows read under the page's
  locks, for every way a link reaches a person. Only a bound, observing link of
  the contact's own stream keeps its person or hands a replaced record's over
  (`PartyManager.holding_links`); any other link's person, a pull-only record
  returning from a tombstone included, is admitted again, and a two-way stream's
  own link keeps its person through a tombstone. "No other contact of the
  directory names the person" counts every bound link that has not withdrawn it,
  tombstoned ones included (the records a merge replaced are the contact's own).
  `PartyManager.adoption_blocker(person, *, link, parsed, lookup=None,
  replaces=())` replaces `through=` with the contact `parsed`: it refuses when any
  address the contact carries, in any spelling a handle holds, is a person
  account's sign-in address, whether or not the account has a person, and it
  reads the person's liveness (neither trashed nor merged away) and account on a
  freshly loaded row. A pull-only contact also only claims an address an account
  signs in with. `DirectoryBackend.prepare_page` locks the page's whole handle set
  (every spelling of its addresses and every handle stated on the parties its
  links and addresses name) and those parties in one call, then reads who its
  addresses name once (`PartyManager.lookup_emails`, returning the new
  `EmailLookup`); the target decision and `ingest_contact(..., lookup=)` read it,
  an address a record lands is read again by the next record that asks, and each
  adoption verdict is kept for the page. `ingest_contact` takes the contact's
  locks before it decides, whatever its target. `angee.iam`:
  `UserManager.sign_in_addresses(emails)` answers which given addresses a person
  account signs in with, by the key `person_for_email` reads, in one query.

- `angee.parties`: smaller findings of the second adoption review.
  `Directory.objects.connect` refuses to run inside a caller's transaction
  (`RuntimeError`: its connection test is remote); only a missing vendor row reads
  as "load resources", and any other `ImproperlyConfigured` stays itself; each
  directory's credential is named `<backend label> — <display name> (<directory
  id>)`, unique by construction, so a second connection or a reconnect of one name
  gets its own credential, and the refusal of a taken name is gone (it counted
  disconnected and trashed integrations too). The directory is created
  disconnected and then connected with its credential, entering connection
  discovery, and the first sync is requested only when the directory is ready for
  work: a backend that requires discovery gets its first sync when discovery
  completes, where connect used to log a refused request with a traceback. CardDAV's
  configuration ignores unknown keys on every save and at read and validates the
  keys it knows, where any full save of a directory carrying an unknown key was
  refused. `parties/person#adopt` follows editors where they are granted, on the
  party (`owner + editor + party->editor`): the person-level arm alone was empty
  in practice. Schema revision 27: `rebac sync` after compose. A contact link
  leaving a trashed person withdraws what it stated there even while another link
  of its source names that person (`RecordLink.withdraw_statements` would move it
  to that link), and the handle an adoption found the person by is read only from
  the source's current asserted identity statement.

- `angee.parties`: organizations take no existing target yet.
  `PartyManager.ingest_organization` takes the record's locks (the passed
  organization and every spelling of its handles) before it decides, and refuses
  an existing organization new to its link with a `ValidationError`, where it
  used to bind any organization it was handed, unadmitted, before locking, and
  state its addresses in full there. A link keeps its own organization, and an
  unbound one mints. Matching an existing organization, and its admission rule,
  come with the organizations stream. No caller outside the
  tests passes one today; no vendor stream lands organizations yet.

- `angee.parties`: a claim stays a claim. An address a pull-only directory
  already claims on its contact's person is claimed again on every record until
  that person holds it through another statement or a person confirms the claim;
  before, a holder that lapsed (trashed, or its statement withdrawn) left the
  contact's claim as the only one, the next record stated it in full, and the
  directory then outranked the returning holder's rule statement for good.
  Confirming a handle statement another live party holds now needs write on that
  holder too (`Party.confirm_statement`, so the review queue's accept and the
  identity review's confirm both check it); it used to need write on the claimant
  only. A claim for review lends a directory's contact readers nothing:
  `parties/handle#stating_directory` reads current claims at confidence 0.5
  (`Party.REVIEW_CONFIDENCE`) or above, so the holder's handle row, its display
  name and its controlling account stay with their own gates. Schema revision 26:
  `rebac sync` after compose.

- `angee.parties`: a consumer addon maps a pull-only directory backend's source
  fields onto its own person columns with a `DirectoryMapping`
  (`angee.parties.backends`), registered under its key in the new
  `ANGEE_DIRECTORY_MAPPING_CLASSES` setting from its `autoconfig.py`. It names
  the backend, the source `fields` and a `version`; `project(row)` keeps what may
  enter the system and `apply_record(person, values, *, link)` states it on the
  landed person through the contact's link, after the ingest in its savepoint.
  A backend asks its source for `DirectoryBackend.mapped_fields()` and passes
  their values to `observe(..., row=...)`; the payload and the compared mapped
  payload keep only the projections, under a `mappings` key that appears only
  while a mapping applies. Each mapping is one `MappingContribution` of the
  contacts stream, so adding, removing, exchanging or re-versioning one replays
  every contact once. A mapping declares the person statement groups it states
  (`aspects`), and on every pull-only record the base withdraws what the link
  states in a person group neither the ingest (`PartyManager.contact_aspects`)
  nor a registered mapping states, so a mapping no longer registered has its
  statements withdrawn on its replay. A `project` or `apply_record` that raises
  `ValueError` or `TypeError` for one record refuses that record alone
  (`mapping_refused`, its details naming the mapping, never the value), where it
  failed the whole page; it applies once its source changes. A backend's error
  payload passes its other keys to the refusal's details. The system check
  refuses a mapping of a backend that writes back (`parties.E002`), of no
  registered backend (`parties.E001`), or declaring no group or one the person
  has not (`parties.E003`). CardDAV and any backend without a mapping keep their
  payloads, comparison and mapping version.

- Sharing a directory shares its contacts. `parties/directory` has a stored,
  grantable `contact_reader` relation (shared through the record-access surface
  under the directory's `write`) and a `contact_read` permission: its grantees and
  the integration's owner read the people and organizations the directory's live
  links name, and the handles, addresses and employment edges those links
  currently assert, never another source's, never `read_private` or a `read__*`
  gate, and nothing of the directory, its integration, streams, links or
  credential. A tombstoned or unbound link, or a withdrawn or superseded claim,
  lends nothing. Schema revisions 21 to 24: a database synced at an intermediate
  revision, where the derived permissions were named `read_contacts` (and the
  party's `contact_reader` at 21), retires those names through provision's
  `--skip-checks sync --prune-stale --yes`.

- A statement member declared as a new foreign key keeps the `related_name` it
  declares (`StatementRecords.copy_fields`); one that declares none stays hidden
  as before. The parties handle member declares `%(class)s`, so `Handle` reaches
  its party statements as `partystatement`, the same spelling Django gives the
  statement subjects' reverses. A host generates one state-only `AlterField` on
  `partystatement.handle` with `makemigrations parties`; Django issues no SQL.

- The directory backend seam is neutral of CardDAV. `ParsedContact` loses `uid`,
  `etag`, `raw_vcard`, `href` and `department` (a backend keeping wire facts
  subclasses it, as CardDAV's `ParsedCard` does); `ParsedAddressbook.href` is
  `key`. A backend returns payloads keyed by external key (`observe`,
  `extract_contacts`, `read_contacts`, `contact_keys`, which seeks past `after`)
  and the base builds and applies the records (`record_changes`). Its
  `direction` is pull-only unless it declares otherwise; a pull-only stream
  compares what its source last applied, withdraws a confirmed-absent contact's
  statements and lets a payload name the keys a source merge replaced.
  `DirectoryBackend.probe()` is folded into `test_connection()`, which
  `Directory.test_connection` forwards to; the
  `remote_delete` stream option, validated and never read, is removed. CardDAV
  links need no migration and no re-download.

- A merge at the source keeps a pull-only directory's pages to one record per
  payload: `record_changes` no longer appends the replaced keys, which leave the
  source's key walk so the absence sweep tombstones their links, and an identity
  read of one answers it gone. The survivor lands on the first replaced record's
  person in the source's order (`observe` now keeps `replaces` in that order), and
  what only a replaced record stated on that person is withdrawn rather than moved
  to the survivor's link (`ingest_contact(..., replaces=...)`). One function
  decides a contact's target (`DirectoryBackend._contact_target`), once, under the
  contact locks; a trashed person is nobody's target
  (`PartyManager.contact_people`), so its record lands on a new person instead of
  quarantining. `ingest_contact` and `ingest_organization` decide nothing: they
  land on the target given or mint one, and refuse to move a link off a live
  party, `target=None` included. `DirectoryBackend._local_states` is public as
  `local_states`, the binding seam for a backend that builds its own records, and
  `lock_contact` takes several parties. CardDAV admits only Basic-auth
  credentials and names its server by host name and port in its connection
  message. Its configuration is a typed config model (`CardDavConfig`:
  `server_url`, and per address book a `ContactsPolicy` whose only key is
  `local_delete`), so every save of a directory validates the keys it knows and
  drops the others; a book's stream reads only what the policy knows, so a stored
  setting the write never validated
  no longer fails the sync (it did since the seam change). The directory's config
  form shows the server URL and the book policies through the JSON control.

- Connecting a directory is one verb, `Directory.objects.connect(owner, *,
  backend_class, display_name, credential_kind, material, config=None)`
  (`DirectoryManager`): the backend admits the unsaved credential and tests the
  connection outside any transaction, a refusal is a `ValidationError` with the
  backend's own operator message and nothing is saved, then the credential and
  the directory are created atomically, the address the account signs in as
  (`DirectoryBackend.account_address`, new, `""` by default) becomes the owner's
  own handle, and the first sync is requested. CardDAV's connect mutation keeps
  its GraphQL contract and calls it (its `connect.py` is gone), so connecting a
  CardDAV account now queues its first sync, which it did not before; a refused
  connection test now reaches the client as a `VALIDATION` error carrying the
  server's refusal instead of `INTERNAL`. The `carddav` vendor is a master
  resource adopted by slug: load resources before connecting the first one.

- A directory's credential rule is integrate's one admission rule:
  `DirectoryBackend.credential_blocker(credential)` returns a public-safe
  refusal or `None` (the base admits any credential), `Directory.credential_blocker`
  forwards to it, and `Integration.admit_credential` raises it on every
  attachment, so the connect picker lists a credential the backend refuses as
  refused instead of refusing it only once attached. `DirectoryBackend.admit_credential`
  and `Directory.admit_credential` are removed: a vendor backend implements
  `credential_blocker` (CardDAV's Basic-auth rule moved there), and an
  `admit_credential` override on a directory backend is no longer called.

- A pull-only directory adopts an existing person (an option,
  off by default, since the entry above): a contact
  with no person of its own or of a record it replaced lands on the first person
  its emails name (`people_for_emails`, preferred email first) whose adoption
  `PartyManager.adoption_blocker` admits; otherwise it mints its own. A two-way
  directory, CardDAV included, never adopts. The rule sits on the binding owner:
  `ingest_contact` refuses a person new to its link that no replaced link names
  unless the rule admits them, so no caller of the ingest verbs binds past it
  (integrate's own link writers do not ask it: a vendor overriding `apply_record`
  and returning a target is trusted code). It admits a person only when the stream is
  pull-only, the person is no account's own, the address that found them is no
  account's sign-in address, the directory's owner holds the new `adopt`
  permission on `parties/person` (owner or editor, no platform-admin arm: every
  directory's owner is a platform admin, so `write` admitted everyone), no other
  live link of the directory names them, and no live link of a stream that writes
  back names them. A pull-only contacts page locks every spelling of its contacts'
  addresses (by person-matching key), the people they name and the parties its
  links name before any record decides (`DirectoryBackend.prepare_page`), and
  each record checks admission again under those locks. The handle that found the
  person is the evidence of the directory's identity statement
  (`ingest_contact(..., through=handle)`), restated on later records, and the
  contact's spelling of that address lands on that handle row. The link's
  `adopted_through` metadata and `angee.parties.backends.ADOPTED_THROUGH` are
  removed: the driver replaces link metadata wholesale. Schema revision 25:
  `rebac sync` after compose. Deferred, open with the architect: a source states
  whole aspects, and survivorship applies a winning empty value, so a field of an
  adopted person that no statement holds (written as system work, or stated by a
  lower-ranked source) is cleared by a contact that lacks it. Provenance has no
  option that keeps such a value for an adopted person without changing
  survivorship for every source; the expected behaviour is a strict expected
  failure in the pull-only directory tests.

- A pull-only contact never moves an address away from its holder. An email the
  lookup answers with a person other than the contact's own, who does not hold it
  too, is stated as a claim for review (confidence 0.4, below
  `Party.REVIEW_CONFIDENCE`), without touching the handle's display fields, and
  each such person is proposed as the contact's same person by
  `parties.directory_match`; one the contact claimed stays a claim while nobody
  holds it. Before, a refused contact's minted person stated the address in full
  as a directory source and resolution moved it, and what is attributed to it,
  off its holder; so did a second contact colliding with an adopted person. The
  ingest owner (`ingest_contact`) now makes these proposals, so the backend's
  decision proposes only the other people a source merge's replaced records
  name. A two-way directory (CardDAV) still states every address in full: its card
  projects only applied handle statements, so a claim would drop the address from
  the card, and what a two-way card publishes is open with the architect.

- `people_for_emails` reads and never writes: on the account basis it answers an
  account's existing person only. It used to create a person for every matched
  account that had none (`for_user`); a caller that needs the account's person
  asks `PartyManager.for_user` itself. `EmailHolder.person` and `.handle` are
  typed as `Person` and `Handle | None`. The connections import's fallback (the
  person its earlier run linked) passes over a trashed person, so such a
  re-import mints a new one.

- `Directory.objects.connect` checks that its owner may create a directory
  before anything else. Each connected directory gets a credential of its own,
  where a second connection of one display name used to update the first one's
  credential. A backend whose vendor row is
  not loaded is a `ValidationError` that says to run `manage.py resources load`
  (it was an `ImproperlyConfigured`). The first sync is requested after the
  transaction commits, and a failure to queue it is logged instead of raised.

- A contact whose person was trashed lands on a new person, and its link now
  withdraws what it stated on the trashed person before it binds the new one, with
  the `directory_match` proposals pairing
  the trashed person with the new person or with whom the contact's addresses
  name. Before, those statements stayed asserted on the trashed person, and so
  did the pair a refused adoption had proposed for it. The binding owner
  (`ingest_contact`) does this on every rebinding, so the backend no longer
  withdraws a refused adoption's pair itself.

- A directory proposes for the same-as review each person its decision of a
  contact's target passed over: a candidate an adoption limit refused, and the
  other people the records a source merge replaced were linked to. The new
  install rule `parties.directory_match` (a `parties_statement_source`) states
  the pair (`PartyManager.propose_directory_match`), citing the contact's link
  and the handle or the replaced link; the Review page lists it and its merge
  and keep-separate verbs act on it. A pair kept separate is not proposed again,
  an unchanged one is not restated, and merging the two (`Party.merge_fields`)
  or the contact later adopting the refused person withdraws it
  (`withdraw_directory_match`). `reconcile_same_as` withdraws only its own rule's
  pairs, so it leaves these standing; that it never proposes two people who
  claim one handle row by itself stays open. Load the install tier before a
  directory's next sync, since the rule is looked up by key.

- A person's merge never sets two live contacts of one pull-only directory on
  one person. A survivor takes every link of the
  records merged into it, and two bound, live links of one pull-only directory
  from different records would put two records the source keeps separate on one
  person, whose statements overwrite each other on every sync:
  `Party.validate_merge` refuses it (`PartyManager.directory_merge_blocker`) with
  a message that says to merge or remove one of them at the source. A tombstoned
  or withdrawn link does not count. Any other merge of people the merging person
  writes goes through, an account's own person and a person a two-way card names
  included.

- `PartyManager.people_for_emails(emails)` answers who email addresses name: per
  address, in the caller's preference order, an `EmailHolder(email, person,
  basis, handle)` for each basis that names someone (`EmailBasis.ACCOUNT`, the
  account's own person; `HELD`, the live person holding a handle of the address
  through merge survivors; `CLAIM`, whenever no live person holds it, the one
  person a current asserted contact claim proposes it for, so an address an
  organization or a trashed person holds still finds the person claimed for it).
  Handles compare by `normalized_value`; a trashed
  person, an organization and a merged-away row are nobody's answer; any batch
  reads in a bounded number of queries. The connections import finds a handle's
  holder by the same rule, so a handle an organization or a trashed person holds
  now falls back to the person the import's earlier run linked instead of minting
  (organization) or landing on the trashed row unless the import linked it.

- Parties land organizations and employment from a source.
  `PartyManager.ingest_organization(parsed, *, stream, link, created_by_id,
  target=None)` lands a `ParsedOrganization` (comparison shape:
  `organization_projection`), states its legal identity whole or withdraws it
  when the source carries neither field, and like `ingest_contact` refuses a
  target of another kind or one that would rebind a bound link.
  `RelationshipManager.land_employment(person, employers, *, created_by_id,
  asserted_by, link, evidence=(), kinds=None)` replaces the free-text-only
  `land_employment(person, *, organization, title, ...)`: an `Employment` names a
  tracked Organization or a free-text name, a link may name several, an employer
  named twice lands once, and the link's edges it no longer names lose its
  statement. A connections import that renames or drops an employer now renames
  or withdraws the link's own edge instead of keeping the old one asserted.

- Creating a `parties.Address` or `parties.Relationship` takes write on its party
  (`create = party->write + admin->member`, evaluated on the unsaved row; a
  relationship's party is its anchor). It was `authenticated`, so anyone who could
  read a party (an identity reader, a per-row reader, a directory's contact reader)
  could attach a row its owner does not read, and a two-way directory wrote it to
  the remote card. Sync and imports run under system context and are unaffected.
  A caller that attached rows to parties it only reads is now refused: the
  console's Relationships page and the `create_relationship` MCP tool offer any
  readable party, and so does a consumer page with a party picker over
  `parties.Address`. The permission is schema revision 23: `rebac sync` after
  compose.

- Parties: a person merges duplicates in a batch,
  `Party.objects.merge_duplicates(actor=, sets=, certain=False)`, the
  `merge_duplicates(sets, certain)` mutation: confirmed sets of two to ten
  records (at most 50 sets), from the certain pairs the Review page lists
  (`certain_same_as_pairs`, `certain=True` re-checks each) or a selection from a
  list. `duplicate_set_previews(sets, certain)` reads what the dialog shows
  (members oldest first with their statements and handles, the survivor, a
  refusal, and, for a set that merges, the fields the records disagree on with
  the value that will show, each field behind its own `read__<field>` gate per
  record) in a fixed number of queries. Only an active person account writing
  every record may (the party's new `batch_merge` permission,
  `write & person->active_member`, parties schema revision 30), read on the
  party whatever manager is asked; no agent tool offers it. A set holding an
  account's own person, two kinds, a trashed or merged record or two records a
  person kept apart refuses with its reason; a set of more than ten records, one
  holding a record the person may not read, or one the person may not merge in a
  batch is refused before anything is read further or locked; a set merges exactly as confirmed, judged again under
  one lock pass of its members, their same-person partners and their handles; the oldest record survives and the others fold into it in
  key order; each set runs in its own transaction: a lock conflict (deadlock,
  lock not granted) is that set's `stopped`, and any other database failure (a
  statement timeout, a lost connection) its `failed`, with a reason for the
  person and the error in the log, and the next set still runs. A batch records no value
  as the person's choice (`PartyManager.BATCH_CONFIRMED_FIELDS`): statements move
  as their sources' own and an empty survivor field takes a merged record's
  value as a plain value (`Party.merge_values`). A pair is certain when both are
  people, neither is an account's own person, exactly the two are linked to an
  address it cites, and their names are equal but for case, accents and hyphens
  (`Party.comparable_name`); a name that is one of the pair's cited addresses
  (`Party.names_an_address`) is no name. Every party merge now refuses a person
  with an organization (`Party.validate_merge`). A person's `anniversary` is a
  merge choice (the Merge page shows it). The web fragment's `DuplicatesDialog`
  is the one batch surface: the Review page's "Merge certain pairs" action, and
  the People and Organizations lists' Merge…, where one selected record opens
  the person form's "Merge into…" (`useMergeIntoAction`, shared by both), two
  open their compare page, and three or more on an ungrouped list open the dialog
  with the duplicate sets the server finds among them
  (`selection_duplicate_sets(ids)`, at most 1,000 ids, under the reader's own
  read): the review's own pairs between selected records
  (`PartyManager.selection_pairs`, the one rule of what makes two selected
  records one), joined into connected groups, the rest left out and counted;
  three to ten with no pair are one set, as selected, and above ten with none the
  dialog says what to do. Both lists opt in to the list's "Select all N"
  (`selectAllMatching`): on a list grouped by one text merge field (People's
  display, given or family name, Organizations' display name), Merge… opens the
  dialog on every group the list's read matches, each group of two or more
  records with a value one set grouped by that field. The dialog pages the list
  resource's own groups read (`PeopleGroupSets`, `OrganizationGroupSets`, under
  the reader's own read) with the list's read forwarded through
  `groupByVariables`, fifty groups a request with each group's first eleven ids,
  saying "Loaded N of M groups…"; it skips and counts groups of one and groups
  without a value, previews the sets as any others and enables Confirm once every
  page is listed and previewed, at most 1,000 sets with the rest stated. A flat
  list, a date bucket, a relation or another field is refused with what to do,
  and so is a grouping without "Repeated values only" (the read's `having`),
  which would page through every group of one. The dialog lists a page only as
  it read it itself (fetched since it opened and not being read again): a page
  an earlier dialog left in the cache is read again first, the end-of-run
  invalidation reaches the listing's pages, and a dialog that does not page
  shows nothing of its disabled listing read, data or error.

- Parties: `Party.objects.propose_same_person_as_system(left, right, *, evidence,
  reason)` lets an importer propose that two parties are one person, citing the
  handle rows that link them. It elevates, so it takes a named reason. It issues no
  query and takes no lock in the caller's transaction: it registers the proposal
  with `transaction.on_commit`, so a rolled-back caller proposes nothing, and runs
  it after the commit in its own short transaction and changeset, returning
  nothing. There it reads each cited handle as its merge survivor, requires it to
  link one of the two and the two to be a same-person pair at a cited address, and
  states the `parties.same_as` rule's normal pair statement, the one
  `reconcile_same_as` states, keeps and withdraws. It writes nothing when the two
  are one party, either is trashed or merged away, the pair already holds a
  current assertion or a keep-separate decision, or the evidence does not hold; it
  never merges, and a failure after the commit is logged for the job to heal. A
  pair now locks both parties in one identity pass, Handles before Parties
  (`StatementsMixin.lock_subjects`, which `Party` implements and its merges use);
  locking one party after the other ran against the Handle, Party order. A party
  merge also takes its same-person partners and every Handle its parties hold in
  that pass (`Party.lock_merge_records`): the fold re-keys the merged party's
  other pairs onto the survivor, which locked each partner's Handles after party
  rows and could deadlock with a resolution of the partner's address (a defect
  already on `main`); the pass reads the partners again under its lock and tops
  the set up when a pair committed while it waited. The job
  no longer withdraws a proposal stated after its run began, and restates a
  standing proposal whose cited handle was deleted or merged away with the handles
  that still link the two, so it never hides from the review list. Only the
  rule's own undecided proposal is restated: a pair a person kept apart or
  confirmed spends none of the run's budget, and a decided pair is read before
  it is locked, so it takes no lock and makes no pair row.

- Parties proposes a same-person pair for every two live parties of one kind
  linked to one address (`PartyManager.reconcile_same_as`, over
  `same_person_links`). A party is linked when it holds a handle of that
  person-matching key or when a source that states its own record names one for it
  in a standing statement, a claim below review confidence included; before,
  only two holders of two spellings were proposed, so one address claimed by a
  second source's party was never proposed. The linking sources are an
  allowlist: `PartyManager.LINKING_SOURCE_KINDS` (a person, a system of record,
  a directory, an import) and `PartyManager.LINKING_RULES` (a source's claim, a
  holder found on its row); any other rule or extraction, parties' suggesters
  included, links nobody until it is named. Only a handle that names one account
  links (`Handle.identifies_account`: an email address, a phone number, or a
  platform id), so two friends an export records by one name are never one
  person. A person is never paired with an organization, nor two accounts' own
  persons with each other, and a contested control claim links nothing. An
  address more than `PartyManager.SHARED_ADDRESS_LIMIT` (four) parties are linked
  to, or one the shared-sender providers name, is shared and pairs nobody, and a
  pair needs two sources between its parties, so one source's two records of one
  address are not proposed. The job finds candidate addresses in SQL, reads only
  their links, looks the rule up once, and withdraws exactly the rule's pairs no
  link supports; the hourly task reads the shared-sender providers once for both
  passes (`PartyManager.shared_sender_ids`, the new `shared=` argument of
  `reconcile_suggestions` and `reconcile_same_as`). The review list
  (`same_as_pairs`) pages by cursor: `same_as_pairs(limit, after)` returns the
  pairs after the pair `after` names, in the pair rows' key order, each with
  its `id`, so a page continues after the last pair seen and a pair merged or
  kept apart meanwhile moves no other one. Which pairs a reader may review
  (both endpoints and every cited handle readable) is decided by a walk
  (`PartyQuerySet.review_walk`): the endpoints' visibility and the cursor are
  SQL, then each window of pairs reads their statements and cited handles, and
  the walk goes on until the page or the certain batch is full or the pairs
  end, with no cap, so every pair stays reachable; a reader who reads the cited
  handles reads one window whatever the number of pairs, and a reader who
  reads both endpoints of a long run of pairs but not their cited handles
  walks that run. A pair whose party was merged away between the walk and the
  members' read is moot and left out, never read through its missing party.
  The totals are exact in the rows' scope up to 1,000
  (`same_as_pair_counts { pairs certain capped }`); past that the page reads
  "1,000+", and the certain count covers the first 1,000 pairs and reads
  "<n>+". `certain_same_as_pairs(limit,
  after)` gives the certain pairs a batch at a time the same way, and
  `same_as_pair_counts { pairs certain }` (`PartyManager.same_as_review_counts`)
  says how many of each the reader may review. The Review page shows both totals
  and gives each of its lists its own pager (the claims list embedded in its
  section, the pairs under their cards); "Merge all certain pairs (180)" opens
  the dialog on every certain pair (`allCertain`): it lists them page after
  page, fifty a request through the `after` cursor, saying "Loaded N of M
  sets…", previews each page as it is listed, and enables Confirm only once every
  page has loaded (a page that fails offers a retry); then "M sets: X will merge,
  Y need a look" comes from the loaded list. One confirm lists and runs at most
  1,000 sets (`CONFIRM_SETS`) and says when more may wait ("run again for the
  rest"); the dialog renders fifty sets at a time through the shared `Pager`, and
  once every page is in only the last page stays live. The overview counts every
  pair instead of a capped read. In the dialog each set that may merge has its
  own Include toggle, off by default when the set carries a warning (a
  disagreement, a member that no longer matches its group) and off again when
  the set changes from the state the person saw or ticked it in, and the
  mutation sends only the included sets, five a request in order
  (`MERGE_CHUNK`), each set's outcome showing as its chunk answers; Stop ends
  the run after the chunk in flight, a failed request ends it with what
  answered kept, closing mid-run asks first and sends nothing more, and the
  models are invalidated once, when the run ends: the authored reads and the
  resource lists of the merge's resource models (`PARTY_MERGE_RESOURCES`, rows
  and totals, through `useResourceInvalidates`), which authored invalidation
  does not reach, so a list's heading count no longer keeps its pre-merge total
  until a reload; the compare page's merge and keep-apart refresh the same
  resource lists. On the server each request's
  sets merge with their per-row changes muted and collected
  (`mute_changes(collect=...)`), and once its last set is done every row a
  committed set wrote is published once: its records (the survivor observed
  with its set) and the handles their merge re-pointed, each through its own
  read gate, so a chunk is one burst for every viewer of those pages. A set
  that was refused, stopped or failed rolled back and publishes nothing, and a
  hand merge publishes as before. Measured with a record holding 30 handles,
  circle memberships and relationships, the batch broadcasts 32 changes (each
  row once) where the hand merge broadcasts 92, one party up to 32 times; the
  publish costs about 4 statements a handle (117, 197 and 317 at 10, 30 and 60).
  There is no cap: every row is published. Known limits: the circle
  memberships, relationships and every other reference the base merge
  re-points (`Reference.move`, one queryset update) are never observed, by hand
  or in a batch, so their lists refresh for other viewers only on their next
  read; that owner would have to observe the rows it moves. The statements,
  pair statements and addresses have no change feed, so no viewer's list of
  them refreshes from any change. Each set asks the batch permission and
  reads its members once for the whole batch, before any lock, and keeps under
  its own lock what must be live there (the members, their statements and
  handles through the person, the kinds, the keep-apart decisions and the field
  values the digest covers). A disagreement is a field the records
  state at least two different values for; a field one value is stated for,
  the rest empty, is a fill (`DuplicateSetPreview.fills`, the same
  `MergeFieldValues` rows), which the merge gives the survivor and which warns
  nobody; the dialog names a set's fills in one line, "The survivor also gains:
  …", by their merge field labels. A grouped selection sends its grouping
  field names (names only) to the preview and the merge, and the preview returns
  a row for each that is a text merge field whatever the members hold
  (`DuplicateSetPreview.grouping`, in the digest), so a member whose value moved
  from the group's key no longer matches its group, a cleared value and a set
  whose members all moved alike included; a relation or a date-bucket group has
  no row and is not marked. Each set that may merge carries a `digest`
  (`DuplicateSetPreview.digest`, `keyed_facts_digest`, the keyed hashing
  `IdentityBasis.facts_hash` now shares) of what the dialog shows of it: each
  member's id, name, creation time and first-met note as the reader's gates
  leave them, the readable handle statements with their source and handle, the
  survivor and the disagreements with the values that will show. The mutation
  requires the digests (`merge_duplicates(sets, digests, certain)`), and a set
  whose digest no longer matches under the lock is refused with a reason that
  asks the person to look again.

- Parties: a handle's holder is always the projection of a statement. A holder
  written onto the row with no statement behind it lost its address the moment
  anything resolved the handle, a claim below review confidence included.
  `Handle.objects.upsert` now refuses `party`, `party_id` and
  `party_link_confirmed`; a seeded handle row naming its holder is stated by the
  new `parties.stored_holder` rule after its load
  (`HandleManager.state_stored_holders`), and a seed that moves or clears a
  holder withdraws what its earlier load stated for the old one; and the
  `resolve_stale_owners` repair states every such holder before it re-resolves
  stale ones, where it used to clear them. The rule is the last kind the handle
  aspect ranks (below a person, a system of record, a directory and an import),
  so the repair leaves a confirmed holder and one another party's applied
  statement contests as they are, for a person, rather than clear the
  confirmation or move the address; it leaves a trashed holder's address alone,
  neither stating nor re-resolving it (resolution ignores a trashed party, so
  either would clear the row), states it after a restore, and states a
  merged-away holder for its survivor. It returns a `HolderRepair`, and the
  command reports how many it stated, left confirmed, left contested and
  re-resolved (`-v 2` lists the handles left). Every provision runs it
  (`PartiesConfig.compose_provision`), after the install resources load the
  rule; it is idempotent. One run writes at most `HandleManager.REPAIR_LIMIT`
  (500) holders (`resolve_stale_owners(limit=)`, the command's `--limit`); past
  the cap the command's last line, in the provision log too, says how many
  remain (`HolderRepair.remaining`) and the next run continues. Test fixtures
  that create a handle with `party=` still write a bare holder.

- `angee.integrate`: a stream's mapping can be composed from several declarers.
  `StreamDefinition.mapping_contributions` declares one
  `MappingContribution(key, version, sequence=...)` per part; integrate orders
  the parts by sequence, then key, and `SyncStream.mapping_contributions` retains
  the ordered `[key, version]` list a generation ran with the version it was
  assigned, `{"version": V, "parts": [...]}` (read through
  `SyncStream.retained_contributions`). Any change of that list (a part added,
  removed, exchanged, reordered or re-versioned), or a list that no longer names
  the stream's version, opens one baseline under a version above the retained
  one, above every version the stream's records were applied with and at least
  the parts' sum, so each record replays once and a composed version never
  lowers. A renumbering that keeps the order changes nothing. A plain
  `mapping_version` keeps its rule, rollback included; declared on a stream that
  composed, it reads as one part under the empty key. A declaration with
  contributions leaves `mapping_version` at its default, and a malformed
  declaration is refused with `ValidationError`.
  Upgrade: a host runs `makemigrations integrate` for the `mapping_contributions`
  column (one `AddField`, `JSONField(blank=True, db_default={}, default=dict)`),
  then `migrate`. Existing streams hold the empty mapping and keep their
  generation, cursor and version; nothing is read again until a stream first
  declares contributions, which replays its records once. The database default
  lets a release before the column, rolled back onto the migrated database,
  still create stream generations.
  Rollback: the stored `{"version", "parts"}` format is forward-only. Code from
  this column's first form, which stored a bare `[[key, version], ...]` list,
  reads `{}`, `[]` and bare lists, but fails on every composed stream this
  release wrote: that stream's partition errors on each sync and writes nothing.
  Before or after rolling back to it, run once on the host's PostgreSQL
  database. The statement is idempotent and safe while the stack runs:

  ```sql
  UPDATE integrate_syncstream
  SET mapping_contributions = CASE
      WHEN (mapping_contributions ->> 'version')::bigint = mapping_version
      THEN mapping_contributions -> 'parts' ELSE '[]'::jsonb END
  WHERE jsonb_typeof(mapping_contributions) = 'object' AND mapping_contributions ? 'parts';
  ```

  A stream whose stored version is its own gets its bare list back, so it
  replays nothing under that code. Any other stream gets `[]`, which that code
  reads as never composed, so it replays once. Returning to this release then
  replays each composed stream once, because a bare list carries no version.
  Clearing every composed row to `[]` also recovers, but replays all of them.
  It also leaves any stream the older code declares plain on the plain rule,
  which can lower that stream's version onto a number its composed records
  already carry, so those records are never replayed.

- `angee.integrate.http` owns a vendor's typed JSON request
  (`HttpClient.request_model`) and one rule for a refused answer
  (`HttpRefusal`): a transport failure, a 408, a 429 or a 5xx other than 501
  and 505 is transient and waits for `Retry-After` (`is_transient_status`: a
  408 may be repeated, a 501 or 505 refuses the request itself); a transport
  failure after sending is worded "<service> did not answer.", a connect
  failure "<service> could not be reached."; a success that is oversized or unreadable, a body httpx2
  cannot decode included, is permanent; an adapter that reads one record per
  request makes that record's oversized or unreadable answer the record's
  refusal (Notion does). The status decides before the
  body: `HttpClient.request` keeps a refused answer's status, with no body,
  when its body is over the cap or httpx2 cannot decode it, never reading past
  the cap, and still follows a redirect hop whose body is over the cap.
  `HttpRefusal.as_error` builds the
  vendor's `IntegrationError`, with the vendor's own words, transience and wait
  when it states them (a wait implies transience); a refusal keeps the answer's
  headers, without credential or cookie headers and out of its `repr`, for a
  vendor's own signal, and its `cause` tells a
  request not sent from one whose outcome is uncertain. A request the HTTP
  library will not build, a header value it cannot encode or will not send, is
  `RequestNotBuiltError`: not sent, permanent, worded as a request that could
  not be sent as configured, and chained to none of the library's text, which
  quotes the value; callers read a not-sent failure's `transient`, so OAuth
  answers such a token request with a permanent 400 and leaves such a
  revocation best-effort. Notion, the Google
  client (Drive and Calendar), ICS, GitHub and OAuth's JSON reads (discovery,
  userinfo, JWKS) moved onto it, and `HttpClient.get_json` is removed. GitHub's
  refusals are now `IntegrationError`s, a 429 or 5xx transient, and its rate
  limit (a 403 or 429 with no requests remaining, or with a `Retry-After`)
  transient until the window resets; OIDC discovery
  keeps a provider's 5xx or 429 transient instead of a permanent configuration
  error; Google's oversized and unreadable answers are no longer retried; a
  Notion page over the cap or unreadable is quarantined instead of stalling its
  stream. The posts feed's `request_json` sends through the refusal hook and
  leaves integrate the status rule and the wait: a refused answer its adapter
  does not name is integrate's refusal, so an unnamed 429 is transient and
  waits (it was a permanent "refused" that ignored `Retry-After`), and a 3xx a
  read did not follow is refused instead of returned as data; a GET's oversized
  answer, and a GET success that is not a JSON object or that httpx2 cannot
  decode, are permanent; a POST's 3xx is uncertain. A refusal factory that
  returns the failure it was handed has it raised unchanged. Remaining:
  `download_bounded` (with `download_capped`) and `stream` still signal a
  refusal with `None` or a raw transport error, so calendar feeds, media and
  attachment downloads and page analysis classify a failed download
  themselves.
  Google Drive and Google Calendar word a file's or an event's refusal in their
  own phrases, never Google's reason. Capped JSON requests, GitHub's and
  OAuth's included, ask for an unencoded answer, `is_transient_status`
  reads only 500–599 as server errors, and a typed request answered with no
  JSON body (a 204) is unreadable.

- The CardDAV directory's requests compose that rule too
  (`HttpClient.request(error=)` and `HttpRefusal.as_error`). A transport
  failure, a 429 or a 5xx is now transient and waits for `Retry-After`; before,
  a refused answer reached the operator as a permanent "CardDAV <method>
  returned HTTP n." and a transport failure as a raw error. Integrate words every
  other refusal, and a multistatus httpx2 cannot decode is a permanent unreadable
  answer. CardDAV keeps only its own answers: a 412, or a 403 to a write, sets
  that card aside; a cursor's 404, or a 403 naming `DAV:valid-sync-token`,
  restarts the stream; a success over its byte cap splits a multiget, and a
  listing over it says to use smaller address books. A tokenless book's listing
  refused only for now stays transient instead of reading as a book with no
  complete ETag listing, and a vCard photo's refusal keeps its words and takes
  integrate's transience.

- `angee.integrate`, `angee.workflows_integrate`: static-token and workflow loose
  ends. Testing a connection whose static token is not a header (an ICS feed
  address with a space or a non-ASCII character) failed with "Credential is not
  usable", because the default probe built a header; the static-token probe now
  checks the token is active and readable without one. An inactive static token
  raised a plain `ValueError` on the header path, which a sync reported as an
  unexpected failure; it raises a permanent `IntegrationError` asking for the
  token again. A workflow step waiting for a discovery whose retry time had
  passed woke every second and noted the same message each time; it backs off,
  doubling from one second, and notes once per discovery attempt.

- `angee.integrate`: the lock order is completed. Deleting an integration locked
  the parent row with its child in one statement, the reverse of
  `Integration.lock_capability`; `Integration.lock_for_delete` now takes the
  capability lock first, on every delete path. An account's disconnect took the
  integrations, the credential and the user before the account an OAuth connect
  locks first; `CredentialManager.disconnect_account` now locks the account row
  first. The README's lock order names the external account (first) and the
  credential's user (after the credential). The savepoint retry in
  `CredentialManager.lock_with_served_integrations` treats an integration deleted
  between its read and its lock as a changed set, and gives up after three changed
  sets with a transient `IntegrationError`. An unchanged re-entry of a
  `jwt_bearer` key compares what was entered, not the cached scoped tokens the
  re-entry drops, so it no longer sends the integrations it serves to discover
  again. The PostgreSQL tests of the two inversions run only on PostgreSQL.

- `angee.integrate`: derived credentials. `CredentialManager.store_derived` now
  overwrites a credential of the derived name that nothing holds, so a row left
  from an integration deleted before derived credentials left with it no longer
  fails every later discovery of that name; it still refuses one something else
  holds. `CredentialManager.unattached` derives what holds a credential from the
  model's own reverse relations (each foreign key under its live policy), so an
  agent's inference credential or an MCP server's is no longer deleted, and
  silently nulled, when the integration that derived it leaves. The delete
  cleanup reads the integration's links from its locked row (a `pre_delete`
  receiver takes the delete lock, as every delete path then does), covers an
  integration whose source grant was lost (`Integration.derived_credential_id`),
  and locks the credential before deciding (`delete_unattached_derived`).

- `angee.messaging`: outbound delivery waits for connection discovery.
  `run_message_delivery` published through a channel whose integration was
  discovering again, so a queued reply on a feed that requires discovery went out
  with a grant discovery had not confirmed. The delivery now asks the transport
  channel's integration (`Integration.require_discovery_ready`) before it sends:
  a pending discovery defers it as lock contention does, spending no attempt, and
  a failed discovery fails it with the discovery's own message.

- `angee.integrate`: the discovery check on stream commits covers what rests on
  remote facts, and says why it refuses. Pinning, unpinning, dismissing a failure
  and reopening a conflict whose follow-through was refused change local state
  only; they were refused until discovery succeeded, and the reopen left the
  conflict closed with neither side applied. They now commit through
  `angee.integrate.states.exempt_from_discovery()`, the one named way past
  `lock_current`'s check. So does the reflection of a write already sent (and a
  remote's refusal of it): a write that landed while a secret was re-entered is
  recorded, so the next run neither repeats it nor conflicts with it. A two-way
  page now asks before each write-back, not once. A discovery that failed
  refuses permanently with its own operator message instead of a transient "must
  finish", so a workflow sync step fails with it. The check before a remote write
  is one read. Retrying a failure still waits for discovery. Known limit: an
  adapter that reads its credential again between the check and the send can send
  that one write with the new secret.

- `angee.integrate`: a re-entered secret is discovered again.
  `Credential.replace_material` kept every attached integration running on the
  facts its connection discovery found with the old secret, so a key of another
  remote account was read with the old account's cursor, links and identifiers.
  Now each integration the credential serves (attached, or derived from it) whose
  capability requires connection discovery awaits it again in the same
  transaction, locked before the credential as an attachment is
  (`CredentialManager.lock_with_served_integrations`), and sync waits for it. An
  `apply_discovery` that refuses another account lands as failed discovery with
  its operator message. Refreshed and minted tokens and transient material
  (`Credential.update_material`) keep discovery. `Bridge.subscription_state` is
  documented as holding the connection facts discovery learned, beside
  live-session state.

- `angee.integrate`: a secret re-entered in place or by name, or an account-less
  credential adopted by its first account, is discovered again.
  `CredentialManager.create_local_credential` with a name the user's credential
  already has (the console's create, connect flows that key their credential by
  name) replaced its material, and even its kind, without the integrations using
  it discovering again. That update and `Credential.replace_material` now share
  one owner, `CredentialManager.reenter_secret`. It refuses a credential an
  integration attaches as derived material; when the kind or material changed,
  every integration the credential serves admits it again
  (`Integration.admit_credential`; a refusal rolls the re-entry back) and those
  whose capability requires discovery await it again; an unchanged re-entry
  changes nothing. Adopting an account-less OAuth credential sends the
  integrations attaching it to discover again. Discovery stores the material it
  derived through `CredentialManager.store_derived` instead, which sends no
  integration to discover again, so two that derive a credential of one name do
  not loop, and refuses to overwrite a hand-made credential of that name.
  `Credential.update_material` refuses the fields the kind stores as its own
  secret (`CredentialKindHandler.secret_material_fields`: `api_key`, `password`,
  …, every token an OAuth grant stores, and for `jwt_bearer` the signing fields
  its key file becomes) and points to `replace_material`; both judge by the kind
  of the row as locked, so a concurrent kind change cannot let a stale instance
  clear the real secret. A token refresh, a minted scoped token, transient material
  and the reconnect of an account already bound keep discovery. The integrate
  README states the lock order once: `CredentialManager.lock_with_served_integrations`
  takes the integrations a credential serves before it on every path (re-entry,
  reconnect, adoption, `Credential.lock_for_delete` for its deletion and
  disconnect), and takes every lock again when what the credential serves
  changed between its two reads.

- `angee.integrate`: an owner can transfer their own integration.
  `Integration.transfer_ownership` released the previous owner's connection on
  an instance still pinned to that owner, who lost write with the row, and a
  pinned actor outranks the system context, so an owner's transfer of an
  integration running on their own credential was refused. The release now runs
  on the locked capability row (`Integration.lock_capability`). The transfer
  also locked the parent row before the concrete one, the reverse of bridge
  work; `Integration.lock_for_record_access` now takes the capability lock
  first, for a transfer and a record grant alike.

- `angee.integrate`: a static token is clean, and dead when revoked. A token was
  stored exactly as typed, so a pasted trailing space or an invisible character
  made a header value no request could carry, failing every request. The
  `static_token` handler now strips surrounding whitespace on creation and
  re-entry and otherwise stores the value as entered, since some static tokens
  are never a header (a calendar feed subscription keeps its feed address as
  one). Where it builds the bearer header, a token with a space, a control
  character or a character outside printable ASCII is refused with a permanent
  `IntegrationError` saying the stored token cannot be sent and must be
  re-entered, without quoting it. A revoked or expired static-token credential no
  longer produces authorization headers: it fails closed through
  `Credential.require_active`, as the scoped-token path does.

- `angee.integrate`: an integration's refusal reaches the operator as its
  message on integrate's own console actions. Retrying a sync failure, choosing a
  side of a conflict, retrying discovery or resuming an integration let an
  `IntegrationError` propagate, so the console showed a raw "An unexpected error
  occurred." Those actions are now guarded by
  `angee.integrate.schema.integration_action_guard`, `action_guard` with the
  integration error expected: it answers in band with the error's public message,
  keeps an `OAuthFlowError`'s code, and logs a permanent refusal at warning
  level. The shared guard, `ActionResult.from_error` and `angee.base.exceptions`
  are unchanged, so no other addon's guarded action changes behaviour.

- `angee.integrate`: a derived credential leaves with its integration. Deleting
  an integration left the credential its discovery derived, which
  `CredentialManager.store_derived` then refused to overwrite, so the next
  integration deriving the same name failed discovery until an operator removed
  it. A `post_delete` receiver (bound through `angee.base.signals.connect_for_models`
  from `IntegrateConfig.ready`) now removes it in the delete's transaction, after
  the integration row, unless another integration still uses it. The refusal
  stays for a hand-made row or one left from before, and names the credential
  to remove or rename.

- `angee.workflows_integrate`: a sync step waits for a pending connection
  discovery instead of failing. The discovery refusal reached `bridge_io`'s
  catch-all as a retryable "Stream transport failed.", so a step was failed
  within seconds of a re-entered secret, with the wrong message, before
  discovery could finish; a single-sync bridge's attempts also held the lock
  discovery needs. `bridge_io` now asks the bridge before any IO or lock: a
  pending discovery parks the step in a time wait until discovery's next attempt
  is due, without spending an attempt or beginning an effect, and notes the
  discovery message; a failed discovery fails the step with that message. Known
  limit: a step already in its IO when discovery turns pending spends that one
  attempt before the next one waits.

- `angee.integrate`: a sync run already in flight sends and commits nothing once
  a secret is re-entered or a credential attached. Admission was fenced, but a
  run admitted before the change read the fresh credential and went on with the
  facts discovered from the old one. Every commit to a stream or its links passes
  `SyncStreamManager.lock_current` (a page, a push's reflection, a sweep, an
  absence, a retained failure, a conflict decision), which now asks the stream's
  integration `Integration.require_discovery_ready()`; the driver asks again on
  the stored row before each remote write (a two-way page's write-back, each push
  candidate, `RecordLink.resolve_conflict`) and each reset (`reset_stream`, which
  `begin_stream_cycle` now resets through). A pending discovery refuses with a
  transient `IntegrationError`; earlier pages and their cursor stay, and the next
  run waits for discovery. An operator's resolve or retry of a retained failure
  and a calendar publish wait for discovery too. Known limits: a multi-partition
  workflow step runs without the sync lock, so a discovery that succeeds between a
  page's extraction and its commit lets that page commit; an attach on a
  capability that requires no discovery does not stop a run.

- The UX guard accepts manifest `vocabulary` field tones by structure while rejecting local tone maps and switches.

- Integrate compares synchronized JSON as JSON values (`json_equal` in
  `angee.base.serialization`), never with Python's `==`. A move from `[False]`
  to `[0]` was classified unchanged, because `False == 0` in Python and
  `DeepDiff` matched array items by that equality, so the remote's change never
  applied; a bool and a number now always differ. A number is the value its
  spelling denotes: `1` and `1.0` are one number at any depth (`DeepDiff` called
  `{"a": 1}` to `{"a": 1.0}` a change but `[1]` to `[1.0]` none), and a base
  whose numbers PostgreSQL's `jsonb` respells (`1e+16` reads back as
  `10000000000000000`) still equals the projection that wrote it. The stream
  fence and the sweep's cursor-progress checks compare cursors the same way.
  `angee-integrate` no longer requires `deepdiff`.

- Authored row actions declare `toast.successTitle` and `toast.failureTitle`
  separately; `toast.description` remains the fallback failure reason. Callers
  migrate from the former shared `toast.title` so successful and refused verbs
  report the right outcome.
- Message delivery recovery controls consume `delivery_actions`, projected from
  the same retained-state admission check as Retry and Mark as sent. Task Wake
  joins `task_actions`. Project permissions expose `transfer`; files expose the
  sealed `inherit_visibility = drive->share` for the existing widening rule.
- Record verbs, Delete, Archive and Trash are supplied by the shared views
  instead of each page.
  - **Passwords and credentials.** Change password uses the login throttle and
    retains the requesting session. Administrators Set password through a
    revision-checked account verb sealed to platform-admin membership and both write gates:
    another person's protected account (including staff and superusers) is admitted;
    self and service accounts remain refused, as do protected targets of Issue
    password and Reset password. Non-user subjects are refused; successful sets log
    only the verb and actor/target public ids after commit. **Contract change:**
    raw `users` updates no longer accept `password`; use `set_user_password`.
    Creation keeps its password input. Typed creation, set and change share
    Django validation. Non-OAuth credentials expose name editing and an
    administrator-only Replace secret verb that requires nonempty material,
    removes stale keys and preserves attachments; expiry stays read-only.
    Shared forms preserve multiline keys, declare autocomplete and use transient
    mutation handling. The user menu preserves dialog lifetime and focus and
    hides Change password when the session has no usable password or is in view-as;
    preview identity reads return null for password usability.
  - **Toolbar.** Explicit placement wins; `primary` implies the toolbar. On a
    saved record, the form's own band then fills to two buttons with its visible,
    unplaced, non-danger verbs in declaration order, counting verbs already on
    that toolbar. Filled buttons stay secondary; the rest go to `⋮`, after the
    verb buttons. `RecordActionBar` replaces `menuPlacement` with
    `menuTrigger="icon" | "label"` (default `"label"`); both triggers follow the
    buttons. An overflow menu is the last control of its group and never sits
    between two buttons, in any toolbar: `ActionMenu` owns the rule, and a menu
    behind the `more-vertical` or `more-horizontal` glyph orders its own trigger
    after every sibling of its row, whatever contributed them; menus behind
    other glyphs are unaffected. Contributed band buttons also render before
    it (`RecordActionBar` `contributedVerbs`), and the message reader writes its
    record chrome before its menu.
    A verb contributed through `#sections` stays in the menu unless it declares
    a placement. Create forms show Save / Create without record verbs.
  - **Delete.** `hasura_model_resource(delete=True)` generates
    `<res>_delete(id, confirm): DeletePreview`, served by the write backend's
    `delete_preview`, which `delete` composes; a `delete=True` resource whose
    backend lacks it fails at composition. Delete is gated by the resource's
    delete-preview root, including preview-only resources, without requiring a
    projected row permission. **Upgrade:** authored previews are removed and
    their roots renamed (`delete_calendar` → `calendars_delete`,
    `delete_calendar_event` → `calendar_events_delete`, `delete_agent` →
    `agents_delete`, `delete_user` → `users_delete`, `delete_vault` →
    `vaults_delete`, `delete_page` → `pages_delete`, `delete_folder` →
    `folders_delete`, `delete_channel` → `channels_delete`, `delete_note` →
    `notes_delete`, `delete_external_account` → `external_accounts_delete`,
    `delete_credential` → `credentials_delete`); a consumer's authored preview on
    a `delete=True` resource collides with the generated one and is deleted; a
    custom delete moves into its write backend's `delete_preview`. Preview and
    confirmation report live record links holding the target or a cascaded row
    through the same edge-owned rule as deletion; confirmation deletes nothing
    while a blocking link remains. Hold checks batch cascaded rows per edge and
    target type; a deletion-time refusal with no retaining rows still reports a
    readable blocker after rollback.
  - **Not delete surfaces.** The `integrations` inventory and the storage
    `files` resource are `delete=False`: deleting a channel's inventory row
    skipped its purge, and a file's delete was already the move to trash.
    `delete_integrations_by_pk`, `delete_files_by_pk` and `delete_file` are gone;
    a file is removed through `trash_record`.
  - **Archive.** A resource whose update root accepts its `archivable` flag gets
    Archive / Unarchive on the record and the selection bar, and an Archived
    header chip. Archived rows leave default lists, dashboards and relation
    pickers unless a filter names the flag; every such list offers an
    "Archived" filter. Pages drop their `is_archived` checkbox, grouping and
    picker filter.
  - **Flags and Trash.** Every resource whose model composes `TrashMixin` or
    `ArchiveMixin` exposes its flag, including multi-table children. Trash verbs
    act on the model storing the flag. A trashable resource gets Move to trash / Restore,
    and its Delete is offered only for a row already in the trash.
    Record Trash / Restore retain `allowsRecordPermission` gating.
    `useTrashActions` is no longer exported: the form supplies it.
  - **Bulk.** A page's `bulkActions` are added to the generic actions and no
    longer replace Delete. Every bulk action is gated by the resource's roots
    and flag contract, without projected row permissions; the server authorizes
    each write. Bulk is a client fan-out over the single verb, bounded at 25 rows
    a click (`BULK_ACTION_FANOUT_LIMIT`, distinct from the server selection limit).
    Outside embedded presentation, selection defaults on only for lifecycle
    actions, page `bulkActions` or a grantable model. A `source` list counts only
    page `bulkActions`; explicit `selectable` wins.
  - **Shared owners and API changes.** Metadata exports `resourceLifecycle` and
    `canDeleteRecord` beside `archiveFlagField` and `unarchivedFilter` in
    `packages/metadata/src/fields.ts`. Archive scope and the Archived filter
    (stable id `archived`) share filterability independently of update support;
    collection reads use one internal `useArchiveScopeFilter` hook.
    `allowsRecordPermission(record, permission, metadata)` derives the permission
    contract from resource or model metadata. Authored form Delete actions keep
    their own admission while sharing the generic trash-state rule. `RemovedList` refuses its default Restore
    without a resource; a domain may supply `canRestore`.
    The relation picker option `catalogue` becomes `includeArchived`.
    `useBulkAction` and `BulkActionRunner` are internal, and the unused
    `useTrashRowActions` is removed. `RecordActionBar` adds `fillBand` and
    `genericActions`; `useBulkDelete` takes the shared runner and optional row
    snapshots, and `useTrashPrompt` accepts a count.
  - Deferred: permanent delete in `RemovedRecords`, a transactional bulk verb,
    `permissions` on master-data nodes, and a delete of their own for
    `parties.Directory`, `posts.Feed` and `calendar.CalendarSource`, which were
    deletable only through the inventory root.

- Addons require django-compose 0.1.0.dev13, whose snapshot digest covers each
  addon's resolved path. A host that changes its sync from `--no-editable` to
  editable, or moves a source checkout, now recomposes on `compose --if-stale`;
  before, the receipt stayed current while the web manifest's roots named the old
  location, and the frontend build failed on a missing addon entry.

- A Docker-mode framework stack serving production on `localhost` comes up: the
  Caddy `frontend` script no longer opens with a blank line, which the operator
  re-saved as an unparsable `|4-` block once it had cut the `src` workspace
  (`Stack prepare: yaml: … did not find expected '-' indicator`).

- The shared Celery worker runs a bounded prefork pool: `celery_concurrency`
  (default 2) in `stacks/dev`, `stacks/local` and `stacks/staging`. It ran
  Celery's default of one child per CPU, each loading the whole application,
  which held 10 GiB on a 32-core staging host. The queue worker keeps its own
  thread pool.

- A framework stack serving production (`stacks/dev` with `serve_mode:
  production`, `stacks/staging`) installs its slots editable, so
  `frontend-build` reads each fragment from its slot. A non-editable install
  copied the addons into site-packages, where the fragments' `tsconfig.json`
  chain (`../../tsconfig.base.json`) and their pnpm dependencies do not exist,
  and the build failed with `Tsconfig not found`. `stacks/local` still installs
  non-editable; its frontend builds from the baked web image. An existing stack
  drops `--no-editable` from its `py-sync` command and reruns the chain.

- A change to `ANGEE_UI` alone now recomposes. `angee.web` renders it into
  `runtime/web/manifest.json` but never declared it a compiler input, so
  `compose --if-stale`, the stack's compose job, found the receipt current and
  kept the old deployment layer while `compose --check` reported it stale. The
  web autoconfig appends `ANGEE_UI` to `COMPOSE_FINGERPRINT_SETTINGS`. Like
  every structural input, `ANGEE_UI` is authored YAML: a deployment that set it
  through `ANGEE_UI` or `YAMLCONF_ANGEE_UI` in the environment is refused and
  moves it to its `settings.yaml`. GraphQL had the same gap for the SDL: its
  autoconfig now appends `STRAWBERRY_DJANGO` and `ANGEE_GRAPHQL_RESOURCE_FILTERS`,
  so a host override of either alone recomposes, and neither comes from the
  environment.

- The sign-in card's "or use password" divider shows only beside a sign-in method
  that renders. A contributed method that renders nothing, such as the OIDC
  method with no configured connection, no longer leaves an orphan divider above
  the password form.

- The Django images run as the owner of the mounted project, so a Docker-mode
  stack works on a Linux host whose stack root does not belong to uid 1000. The
  entrypoint gives its `angee` user the project's uid and gid before dropping
  privileges, as the operator image already does; a root-owned project keeps the
  image's own user. Before, `py-sync` failed with `Permission denied` creating
  `caches/uv`, and runtime files were left owned by uid 1000.

- A Docker-mode framework stack (`stacks/dev` with `runtime_mode: docker`,
  `stacks/staging`) installs its JS dependencies with the framework's pnpm. The
  stack root's `package.json` now declares `packageManager: pnpm@11.1.3`, the
  framework's own. Without it Corepack in the `deps` container downloaded the
  latest pnpm, and pnpm 12 refused the framework's patched dependencies
  (`ERR_PNPM_INVALID_PATCH` on `nuqs-2.10.1.patch`). An existing stack adds the
  line to its root `package.json`, or re-renders with `stack update --template`.

- Permission statements are compiled for the stored grants their actor can hold
  (django-zed-rebac 0.35.2, actor grant profiles). Inside an evaluator scope one small
  statement reads which stored relations name the actor, directly, by wildcard or
  through stored subject sets, and arms the actor holds no row for are left out, in
  granting positions only. On PostgreSQL an "administrator holds this on every row" arm
  that is left out keeps `(SELECT FALSE)` in its place, so each id set is still planned
  at its table's size and broad reads keep their hash joins. On the composed framework
  host a member's selected-message read went from 1,618 KB of SQL and 1,217 MiB of
  planner memory to 523 KB and 694 MiB with the same rows. Hosts set nothing:
  `REBAC_ACTOR_PROFILES` is on by default, and `False` restores the earlier statements.
  What a host can observe:
  - Statement totals move inside a scope. A read whose actor holds a fixed role (an
    administrator) issues one more statement, the profile's; a read whose actor does not
    issues one fewer on the console documents, because the constant arms it cannot hold
    need no witness. A denied point check issues the profile's statement again before
    it answers.
  - After a grant is written, the next read in that scope reads the profile again.
    While a transaction holds uncommitted grant writes the profile is read at each
    compile until that transaction ends, and a queryset read compiles twice.
  - A grant of a kind the actor did not hold, written by another process, may be missing
    from reads until the scope ends or a check in it refreshes the profile. It is never
    the other way round: a revoked grant is evaluated live.
  - A workflow step body now reads inside one evaluator scope
    (`WorkflowRunner._run_body`), as a request and a GraphQL operation already do, so
    workflow steps get the same statements. Work that runs outside any scope (a
    management command, a task that opens none) is compiled as before.
  - Every changeset writes one stored grant naming its actor, so an active user holds
    one grant row per write boundary. 0.35.2 is the floor because its profile read does
    not grow with those rows: a member with 100,000 of them reads the projects list in
    79 ms where a member with none takes 71 ms, and 0.35.1 took 315 ms. Such a user's
    scope issues two profile statements instead of one, and a relation it holds is
    kept on every type that declares that relation name.

- A theme or branding fragment owns the sign-in presentation through
  `auth.login#hero`, a framework container with one child per host. Installing
  the fragment is enough: `LoginPage` renders the hero on `/login` and
  `/sign-in-link`, so a host keeps the template's `main.tsx` that mounts
  `IamLoginPage`, and a rendered host needs no re-render or new answer. The
  fragment declares:

  ```tsx
  containers: {
    "auth.login#hero": {
      "theme.acme.login-hero": {
        content: { render: AcmeLoginHero, presentation: "full-bleed", backgroundImageUrl: acmeBackdropUrl },
      },
    },
  },
  ```

  An explicit `hero` prop still wins. The hero renders at every width, stacked
  above the card on small screens; it picks its own responsive assets through CSS
  or media queries, with no viewport hint from the page. `presentation:
  "full-bleed"` (also a `LoginPage` prop) puts the backdrop and the floating card
  behind any hero, so a branded host reaches the layout that only the unbranded
  framework hero had. A host's hero is no longer hidden below `lg`. A contributed
  hero brings its own `backgroundImageUrl`; the page's prop serves only the
  page's own hero, so IAM's rotating backdrops stay with the framework hero. Two
  installed contributors fail at boot; keep one by `remove: true` on the other
  from the deployment's `ANGEE_UI.containers`.

  **Host upgrade:** a host that hand-edited `main.tsx` to mount its own branded
  page restores the template's `host-auth` route on `IamLoginPage` (revert the
  edit, or `stack update --template`), drops the fragment's package from its own
  `package.json` and relocks at the stack root; the fragment declares the hero
  as above. A kept hand edit still works, since its explicit `hero` wins.

- The `auth.login` route's declaration is the one spelling of the sign-in URL.
  `createApp` reads its path for the auth gates, the auth provider and
  `useLoginPath`, and its `loginPath` input is removed: a host that passed it
  drops it and declares `auth.login` at that path. `DEFAULT_LOGIN_PATH` remains
  only for a runtime that composes no `auth.login` route.

- `@angee/ui`: `CommandBand.editable` keeps an editable record's command band
  row in the layout while nothing in it renders, blank and hidden from assistive
  technology, so the Save and Discard its first edit brings shift nothing.
  `FormView` sets it from the save surface's `formTakesEdits` (`formReadOnly`
  without the wait for the record), so the row holds from load on. The layout
  band marks the band holding its row `data-layout-band`; an inline band (the file
  details card, a relation record dialog) collapses as before, as does a record
  that takes no edits and has no verbs.
- `@angee/ui`: every call `MutationDialog` makes for its caller (`validate`,
  `onSubmit`, `mutation`) gets the `AuthoredMutateOptions` that turn refine's
  generic error notification off, so a failure is reported once, in the dialog.
  `@angee/refine`'s `ActionMutate` takes them as a third argument; the dashboard
  store's `save` and `createPersonal`, the operator's `OperatorActionHook.run` and
  `useDaemonMutationRun` take them per call. The dashboard, portfolio-update and
  add-source dialogs run their owner's call as `mutation` (deleting their
  `onSubmit` result wrappers); the operator's workspace-create and secret dialogs
  pass the options on from `validate` and `onSubmit`.
- `@angee/ui`: an action's `submit(values, context, options)` gets the same
  `AuthoredMutateOptions` from the surface running it: `useActionForm` (so
  `ActionFormDialog` and the stream composers) renders a failure in its form, and
  a row's direct submit settles it in one toast. The framework's action submits
  pass them on to their authored call, and `useRecordChromeActionOutcome`'s
  authored transport forwards them, so a transport failure is reported once.
- `angee.integrate`: `Integration.credential_blocker(credential)` is a
  capability's one admission rule, a public-safe refusal or `None`;
  `admit_credential` raises it on every attachment and the connect picker shows
  it. `ConnectWithAccount.accounts` lists `ConnectWithAccountChoice` entries (`id`,
  `display_name`, `blocked_reason`), so the connect-with-account field lists an
  account the capability refuses with its reason ("Already connected" for a Google
  account another calendar source syncs) and never offers it, instead of refusing
  it once picked. `Mount`, `CalendarSource` and the calendar backends move their
  rules onto `credential_blocker`; `GoogleCalendarBackend.admit_credential` only
  holds the credential's row lock around it.
- `@angee/ui`: `PaneRow` takes `disabled` and `disabledReason`. An unavailable row
  stays listed, muted and without a hover fill; it is a focusable button with
  `aria-disabled`, so keyboard users reach it, and its reason, shown in full under
  the title, is its `aria-describedby` description. The connect-with-account
  field lists a refused account through it.
- Calendar time zones follow Google Calendar's model. An all-day event is dates
  in its effective zone, `CalendarEvent.effective_timezone` (its own, else its
  calendar's `Calendar.effective_timezone`, else the project `TIME_ZONE`; it
  replaces `expansion_zone`, which left the project zone blank; the
  `effective_timezone_expression()` of `CalendarEventQuerySet` and
  `CalendarQuerySet` reads it as a query), read as `effective_timezone` on an
  event and on each `event_occurrences` item: the calendar grid, the events list
  and the event form show and edit those days in every browser zone, and
  changing an all-day event's own zone keeps its days. The events list shows a
  timed event's bounds as their date and clock time in the viewer's zone.
  `@angee/ui`'s `AbsoluteTime` reads a bare `yyyy-MM-dd` value as that date,
  with no time and no zone, and list date cells compose it. Dragging an all-day
  event sends the days it lands on, which the event places at midnight in its
  zone; the nearest-midnight snap is gone, and an instant off that midnight is
  refused. A dragged timed event refuses a time without an offset. A
  timed event is an instant edited on the viewer's clock: `@angee/ui`'s
  `formatDateTimeStorage` (`DATETIME_STORAGE_FORMAT`) writes the local wall time
  with its UTC offset (`yyyy-MM-dd'T'HH:mm:ssxxx`), so every `datetime` widget
  (record forms, filters, structured form specs, action dialogs) sends the
  instant meant, never a naive time the server reads in its own zone, and
  `mutationDialogValueCodecs.datetime` composes it. `calendarDay(date,
  timeZone)` reads the day an instant falls on in a zone. A backend asks a parsed
  event's zone of the same chain (`angee.calendar.backends.effective_timezone`):
  Google Calendar reads and publishes every zone through it and the two
  properties, and a published event's version names the zone its projection
  reads.
- A calendar source can publish local calendars out. `CalendarBackend.direction`
  (`PULL` by default) declares which way a source's streams sync; a `PUSH`
  backend's calendars and events streams are push streams, never swept.
  `CalendarSource.publish(calendar, remote_id)` and the `publish_calendar`
  mutation (`write` on the source, `delete` on the calendar) bind an existing
  local calendar to a remote one through the source's `calendars` link, refusing
  a calendar another source mirrors or publishes; `ANGEE_CALENDAR_PUBLISH_TARGETS`
  (`None`: any) bounds the remote calendars a deployment publishes to, checked
  again before every remote call. A publishing source's purge unbinds its
  calendars and keeps their events and its key. `angee.calendar_integrate_google`
  adds the `google_publishing` backend, which publishes to any Google calendar
  shared with its key: a `jwt_bearer` key minted for `calendar.events` (no
  delegation) and `connect_google_calendar_publishing(credential_id)`.
  It creates each master or single event once under an id derived from its
  public id, stamped `extendedProperties.private.angee_event` and looked up by
  that stamp before any insert (a `409` adopts the event when the stamp and the
  sent fields match), maps a series to its `RRULE` and each override to its
  instance (a cancelled override cancels it), and writes every later change under
  `If-Match`: Google's `412` is a held conflict, never an overwrite.
  `GoogleCalendarClient` gains `stamped`, `insert`, `patch` and `delete`.
- Push streams propagate deletes and accept a kept remote. A push link holds
  nothing (`RecordLink.live_reference_filter`): a row only push links name is
  deletable, its deletion releases them (`RecordLink.teardown_for_target`,
  `RecordLinkManager.release_pushes`), and `push_stream` writes the removal of
  each released, written link as `write_back(link, None)` before tombstoning it;
  a link still naming a row a delete that locked nothing removed counts as
  released (`RecordLinkQuerySet.released`, one anti-join per target type).
  A row a pull or two-way link names stays protected, and a published calendar
  is refused deletion until it is unpublished. Keeping the remote of a push
  stream's conflict (`RecordLink.resolve_conflict`) records the remote's current
  version as the link's base over the local projection, copies nothing, and
  pushes again only after the next local change. `push_stream` reads the cycle's
  deadline (`sync_deadline()`) between candidates. `push_candidates` is public.
- Base's target-delete receiver filters, then tears down: an edge that
  `blocks_target_delete` has the rows naming the target read once, those its
  `live_reference_filter` selects refuse with `ProtectedError` (the rule creation
  undo applies), and its teardown or policy runs only while a row names the
  target; a teardown never blocks. Its read of an edge's rows loads only their
  keys. `RecordLink`'s teardown only releases push links
  (`RecordLinkManager.release_pushes` no longer refuses; its caller holds the
  row's lock inside the deleting or moving transaction, and it locks the row
  again before its links). `RecordLinkManager.lock_target` locks a linked row in
  its model's delete order (`AngeeModel.lock_for_delete`), read through its base
  manager. `push_stream` skips a link released since its batch read it, and binds
  a written candidate's row only when, under the row's lock, the adapter's keyed
  `local_changes` still yields it under that key on a push stream (a push
  adapter's keyed read yields each selected row, changed or not:
  `BridgeImpl.local_changes`); a row deleted or moved off its key
  meanwhile (a moved override, new or written before) binds nothing, so the next
  push writes the removal. `CalendarEvent.rebase_overrides` locks the overrides
  before moving or deleting any. `SyncStreamQuerySet.in_lock_order` is
  integrate's stream lock order (roots before contained streams), composed by
  `retire_children` and the calendar purge; a contained stream cannot hold
  containers (`SyncStreamManager.current`). A missing seeded row an
  implementation default names raises `ImproperlyConfigured` with the
  `manage.py resources load` guidance (was `ValueError`).
  `angee.base.querysets.row_lock_queryset(model, *, no_key=False)` is the one
  base-manager row lock (each row it reads and its MTI tables): `lock_subject`,
  `lock_target`, storage's and knowledge's target locks and messaging's thread
  teardown compose it.
- A published calendar's poll projects only the events changed since their push.
  - **Provenance:** `ModelHistory.current_version(model)` is the outer row's latest
    history version id, joined with the latest id of each tracked MTI descendant's
    table that carries its columns; it is opaque, compared only for equality. It is
    exact and committed with the write, and `NULL` before the row's first version or
    while capture is off.
  - **Local versions:** `LocalChange.local_version` (and `RecordChange`'s) carries the
    version a push adapter read with its projection. The push records it beside the
    base it writes: `RecordLink.local_version`, a new column the link's history
    excludes, framed by the mapping version. Every other promotion clears it.
  - **Narrowing:** `RecordLinkManager.with_local_versions(rows, context=…)` annotates a
    row's history version under a container setting, folded into a digest; a version
    is at most `LOCAL_VERSION_LENGTH`, and the push refuses a longer one before it
    writes. `RecordLinkManager.changed_since_base(stream, rows)` leaves out each row
    a link holds at that version.
  - **Sweep:** while `SyncStream.sweep_due` (once per `reconcile_interval`) the read
    narrows nothing, so a projection change without a mapping version bump, or a
    write that skipped history capture, still converges. A push stream's push
    completes its sweep (`last_reconciled_at`). A publishing calendar backend
    declares an hourly one (`CalendarBackend.reconcile_interval`), so the polls
    between stay narrowed. A stream keeps the interval it was first opened with
    (`SyncStreamManager.current` seeds policy once), so streams opened before keep
    the poll interval.
  - **Settling:** `push_candidates(settle=True)` (the push) records the newer versions
    of rows whose projection still equals their base in one statement, conditionally
    on each base, and baselines a row read without a version
    (`RecordLinkManager.settle`, `ModelHistory.record_missing_baselines`).
  - **Google:** `local_changes` versions each event under the calendar's zone, so a
    zone change re-reads every event without touching one. An edit committing
    after the push read its row is the next push's. The publishing backend declares
    its events stream's mapping version (`CalendarBackend.events_mapping_version`),
    and a test pins what a push writes to it.
  - Hosts add the `RecordLink.local_version` column (`makemigrations`). Existing
    links start unknown, so the first poll reads every published event once. Its
    database default is that unknown version (`CharField(blank=True,
    db_default="", default="", max_length=255)`), so a release before the column,
    rolled back onto the migrated database, still creates links. A host that
    already added the column gets one `AlterField` for the default.
- **Breaking (`delete_blocker` overrides):** `AngeeModel.delete_blocker(*,
  cascaded=False)` says where the row sits in the delete: `DeletePreview` judges
  its target as the start and every collected row as cascaded, and a model's
  `pre_delete` receiver enforces the hook's rule for where each row sits,
  passing `cascaded=not starts_delete(instance, origin)`
  (`angee.base.signals.starts_delete`, which the preview composes too). Every
  override accepts `cascaded` (pass it to `super()`). A mirrored calendar
  refuses only a delete started at it, so its source's delete preview no longer
  shows that refusal; a published calendar refuses wherever it sits; an event or
  attendee a delete only cascades to goes with the row it started from. Judging a
  calendar reads only its source's backend key (`Calendar.source_backend_key`,
  `CalendarSource.backend_class_for`). `publish` takes a no-key lock on the
  vendor. Google's `require_calendar` probes with `events.list` (one event, the
  `kind` field), which the publishing key's `calendar.events` scope allows. A
  removal whose `412` finds a master or single event cancelled or gone, or an
  override's instance gone or holding exactly the restore, is done; an instance
  Google cancelled meanwhile is a held conflict. Every mapping error of one
  synced event, its `observe` included, is that event's quarantine, and a
  master Angee cannot map keeps its linked instances listed under its refusal
  (`CalendarBackend.quarantine_series_instances`, one read of the stream's
  instance keys), so no absence sweep or identity read withdraws its cancelled
  instances; an instance Google serves on its own keeps its own payload in both.
- A publishing calendar backend implements `write_event` and `read_written`;
  `PublishingCalendarBackend.write_back` and `read_keys` run them after `admit_push`, which
  refuses an unsubscribed source and a remote calendar
  `ANGEE_CALENDAR_PUBLISH_TARGETS` does not list, once per push as the stream's
  failure. The setting is matched whole and checked at startup (`calendar.E001`).
  A publishing purge moves the source's streams to a new generation before
  unbinding, so a push already writing binds nothing. `publish` reads the
  lifecycle on the locked source, locks the vendor, the stream, then the
  calendar, and refuses a remote calendar another source publishes to. An
  override only pushed is rebased with its series, and its push restores the old
  instance. `Credential.delegated` names a `jwt_bearer` key with a `subject`;
  the Google publishing backend refuses one. Google's refusal of one event
  (`400`, or a `403` naming the event) is `EventRefused`, that event's own
  `RemoteRejected("event_refused")`; a `404` reads as a gone event only once the
  calendar is known to be served, else it is the calendar's failure.
- Calendar sources dispatch on their backend. `CalendarBackend.direction` is the
  one fact of whether a source's calendars take local edits (`writable` is
  deleted; `CalendarSource.is_backend_writable` reads `direction != PULL`); a
  publishing backend extends `PublishingCalendarBackend`, which owns
  `admit_push`, `write_back`, `read_keys` and its purge (`release`: unbind),
  while `CalendarBackend.release` deletes a mirror's events and archives its
  calendars. `CalendarSource.unsubscribe` returns the backend's `unsubscribed`
  message, and `Calendar.delete_blocker` its `calendar_delete_refusal` (the
  `SOURCE_CALENDAR_DELETE` and `PUBLISHED_CALENDAR_DELETE` constants are
  deleted). A purge locks every stream of the source. A publishing backend's
  streams sweep hourly (`CalendarBackend.reconcile_interval`; a pulled one's,
  once per poll interval), and integrate's absence pass never sweeps them. The Google
  publishing backend is `google_publishing` (`GooglePublishingCalendarBackend`,
  `connect_google_calendar_publishing(credential_id)`; formerly
  `google_resource`). A publishing source holds no `statement_source` on the
  calendars it publishes (calendar REBAC revision 5). `event_columns(event,
  fields)` is calendar's public column projection, which Google's push
  projection composes with `canonical_rule`; `CalendarEvent.span_end` gives an
  occurrence's end without a row; `GoogleCalendarClient.instance` takes the
  original start as a moment and owns its wire form. Given keys, Google's
  `local_changes` reads only the events they name, and no projection reads
  attendees.
- `angee.integrate`: `IntegrationManager.build(**fields)` returns the unsaved
  capability row `create_capability` saves; `Credential.grants(scopes)`,
  `CredentialQuerySet.owned_by(user)` and `Integration.ready_oauth_client()` are
  the one rule each (`ConnectWithAccount.of` is a pure projection). A Mount's
  vendor is its backend's `defaults` (`MountBackend.vendor_slug` is deleted).
  `@angee/integrate` adds `useConnectWithAccountQuery`, which Mount's and
  Google Calendar's connect actions compose.
- One connect-with-account surface in `angee.integrate`: `Integration.reads_with`
  (an OAuth grant of the capability's client covering its `oauth_scopes`) and
  `Integration.connectable_credentials(user)` replace `Mount.reads_with`'s rule,
  `MountManager.connectable_credentials` and `MountManager.connect_oauth_client`;
  a capability offers accounts before it exists from an unsaved row
  (`IntegrationManager.build`, which `create_capability`, `CalendarSourceManager.subscribe`
  and `MountManager.build` compose). The `ConnectWithAccount` GraphQL interface
  (`oauth_client`, `oauth_scopes`, `accounts`) is implemented by `MountBackendType`
  and the new `calendar_source_backend(backend_class)` query's type; integrate's
  console `types` bucket registers it, so a host composing neither still has it.
  `@angee/integrate` exports `ConnectWithAccountAction` and
  `useConnectWithAccountField` and owns the `ConnectWithAccountFields` fragment
  their consumers spread. The action takes the consumer's authored connect
  mutation (`connect`, over `{ credentialId }`) and its dialog runs it as
  `MutationDialog`'s `mutation`, so a refusal is reported once. While the
  capability has no ready OAuth client and the user no account it reads with, the
  account field says the connection is not configured and links an administrator
  to the OAuth providers page, instead of an empty list and a disabled Connect. `ConnectMountAction` composes the field
  (`MountAccountPicker` is deleted; its `mount.account.*` copy moves to the
  `integrate` namespace), and `@angee/calendar-integrate-google` adds "Connect
  Google Calendar" to the sources toolbar over `connect_google_calendar(credential_id)`.
  `GoogleCalendarBackend.admit_credential` composes `reads_with` and keeps only
  one source per account.
- `angee.calendar_integrate_google` syncs a connected Google account's calendars
  (the `google` client, `calendar.readonly`) with sync tokens;
  `connect_google_calendar(credential_id)` connects one of the user's accounts as
  one source, and `GoogleCalendarBackend.admit_credential` refuses an account
  another source already syncs, on every attachment. Every calendar connect verb
  runs `CalendarSourceManager.subscribe` (quota and rate under the owner's row
  lock, integrate's attachment under the credential's). A source's events stream
  is held by its calendar's link (`SyncStream.container`);
  `CalendarSource.calendar_for_partition` is removed and `events_stream` takes the
  calendar's link. A calendar the source stops listing retires its events stream
  and withdraws its events; when it is listed again they re-apply. Each sweep
  lists a calendar once, in pages of 250, and an empty calendar list confirms no
  absence. `CalendarSource.admit_credential` delegates to
  `CalendarBackend.admit_credential`.
- `angee.integrate`: `BridgeImpl.on_absent` may return each withdrawal's
  `ApplyResult` by link; the driver records it as the link's applied base, as a
  page tombstone, so a record that returns applies. A CardDAV address book that
  returns restates its folder's name.
- `angee.calendar.backends` owns the source-neutral readers both calendar
  backends compose: `series_rule` (a VEVENT's first `RRULE`) and `excluded_dates`
  (through icalendar, now an `angee-calendar` dependency), `cancelled_instances`
  (each `EXDATE` judged by `CalendarEvent.is_instance`), `organizer_first` and
  `parse_key`.
- A fresh installation no longer offers "Continue with Google Gemini" on the
  sign-in page. `iam_integrate_oidc`'s install seed gave Google's public Gemini
  CLI client `login_enabled: true`, and that client ships with a published client
  id, so every new database showed it. The seed now contributes the client's OIDC
  metadata only; signing in through it is an operator's switch on the OAuth
  client. An installation that already loaded the row keeps its current value:
  turn it off on the client if it was never chosen.

- A host whose name opens one app still reaches the full console. An
  `ANGEE_UI.shell.apps` entry without a `rail` shows every root, with its own
  brand and theme else the shell's, so `apps: {console: {}}` makes
  `?app=console` the full menu on any host. `ANGEE_UI.shell.app` names the app
  a page opens when neither `?app=` nor its `hosts` entry selects one, so a
  product's settings can open its app without knowing the deployment's host
  names. Both are checked at boot like `hosts`.

- `stacks/staging` renders a remote, public, container host in one command from
  repositories, with no project repository carried to the machine:
  `angee init <dir> -t staging --repository <repo> --extra-source <repo>`. It is
  `stacks/dev`'s Docker mode with production serving fixed, no Storybook or
  Playwright, a first administrator and a `makemigrations` job that authors the
  host's own migration history, so its data is disposable. A repository given by
  SSH URL is fetched with its own deploy key, the required secret
  `deploy-key-<name>`; `settings_file` names a repository's settings file, loaded
  as the final `YAMLCONF_CONFFILE` layer. It needs angee 0.28.0 or later.
  [Templates](templates/README.md#deploy-a-staging-host-in-one-command).
- Stack templates read three wrapper-set flags instead of the flavor:
  `bootstrap_admin`, `dev_tools` and `author_history`; `template.active` comes
  from the wrapper's `stack_template`. `stacks/dev` and `stacks/local` render the
  same manifests as before, with two exceptions that apply to both. `py-sync`
  authors a missing `uv.lock` before its locked sync, so a freshly rendered host
  no longer stops there. A production render behind a public `ingress_domain`
  sets `YAMLCONF_DEBUG` to false and `YAMLCONF_ALLOWED_HOSTS` to the domain, its
  aliases and the compose-internal names; it served the project's `DEBUG: true`
  and wildcard hosts before.
- `projects/web` takes `repositories` (a requirement and an editable source per
  repository slot, in a framework workspace only) and `roots` (root apps appended
  to `INSTALLED_APPS`). The `src` workspace template declares
  `_angee.source_slot`, so the operator cuts one slot per stack source marked
  `slot: true`.

- `storage/file#write_granted` holds only the fragments' record arms; `write`
  derives the drive, folder, inherited-owner, draft-owner and admin arms itself,
  and `owner_writer` is `inherited_owner + draft_owner + (owner & write_granted)`.
  Every `read`, `write`, `share`, `delete` and `transfer` decision is unchanged;
  a file's read statement no longer compiles its folder's write, which `delete`
  reached through `owner_writer`. Fragments contribute `write_granted` arms as
  before. `write_granted` and `owner_writer` are composition terms: a caller that
  checked either directly checks `write`, `delete` or `transfer`. Operators re-sync
  the permission schema: storage revision 14.

- An `angee.integrate` stream names its container: `StreamDefinition.container`,
  persisted as `SyncStream.container` (a `PROTECT` key to `integrate.RecordLink`,
  `related_name="child_streams"`), is the parent stream's link whose record
  holds the partition; the partition is its external key. The container is
  immutable on the model; a stream declared before containers existed adopts it
  once. The parent declares `holds_containers` (`SyncStream.holds_containers`).
  `SyncStream.partition` widens to 512 characters: a child's partition is its
  container's external key, so both take `integrate.states.EXTERNAL_KEY_LENGTH`;
  the driver refuses a longer replica identity once, as a coalesced stream
  failure, and the page goes on.
  `RecordLinkQuerySet.observing_rule()` and `live_container_rule()` (observing,
  bound to a target, no absence counted) are the one rule for joined reads,
  `observing()`, `live_containers()` and `containers_of(bridge, key)` apply it.
  A container missing from a complete listing (`StreamPage.absent`) counts
  against the parent's absence threshold: an unavailable container pauses its
  child, which is neither declared nor retired; a container that stops observing
  (tombstoned or withdrawn) retires it. Retirement flips the child to
  `StreamState.RETIRED` inside the parent's page
  (`SyncStreamManager.retire_children`); a bounded, resumable pass over
  `reconcile_state` then tombstones the child's links and closes their open
  failures (`RecordLinkManager.mark_absent(..., confirmed=True)`) with
  `on_absent`, nothing is deleted, and the pass pauses while the container
  observes again (reopening drops it). `mark_absent` now returns the links whose
  status changed.
  `bump_generation` reopens a retired generation only while its container is
  live, and `reset_stream` reports a retired one exhausted. `sync_bridge` drains
  every declared partition in its first wave, a container-held partition only
  after the stream holding its container applied its pages and sweep (in holder
  depth order, or concurrently once that worker finished), runs the holders'
  retirement passes last, declares again only after a container-holding stream
  gained a live container, and opens no partition and starts no wave after its
  deadline. A cyclic or self-held container declaration fails fast. New
  `RecordLinkQuerySet.observing()` and `SyncStreamQuerySet.latest_generations()`.
  A page of a superseded generation is refused as a "superseded stream generation".
  `ImmutableFieldsMixin` checks only the immutable fields a partial save's
  `update_fields` writes.
- `angee.parties` address books are records of the directory's `addressbooks`
  stream: each book's link targets its `Folder` (`FolderManager.ingest_addressbook`,
  which truncates an over-long name) and holds its contacts stream; both
  declarations live on `DirectoryBackend` (`addressbooks_stream`,
  `contacts_stream`). The folder's name is an `identity` statement, so a person's
  rename outranks a remote one; `Folder` composes statements and history, and
  `parties/folder#write_statements` admits the directory (parties revision 20).
  A book missing from one listing pauses its contacts; once its absence is
  confirmed it is tombstoned, its statements are withdrawn (as a read tombstone
  withdraws them) and its contacts stream retires. An empty listing confirms
  nothing. CardDAV discovery raises when the server refuses the principal or
  home-set request instead of falling back to the server URL.
  Removed: `Folder.source_href` and `uq_folder_directory_source`,
  `FolderManager.sync_addressbook`, `Directory.addressbook_stream`, GraphQL
  `ContactFolderType.source_href`, and the `folder` argument of
  `PartyManager.ingest_contact`, which now takes the page's `stream` and finds
  its folder through that stream's container. `StatedRecordMixin` moves from
  `angee.projects.models` (which still imports it) to `angee.integrate.mixins`,
  beside `LinkedRecordMixin`, the `record_links` relation `Party` composes;
  `Folder` composes `StatedRecordMixin`. A source backend implements `discover`,
  `extract_contacts` and `read_contacts`.
  Upgrade: a host runs `makemigrations integrate` for the `container` and
  `holds_containers` columns and the widened `partition`, copies the migration template
  `src/angee/parties/compose_migrations/parties/addressbook_links.py` into
  `runtime/parties/migrations/` and pins its placeholder dependencies to its own
  leaves, then runs `makemigrations` for the folder's history and statement
  tables, `migrate` and `rebac sync`. Every folder, contact and link is kept and
  nothing is downloaded again. A folder whose href is longer than a link's
  external key never synced; the template skips it and logs a warning. The first
  sync states each listed book's name on its folder, so a folder renamed after
  the last sync before the upgrade takes the directory's name. A book removed
  before the upgrade misses its first listing then: its contacts pause in that
  sync, unopened, and retire on the sync that confirms its absence (the second,
  at the default threshold of two). The template reverses by restoring each
  folder's `source_href`. Upgrade cutoff: the template ships through the 3.x
  releases and is removed in 4.0; a host upgrading from an earlier release
  applies it through a 3.x release first.
  The parties web fragment lists the folders on a read-only Folders page
  (`parties.folders`, `/parties/directories/folders`). Its record shows the name
  and directory; field provenance, the Links tab's Sources and History compose
  onto it from their owners. The `parties.directories` menu node becomes a
  route-less Settings category holding `parties.directories.list` (the
  directories) and `parties.folders`.

- A resource row naming a `to_field` foreign key by xref stores the named row's
  target column, not its primary key: `AngeeResource.get_fk_widget` binds the xref
  widget's native `field` to the relation's `target_field`, so a seed can set
  `projects.Task.activity_type` (keyed by `ActivityType.key`), which previously
  failed validation, and export renders the key back. An adoption condition
  compares a related row by the same column.

- Time-of-day fields can be exposed as resources. Resource metadata accepts the
  GraphQL `Time` scalar, which it previously refused at schema build, and a Django
  `TimeField` defaults to the new `time` widget. It filters with Date's operators
  (`exact`, `ne`, `gt`, `gte`, `lt`, `lte`, `inList`, `notInList`, `isNull`), sorts,
  and groups by value without calendar extractions. On the web, `Time` is a
  generated `string` (`HH:MM[:SS]`, no zone); `@angee/ui` registers the `time`
  widget, which edits through the native time control and reads and lists through
  `formatTime`. `formatTime` and `formatTimeInput` accept a `Time` value and read
  it as written, an empty time drafts as `null`, the filter editor offers a `time`
  field type, and the client row model compares clocks as SQL does (`09:30` equals
  `09:30:00`).

- Storage mounts read Google Drive: `angee.storage_integrate_google_drive` mounts
  My Drive, a folder or a shared drive, in place (read-only) or copied into a chosen
  writable backend, reading with one of the connecting user's Google accounts that
  granted `drive.readonly`; Google-native documents and shortcuts are skipped and
  counted. One `connect_mount(backend_class, name, source_root, mode, credential_id,
  copy_backend_id)` mutation replaces `connect_local_folder` and the per-backend
  connect mutations, and `mount_backend(backend_class)` tells the dialog what a
  backend asks for. A mount's root is its backend's source token
  (`MountBackend.source_root`), `MountEntry.storage_key` keeps a file's row across
  renames and moves, `Backend.writable` and `ExternalStorageBackend` own read-only
  serving, and a refused download answers 404, 403 or 502 instead of 500.
- Integration follow-ups across the OAuth, credential and mount owners:
  - every token request (the authorization-code and refresh grants, the JSON shim and
    the JWT bearer assertion grant, now `angee.integrate.oauth.client.jwt_bearer_grant`)
    maps its failures once and keeps the response's real HTTP status, so a JSON 429 on
    an OAuth refresh is transient instead of failing the credential; a token endpoint
    the address policy refuses is the permanent `endpoint_not_allowed` refusal;
  - `CredentialKindHandler.carry_forward` decides what a new grant keeps of a
    credential's stored material (the OAuth kind keeps its refresh token);
  - a code exchange whose response omits `scope` granted the requested scopes
    (RFC 6749 §5.1), so the credential records them;
  - `connect_account_start(scopes:)` requests a consumer's scopes, `@angee/integrate`
    exports `ConnectAccountButton` and `useConnectAccountStart`, and the Drive account
    picker connects another account with `drive.readonly`;
  - `Integration.admit_credential` is asked on every attachment; a Mount admits only
    an account its backend reads with (`Mount.reads_with`);
  - `angee.integrate.http.retry_after` is the one `Retry-After` parser (delay-seconds
    or a future HTTP-date, at most a day); posts, Notion and Google Drive compose it,
    and posts keeps its one-minute fallback;
  - the Anthropic, work, uom and WhatsApp migration templates carry named placeholder
    dependencies and no `applies()`; the Anthropic rehome gains its reverse, `restore`.
- `angee.calendar` is the framework calendar, moved from arpee's `arp.calendar`
  and reshaped: a `Calendar` belongs to a `parties.Party` and is the access root
  of its events, an exception to a recurring event is an override row (`series`,
  `original_start`), attendees are `parties.Handle` rows with the organizer as a
  role, calendars share as reader, editor or free/busy, and a `refuse` calendar
  rejects overlapping busy time. The event form offers the calendars the viewer
  writes, defaults to the only one, and offers a user with none their own personal
  calendar (`Calendar.objects.ensure_personal`), never creating one unasked. The
  [calendar README](src/angee/calendar/README.md) lists what it expresses.
  `angee.projects_calendar` overlays the viewer's due tasks on the calendar page;
  projects no longer depends on a calendar.
  `Recurrence.get_last_occurrence` returns where a series ends, `None` when any
  rule it holds is open-ended. Recurrence is bounded for every consumer: a `COUNT`
  over `MAX_OCCURRENCES` (10,000) is invalid and an expansion past it
  raises `ValidationError` instead of running on (`series_too_long`): a read is
  re-anchored at its window, like libical's, and a save counts a series from its
  start to a horizon; a rule is one bare `RRULE`, and one with no
  occurrence within about 30 years of its start is refused (`never_occurs`);
  `RecurrenceField(finest_frequency=…)` refuses finer rules (a calendar event
  repeats at most daily). A calendar read skips a row it cannot expand.
  A `refuse` calendar judges an event's overlap only from now, over two years
  and no further than the event ends, a series and a single event alike: an event
  wholly before now is never judged, and nothing is judged against its past. The
  check fails closed: a save beside another busy event it cannot expand is
  refused (`unexpandable`, naming that event) where a read skips it; a free one,
  or the saved event's own series, is skipped. `angee.integrate.sync` gains the
  sync's deadline seam, `sync_deadline()` and `sync_deadline_context(deadline)`:
  the bridge sync sets it once per cycle and every stream driver given a
  `deadline=` enters it, so an adapter's nested parse or identity read stops by
  it.
  **Host upgrade:** the `calendar` app label carries the deleted `arp.calendar`'s
  migration history and no data moves (clean slate). Each host writes a `calendar`
  migration (`0003`) that purges the old event, attendee and history rows and the
  `arp.calendar` resource-ledger rows, then applies the generated schema
  operations; then run `rebac --skip-checks sync --prune-stale --yes` (calendar
  revision 3, arp revision 7) and `resources load`. Add `angee.calendar` (and
  `angee.projects_calendar` where projects is composed) to `INSTALLED_APPS` in
  place of `arp.calendar`.
- `angee.calendar` mirrors connected calendars. A `CalendarSource` (an
  `integrate.Integration` child and a `Bridge`, its protocol selected by
  `backend_class` from `ANGEE_CALENDAR_SOURCE_BACKEND_CLASSES`) mirrors each remote
  calendar it serves through its `calendars` stream as a `Calendar` on its owner's
  person, whose `source` names it and whose name, colour and zone the source states
  (a person's own edit outranks it); each calendar's events sync through an
  `events` stream partitioned by its key. A backend declares `writable`: a
  read-only source's calendar refuses local edits on every save path
  (`Calendar.is_writable`), and `CalendarQuerySet.local_edits_rule()`
  (`taking_local_edits()`) is the same decision as a query, so the event form's
  `writable` calendars and `Calendar.objects.ensure_personal` take only calendars
  that accept local events. Its owner syncs it (`sync_calendar_source`) and
  unsubscribes it (`unsubscribe_calendar_source`): the source disconnects at once
  and the `calendar.purge_source` job deletes its events, archives its calendar and
  retires its credential. How many sources a user keeps, and how fast they add them,
  are bounded (`ANGEE_CALENDAR_SOURCES_PER_OWNER`, `ANGEE_CALENDAR_SUBSCRIBE_RATE`).
  The new `angee.calendar_integrate_ics` addon is the read-only `ics` backend: any
  signed-in user subscribes to a feed (`webcal://` reads as `https://`), whose
  address is the source credential's material; it is polled with a conditional GET
  through integrate's bounded download and parsed by python-icalendar (`VEVENT`,
  `VTIMEZONE`, `RRULE`, `EXDATE`, `RECURRENCE-ID`). It seeds the `ics` vendor in the
  master tier.
  **Host upgrade:** add `angee.calendar_integrate_ics` to `INSTALLED_APPS` beside
  `angee.calendar` and install its distribution (it requires `icalendar`); write the
  `calendar` migration with `makemigrations calendar` (`CalendarSource`, a calendar's
  `source` and `is_archived`, calendar statements and their history, and the event
  recurrence's daily floor; the ICS addon has no tables); then `migrate`,
  `rebac --skip-checks sync --prune-stale --yes` (calendar revision 4) and
  `resources load` (the `ics` vendor).
- One Google OAuth client per deployment serves every Google feature. The new
  `angee.integrate_google` addon owns the `google` provider preset and seeds the
  deployment's blank `google` client and Google's public `gemini` client
  ([Register the deployment's Google client](docs/howto/google-oauth-client.md)).
  `iam_integrate_oidc` depends on it and no longer ships `GoogleType` or the demo
  `google` row; it turns sign-in on for a `google` row the load creates, never for
  an existing one.
- A resource entry may declare `create_only` fields: they reach a row only when
  the load creates it (through any of its entries or an owner verb), never an
  adopted, existing or re-applied row, and they stay out of the row hash like
  transition-owned state. Adding it to a shipped entry re-applies that entry's
  existing rows once.
  `angee.resources.models.move_seed_ledger` moves seed ledger rows to the addon
  that now ships them in a data migration; the Anthropic and Gemini steps use it.
- Consumers declare the scopes they need (`IntegrationImpl.oauth_scopes`).
  Credentials are keyed by (user, OAuth client, external account), so one user
  connects several accounts through one client, and an integration stays bound to
  the account it was connected as (`account_switch_refused`). The integration
  resource's `account` is no longer updatable: the binding follows the credential,
  and only ownership transfer releases it, detaching the previous owner's
  credential and disconnecting the integration in the same transaction. When the
  provider can be asked for consent again (`OAuthProviderType.authorize_params`),
  a connect whose grant lacks the refresh token a refreshable client needs restarts
  asking for it (`consent_required`); one whose grant drops a scope an attached
  integration uses is refused (`scope_not_granted`). Retired provider keys
  (`OAuthProviderType.retired`) still load but are not offered for new clients.
- `integrate.OAuthClient` owns `issuer` and `jwks_uri`, and ID-token verification
  (with `ANGEE_OIDC_JWKS_TTL` and `pyjwt`) moved into `integrate`; the fake
  OpenID provider moved to `angee.integrate.testing.oidc`.
- **Upgrade.** Projects author the schema migration: the two credential constraints
  replace `uniq_integrate_credential_user_oauth_client`, and `issuer`/`jwks_uri`
  move to the base model (new columns where the login addon was absent). The
  reverse migration fails once any user holds two accounts at one client. For the
  data, copy the migration templates into `runtime/<app_label>/migrations/` and
  replace their placeholder dependencies with the host's own migrations:
  - `integrate_google/compose_migrations/integrate/align_google_clients.py` fills the
    preset's endpoints, catalogue and `include_granted_scopes` on existing
    `google`-type clients (the demo row included), never replacing client ids,
    secrets or values an operator set;
  - `integrate_google/compose_migrations/resources/rehome_gemini_seed.py` moves the
    `oauth_gemini` seed's ledger row from `integrate` to `integrate_google` (its
    content is unchanged), so the row is not re-applied;
  - bridges `posts_integrate_youtube/compose_migrations/integrate/move_youtube_client_to_google.py`,
    before `align_google_clients` (see its README).
- **Re-applied seed rows.** On the first provision after upgrading, the
  `oauth_google` seed adopts an existing `google`/`prod` client and sets its
  provider type, display name and icon; without the ledger step, the `oauth_gemini`
  row re-applies its released values. No other OAuth seed row changes.

- `MCPServer.authorization_for(agent)` owns the whole `Authorization` value an MCP
  server receives, for the in-process transport and the provisioned `.mcp.json`
  alike. Breaking for consumers and provisioned agents:
  - the container env var is renamed `ANGEE_MCP_BEARER_<sqid>` →
    `ANGEE_MCP_AUTHORIZATION_<sqid>` and now carries the whole header value
    (`Bearer …` or `Basic …`); `.mcp.json` renders `"Authorization": "${VAR}"`;
  - `Agent.mcp_bearer_env` is renamed `Agent.mcp_authorization_env`, and
    `MCPServer.config_entry(bearer_env=…)` takes `authorization_env=…`;
  - `MCPServer.bearer_for` mints only an internal server's per-agent bearer and
    refuses other placements, which receive `authorization_for`;
  - an external server sends its credential's own header: a basic-auth credential
    sends `Basic`, and a static token or OAuth sends `Bearer` (refreshed first);
    before, every kind's secret was sent as `Bearer`;
  - MCP credential kinds are restricted, and `MCPServer.clean` enforces it at save.
    External servers take a static token, OAuth or basic auth. An internal server
    takes only an active static token of at least 32 characters (stripped) that no
    other server, agent or integration references; an external server may not hold an
    internal key;
  - the internal HMAC now binds the server's sqid, an empty or weak key mints and
    verifies nothing (no `<sqid>.<HMAC("", sqid)>` forgery), and revoking the key cuts
    every agent bearer off.

  Reprovision every agent with MCP servers. Reprovision now re-renders the
  workspace's `.mcp.json` (`OperatorDaemon.update_workspace`, `PATCH /workspaces/{name}`)
  and refuses a locally modified one rather than overwriting it. The demo internal
  server's key is generated at load by the `agents.mcpserverkey` resource kind; the
  committed `demo-mcp-bearer-token` credential row is gone (an existing database keeps it
  orphaned until deleted).
- `integrate` gains the `jwt_bearer` credential kind: a pasted provider key file (a
  Google service-account key is one accepted vocabulary) minting per-scope access
  tokens through the RFC 7523 JWT bearer grant, via `Credential.auth_headers(scopes=…)`
  or `Credential.scoped_access_token(scopes)`. `CredentialKindHandler` gains `clean`,
  `probe`, `mint_access_token` and `records_failure`. A `jwt_bearer` credential's
  `secret_value()` is empty, so its signing key is never revealed or sent as a bearer.
  `Integration.probe_credential()` refuses any credential that needs reconnecting
  ("Reconnect this account.") before the kind's probe.

- Notion connections connect through Notion's public-integration OAuth from the
  saved record's **Connect** action; an internal integration's API token remains an
  alternative. `angee.knowledge_integrate_notion` installs a `notion` OAuth
  registration whose `notion` preset seeds Notion's endpoints, per-user `owner`,
  HTTP Basic client authentication and token-response identity; the deployment
  supplies the client id and secret. `OAuthClient` gains
  `token_endpoint_auth_method` (`client_secret_post` or `client_secret_basic`,
  honoured by both token-request formats) and `token_identity_keys` (the non-secret
  token-response keys connect reads the account from when userinfo cannot; token
  material is never among them). Projects author the `integrate` migration that
  adds both columns. The token-response keys were previously hard-coded as
  `account`/`organization` for every registration; Anthropic's install rows now
  declare them, and a resource reload updates existing rows.
- `connectIntegrationAction()` in `@angee/integrate` is the saved record's OAuth
  Connect child a vendor addon contributes at its own model's `#actions`; posts
  composes it, so `FeedConnectAction` and the `ConnectIntegration` re-export are
  removed.
- The Notion Markdown converter supports embeds, link previews and meeting notes,
  labels links that export no text by their kind, and removes the tabs Notion nests
  a heading's, paragraph's, quote's or container's children by (lists keep theirs;
  fences and tables keep their opener's). Toggle-heading children are no longer
  rendered as code, and pages carrying those blocks are no longer quarantined. The
  Notion mapping version advances, so the next sync re-reads every connection.

- `Message.objects.compose_reply` composes an email reply as a complete envelope:
  addressed to the parent's `Reply-To` when it carries one, else its sender (RFC
  5322 §3.6.2; `Message.reply_addresses(actor=)` is the one reader of `Reply-To`:
  lower-cased addresses with their display names, in header order, read with the
  caller's access, empty without the header), titled `Re: <thread title>` without stacking prefixes, and
  identified by a Message-ID (`make_msgid(domain=DNS_NAME)`, as Django mints one) as
  its external id. The email transport renders the parent's Message-ID as
  `In-Reply-To` and `References`, so the answer threads onto the same conversation
  instead of opening a new one. Replying to an email with neither a Reply-To nor a
  sender is refused; replies of other kinds are unchanged. Header parts named
  `message-id`, `in-reply-to` or `references` no longer render beside the
  transport's own. Email replies composed earlier keep their old envelope, which had
  no recipient and could not be delivered. The unread
  `ChannelBackend.message_platform` attribute is removed.

- A triage task's hold may carry a wake date, an awaited user, both or neither:
  `TaskWork.snooze(until=None, *, awaiting=None, expected_revision=None)` takes the
  write and revision check accept and decline take, reads the persisted stage
  under the row lock and refuses a hold awaiting its own holder.
  `TaskWork.wake(reason="manual", *, message=None, expected_revision=None)` ends a
  hold and sends `angee.work.events.task_woken` (`task`, `reason` of `due`, `reply`
  or `manual`, `message`); the task carries no instance sudo and keeps the waking
  actor, and a consumer asks its review again there. New columns `snoozed_at` (set
  exactly while held; the triage inbox filters by it) and `snoozed_awaiting` (the
  awaited user); `snoozed_until` is no longer editable. One rule decides a reply,
  `TaskWorkQuerySet.wake_replied(message, replier_id=)`: a hold wakes only on its
  awaited user's message, so the reviewer's own comment and any message to a hold
  awaiting nobody wake nothing; such a hold wakes only at its date or by hand.
  `wake_from_chatter_thread` is replaced by `wake_on_chatter_reply`. The due job
  and the reply paths wake row by row through `TaskWorkQuerySet.wake_each`, with
  history and a revision bump, where they used bulk updates; a failing row is
  logged and stays held for the next run without failing the others or the
  message that woke it. `held()` leaves out trashed tasks. Leaving triage ends a
  hold. GraphQL `snooze_task(task, until, expected_revision)` makes `until`
  optional; `wake_task(task, expected_revision)` is new, with its MCP tool.
  Upgrade: a host authors the schema migration for the two columns and the
  `snoozed_until` option, then a data migration that marks existing holds and
  clears holds left outside triage, through the historical model and the schema
  editor's alias:

  ```python
  def mark_holds(apps, schema_editor):
      tasks = apps.get_model("projects", "Task")._base_manager.using(schema_editor.connection.alias)
      # Historical models keep Meta.ordering on ``sqid``, which migration state does not
      # carry, so a joined update must clear the ordering.
      held = tasks.filter(snoozed_until__isnull=False).order_by()
      held.filter(stage__category="triage").update(snoozed_at=models.F("updated_at"))
      held.exclude(stage__category="triage").update(snoozed_until=None, snoozed_by=None)
  ```

  `snoozed_at = updated_at` only approximates when each hold began. A migrated hold
  whose wake date has already passed wakes on the due job's first run, and each
  wake sends `task_woken`.
- Intake asks a requester to clarify a request: `Task.clarify(question, *, to=None,
  reply_by=None, expected_revision=None)` (GraphQL `clarify_task`) locks the task,
  gives a requester without an account a passwordless one
  (`Need.provide_requester_account`, the linking the `["*"]` policy uses: no
  credential, admission or membership), holds the task awaiting that account,
  posts the question as a task comment, and also emails it as a reply on the
  request's source message when the requester has no admitted account and the
  request came as an email with a sender on a channel with an outbound sender (the
  reviewer needs the channel's `reply`); a requester reachable neither way is
  refused. `to` names the request to ask about. An inbound email answering a
  message on a request's conversation (its `In-Reply-To` resolved there), while
  its task is in triage, from that request's sender or from an address its
  `Reply-To` named (read through `Message.reply_addresses`), is the request's reply: it files
  no new request and task, and wakes the hold when it awaits that requester's
  account. A relayed request's requester is its `Reply-To` address, which their
  account is created for. A fresh email that only reuses a subject, and any email
  after accept or decline, is a new request. `intake_requester_domains = ["*"]`
  gives every claimed webform address a passwordless, unadmitted account on
  capture; the intake README states its trust model. The intake Task donor
  `TaskIntakeFilters` is renamed `TaskIntake`.

- Failed or retried tool calls are now recorded as failed. pydantic-ai reports
  them as a `ToolReturnPart` whose `outcome` is not `success` (`retried` for a
  tool raising `ModelRetry`, as built-in tools do on every error), which the
  in-process runtime used to save as `completed`. The chat view shows them as
  errors; turns saved before keep their `completed` status.
- A `start_conversation` step may require grounding evidence:
  `StartConversationConfig(grounding=GroundingPolicy(search=("web_search",), fetch=("fetch_url",)))`
  names the tools that satisfy each requirement. One completed call to a named
  tool meets a requirement, read from the completed turn's saved calls. A
  non-empty answer that leaves one unmet fails the step with the unmet
  requirements and every call the turn made; an empty answer still routes
  `no_reply`. Operator Retry posts another turn whose prompt ends with the
  reason. A completed call proves only that the named function tool returned
  without raising during the turn, so a grounding tool raises on empty results
  or HTTP errors; provider-native tools are not saved and cannot meet the
  policy. `AgentTurn.tool_calls(*names)` folds a turn's saved ACP tool updates
  into one `acp.schema.ToolCall` per `toolCallId`, ignoring null fields, selected
  by tool name: a saved tool call's `title` is its tool key (the `SessionRunner`
  contract). What agents store is unchanged, and a step without `grounding`
  behaves as before.

- `angee.scheduling` owns due rules: a `DueRule` (`angee.scheduling.due`) names due
  anchors the subject supplies later and labelled terms measured from them; the
  [scheduling README](src/angee/scheduling/README.md) lists what a rule expresses.
  A consumer stores it in a `DueRuleField` beside its own date or instant column;
  the pure `DueRule.resolve` returns a `Due` whose point and canonical JSON basis
  the consumer writes, and `Due.get_status` is computed on read and never stored.
  `projects` tasks and milestones compose it (below).
- `projects` templates: a project with `is_template` is copied by
  `Project.objects.create_from_template(template, idempotency_key=, values=, task=,
  anchors=, role_mapping=)` (idempotent per actor and key; template read and project
  create, and with `task=` write on the task, whose promoted project is built in one
  insert under the task's lock). The copy carries its phases through
  `Milestone.setup_template_values`, its open tasks and subtasks with their audience
  and relations, the tags (through the new `TagAssignmentManager.copy`) and every due
  rule; dates, statements, grants, participants, bindings, links and files stay
  behind. `Task.assignee_role` names a consumer's role, which `role_mapping` maps to
  a person. `Project.created_from_template` records the provenance. A project with
  closed tasks or reached phases cannot become a template. Ordinary lists, boards
  (projects' and work's), My Work, the project picker, attention and overdue phases
  leave templates out; a Templates page lists them. GraphQL:
  `create_project_from_template`, the project resource's `is_template` and the task
  resource's `in_template` filter (a boolean, false for a task about no project).
  Contributors extend `template_copy_values()` on Project, Milestone and Task and
  `validate_template()` on Project.
- `projects` due dates: `Task` and `Milestone` compose `RuleDatedMixin` (`due_rule`,
  `due_basis`), resolved into `Task.due_date` and the new aware `Task.due_at`, and
  into `Milestone.target_date`, against the project's due anchors (`created` and the
  named `Project.due_anchors` that `set_due_anchor` records). A person's edit or a
  source's stated `schedule` holds the date (`due_basis.held`), even at the rule's
  value; `reset_due_to_rule` releases it. Closed tasks and reached milestones keep
  their dates. Rules over counters are refused, and a rule that cannot resolve when
  anchors move records why (`due_basis.unresolved`). When a save moves a task to
  done by any path, a repeating rule creates its next task once
  (`Task.repeated_from`, `Task.repetition_values()`), due from inputs stored on it;
  a failed repetition is logged and the completion stands. GraphQL:
  `set_project_due_anchor`, `reset_task_due_to_rule`, `reset_milestone_due_to_rule`,
  and `due_rule`, `due_basis`, `due_status` on tasks and milestones.
  `MilestoneTemplate` takes a `due_rule`. The task form edits `due_rule` as raw JSON
  until scheduling ships a rule editor.
- `projects.Task.recurrence` is removed: a task's repetition is its due rule's
  `repeat`. Projects author
  [`task_recurrence_due_rule`](src/angee/projects/compose_migrations/projects/task_recurrence_due_rule.py)
  as their next `projects` migration. It adds `due_at`, `due_rule` and `due_basis`
  to the task table and its history table, moves each recurrence into "the date set
  by hand, repeating" (a `COUNT` becomes the `UNTIL` of its last point, the task's
  date counting first), skips and counts blank or malformed rules, and removes the
  column from both; it is irreversible. Then run `makemigrations` for the release's
  other columns: `Project.is_template`, `created_from_template`, `due_anchors`;
  `Milestone.due_rule`, `due_basis`; `Task.assignee_role`, `repeated_from`.
- `angee.scheduling.fields.TimeZoneField` stores an IANA zone name and
  `angee.scheduling.zones.ZoneName` is the same rule for Pydantic inputs; a blank
  zone takes its context's zone and finally the project `TIME_ZONE`, which
  `get_zone_info` returns. `Recurrence.occurrences` takes a keyword `zone` (blank
  keeps the project `TIME_ZONE`), and `Recurrence.get_occurrence_after` returns the
  next occurrence after a moment. `angee-scheduling` now declares `angee-base`,
  which it reached through `angee-graphql` before. Follow-up: the zone strings in
  `arp.hr`, `messaging` and `posts` compose the new owner.

- IAM sends sign-in links: a person without a password signs in once through
  an emailed link. `User.issue_sign_in_link()` is an account verb with its own
  `auth/user#issue_sign_in_link` permission (admin by default), the usual
  protected-account refusal, a valid-email check and a per-account cooldown
  (`ANGEE_IAM_SIGN_IN_LINK_COOLDOWN`). The console mutation is
  `issue_user_sign_in_link`. The new internal `iam.SignInLink` row keeps a
  keyed token digest, a digest of the account facts it is bound to (email,
  password, last sign-in), the issuer, `expires_at`, `sent_at` and `used_at`,
  never the token. Only an account's newest sent link signs in, and
  deactivation retires its links. The link goes to `User.email` through
  Django's `MAILERS["default"]` once the row commits. Redemption is
  `authenticate()` through `angee.iam.auth.SignInLinkBackend` with
  `sign_in_credentials(token)`, behind the public `redeem_sign_in_link`
  mutation and IAM's public `/sign-in-link` route. A request now makes one
  sign-in attempt: `login` and `redeem_sign_in_link` share
  `angee.iam.auth.authenticate_once`, and a second attempt in the same request
  (aliased or batched fields) is refused. IAM now owns the django-axes policy
  (axes 9 or later): `AXES_COOLOFF_TIME` (one hour; lockouts were permanent;
  a successful sign-in clears no failures), and username and whitelist
  callables, so link attempts are recorded under the account public id they
  name and a genuine spent link is not a failure. `ANGEE_PUBLIC_ORIGIN` is now
  a base setting, fed by the environment variable of that name or authored,
  with one rule (`angee.base.origins.public_origin`): only a bare `https`
  origin (`http` only under `DEBUG`) joins the CSRF trusted origins, so an
  origin authored in `settings.yaml` is now trusted too, and `angee.E051`
  reports an invalid one (an `http` origin without `DEBUG` now fails the
  check). Browser error reports drop URL fragments, frame locations included.
  `safeRedirectPath` resolves a `next` value as the browser does and accepts
  only a same-origin result, closing `/%09/host`-style escapes.
  `useSignInRedirect` (`@angee/app/auth`) is the post-sign-in navigation
  `LoginPage` uses. Upgrade: compose and author the
  `iam` migration for the new table, then re-sync the permission schema (iam
  revision 25). Projects whose `AUTHENTICATION_BACKENDS` replace IAM's list add
  `angee.iam.auth.SignInLinkBackend`; projects with their own
  `AXES_WHITELIST_CALLABLE` or `AXES_USERNAME_CALLABLE` keep theirs and lose
  the link exemptions.

- Tags gain categories. `tags.TagCategory` (name, description, a fractional
  `position`, an optional `max_per_record`) groups the vocabulary for every
  taggable type, and `Tag.category` files a tag under at most one of them
  (nullable; deleting a category un-files its tags). Tag administrators curate
  categories as they curate tags (`tags/tag_category`; tags revision 8).
  - **One check:** `TagAssignmentManager.require_category_maximum` refuses a
    record over a category's maximum, counting archived and unreadable tags.
  - **Edge inserts:** every insert is judged in `TagAssignment.save`, for its
    record in its tag's category. That covers the `tag` verb, a record's `tags`
    input, a changeset revert's restore, a resource load and `objects.create`,
    under the record's and the tag's row locks.
  - **Tag saves:** a tag save that changes its category judges the records holding
    the tag.
  - **Category saves:** a category save that lowers its maximum judges its records
    ("records already hold more").
  - **Merges:** a merge is judged after its moves, through `pre_merge`. Merging a
    duplicate into a capped tag collapses it, and a merge that would leave a
    record over a maximum rolls back.
  - **Category-side locks:** a category-side write locks the category row and its
    tags' rows, so it and concurrent edge writes judge each other's committed
    state.
  - **Bypasses:** edge `bulk_create`, and queryset `update`/`bulk_update` of
    `category` or `max_per_record`, are not judged.
  - **Console:** a categories page, and a `category` column, facet and form field
    on tags. `angee.tags.recordTags` shows a labelled group with one picker per
    category, each showing its maximum.
  - **Upgrade:** hosts author a migration for `tags` (`TagCategory`,
    `Tag.category`) and re-sync the permission schema.

- Decisions answer for a represented record, replace questions atomically and
  remind once. `Decision.decide(..., on_behalf_of=, evidence=, note=)` takes
  `EvidenceReference`s (model, public id, pointer) and stores `answered_for`
  and `answer_evidence` rebuilt from the resolved records, plus `answer_note`;
  `answered_by` stays the actor, `act` is unchanged, every participant must
  read each record, and GraphQL shows each reference only to its record's
  readers. `Decision.objects.supersede(decision, request, *, actor, reason)`
  asks the replacement and withdraws the old question with its
  `withdrawal_reason` and a `superseded_by` link in one transaction, in the
  asking owner's system context (any named system context), and refuses a
  question a requesting record (a workflow step) retains. Escalation is a
  supersede of `decision.replacement_request(due_at=, remind_after=,
  assignees=)`, which derives the request from the stored question and never
  copies its instants. `withdraw` takes an optional `reason`. Requests carry
  the asker's `due_at` and `remind_after`; overdue (`Decision.objects.overdue()`,
  `Decision.is_overdue`, the `is_overdue` field and filter) is false for an
  undated question. `Decision.remind()` stamps `reminded_at` once, returns
  whether it sent `decision_reminder_due`, and runs receivers without
  decisions' elevation; the `decisions.remind_due` beat task runs a bounded,
  skip-locked sweep with a savepoint per reminder and shows a
  `decisions.reminder` timeline line. `decisions/decision` gains
  `read_granted` (assignees, requester, admins) and `read` derives from it:
  consumers union outside audiences into `read_granted`, and fragments that
  still add `read` arms (workflows, `tests/extcontrib`, arp) move there next.
  Upgrade: decisions depends on `angee-jobs`; hosts author the decisions
  migration (`answered_for`, `answer_evidence`, `answer_note`,
  `withdrawal_reason`, `superseded_by`, `due_at`, `remind_after`,
  `reminded_at`, the widened `decisions_verdict_consistent` constraint and the
  `decisions_reminder_due` index), re-sync the permission schema (decisions
  revision 8) and restart the whole application.

- A record-visibility file takes its access from its attached records, its
  direct viewers and admins. Its owner (the uploader, by default) holds it while
  the upload is a draft, which the record edge needs, and once it is published
  manages it only while its records let the owner write it, so whoever loses the
  record loses its record files, the ones they uploaded included. An inherited
  file keeps its owner's access. `storage/file` gains the `inherited_owner` and
  `draft_owner` relations and the `owner_writer` permission, which `transfer` and
  `delete` use. An unattached record file is reachable only by its viewers and
  admins, so narrowing one leaves its owner without it. Operators re-sync the
  permission schema: storage revision 13.
- A record's chatter thread has no owner; its creator keeps attribution
  (`created_by`). The current `ThreadManager.ensure_chatter` reconciles retained
  owners, and access follows `Thread.parent`. The parent-link and chatter-kind
  upgrades supersede the attachment-backed policy and lookup described by this
  original change; see [Messaging contracts](src/angee/messaging/README.md).
- `ThreadedModelMixin.thread_moderate_access` (default `write`) names the record
  permission chatter moderation requires: editing and deleting other people's
  comments, trashing and restoring comments, listing the removed ones and managing
  another party's follow. `can_moderate` and the record thread's moderation facts
  (`can_trash`, `can_edit`, `can_delete`, `removed_message_count`) read it, so a
  record whose `write` reaches people who may move it but not edit it declares a
  narrower permission. Hosts that declare nothing keep moderation on `write`.
- `StatementsMixin`'s subject verbs are `confirm_statement(*, aspect, values, **members)`
  and `dismiss_statement(*, aspect, **members)` (were `confirm` / `dismiss`), so a
  subject model's own `confirm` verb, such as a lifecycle transition, no longer
  shadows or is shadowed by the statement verb. `Statement.confirm()` /
  `dismiss()` (the stance row's verbs) and every GraphQL mutation keep their
  names; callers of the subject verbs move to the new names.
- `EditableLineField.readOnlyWhen(row, parentRow)` locks one line cell per row
  from the row and its owning document, so a document's section and note rows
  read their commercial cells while their text and row actions stay editable.
- An adopted Person (`Party.objects.for_user(user, adopt=)`) is owned by its
  account, like a Person the account's creation makes, so the account reads and
  edits its own private fields. `follow_user_name` no longer renames a Person
  whose `identity` aspect a source states: survivorship keeps the source's name.
- `UserManager.create_person_as_system(..., identity=)` carries an existing
  identity record on `person_created`, and `Party.objects.for_user(user,
  adopt=)` links that Person to the new account instead of creating another:
  an integration that imported a person's contact provisions their account
  onto it. Adopting a Person another account holds refuses and rolls the
  account back.
- A `workflows.workflowextension` row may declare `points` over its own nodes,
  and a fragment composed after it may splice there with `at`: a dependent
  addon's phase runs at a declared point inside another addon's fragment, ahead
  of the nodes that follow that point. Base points splice first, then fragment
  points in declaration order; a point used before its
  declaring fragment, or declared twice, refuses the load. Published
  contributions retain the declared points and the authored routes a splice
  rewrote, so a narrow reload recomposes the same graph; documents without
  fragment points keep their published shape and fingerprints.
- The `composed_tables` test fixture is removed: a database test requests
  pytest-django's `db` or carries a `django_db` mark, and rolls back over the
  session baseline `angee.base.testing.fixtures` records. The
  `angee.parties.testing.fixtures` plugin and its `statement_sources` fixture are
  removed too; `angee.provenance.testing.fixtures` loads every installed addon's
  statement principals into that baseline.
- `storage/file` derives `read`, `write` and `share` from the new
  `read_granted`, `write_granted` and `share_granted` alone and withholds a
  trashed file from everyone who cannot delete it, as knowledge pages and
  dashboards do. Fragments union their file arms into the granted permissions
  (messaging's `message_part`, projects' `task_record` and the notes example's
  `note_record` moved); the security check `storage.E001` refuses an arm on
  `storage/file` `read`, `write` or `share`. Operators re-sync the permission
  schema: storage revision 12, the messaging fragment 7, the projects fragment
  10 and the notes example fragment 4.
- Systems of record state projects, milestones and tasks. Each composes
  `StatementsMixin` through `angee.projects.models.StatedRecordMixin` and declares
  `StatementRecords` (identity, lifecycle and schedule; a task adds priority,
  assignment and structure), and takes a person's edit as a stance only once a
  source states the row. A source is admitted by the new `write_statements`
  permission alone (`write + statement_source`), never through `read` or `write`,
  so no row inheriting a project's or task's access reaches it. A stated lifecycle
  applies through the row's own lifecycle verbs, and a row carrying statements
  refuses deletion. Parties keep `statement_source` out of `read_as_subject` and
  `write_as_subject`, so a record task about a party lends that party's source
  nothing. Upgrade: a host project runs native `makemigrations` for the new
  `ProjectStatement`, `MilestoneStatement` and `TaskStatement` tables and their
  history tables, then runs `rebac sync` after migrate for projects revision 16
  and parties revision 19. A composer of the abstract `projects.Task` under its own
  resource type declares `permission write_statements` in its schema and keeps a
  concrete `milestone` foreign key: the task's `structure` aspect copies
  `project`, `milestone` and `parent` into its statement table.
- Stages: the `angee.base` stage primitive owns every user-named pipeline.
  `Stage` gains `description`, `fold` (a board's default-collapsed lane, read as
  `foldField`), `rotting_days`, `for_record` applicability, a
  `validate_transition(previous, following, *, manual, admitted, adding)` admission
  hook and idempotent `provision(container, rows, key=...)`. `Stage.resolve_default`
  becomes `resolve_default(container, *, stages=None)` and
  `StagedModelMixin.resolve_default_stage` always passes the record's applicable
  stages, so an override of `resolve_default` accepts the keyword-only `stages`,
  and `resolve_default_fallback` receives those applicable stages rather than
  every stage of the container. `StagedModelMixin` gains `stage_entered_at`,
  `stage_scope_fields`, `stage_container()`, `stage_transition`, `project_stage`,
  `writes_stage`, the `carry_instance_facts(stored)` and
  `validate_stored_row(persisted, stored)` hooks and `save(admitted_stage=...)`. A
  save reads the committed row once under its lock and judges a partial save on
  the row it stores. Every save and `clean()` requires the stage to belong to the
  record's container, read from the stage row admission already loads, so a record
  whose stage moved to another container refuses every write. Applicability is
  judged only when the write changes the stage, the container or a
  `stage_scope_fields` input, so a record resting in a stage later narrowed away
  from it stays editable; a record whose `Stage.for_record` override reads its own
  fields lists them there. Admission asks `validate_transition` only about a move:
  a write that keeps the stage is not admitted, so an override drops any
  same-stage guard. `work` composes it (its private transition read, provisioning
  loop and same-stage guard are gone; `Stage.validate_transition` takes the new
  signature), and a work stage's `queue` is write-once (`ImmutableFieldsMixin`),
  which replaces the narrower check that kept only a phase-mapped stage in its
  source task's queue.
  Projects run `makemigrations` for the new columns. Existing staged rows keep a
  null `stage_entered_at` until their next move; a project that wants dwell time
  at once authors an optional data migration setting `stage_entered_at` to
  `updated_at` where `stage` is set (an approximation: the last write, not the
  last move).
- Native lists accept `relatedModels: readonly string[]` for columns and filter
  membership derived from related rows. Declared model changes refresh flat,
  client and grouped lists when `related_records` names any record of the list's
  model, including records outside the page. They share authored reads' matcher
  and the existing non-cancelling 300 ms / 2 s live coalescer.
- Timeline invalidations use `timelineChanged(model: String!, id: ID!): Boolean!`
  on the console schema, with the timeline read's record authorization at
  admission and each delivery. Synthetic record-feed updates are removed.
  The rail and attention read use Refine's shared 300 ms / 2 s coalescer over
  their own query keys, so workflow/provenance activity no longer refreshes
  unrelated inbox reads of the record's model.
  The existing Refine patch makes native subscription effects track their
  channel, arguments, provider and callback across navigation, removing the
  actor-keyed user-preferences remount workaround.
- Download tokens use Django timestamp signatures aligned to 300-second windows.
  URLs are stable within each window; the 900-second maximum age leaves
  600–900 seconds of validity from issue. Download lookup still checks expiry
  and the issuing actor's current read permission. URLs include the content
  digest for cache versioning. Preview renderers and storage gallery images
  retain their loaded URL by public file ID plus digest across token rollover;
  changed content or a different file loads the current URL.
- The provenance typing plugin preserves its declared protocol when Django
  has no configured storage setting; it does not invent that setting. Bare-host
  fixtures declare the required settings of the capabilities they exercise.
- The provenance typing plugin types an abstract composed source's history and
  statement rows as those of the model registered under its label (a `Project`
  source's `history` yields `HistoricalProject`); only a pure mixin keeps its
  declaration's row bound. `StatementPair.statements` is typed as its descriptor,
  so a pair row reads its statements as the class does. Framework `merge_policies`
  redeclarations take the owner's `ClassVar[Mapping[str, Any]]`, so a consumer
  donor composing another owner-typed base passes mypy's base-compatibility check.
- Source retirement: `ChangesetQuerySet.history_written_only_by(record, predicate)`
  shares document history selection with `touching_filter`, requires a creation
  snapshot and refuses unmatched or unattributed writes. The reference owner adds
  `owned_reference_parts` and `has_live_references`; Statement declares retained
  authorship/current-state policy. `PersistenceMixin.owned_relations` declares
  document parts once for history and live-reference retirement. Stored relationship
  exclusions compose `named_in_relationships(exclude=...)`.
  Creation undo uses the same live-reference owner without an authorship exclusion.
- Stream apply contract: `ApplyResult.mapping_version` is removed. The driver
  stamps the stream declaration's `mapping_version` at promotion and quarantine;
  `RecordChange` and `LocalChange` carry no version copies. A lower declaration
  updates the active stream mapping without resetting progress; a later increase
  replays rollback output. Mapping changes fence already-extracted pages. Notion
  and the framework's adapter fixtures use this contract.
- Integration branding: the existing public vendor projection carries slug and
  display name together. Unnamed integration and inbox channel labels fall back
  to that branding; stable labels and connection selection compose the same
  owner. GraphQL annotates the branding instead of prefetching a protected Vendor.
  Fallback branding is cached per instance, including reads by `__str__`;
  the Vendor catalogue remains admin-only. Record-reference guards explicitly
  allow one bounded represented-content-type read per compile, included in
  statement budgets; declaration and optimizer probes remain query-free.
- Reader scopes: `base.permissions.reader_queryset(source, actor)` pins a given
  actor and otherwise follows ambient scope. It accepts a model or preserves an
  existing queryset's subtype and filters. Relation reads, record-target
  prefetches, sender-name projections, party/circle reads, history, statement
  endpoints and evidence display compose it; same-model source querysets used
  only for reader selection are removed. Evidence admission still requires an
  explicit actor.
- Query checks: `angee.base.testing.queries` classifies captured SQL by its outer
  statement, including CTE-prefixed reads and writes; `angee-base[testing]`
  declares `sqlparse>=0.6,<0.7`. Its shared `capture_planner_memory` measures
  parameterized statements with PostgreSQL 17's `EXPLAIN (MEMORY)`. Timeline,
  inbox parts, and composed member person/projects reads now gate planner
  allocation; document gates sum the separately planned SELECT allocations.
  SQLite statement/text ceilings remain. Inbox SQL also bounds every message-table
  permission CTE body: one on PostgreSQL, five distinct permission stages on SQLite.
- OIDC: JWKS fetches compose `integrate.oauth.client.oauth_get_json`, sharing
  discovery/userinfo headers and private-provider policy. Transport, status and
  JSON failures map to `PyJWKClientConnectionError`; PyJWT retains key parsing
  and JWK-set caching.
  Direct disconnect-guard tests now hold the caller-owned transaction through
  admission, matching production, and run in PostgreSQL CI so user locks are exercised.
- Statements: `StatementsMixin.statements` declares the subject-bound statement
  descriptor contract for donors; `StatementRecords` installs the concrete accessor.
- `StateTransitionsMixin.transition_fields` replaces `_transition_fields` as the
  public set of companion field names, defaulting to `frozenset()`.
  `save_state` writes them with the guarded state and resets the collection even
  when its concurrency check or save fails. Callers assign/read the attribute
  directly and reset it with `frozenset()`, never `hasattr`/`delattr`.
- IAM authentication checks Django's configured `get_user_model()` so composed
  and swapped user models share the active-person login contract.
- Jobs consumes provenance's optional `ANGEE_CELERY_TASK_CLASS` setting; without
  provenance's scalar default it uses Celery's native `DjangoTask`.
- Declaration owners: `decisions.mixins.DecisionTargetMixin.decision_methods`
  defaults to `()`; declarers inherit it. Party identity review contributes its
  opt-in through `workflows_parties`, keeping parties independent of decisions.
  `HistoryDocumentMixin.timeline_subject` defaults to `True` and controls
  provenance timeline admission.
  `ChangesetHistory.provenance_history` defaults to `None` until the native
  history factory binds its capture declaration; `ModelHistory` composes it
  alongside custom history bases. `ImplBase.key` retains its `""` default;
  `StorageBackend.key` explicitly defaults to `""` for registry-only native
  backends, while nonempty keys must match their registry entry.
- `StatementField` is an explicit Django field base with a `for_statement`
  default returning the copied field. Custom adapters inherit it; ordinary
  fields are unchanged. Document-save backends extend `AngeeHasuraWriteBackend`.
- `base.addons.addon_contribution` reads ordered iterables, mappings and callable
  exports with typed return variants. Mapping factories can require a callable;
  callable exports are returned without invocation. ASGI protocols, GraphQL
  schemas and MCP registrars share this owner; malformed present exports still
  fail, and absent exports contribute nothing.
- Autoconfig owns optional settings defaults. Bare settings modules using these
  capabilities must explicitly declare `ANGEE_BUILTIN_MCP_URL`,
  `ANGEE_RESOURCE_EXCLUDED_ENTRIES`, `ANGEE_CHANGESET_MODEL`,
  `ANGEE_ADDON_INSTALLER_BACKEND`, `ANGEE_OPENCODE_OAUTH_ENABLED`, and the
  operator's `ANGEE_OPERATOR_GRAPHQL_ENDPOINT`, `ANGEE_OPERATOR_URL`,
  `ANGEE_OPERATOR_TOKEN` and `ANGEE_OPERATOR_RESTART_JOB`; readers no longer
  invent missing-setting defaults.
  Money declares `ANGEE_MONEY_REFERENCE_CURRENCY=None`; conversion still requires
  a project-selected currency. Named hooks are optional: an absent setting means
  inactive because its declaring addon may not be installed, and the shared hook
  resolver then contributes no callable. Live implementation registries and
  transition policies remain required inputs; empty registries and `None` policy
  overlays express inactivity. The optional provenance typing plugin leaves its
  declared types unchanged when no storage binding is configured. Retained
  migration fields may outlive retired settings.
- Base: `AngeeModel` declares `change_read_resource`, `change_related_records`
  and `change_batch_targets`; adapters dispatch through these contracts.
  `AngeeQuerySetMixin` and `SCHEMA_BINDING` replace their underscored names.
  `relation_read_queryset` now lives only in `base.permissions`; ordinary
  relation reads use a pinned actor or REBAC's ambient scope. Knowledge page-tree
  expressions compose that owner and use fresh related selections, independent
  of the outer page filter. Actorless runtime reads fail closed; explicit system
  reads are unscoped. `prefetched_objects` reads Django's materialized ordinary
  relation cache without evaluation (`None` is a miss, `[]` an empty hit).
  `base.permissions.user_subject_ref` is the canonical inverse of `actor_user_id`;
  bare user keys no longer trigger a database read. Thread reader grants and
  revocations share one existing-user lookup; the unused messaging alias is removed.
  Proposal responders and storage's wildcard share compose the canonical owner.
  `retained_reference_exists(cls, lookup)` drops the unused
  `record` argument; overrides and callers must use the lookup-only signature.
- Base writes: immutable changed values retain their identity; mutable values
  are copied before observers run. `bulk_updated` carries only `instances` and
  `update_fields`, without `using`. The public `send_bulk_update` delivers that
  batch robustly and logs every failed receiver; trash, provenance and workflows
  share it. `PostgresAdvisoryLockBackend` and its handles no longer carry an
  `alias`; they use Django's default connection.
- One database: owner-initiated database selection has been removed across base,
  provenance, timeline, messaging, posts, parties, projects, work, knowledge,
  proposals, resources, IAM, storage, sequence, decisions and workflow verbs.
  `using` is removed from `initialize_rows`, `canonical_ids`, `record_view_refs`,
  `FractionalRankField.allocate_missing_ranks`, `Task.ordering_write`,
  `changeset`, `_ChangesetBoundary`, `ChangesetContext`, `Aspect.coerce_members`,
  `history_related_scopes`, `ModelHistory.changeset_states`, `build_resource`,
  `resolve_xref`, `resolve_ledger_xref`, `resolve_content_type` and
  `materialize_grant_groups`. Resource widgets no longer carry a `using`
  attribute, resource construction no longer sets `using_db`, and `pre_load`
  sends no alias. Native Django/history hooks retain their handed aliases;
  import-export's own lifecycle retains `get_db_connection_name`, with no
  Angee-initiated calls. `angee.E050` requires exactly `DATABASES['default']`
  and empty `DATABASE_ROUTERS`.
- Provenance: `_ChangesetScope` / `ChangesetScope` becomes `ChangesetContext`,
  distinct from the existing `Changeset.scope` and `ChangesetScopeMiddleware`.
  `_ChangesetHistory` and `_UNLOADED` become public `ChangesetHistory` and
  `UNLOADED`. Command and resource-load attribution no longer select a database;
  bulk history capture no longer partitions rows by database. Member timeline
  reads have statement and SQL-size budgets.
  History, field provenance, statement links and evidence display now share
  ambient read policy: system scope without an actor can read, while strict
  actorless access fails closed. Evidence admission still requires a named reader.
- Saved rows: `base.validators.SavedRow` is the shared Pydantic annotation used
  by `DecisionRequest.records`; `is_saved_row` exposes the same predicate to
  other callers. A row requires a primary key and `_state.adding == False`.
  Constructing `Model(pk=...)` does not make it saved; validation names the
  containing field and preserves nested error locations.
- State and hierarchy: `StateTransitions` accepts abstract donor declarations
  against abstract source fields and binds once to the composed host, refusing
  collisions. `TaskWork` uses that guard and explicit `save(admitted_stage=...)`
  for owner-authorized stage entry; its private status flags and `__setattr__`
  workaround are removed. Projects-only hosts remain unguarded by work, and
  work hosts still reject constructor-authored status. Public
  `validate_hierarchy_parent` and transactional `validate_hierarchy_move`
  replace private ancestry access; refused moves restore the in-memory path.
- Messaging and posts: `angee.posts.ingest` is removed; use `Message.posts.land`
  and `land_relations`. Parsed envelope hashing lives on `ParsedMessage.sync_hash`
  and `ParsedPart.sync_digest`, replacing the manager's private hash helpers.
  `ChannelQuerySet.outbound_email(backend_class=...)` is a lazy, chainable
  predicate. `require_outbound_email` on that queryset and its manager raises
  `OUTBOUND_EMAIL_NOT_CONFIGURED` or `OUTBOUND_EMAIL_CHANNEL_MISSING`; callers
  needing an admission refusal must use the verb. `Channel.outbound_sender`
  retains those coded, channel-keyed refusals; invalid sender setup also names
  the channel field.
  Comment timeline reads gate the host's thread permission in SQL and return
  no comments when a retired record redirects to unreadable chatter.
  Threaded-record and audience contracts live in `messaging.mixins`; historical
  public imports from `messaging.models` remain aliases to those same classes.
  The moderation audit reason is `posts.message.moderation`.
- Proposals: manager access composes the task owner's `read_granted` and
  `share_granted` rules instead of overriding derived permissions. Managers
  cannot read withheld task content or record-bound tasks they cannot otherwise
  read. The proposals permission extension revision is 11; deploy with
  `rebac sync`.
- Resources, IAM and storage: `_NativeJSONWidget` becomes public
  `NativeJSONWidget`. Post-load hooks dispatch through `ResourceLoadMixin`, which
  hook authors must compose. `AngeeResource.adopt_persisted_instance` copies a
  verb-persisted row, marks it saved and completes the import lifecycle for
  chatter and workflow-definition adapters. Dashboard loads revalidate parents
  in one read. Mount connect helpers and `MountManager.provision` now require
  `MountMode` values; the manager no longer coerces strings.
  `resources.E001` rejects models defining `after_resource_load` without
  composing `ResourceLoadMixin`.
  `File.purge_if_unretained` treats
  every reverse foreign key as retention regardless of `on_delete`, including
  a committed `messaging.Part.file` with `SET_NULL`.
- Workflows and extraction drop private manager copies of transaction helpers.
  `angee.base.transactions` owns `RETRYABLE_SQLSTATES`, `sqlstate` and
  `database_timeout`. `angee.workflows.transactions` owns `isolate_failure`.
  `StepContext` requires its `runner`. `Settlement` replaces the
  result union and private base with an abstract class; extending it is
  framework-internal, while addons return `Done`, `Wait`, `NextPage`, `Ask` or
  `Fail`. Attempt errors retain exception types and causes and, like stacktraces,
  require run-operator access. Run-level errors retain their writer gate.
  Workflows schema revision 25 requires `rebac sync`. Extraction acquisition
  exposes `text_part` instead of `_text_part`.
- Integrate locks: `bridge_lock_key` and the module-level lock forwarders are
  removed with `integrate/locks.py`. Use `Integration.sync_lock_key`,
  `sync_lock`, `sync_is_locked`, `live_session_host_lock_key` and
  `session_is_hosted`. `Bridge.admit_due_sync` decides from the scheduler's
  already-locked row, with one row lock. A fresh or declined admission claims
  the poll interval; stale queued recovery retains its claim. Declined manual
  admission still writes nothing.
- Integrate mapping upgrades: `StreamDefinition.mapping_version` declares the
  mapping revision; a real increase opens one baseline generation, preserving
  links and resetting the cursor. `SyncStream.mapping_version` is nullable with
  no default: an unknown version is initialized under the integration lock from
  the minimum applied `RecordLink.mapping_version` (`applied_at IS NOT NULL`), or
  the declared version when there are no applied links. Never-applied observations,
  quarantines and pinned links do not lower the seed. Deploying streams whose
  applied links are already current preserves progress and closed snapshots; an
  older applied link triggers exactly one replay.
  Projects adding this column must generate a nullable `AddField` with no default
  so existing streams start unknown. Hosts retaining the earlier column addition
  need `AlterField` to `PositiveIntegerField(null=True, blank=True)`, removing
  `default=1`. That alteration preserves existing numeric values; it does not
  undo an earlier migration's version-1 seed. No per-host link backfill is needed
  for unknown versions. Already recorded versions are preserved, including on
  rollback. Adapters stamp record evidence with their
  declared version, independently of the stream's recorded maximum.
- Integrate progress and OAuth: `BridgeProgressReporter`, `current_bridge_progress`
  and `LiveSession(reporter=)` / `.reporter` are removed. Nested sync code uses
  `current_progress_bridge().report_progress`; `bridge_progress_context` becomes
  `progress_bridge_context`. `ExternalAccount.account_label` owns its display
  fallback; `provider_*` properties now raise for a missing required OAuth client
  instead of returning empty strings. The typed OAuth protocol calls
  `OAuthClient.discover_endpoints` directly; the duplicate OIDC `ensure_endpoints`
  override and parameter-coercion helpers are removed (the base protocol method
  remains). `HTTP_TIMEOUT_SECONDS` is owned by `integrate.http`.
  `HttpClient.get_json` owns JSON GET. OAuth's `oauth_get_json` composes its
  outbound headers and private-provider policy for discovery and userinfo;
  the obsolete private helper and `USERINFO_FAILED` code are removed. Discovery
  translates failures to its coded errors; userinfo remains best-effort.
- GraphQL: `line_metadata` replaces `_line_metadata`; generic adapters call the
  base model's change, deletion and redaction contracts. `AngeeManager.admit_view_as`
  declares a refusing default; IAM's manager owns admission. Record-reference
  filter targets come from `accepted_target_models` without a content-type
  lookup during expression construction. Relation resolvers use base's ambient
  read and ordinary-prefetch owners; actorless fallback does not reuse an
  evaluated actor-bound cache.
  SQL relation guards resolve scopes lazily at compilation, keeping declaration
  and optimizer probes query-free. `angee.graphql.testing.capture_broadcasts`
  captures committed change-feed payloads through the public test seam; its
  context must include the delivering commit.
- Tags: readable extension fields no longer imply filter or group axes.
  Consumers must declare `hasura_filterable_fields` and `hasura_groupable_fields`
  explicitly for each extension field they expose on those query axes.
- Web: imperative TanStack reads use `query` / `infiniteQuery` (react-query
  >= 5.102); `readSharedIdentity` owns the shared static identity read. ACP chat
  removes runtime dispatch props/context and the retired `@angee/agents/chat`,
  `AgentChatProvider` and `useAgentChatContext` exports. `AgentChatTarget.runtime_class`
  is removed from GraphQL; the agent model's runtime implementation remains.
  `AgentChat` incorporates its former `AcpAgentChat` wrapper and drops the
  non-lazy boundary. The detail Chat tab distinguishes loading, errors and
  unavailable chat; roster selection falls back when the picked agent stops.
  Provisioning reads workspace status directly and uses `ErrorBanner`'s null
  state. `ActionFormDialog` enforces required static/dynamic definition fields,
  binds missing-field errors and disables incomplete submission by composing
  `MutationDialog`'s `requiredDialogErrors`. The shared test harness supplies
  zero tooltip delay; hover assertions are synchronous after `mouseEnter`.
- Native embeddings: `InferenceModel.embed` requires an approved model for the
  requested use,
  composes native OpenAI/Ollama embedding bindings and validates batch shape and
  consistent dimensions, recording the size through `embedding_dimensions`.
  SDK client lifetime is shared with chat; discovery records embedding
  capabilities. `knowledge_embedding` and `knowledge_graph_extraction` are
  deployment approval roles for embedding and chat models, respectively.
- Pgvector retrieval: `angee.knowledge_graph_pgvector` implements permission-scoped
  PostgreSQL passage retrieval selected by `Vault.retrieval_class = "pgvector"`.
  Vaults configure `embedding_model`, optional `extraction_model` and
  `graph_entity_kinds`; composed host migrations add these fields and the
  `Passage`, `PassageEmbedding`, `Entity`, `EntityMention` and `EntityEdge` models
  with their constraints/indexes. Provisioning prepares `vector` and `pg_trgm`;
  activating/searching the backend on SQLite is refused.
- Retrieval indexing preserves unchanged passage identity, heading paths and
  exclusive source offsets. Commit-triggered embedding jobs and bounded
  reconcilers fence concurrent work, keep provider calls outside transactions
  and recheck source/model fingerprints before persisting. Search combines
  exact cosine similarity, PostgreSQL full-text ranking and one-hop page links
  using reciprocal rank fusion. Every arm scopes readable live evidence before
  ranking; vectors must be finite and nonzero, and model failures are explicit.
  `search_pages` retains page results;
  GraphQL/MCP `search_passages` adds passage evidence, and `related_pages` uses
  page centroids and links without embedding a query.
- Optional local graph RAG extracts typed entities and relationships from
  passage evidence through the approved inference owner. Evidence and both
  endpoints are permission-filtered before bounded traversal and personalized
  PageRank; graph evidence contributes another fusion arm. Disabling extraction
  immediately removes that arm; stale source/configuration evidence is excluded.
  Global summaries and thematic graph search are outside this capability.
- `knowledge_retrieval_eval` accepts YAML/JSON golden cases, an actor and vaults;
  it reports recall@10 and MRR overall and by factoid/multi-hop category across
  vector, lexical, hybrid, hybrid+G0 and hybrid+G1 rankings. It shares production
  ranking, resolves titles under the actor and does not backfill or mutate the
  index. The bundled synthetic corpus is a starter, not a measured quality claim.
- Dependencies: base requires Pydantic >= 2.14 and imports its public `MISSING`;
  agents requires pydantic-ai-slim >= 2.60 and the OpenAI addon >= 2.66 for native
  compatible-provider embeddings. The optional pgvector addon adds agents, jobs
  and MCP dependencies plus `pgvector>=0.5.1,<0.6`,
  `semantic-text-splitter>=0.33,<0.34`, `networkx>=3.7,<4`, `scipy>=1.16,<2` and
  `pyyaml>=6,<7`. Refresh project locks/environments and regenerate composed
  schemas and clients when upgrading these contracts.
- Tests and CI: installed-model registry restoration and its ordered monkeypatch
  fixture live in `base.testing.fixtures`, shared by framework and resource tests.
  Test module/timing names describe their subjects; obsolete timing entries are
  removed. Both PostgreSQL services in `reusable-checks.yml` use
  `pgvector/pgvector:pg17`, installing `vector` in host and template databases
  before composition/tests. Readiness tests cover native and composed databases.

## Unreleased — domain and capability owners on their rows, managers and querysets

- Storage: `FileManager.ingest_bytes`/`ingest_stream` (and `PartCarrier.retain`)
  return `(row, created)`, as `get_or_create` does. Metadata merge, placement,
  dedup reach and `purge_if_unretained` live on `File`; prune, trash and purge
  selections on the folder and file querysets. Extraction retention locks its
  lineage, then its source and carrier files in one key-ordered
  `FOR NO KEY UPDATE` read, then message parts. Mounts provision through
  `MountManager.provision`; iPhone backups close their backend after a sync.
- Integrate: `Bridge.request_sync(*, now, persist) -> bool` sends an admitted
  sync and `Integration.request_sync` fans out; `angee.integrate.queue` and its
  `queue_bridge_sync` are removed. `Source.complete_sync`,
  `Integration.preview_push`, `Integration.load_connection_credential`,
  `RecordLink.resolve_conflict` and the stream/absence querysets own their
  rules. Credential refresh runs behind a blocking fence and refuses to run
  inside a transaction (`ensure_fresh` raises `RuntimeError` there), and a forced
  refresh of an inactive credential is refused (`ValueError`; the admin
  mutation answers "reconnect it"). Authlib's `prepare_grant_uri` builds the
  authorization URL without a client session or secret and omits an empty
  `scope`. `OAuthClient.discover_endpoints(*, persist=False)` saves what it
  discovers when asked.
- Messaging: `angee.messaging.connect` is removed. Pairing verbs live on
  `Channel` (`pairing`, `resume_pairing`, `submit_pairing_password`,
  `skip_pairing_password`, `reset_pairing`, `disconnect_pairing`) and
  `ChannelManager.resume_or_create_pairing`; `PairingActionError` moves to
  `messaging/backends.py`. `Message.reserve_delivery`, delivery limits in
  `messaging/constants.py`, `Channel.outbound_sender` and
  `ChannelQuerySet.outbound_email` (IMAP admitted when configured),
  `ChannelWebform.submit_webform`, `MessageSubtypeManager.resolve` and
  `PartManager.attach_file`. IMAP credential refusals answer `VALIDATION`
  instead of `BAD_USER_INPUT`. The pairing GraphQL names are unchanged
  (`disconnect_channel` → `Channel.disconnect_pairing`, `reset_channel_pairing` →
  `Channel.reset_pairing`, and so on), and the owner lock is
  `FOR NO KEY UPDATE`. Projects declares the `activity_done` subtype as a master
  resource row: stacks run `resources load`.
- Posts: `MessagePublic` owns the public payload, provider moderation and
  `PROVIDER_TRASH_REASON`; `PostMetricsManager.reply_counts`.
- Agents: `angee.agents.deployments` and `agents/skills.py` are removed
  (`InferenceDeploymentIdentity` lives in `agents.models`; `Skill.parse_manifest`
  replaces `parse_skill_meta`). The built-in MCP server and catalogue are
  `MCPServerManager.builtin` and `MCPToolManager.sync_builtin`. Provisioning
  verbs take a saved `Agent`, return their message and raise
  `ProvisioningError`. Hand-written built-in MCP tools declare
  `meta=ACTOR_EXECUTION_META`; a tool without it fails closed.
  `InstallResult.reconciliation_pending` reports a failed catalogue refresh.
  A nested `OperatorTransportProvider` passes through. The actor-tool check is
  `angee.mcp.graphql.require_actor_tool`; `RESOURCE_READER_TOOL_TAG` lives in
  `angee.mcp.tool_tags`.
- Domains: `Decision.decide`/`withdraw` are row verbs. `Currency.convert` refuses
  non-finite or non-positive operands. Portfolio health is one `Health` enum and
  one GraphQL name; `Update` saves under its target lock and repairs health on
  delete; `Update` rows do not merge (`MergePolicy.BLOCK`). Topic keys normalize
  once (`proposals.validators.normalize_topic_key`).
  Donor querysets are separately named managers (`Thread.spaces`, `Task.work`).
  Triage tasks are audited as `work.task.capture_triage` (was
  `intake.need.create_triage_task`); chatter wakes as `work.chatter.wake`.
- Workflows: the run row owns its state. `WorkflowRun.advance` settles, plans
  and writes status; `Runner` keeps the tick, dispatch and failure
  classification and hands classified failures to `WorkflowRun.fail_advance`
  (`AttemptRecord`, `isolate_failure`). `WorkflowRun.admit_subject`, `interrupt`
  and `cancel_owned_work` are the held-run verbs managers compose.
  `StepRun.wake`/`redispatch`/`reap` report whether to replan. `reopen()` no
  longer replans; callers advance through the runner.
- Parties: `Handle.resolve`, `Party.apply_identity`, `PartyManager.ingest_connections`
  (`parties.connections` keeps only its parsed value types),
  `CircleQuerySet.memberships`, `PartyQuerySet.circle_members_prefetch`,
  `Party.circle_names()` and the GraphQL
  `merge_scalar_fields` on PartyType and PersonType, which the merge page reads.
- Tests: PostgreSQL lock races share `tests/lock_waits.py`.
- Consumers: arp, bridges, odoo and phrogg companions move to these owners.

## Unreleased — one database, base-owned observation and locks, model-owned lines and service users

- One database is the contract. `transaction.atomic()` and `on_commit()` are
  bare in owner verbs; an alias that Django or a library passes into an
  override or hook (`save(using=)`, signal `using`) passes through unchanged.
  System check `angee.E050` requires exactly the `default` database alias and
  empty `DATABASE_ROUTERS`; the static placement test is retired. The owner and
  helper sweeps are complete under the native-hook pass-through rule above.
- Locks: `angee.jobs.locks` moves to `angee.base.locks` with unchanged names
  (`task_lock`, `LockKey`, `record_lock_key`, `task_lock_is_held`,
  `task_locks_are_cross_process`). `task_lock(key, blocking=True)` waits and
  then adopts; on PostgreSQL it refuses a key the same session already holds,
  as the local backend does.
- Observation: write observation moves from `angee.graphql.publishing` to
  `angee.base.signals` (`ModelChange`, `change_observed`, `change_published`,
  `publish_change`, `mute_changes`, `connect_observers`). GraphQL keeps only
  the transport adapter, which fires for models with a subscription feed.
  `change_observed` receivers fail the write; `change_published` observers stay
  robust. `ChangePayload` drops `instance`; the unread ingestion mark
  (`during_ingestion`, `publication_ingestion_context`,
  `angee.integrate.sync.bridge_sync_context`) is removed.
- `change_related_records()` returns `angee.base.refs.RecordRef` values; the
  hook owns any `record_view_refs` widening. `ChangeRelatedRecord.for_records`
  is removed.
- Lines: `AngeeModel.replace_lines(field, rows, *, position_field, replace,
  permission="write")` owns line writes with native validation, temporary
  fractional ranks, row locks and the parent's model-owned `lock_subject()`.
  It always checks the parent permission; a GraphQL nested insert names
  `permission="create"`. `AngeeModel.line_relation` refuses reverse relations
  and other non-columns, at build time for `HasuraLines.writable`. Line writes
  are audited as `base.replace_lines` (was `graphql.hasura.save.lines`).
  `InputExtensionsMixin.pop_input_extensions` is the one input split.
  `FractionalRankField.get_temporary_ranks` takes no `using`.
- IAM: Agent and Workflow compose `ServiceUserMixin`; `UserManager` owns
  `ensure_service_user`, `create_user_from_seed` and `get_for_session`, and
  `UserQuerySet` owns `directory`, `colleagues` and `view_as_queryset`.
  System check `angee.iam.E002` refuses a participant without its `user`
  one-to-one. `angee.iam.service_users` and iam's `ROLE_SUFFIX`/`is_role_type`
  are removed (use `rebac.roles`). The OIDC link and OAuth connect reloads are
  audited as `iam.session`.
- Integrate declares `ANGEE_OIDC_DISCOVERY_TTL` (key unchanged). `runserver`
  closes its preflight connections before serving. FormSpec field annotations
  are one `$defs` entry.
- Consumers: arp, bridges and odoo re-import `angee.base.locks`,
  `angee.base.signals.publish_change` and `RecordRef` hooks.

## Unreleased — run interrupts, identity sharing, annotation and delivery expiry

- Workflows: `interrupted` joins `done`, `error` and `canceled` as a native run
  fallback outcome. A parent must route every frozen child outcome, so a parent
  that awaits a child fails `Definition.check` until it routes `interrupted`;
  frozen published versions keep their contract until republished.
- Parties: Organization now declares `read_private` and gates `notes`,
  `first_met_note` and `handle_count` behind it, as Party and Person do.
  Statement sources and identity readers read the Organization without them.
- Parties: `identity_reader` on the canonical Party shares its basic identity;
  the Person or Organization row reads the grant through its `party` link. It
  lends no private fields, handles or related subject records. Grant it on the
  Party: the MTI children declare no share surface. Handle `read` now derives
  from `read_granted`; the sender Handle stays directory data, and a message's
  reader takes its sender from `Message.source_header_values`.
- Tags on messaging threads and messages are governed by `annotate`, not
  `write`. The channel's grantable `annotator` relation allows tag changes on
  readable conversations without content-edit access; withholding and trash
  still apply.
- Ollama: SDK retries are disabled (`max_retries=0`). Callers own retries within
  their execution budget.
- Workflows: execution messages carry Celery expiry anchored to the database
  `dispatched_at`: the whole redelivery allowance
  (`ANGEE_WORKFLOW_MAX_DISPATCHES` recovery intervals) plus one interval.
  Replacement admission stays at 60 s. Workers are assumed to run at most 45 s
  ahead of the database clock.
- Agents: TypeSafe's SDK is the framework's decision-inference owner.
  `angee-agents` depends on `typesafe-sdk`, and the public `decide` contract of
  `InferenceBackend`, `InferenceProvider` and `InferenceModel` takes its
  `Content` and `Question` types and returns its `SystemOneResponse`. The Ollama
  backend answers through System One.
- Integrate: `Bridge` replaces `next_subscription_refresh_at` with `live_retry_at`
  and `live_retry_attempts`: a transient live-session failure defers the
  reconciler's restart by a doubling backoff instead of latching the bridge for
  repair. Projects author the host migrations for every concrete bridge
  (messaging channels, party directories, VCS bridges, Notion connections and
  the personal-messaging bridges).
- Agents: `angee-agents` now requires `pydantic-ai-slim>=2.60`. Inference
  retries classify failures through pydantic-ai's typed provider errors
  (`ModelConnectionError`, `ModelRateLimitError`, `ModelServerError`,
  `ModelUnavailableError`), which that release introduced; projects relock to
  pick up the floor.
- Agents: `InferenceModelUse.DECISION` is a new model use. Projects author the
  `AlterField` migration for `InferenceModel.model_use` before
  `makemigrations --check` passes.

## Unreleased — record access threads no database alias

- `AngeeModel.lock_for_record_access()` takes no `using` argument: an override
  drops it and locks its prerequisite rows through their managers. The
  `record_access_revoked` signal no longer sends `using`.

## Unreleased — django-zed-rebac 0.32

- In 0.32.2, frozen permission id sets compile with Django's compact subquery
  aliases, including recursive role helpers. This removes the repeated full-table
  names introduced in 0.32.0 while preserving id-set sharing and statement counts.
  SQL-text and planner-memory ceilings follow the measured reduction; content-hash
  id-set names remain.

- In 0.32.1, cross-row validation retains queryset-level bypass authority instead
  of losing it during save admission. Instance sudo audit deduplication follows
  transaction/savepoint rollback, so a rolled-back audit cannot suppress the next
  committed bypass entry.

- The base addon requires `django-zed-rebac>=0.32.2,<0.33` (GraphQL its
  `strawberry-django` extra, the dev group its `caveats` extra); the engine now
  requires `django-cte>=5.0.1,<5.1` (locked at the tested 5.0.1).
- Equal permission id sets across embedded SELECT scopes share one outer
  `WITH RECURSIVE`. The timeline opts both plain statement roots in through
  `rebac.share_id_sets`; each read remains one statement. Differently bound
  templates and writes retain nested definitions. Parametric embeddings use one
  application-clock instant per outer SELECT compilation.
- The library ships only its local backend: `rebac.Backend`, `SpiceDBBackend`,
  the `REBAC_SPICEDB_*` settings, `PermissionEvaluator.accessible()` and
  `RebacManager.raw()` are gone (`LocalBackend.accessible()` and the queryset's
  `raw()` stay). Base autoconfig no longer sets `REBAC_BACKEND`; the library's
  default selects the local backend.
- An actor-scoped read compiles to one actor-independent statement: arrows,
  subject sets and memberships are predicates (each id set one CTE), not reads
  decided beforehand. A scoped read is its revision witness plus one statement,
  and a fetched page adds one decision of its gated fields per distinct
  permission over the fetched ids.
- Inside a request's evaluator scope, a witness statement decides whether the
  actor holds a permission's constant arms (`admin->member`). An administrator
  then reads a statement of those arms alone. The answer is kept per request and
  database alias for a type none of whose decisions reads a model column, as the
  compiler's dependency graph decides; a type whose policy follows an arrow or
  subject set to a model-backed relation (here the field-backed
  `auth/user#person`) is decided again at each read. Each actor pays one witness
  per distinct arm per request on the console reads, and a member's statement
  leaves out the arms it does not hold. On the composed test host the admin
  transcript is 32 statements and 129 KB (0.30: 35 and 85 KB), the member's 32
  and 2,593 KB (0.30: 250 and 2,505 KB). The console ceilings and the statement
  pins are re-measured.
- Known limit: a statement materializes the id sets it reaches without the
  outer row restriction, so on SQLite a member's parts read of one message
  scans the thread, message, channel and integration tables beside its index
  seek on that message's parts; an administrator's read, of the constant arms
  alone, seeks only them.
- A related manager reads with its source instance's pinned actor (never its
  sudo pin) instead of the ambient actor, and `iterator()` streams chunk by
  chunk. A row list loaded for one actor and reused under another actor's
  context returns the first actor's relations; load the rows for that actor.
  That actor survives `system_context()`, so system work on an actor-bound row
  reads its relations through `<related>.system_context(reason=...)`;
  `Runner.advance` is the reference.
- REBAC's `relation_actor()` answers no actor inside `system_context()`, where
  0.30 answered the ambient actor. `held_permissions`, `permission_annotations`
  and `permissions_field` decide for the ambient actor they stamp, so a verb's
  admission inside a system block still sees that actor's own rights;
  `permission_expression(queryset, name)` follows the queryset's relation actor
  and projects nothing there unless the queryset is pinned.
- A queryset `sudo()` or `system_context()` entry writes its audit row at least
  once per actor and evaluator scope, however many querysets derive from it; a
  row in a transaction that rolls back does not count. An embedded one is
  audited when its enclosing statement executes, so its audit row follows that
  statement.
- Follow-up for REBAC 0.31.6: a `<related>.system_context(reason=...)` entry
  opened inside a `system_context()` block with the same reason is an entry of
  its own, so `Runner.advance` writes two `workflows.advance` rows and the map
  concurrency test bounds the settling item at 101 statements; the library is to
  fold it into the block's row. A queryset built inside a block and embedded
  twice in one statement (two `Subquery` uses) writes two rows; the release is
  to derive that capture entry from the block, so one block gives one entry.
  Outside an evaluator scope an entry is audited once per actor for its life;
  the same release is to audit it once per top-level operation there.
- GraphQL permission projections (`permissions_field`, `held_permissions`,
  `permission_expression` filter expressions) and `Membership.with_can_read`
  compose REBAC's native `permission_expression` instead of a correlated scoped
  `EXISTS`. Verb eligibility projections that combine a permission with row
  blockers keep their aggregate-scoped subquery, so hidden blocker facts stay
  inside it.
- Change-subscription payloads decide their changed gated fields through
  REBAC's batched field visibility: one statement per distinct
  `read__<field>` permission instead of one point check per field. A
  depth-uncertain field is redacted instead of raising.

## Unreleased — scalar foreign-key public ids

- `public_id_field("relation", nullable=False)` (`angee.graphql.ids`) projects a
  primary-key foreign key as a `PublicID` from the row's stored key, without
  loading or authorizing the target. `nullable` decides the GraphQL type; schema
  build refuses any other field and an annotation that disagrees with it.
  `actor_scoped_public_id` stays the owner when target readability must redact
  the reference. The `knowledge`, `storage_integrate` and `dashboards` schemas
  declare it in place of their hand-written resolvers.

## Unreleased — one page bound, reader batches and loading labels

Consumer-facing renames and removals, each with its replacement.

- GraphQL: `WorkflowRunType.graph_steps` is `graph_step_runs`; clients select
  the new field.
- `require_rebac_queryset(model, actor=None)` reads nothing, whatever the
  ambient actor or system context. Omit `actor` for REBAC's ambient scope; pass
  an actor to pin it.
- `ThreadedModelMixin.thread_attachment_role` is deleted; read
  `Thread.Kind.CHATTER` for thread classification. Record transcript methods
  continue to accept `role="chatter"`.
- A related container declares `relatedCount: { models }` (was `count: { id,
  models }`); its container id is the server related count id.
- Loading owners take `loadingLabel`: `RecordHeader`, `Combobox.Status`,
  `PaneRowsSkeleton` and `SkeletonStatus` (was `label`), `DetailSurface` and
  `MetricStrip` (was `loadingMessage`), and `LoadingPanel` (was `message`).
- `useStorageActionRun` is deleted; storage verbs settle through
  `useBusyRun().settle(action, fallback, failureTitle?)`.
- `GROUP_ROWS_MAX_LIMIT` is deleted; `angee.base.pagination.MAX_PAGE_SIZE` is the
  one page bound. An explicit page size outside it (group rows' `limit`, inbox
  pages, provenance history) is refused as `BAD_USER_INPUT` through
  `valid_page_size`; first-N reads (timeline, removed tasks, people search,
  answered decisions, record runs) clamp to it.
- `angee.graphql.E003` (the in-memory channel layer beside a Celery broker) runs
  only for the serving commands (`serve`, `runserver`, plain `check`) through
  `SERVING_TAG`; build and data commands no longer meet it.

## Unreleased — the inbox reads conversations without record chatter

- `messaging/thread` has two read extension points. `read_granted` takes grants
  that hold for any conversation (channel, owner, shares, identity rule, admins,
  bound projects, selected groups); `chatter_read` takes a record's read of its
  own chatter thread (projects' `record_project` and `record_task`, knowledge's
  `record_page`). `read` unions both; the new `read_inbox` is `read_granted` alone.
  `messaging/message#read_inbox` withholds and keeps exactly as `read` does over
  the thread's `read_inbox`; message `read_granted` now holds only the message's
  own channel and share grants.
- `ThreadQuerySet.inbox()` and `MessageQuerySet.inbox()` select `read_inbox`, so
  every inbox read (results, groups, counts, search, navigator, transcript, feed
  and revalidation, the generic `threads` and `messages` lists) stops compiling the
  chatter arms. The inbox excludes record chatter, so its answers are unchanged.
  A verb that needs another action selects it after `inbox()`.
- A fragment that unions an arm straight into a thread or message `read` or
  `read_inbox` is refused by the security check `messaging.E003`. Consumers move a
  chatter-filtered thread arm from `read_granted` to `chatter_read`; grants for any
  conversation stay on `read_granted`.
- Operators re-sync the permission schema (`rebac sync`, which provision runs):
  messaging revision 23 (it also adds `messaging/part#read_inbox`, through which
  the inbox lists a part of a readable message), the projects fragment 9 and the
  knowledge fragment 3; a source host also syncs the `tests.extcontrib` fragment 9.
  Move every stored REBAC override on a thread or message `read` or `read_inbox`
  to that definition's `read_granted`, which both reads take. While one remains,
  or the store is not yet synced, the inbox reads threads, messages and their
  parts under `read` (`purpose_read_holds`): correct, without the narrower
  statement.

## Unreleased — dead subsystems removed with their schema

Each removal below changes composed models. A project removes the storage in its
own native migration history. No framework addon or consumer reads these facts.

- **Extraction correction.** The decision-backed correction writer and
  everything only it fed are removed: `ExtractionManager.prepare_correction_binding`,
  `revise_from_decision` and `reviewed_correction_authority`, `CorrectionBinding`,
  `CorrectionRef`, the outcome's `corrections` list with its readers
  (`Extraction.corrections`, `fact_correction`, `retained_corrections`,
  `reviewed_facts`), the helpers only the correction path read
  (`Extraction.reference` with its `ExtractionRef` value, `failed_at_inference`
  and `pointers.fact_pointers`), and the `Extraction.correction_decision`
  foreign key.
  Nothing called the writer, so no revision holds a correction; retained
  outcomes may still carry an empty `corrections` list that nothing reads.
  `Extraction.fact_authority` reports `source` or `unverified`. A project
  composing `angee.extraction` removes the column with
  `RemoveField(model_name="extraction", name="correction_decision")` in its
  `extraction` history; the drop guard admits the autodetected removal while
  the column is null on every row.
- **Notification delivery states.** No worker ever advanced or failed a
  notification, so its delivery lifecycle and diagnostics are removed:
  `ThreadNotification.NotificationStatus`, `notification_status`,
  `failure_type`, `failure_reason`, the `ix_thread_notification_pending` and
  `ix_thread_notification_failed` partial indexes,
  `ThreadNotificationManager.mark_failed`, `mark_failed_for_message` and
  `error_count_for_record`, and the queryset's `delivery_errors` with its
  `DELIVERY_ERROR_STATUSES`. GraphQL drops the three fields from both
  notification types and the `notification_status` filter field on
  `thread_notifications`, and the record chatter state drops `message_has_error`
  and `message_has_error_counter`; clients stop selecting them. A project composing
  `angee.messaging` removes the two indexes and three columns (`RemoveIndex` and
  `RemoveField` on `messaging.threadnotification`); the drop guard admits the
  autodetected removal while every row holds `ready` and empty failure text.
- **Intake channel triggers.** Channel intake offered `reaction`, `mention`
  and `command` beside `all_messages`; none of the three ever captured a
  message. They go with `ChannelIntake.IntakeTrigger` and the `intake_trigger`
  field, since its one remaining value carries no fact: a channel with an
  `intake_queue` captures every ingested message. GraphQL drops
  `ChannelType.intake_trigger` with its update input and its filter, sort and
  group axes, and the demo channel row drops the key. A project composing
  `angee.intake` first clears `intake_queue` on channels whose stored trigger
  is `reaction`, `mention` or `command`, so they keep capturing nothing, and
  flushes deferred foreign-key checks (`connection.check_constraints()`); then,
  in the same `messaging` migration (the field folds into the channel table), it
  removes the column with `RemoveField(model_name="channel", name="intake_trigger")`.
  The drop guard refuses the autodetected removal while any row holds a retired
  value.

## Unreleased — jj workspace slots in the templates

- The `src` workspace template takes `slot_mode` (`worktree`, the default, or
  `jj`) as the mode of its three code slots, so a stack can cut them as jj
  workspaces of the shared source caches. The work-state slot still names no
  mode: the stack's `vcs` decides it, and `ws sync-base` and `ws push` skip it.
- `stacks/dev` takes `vcs` (`git`, the default, or `jj`), rendered as the
  manifest's `vcs`, and `slot_mode`, rendered into `workspace_defaults` for
  `workspaces/src`. The defaults render neither key, so a stack that sets
  neither renders as before. `stacks/local` declares no workspace and takes
  neither. [Templates](templates/README.md#cut-workspace-slots-as-jj-workspaces)
  has the requirements and update procedure: angee 0.26.0 applies `vcs` while
  pinning existing unspecified-slot modes; angee 0.25.0 requires the documented
  manual transition.
- The `src` workspace's `AGENTS.md` no longer says the operator does not manage
  jj. It tells a slot the operator cut as a jj workspace by its `.jj`, sends
  agents to `angee ws create` only when the stack's `workspace_defaults` sets
  `slot_mode: jj`, and carries the agent contract for a jj slot: write through
  jj only, never rewrite commits a pushed bookmark or the parent ref reaches by
  hand, never pass `--ignore-immutable`, sync through `ws sync-base`, publish
  through `ws source publish` or `ws push`, and files jj will not snapshot
  block both. An existing workspace picks it up on `angee ws update`.

## Unreleased — addon distribution metadata

- Each addon declares native package metadata and requirements in its own
  `pyproject.toml`, with one `angee.addons` entry point. Capability tables remain
  package data. The repository root is a uv workspace and metadata-only collection.
- Dependency installation, explicit operator `compose`, and Python archive
  builds are separate operations. Native migration history remains reviewed,
  committed project source.
- Framework and addon wheel publication targets the configured private Python
  index because declared dependencies include pinned fork URLs.

The unreleased sections describe the current 3.0 framework cohort. Released
and dated sections below preserve their historical contracts.

## Unreleased — foundation and composition (breaking; 3.0)

- **The `angee.base` foundation addon lives under `src/angee/base/`.** Models, mixins, fields,
  managers, querysets, indexes, validators, identity and permission integration
  belong to that addon. The frozen historical REBAC helper is removed. Existing databases
  must first pass through compatible code that still supplies these imports and
  `reset_migration_history`; finish migrations and collapse their composed history
  before taking the removal. Update pinned addons too: older messaging bridges
  imported `SourceKind` through `angee.base.mixins`; its public owner is now
  `angee.provenance.statements`. Follow the [upgrade cutoff](docs/composer.md#foundation-and-provenance-upgrade-cutoff).
  The persisted Django app label `base`, tables and content types keep their names.
  Retired migration modules must be absent from tracked project history before
  this upgrade; the cutoff guide owns the required transition.
- Mixed root modules are decomposed by responsibility: `ImplClassField` lives in
  `angee.base.fields.implementation`, implementation configuration in
  `angee.base.implementations`, model defaults in
  `angee.base.models.implementations`, and independent hook resolution in
  `angee.base.hooks`. JSON Schema validation and shared schema contracts belong to
  foundation; workflow schema algebra belongs to workflows. `angee.data` is
  retired: GraphQL owns resource projections, and foundation owns the shared
  FormSpec schema consumed by Python and generated frontend validation.
  The superseded top-level modules and compatibility aliases are removed.
- Generic compilation, component ordering, receipts, migration coordination and
  provisioning belong to published `django-compose`. The project owns native
  `settings.py`, `settings.yaml` and `manage.py`; `angee.base.conf` supplies Angee
  defaults. The in-tree compiler and manifest/dependency compiler are removed.
- Jobs/Celery and web builds have optional addon owners. `angee.server` owns HTTP
  policy; base owns reusable Django primitives. Capability adapters contribute
  through native compiler contracts. Stack templates can omit Celery services
  with `enable_celery=false`, independently of app activation.
- Provenance lives entirely in the `angee.provenance` addon. Context, evidence,
  history and statements leave the model foundation; callers import their addon
  owners and explicitly opt into captured managers. The native Django capture
  engine is separate from the `provenance.contrib.angee` permission and replay
  adapters. HTTP, task, command and test boundaries are installed by the addon.
  GraphQL hosts without provenance retain native CRUD and expose no creation
  idempotency argument. See the [addon contract](src/angee/provenance/README.md).
- Model references follow Django's explicit model-package exports:
  `RecordRefMixin` and `DerivedFrom` are imported from
  `angee.base.models.refs` and `angee.base.models.derived`;
  reference discovery and deletion hooks live in `angee.base.models.refs`.
  `angee.base.refs` owns pointer identities and `RetainedGenericRelation`, with
  historical migration imports handled by the upgrade cutoff. Test
  callers use `rebac.testing.install_schema(..., backend=...)` directly instead
  of the removed `angee.testing.permissions.install_permission_schema` wrapper.
- One spelling of ownership: `OwnerMixin.owner` is the column and a relation named
  `owner` is that column (`angee.E045`). `AgentSession.owner` is `user`,
  `parties.Handle.owner` is `controller` (GraphQL `AgentSessionType.user`,
  `HandleType.controller`); `Integration.owner` and `WebhookSubscription.owner` are
  nullable `retained_set_null`; `owner` lands on `Party`, `Folder`, `Circle`,
  `Workflow` and `ExternalAccount` (the external-account `#owner` tuples fold into the
  column). Each addon contributes its cutover through `compose_migrations/<label>/`;
  Django project history retains the materialized migration.
- `client_creation_key` is `idempotency_key` on every create argument and on the
  GraphQL wire; the conflict error keeps its code. A changeset claim owns create
  replay, so a kept database retires the stored creation keys through declared
  cutovers: `retire_creation_keys` in dashboards, knowledge, messaging and projects
  (with `ProjectSetupReceipt`), proposals `retire_clarification_keys` and provenance
  `retire_idempotency_key`. Intake retires `Need.original_task`; posts
  `single_scope_quota` deletes the legacy and spender-less quota rows the required
  `integration` and `scope` cannot hold.
- Workflows: extension points (`workflows.workflowextension` resources add steps to
  a published workflow at `after_<node>` / `before_<node>`), `blocks` tokens with
  `WorkflowRun.objects.blocking(record, action)` evaluated as policy, blocking runs,
  `reap_interrupted()`, page references on decisions.
- Decisions on records; a record call may name required arguments (binding is the
  check).
- One provenance surface: the `record#activity` container and the facts line
  (`context_fields`), `attentionColumn`, lock marks for redacted fields, the Sources
  aside with the provider `source_url` hook; see the `@angee/ui` changeset.
- `FileType.permissions` (verbs contributed to `storage.File#actions` gate on it).

## Unreleased — sync provenance and native history (breaking; 3.0)

The retired names and their owners are listed below; the upgrade path for a
stack that keeps its database follows the [upgrade cutoff](docs/composer.md#foundation-and-provenance-upgrade-cutoff) (a stack with re-importable data starts a fresh database).

- A record's facts are statements: who asserted a value, from what evidence,
  through which link. `StatementsMixin` and `Aspect` (`angee.provenance.statements`)
  declare them, `StatementManager` resolves the winner, and every write runs
  under a provenance changeset. Parties, circles and spaces memberships,
  addresses and relationships carry statements instead of `source` columns.
- django-reversion is retired. `RevisionMixin`, `revisioned_fields`,
  `angee.graphql.revisions` and each resource's `<resource>_revisions` root are
  removed, and every stored revision is dropped by ruling. Models keep native
  history; provenance serves it through `history(model, id)` and
  `revert_changeset`, and shows it as the form's History tab.
- Parties: `PartyHandle`, `MergeVeto`, `LinkSource`, `ScoredLinkMixin` and the
  CardDAV columns on `Party` are folded into statements and record links, then
  retired by a declared chain that preflights every refusal before it drops.
  `Party.merge_into` and `PartyManager.merge` give way to the shared record
  merge (`angee.base.models.merge`).
- Integrate: `RecordRevision` and `SyncDiscrepancy` are retired. A link's
  observations are its native history and a sync failure is a state of its link
  (`SyncFailure`, `LinkStatus.FAILED`); `SyncStream.authoritative` marks a
  system of record.
- Removed ahead of the 0.4.0 window they were promised (ruling 2026-10-18):
  the `DerivedFromRelation` alias of `angee.base.refs.RetainedGenericRelation`
  and `@angee/ui`'s `RevisionsTab`.
- GraphQL removals: `confirm_party_handle`, `dismiss_party_handle`, `veto_merge`,
  `duplicate_party_candidates`, `Party.party_handles`, `Person.folder`, the
  `source` field on circle members, relationships and space memberships,
  `resolve_sync_discrepancy`, `retry_sync_discrepancy`,
  `SyncStream.open_discrepancy_count` and the record link hash bases.

## Unreleased — native permission integration

- Permission integration uses native `django-zed-rebac` managers, queryset gates,
  schema checks and GraphQL extensions. Owning addon requirements and the native
  lockfile identify the reviewed dependency; generated addon dependency groups
  and the `angee build` repair step are removed.
- Since 0.27.1, read guards refuse filtering or ordering
  on a gated field under an actor; filters and sorts over a gated field use the
  queryset's `readable(field)`, and Angee's `gated_field_expression` is removed.
- IAM declares its deliberate disclosures in Zed: filtered constants on the
  account's own `is_active` and `is_staff` back `active_account` and
  `nonstaff_account`, each within the reach of the sites that use them, which
  pickers, preview and account protection match by primary key. Pickers leave
  inactive accounts out without showing their state; protection counts staff,
  and any account outside the verbs' reach, as protected.
- `AngeeModel.validate_unique` and `validate_constraints` compare against every
  row under a named system context when the row's save would pass its REBAC
  gates (REBAC's `check_save`, decided once per `full_clean`), leaving out the
  fields a saved row's actor may not read; before, an actor-scoped check saw only
  readable rows. `OwnerMixin`'s owner default is held for the checks.
- `AngeeModel.system_queryset` returns a permission-naive default queryset as it
  is, and GraphQL filter expressions take their output fields from it.

## Unreleased — record tasks (breaking; 3.0)

Upgrade steps: see the [upgrade cutoff](docs/composer.md#foundation-and-provenance-upgrade-cutoff).

- Record activities are record tasks: a `projects.Task` whose `subject` is a
  record's chatter attachment, typed by `projects.ActivityType` (moved from
  messaging with its public ids). A record task answers to its record alone, in
  the permission schema: a record type takes tasks once its owner declares
  `record_read` and `record_write` on `messaging/thread_attachment`.
- The cutover, `projects:record_tasks`, is irreversible: it converts every
  activity and drops messaging's `ThreadActivity` and `ActivityType` tables,
  holding the task tables' lock throughout. projects refuses the `migrate` run
  that would apply it while activities sit on undeclared record types.
- GraphQL removals: messaging's activity types and nodes, `activity_agenda`, the
  record activity mutations and the activity fields on the record-thread
  payload; `promote_thread_activity_to_task` and `Task.converted_from_activity`.
  Record tasks use `record_tasks`, `schedule_record_task`, `log_record_task`,
  `complete_task(id, feedback)` and `drop_task`.
- Messaging's change-history tab is `messaging.history` (placeholder
  `chatter.history`); the former ids stay as `?chatterTab=` aliases until 0.4.0.
- The composer's drop guard refuses an autodetected `DeleteModel` whose table
  holds rows, except rows the retiring addon's resource files seeded once it
  names the model under `retired_models` in its `pyproject.toml`
  `[tool.angee.resources]`.

## Unreleased — in-process agent sessions

- Integrate feed identity discovery, committed live horizons, quota reply
  reserves and serialized webhook landing with the shared stream and delivery
  owners. Held replies exclude further answers under the comment lock; reply
  hold and delivery settlement remain operator and messaging concerns.
- Publish workflow resource references through the resources ledger. Narrow
  agents can persistently opt out of the generated resource-reader role.
  Administrators own the reader opt-out; `resync_tool_grants` rebuilds every
  agent's membership from its current policy, readiness and runtime.
  Knowledge can ensure role-bound memory pages and create pages through
  vault-scoped GraphQL tools. One canonical `post_delete` teardown removes
  committed bindings and trashes only memory pages no other memory binding uses.
  Binding admission and teardown serialize on the page after the canonical target.
  A re-synced message without a receipt time keeps its stored `received_at`.

- Resource selection follows committed routes and its effective filter scope.
  Bulk actions receive retained `selectedRows` snapshots and explicitly declare
  whether they replace generic delete. Nonselectable views suppress selection in
  render. Held actions read one console `action_selection_limit` and clear settled
  ids for revision-aware reselection. Tags owns the independent record-tag widget.
  Integration models project and enforce `can_connect`, `can_resume` and
  `can_retry_discovery`; discovery owns a saved feed's read-only display name.

- Restore workflow conversations on persisted ACP turns with status-only
  watches, expiring delivery recovery, a deadline starting at claimed-turn observation,
  operator retry and explicit close. Terminal transitions close created sessions
  and cancel run-created turns on continued sessions. Deferred cancellation
  waits for its task to own the run locks; cleanup failures stay in receiver savepoints.
  Compose comment responding through `workflows_posts`: check the posts-owned
  reply predicate, prepare answer text with an agent, and schedule through
  the message owner's creation-key replay. The workflow principal holds reply
  authority; the responding agent receives only read tools and record access.
  Prompt bindings carry JSON only; publisher authority still gates agent calls.
  Builtin tool catalogue sync provisions its server and binds resource handles
  before agent tool selections resolve, without demo resources.
  Knowledge search groups bounded readable vaults by backend; lexical search
  scans each group once and MCP exposes `list_vaults`.
- Enforce transition-owned state assignment guards on composed concrete models,
  including inherited and deferred fields. Reload through `AngeeModel`, and copy
  loaded persisted row values through `StateTransitions.copy_persisted_state`.
  Remove `lifecycle` from agent generic update and insert inputs; lifecycle
  changes use the owning actions, and the statusbar is read-only.
- Run one persisted chat turn per Celery task through the agent's runtime and
  service-user actor. Model verbs own start, post, Stop, Close, streamed updates
  and settlement; a partial unique constraint permits one active turn per
  session. Add the `call` permission and console session mutations. Deprovision
  closes sessions, and retained sessions block agent deletion.
- Replace the session heartbeat with a bounded runtime deadline. Jobs owns the
  worker time budget shared with workflows. Chat has no automatic retries or
  crash recovery; Stop releases a stranded turn. Tool approval requests fail
  readably until session approvals are implemented.
- Protected relations now report readable GraphQL deletion errors. Sessions
  can be deleted after their active turn is stopped; streamed batches emitted
  before Stop is observed remain in the transcript.

## Unreleased — workflow and integration upgrades

- `angee.refs.canonical_record_target`, `canonical_record_model` and
  `CanonicalRecordTarget` are removed: a polymorphic edge stores
  `rebac.generic_target`, and model-level canonical projections read
  `rebac.field_backing.canonical_model`. Currency-rate contexts, resource
  `RecordRefField` imports and tag assignments key their target the same way and
  refuse an untyped row with `ValueError` (a currency-rate context reports it as
  a `ValidationError`). The two edges that name rows outside REBAC — a chatter
  thread on an ungated host and an import record link to a plain domain sink —
  store `angee.base.refs.generic_pointer_target`, the library's identity for a
  gated row and Django's own for an ungated one. Consumers that imported the removed
  helpers move to `rebac.generic_target` (an instance's stored content type and
  id) or `rebac.field_backing.canonical_model` (a model's canonical class,
  `None` when untyped).
- Workflow subjects, step records, step watches, decision records and extraction
  sources stay owner-authorized evidence edges: their access follows the run,
  decision or extraction, and the owner's admission gate (`readable_records`,
  the read-scoped lookup) checks the record at write time, so they take no
  per-type target relations. They now store `rebac.generic_target` and refuse an
  untyped record with `ValueError`.
- Messaging thread attachments authorize their record in the REBAC schema: the
  app that owns an attachable record type declares one `target`-backed relation
  for it and unions its write into `messaging/thread_attachment`'s `target_write`
  (projects: tasks and projects; proposals: rounds; messaging itself: files; the
  notes example: notes). A source conversation is bound to a record under the
  actor with write on the record and, through the library's backed-edge gate,
  write on the thread, and unbound by the record's or the conversation's
  writers; a record type no relation names is refused, and an untyped record
  raises `ValueError`. The target arms reach source edges only (a const relation
  on the row's role): the chatter edge remains the record's own thread,
  materialized by its verbs under system context, with access riding on the
  thread as before, and an ungated host keeps its own concrete content type
  (`angee.base.refs.generic_pointer_target`). The edge's `create` no longer
  admits every authenticated actor.
- Project links, project resource bindings and portfolio health reports
  authorize their target in the REBAC schema: each edge's per-type relations are
  backed by its `GenericForeignKey`, rows are stored at `rebac.generic_target`
  and created, written and deleted under the actor. The three edges derive
  their accepted target types from the schema
  (`RecordRefMixin.declared_target_models` / `validate_target`) instead of
  listing them; a binding requires share on the project and the resource type's
  own grant authority on both create and delete, stores a channel as its
  integration (still the only integration kind a project binds), and is never
  retargeted; a report's target stays immutable. `ProjectBinding.objects.bind`
  and `unbind` replace `angee.projects.access.bind`/`unbind`. Removed:
  `LinkManager.TARGET_RELATIONS`/`target_relation`/`target_model`
  (`Link.declared_target_model` replaces the last), `UpdateManager
  .TARGET_RELATIONS`/`target_relation`/`target_model`, the update's stored
  relationship tuples, `ProjectBinding.allowed_target_models`, its
  `ProjectBindingQuerySet` and the hand-rolled binding save/delete gates;
  `projects.access.require_binding_access` now guards only the project's home
  folder.
- Tag assignments are authorized by the record they tag. The app that owns a
  taggable type (one composing `TaggedModel`) declares its `target`-backed
  relation on `tags/tag_assignment` from its `permissions.extends.zed`, unioning
  the type's read and write into `target_read` and `target_write`: projects
  (projects, tasks), storage (files), knowledge (pages), messaging (threads,
  messages) and parties (parties, handles). Adding or removing a tag, through a record's
  save or the `tag`/`untag` verbs, needs write on the record and runs under the
  actor; an assignment is read by whoever reads both the tag and the record.
  `tag`/`untag` no longer require the `tags_admin` role (`TagsAdminPermission`
  is removed): tag administrators curate the vocabulary, not records. A type no
  relation names cannot be tagged under an actor, so consumers that tag other
  record types compose `TaggedModel` and declare the relation;
  `TagAssignment.check` (`tags.E001`–`tags.E003`) fails startup when the
  composed models and the declared relations differ. `parties.Party` is
  taggable: the party, person and organization console nodes and inputs carry
  `tags`, and `angee.parties` depends on `angee.tags`. `parties.Handle` is
  taggable too: its console node reads `tags`, and since its resource takes no
  writes, the `tag`/`untag` verbs write them. Resource metadata now
  lists `tags.TagAssignment` in `recordEdges` for taggable types.
- File attachments and knowledge record bindings authorize their target in the
  REBAC schema (django-zed-rebac 0.26.0 relations backed by the edge's
  `GenericForeignKey`) and are created and deleted under the actor. The app that
  owns a target type declares it from its `permissions.extends.zed`, unioning the
  type's arms into the edge's `target_write` (and, for bindings, `target_read`);
  projects declares tasks (files, bindings) and projects (bindings). A target
  type no relation names is now refused under an actor: consumers that attach
  files to, or bind knowledge to, other record types must declare them. An
  untyped target raises `ValueError` from `rebac.generic_target`, under system
  context too. `FileAttachmentManager.authorized_target` is removed.
- Hasura input-extension values that name no model field reach their model: the
  default write backend writes the row, then passes them to the cooperative
  `AngeeModel.apply_input_extensions` hook in the same transaction (create is now
  atomic too; nested line rows included). A value no consumer takes fails fast
  instead of being silently dropped. Resource metadata marks every final
  insert/set input field creatable/updatable, extension fields included, so
  IAM's user `password` now reads as creatable.
- Integrate's outbound HTTP (`PinnedTransport`, `HttpClient` and the OAuth
  client) runs on httpx2/httpcore2 and requires Authlib >= 1.8.0, whose
  `OAuth2Client` is an `httpx2.Client`; under Authlib 1.8 the httpx transport
  failed every token exchange, refresh and revocation, including OIDC sign-in.
  `HttpClient` responses, transport factories and transport errors are httpx2
  types, so callers catching httpx errors or injecting `httpx.MockTransport`
  move to httpx2, and downstream repositories regenerate their addons
  dependency group.
- Resource seeds apply transition-owned state only when creating a target;
  updates and adoption preserve live state. Initial state is excluded from
  content hashes, so changing it alone does not trigger re-import.
  Unchanged seeds with state-inclusive ledger hashes skip import and migrate
  only their ledger hash. Seeds whose values or keys changed still import once,
  overwriting operator edits to other fields they name while preserving live
  transition-owned state.
- Workflow IO steps commit claims before their bodies, fence results, reap
  deadlines and retain effect markers. Operator actions recover failed or
  stalled work with explicit duplicate acknowledgement when required. Add
  checkpoint paging, artifact references and reprocess provenance, plus native
  read-only GraphQL execution resources. Cancel bounds its lock wait.
  Failed runs preserve unfinished siblings; retry replans their joins from
  retained rows, including IO results received after the failure.
  Delete the frozen workflow migration compatibility modules and default
  callable under the authorized history reset.
- Project settings composition publishes only after success. App-config
  discovery no longer evaluates money settings prematurely, preserving the
  original dependency error during Django startup.
- `AngeeModel.require_access(permission, actor)` resolves the explicit requester,
  then the instance's pinned actor, then the ambient requester, and returns the
  authorized actor. Missing actors fail closed outside system scope.
  `_require_record_access` remains a temporary alias for downstream callers;
  remove it after those callers migrate. Workflow starters can read identities
  and versions and operate their own runs; monitoring other runs and reading
  unpublished drafts requires workflow monitoring access. Engine rows remain
  admin-write only; synchronize workflows REBAC schema revision 13.
- `RecordRefMixin` uses the model's single native generic foreign key;
  `record_ref_field_prefix` is removed and rejected by Django system checks.
  `ImplBase.parse_value(value, type_, path)` owns typed error paths;
  `parse_config` returns the model and `normalize_config` serializes it.
  Step callers use `parse_config` directly.
- `AutoConfig.apply_installed` composes installed app declarations for bare
  hosts, with environment selection at the owner. Resource managers expose
  `load_xref` for one declared row through the native import pipeline.
  Workers default to `CELERY_WORKER_PREFETCH_MULTIPLIER=1`.
  The operator GraphQL endpoint keeps its same-origin `/operator/graphql`
  default; explicitly configuring `None` enables daemon URL derivation.
- Rebuild the workflows engine around immutable published definitions,
  actor-scoped runs, database steps and durable attempts. Remove the workflows
  web fragment. The `workflows_agents`, `workflows_extraction`,
  `workflows_integrate`, `workflows_messaging` and `workflows_parties` satellites
  compose the rebuilt step, settlement and trigger owners. Remove
  `ANGEE_WORKFLOWS_HEARTBEAT_TIMEOUT`, `ANGEE_WORKFLOW_SUBJECT_SETTLERS`,
  `ANGEE_WORKFLOW_ARCHIVE_EXTRACTOR_CLASSES`, `ANGEE_EXTRACTION_PROFILE_CLASSES`,
  `ANGEE_EXTRACTION_MAX_BYTES` and `ANGEE_EXTRACTION_TIMEOUT_SECONDS`.
  Replace the beat entries `workflows.decisions`, `workflows.reap`,
  `workflows.publish_dispatches`, `workflows.schedule_triggers` and
  `workflows.sweep` with `workflows.tick`.
  `angee.jobs.enqueue_task` sends on transaction commit, immediately when no
  transaction is active, and no longer accepts `eta`.
- Beat keeps its schedule in the database (django-celery-beat) through
  `angee.jobs.scheduler.DatabaseScheduler`: code-declared `CELERY_BEAT_SCHEDULE`
  entries are written at startup and rows no longer declared are pruned.
  `CELERY_BEAT_SCHEDULE_FILENAME` is gone; delete stale
  `ANGEE_DATA_DIR/celerybeat-schedule*` files. Stack templates run beat inside the
  shared worker (`worker --beat`) and no longer render a `celery-beat` service.
  Existing stacks keep working (their `celery-beat` service uses the database
  scheduler after the next provision migrates it); when upgrading, remove
  `celery-beat` and add `--beat` together, never one without the other, or
  re-render the stack passing back every non-default answer.
- Intake captures needs again: `Message.transport_channel()` owns resolving a
  message's concrete `messaging.Channel`, shared by delivery and intake.
- Live authored reads coalesce subscription pushes: a change cancels matching
  in-flight requests at once and each affected read refetches once per burst.
- Generated-runtime rebuilds reset once, preserving migration history and
  warning only for labels outside the current composition. Remove unused
  runtime wrappers; materialization requires
  the composed app registry. Project authors run `makemigrations` explicitly
  and review the resulting history; provision only checks and applies it.
  Generated-tree pruning removes reported empty owned directories after their
  contents, so reconciliation converges while preserving migration history.
- Retained collections use one model-labelled `ValidationError`. Lease updates
  and validated retention batches use the public, framework-protected
  `owner_update` and `owner_bulk_create` paths that preserve downstream guards;
  hierarchy path maintenance uses the same `owner_update` contract. Fixture,
  recovery and dispatch collections consistently reject generic inserts.
  Implementation-field checks share registry resolution
  and reject mismatched implementation keys.
- Provenance autoconfig enables simple-history's native text change-reason setting,
  replacing the private field-factory override. This intentionally applies
  project-wide, including consumer and third-party `HistoricalRecords` using the
  default change-reason field; existing default `CharField(100)` histories need
  schema migrations to `TextField`. Explicit field declarations remain in force.
  System check `angee.E021`
  rejects hierarchy queryset ordering that would bypass another write guard.
- Storage resolves missing drive/backend relations within one system context,
  reusing an active context; cached storage access performs no queries or audit
  writes.
- Currency projection metadata is owned by `angee.graphql.data.resource_fields`;
  import `MONEY_CURRENCY_FIELD_METADATA_KEY` there.
- Add opt-in `angee.workflows.testing` and `angee.integrate.testing` apps for
  addon source test models. Foundation owns the generic
  `angee.base.testing.fixtures.composed_tables` fixture, using pytest-django's native
  table setup and cleanup with REBAC synchronization. Workflow drivers live in
  `angee.workflows.testing.drivers`; duplicated test models, table fixtures and
  suite-local driver forwarding imports are removed.
- Workflow definition validation asserts JSON Schema formats for inputs and
  binding literals.
- Foundation declares the `jsonschema[format-nongpl]` and `referencing`
  dependencies. `angee.base.validators` owns declaration and format validation;
  `angee.base.schemas` owns shared references and form contracts;
  `angee.workflows.schemas` owns workflow schema algebra.
- Row-lock callers consistently use `lock_if_supported`, which delegates write
  routing and backend support to Django.
- Slack rate-limit retries use the SDK's shared attempt budget, explicit polling
  deadlines, and the existing sleep cap. Integration HTTP clients expose a
  transport factory for injected test transports.
- Translation fallbacks use native i18next plurals and interpolation, including
  locale-specific zero-count selection unless the fallback declares a zero form.
  Test fixtures use the shared initializer, and runtime translation types match
  i18next's language contract without instance casts.
- Row and batch resource target resolution share `angee.base.identity` and its
  field-owned public-ID decoding with Django's `in_bulk`; row adoption and hash-skip state
  stay on the resource and are reset before import.
- `angee.base.schemas.references.LocalSchemaReferences` owns root-local JSON Schema
  pointers and anchors through `referencing` for workflow structural proofs and
  implementation forms; remote references and nested resource scopes remain
  unsupported.
- IMAP sample preview fields and validation compose react-hook-form with
  `DialogForm`; previews start directly from validated submissions and validation
  messages describe affected inputs. The backend remains the sample-limit authority.
- CardDAV uses `HttpClient.request(same_origin_redirects=3)` for bounded redirects
  that retain the request method, body and credentials only on the same origin.
  Photo downloads share that origin comparison; URL-gate validation errors retain
  their original type, while origin-changing redirects become `CardDavError`.
- Messaging adapters import `mapping`, `millis_to_utc`, `sequence` and `text` from
  the public owner `angee.messaging.identity`. Its retired `_wire` compatibility
  module is removed after callers have moved.

- Remove write-alias threading and custom `using=` parameters, including the
  `using` payload on `change_published` and `file_finalized`; Django routers own
  database routing. Frozen migration helpers retain Django's connection alias.

- Existing stacks must build and migrate on the previous release line first,
  at least through source revision `0a55a6fb`. Framework runtime history is
  carried forward, including materialized bodies from retired declarations and
  the frozen `angee.historical_relationships` import module. Never empty
  `runtime/*/migrations` on a stack whose database is carried forward. Stacks
  depending on the retired `workflows_ocr` label must remain at that upgrade floor
  until their migration graph has a supported transition.
- The guarded storage runtime migration converts the optional smart-kind
  column from an empty string to NULL while preserving rows and replacing
  affected constraints.
- Run `rebac sync` after migrate for the new dashboards `shared` relation and
  shared-reader reconciliation. Regenerate GraphQL SDL and clients.
- `StateField` `db_index=False` opt-outs now round-trip through migrations;
  schema autodetection can remove indexes previously retained by incorrect
  field serialization. Optional states must declare `null=True, blank=True`;
  concrete models with blank non-null states fail Django's field checks.
- The integration ownership guard now belongs to its consumer addon. The
  framework no longer supplies `angee.integrate.ownership`; consumers own their
  ownership policy through the declared integration contract.

## Unreleased — theme addons and Appearance

- The original blue palette is presented as Default while retaining its
  `angee.stock` preference key. New model-free Angee and Fyltr identity addons
  provide light and dark schemes derived from their public web palettes.
- Themes are ordinary addons with pure headless definitions, optional scoped
  CSS/assets and bounded versioned options. The composer rejects duplicate IDs
  and codegen emits a deterministic catalogue and theme stylesheet.
- Default, Angee, Fyltr and Brand can be personalized from their authored base
  with shared identity, surface, app-rail, status, logo, typography, corner,
  density and elevation controls. The saved inputs regenerate coordinated light
  and dark semantic tokens; restoring defaults returns to the addon's exact
  authored layers.
- The host injects its validated appearance default before application code.
  Signed-in users persist theme, color scheme and supported inputs in the IAM
  preference document through one shared Appearance provider.
- `data-color-scheme` and the color-scheme APIs are canonical. The old
  `data-theme=light|dark` attribute and `lib/theme` exports remain compatibility
  mirrors for one deprecation cycle and will be removed at the next breaking
  release.
- Existing projects must update their project template and run the normal
  `angee build` plus web build so the explicit CSS entry, generated catalogue,
  virtual host defaults and synchronous head bootstrap are present.

## Unreleased — Inbox query performance

- Personal inbox feeds deduplicate only when text search introduces multiplying
  joins. Group pages obtain their header count from a SQL window; distinct root
  totals remain exact when content or sender identities overlap.
- Disjoint message and sender groups derive root totals from the same grouped
  query. Navigator names reuse the authorized handle-name expression directly;
  conversation titles load only for the returned page. Recipient and shared
  content groups retain distinct totals across overlapping buckets.
- Nexus result groups load previews on expansion through the native ListView.
  Source accounts project only eligible channel IDs; relation choices use bounded
  existence checks instead of scanning the full readable quote graph.
- Explorer search combines indexed text matches and attachment filenames as
  distinct message-ID candidates, retaining phrase, role and access boundaries.
- Authored reads share in-flight requests across pane remounts when the data
  provider ignores cancellation. Providers that consume the signal keep native
  cancellation; explicit invalidation and live-connection catch-up remain intact.
- Require django-zed-rebac 0.16.3 for lazy SQL authorization of acyclic,
  non-caveated permissions. Shared access and revocation retain the engine's
  semantics; recursive and caveated permissions keep its conservative fallback.
  Grant expiry uses the application clock consistently; tuple-derived grants
  for non-native identities use the queryset's database alias.

## Unreleased — upstream reuse

- REBAC now owns schema introspection/rendering/extensions and scoped queryset
  projection. Hasura/aggregates own JSON grouping, public-ID key hooks, per-resource
  regex lookups and named generated resource members; Angee copies/global patches
  are removed. Exact feature commits are pinned for review; no package release
  is implied by the development version numbers.
- In-process inference consumes native Pydantic AI model/messages/responses and
  usage. `InferenceRequest`, `InferenceResponse`, `ChatAPI`, the runtime provider
  switch and separate vendor chat serializers are removed. See
  [inference migration](docs/howto/inference.md) for the new public API, credential
  lifetime.
- Imports retain native Tablib datasets through import-export's lifecycle,
  removing `ResourceRow` and its dataset reconstruction. Xref resolution and
  adoption coercion happen once through native fields/instance loading. Rows,
  M2M links, ledger and grants roll back together.
- Forms and tables use native RHF and TanStack state with Refine core transport;
  the Refine table and RHF wrappers are removed. Authored reads expose native
  Query controls and share a provider/document/variables cache; operator snapshots
  update it directly. Resource metadata uses Valibot-inferred wire types;
  FormSpec types and standalone browser validation are generated from the
  foundation-owned JSON Schema.
  [Frontend migration notes](docs/frontend/upstream-reuse.md) record changed APIs
  and preserved URL/favorite contracts.
- Two deliberate gates remain: the bounded import constraint evaluator cannot
  be replaced by Django's fail-open `Q.check`; infinite retained history cannot
  drop its archive until authoritative cursor/revocation reconciliation exists.

## 0.2.0 — 2026-08-24

- Addon dependency facts are unbundled from the framework wheel: folder-addon
  manifests own them and the composer projects their compiled dependency group
  into each host.
- The machine-readable data-surface contract now lives in the Strawberry-free
  `angee.data` core package for use by GraphQL, MCP, and other producers.
- The GraphQL runtime moved from the wheel to the `angee.graphql` folder addon
  in `angee-base`, taking the Strawberry stack and its dependency pin with it.
- The remaining framework apps are plain always-on Django core; their former
  addon manifests and generated entry points are gone.
- Distribution metadata, long-description links, source inclusion, and trusted
  publishing plumbing now produce a PyPI-clean wheel and source distribution.

## 2026-07-15 — Exact grouped pagination totals

- Groupable Hasura resources now advertise a `groupsCount` root alongside
  `groups`, including Angee's JSON-path grouping adapter. The scalar root
  delegates to the aggregation owner's database-side count and shares the row
  query's filter, dimensions, and `HAVING` semantics without inheriting its
  order, limit, or offset.
- Generated group operation documents select the row window and exact total in
  one GraphQL request. The Refine boundary requires a numeric `totalCount`, and
  grouped list/facet pagination no longer guesses cardinality from page length.
- The minimum composition stack is now `strawberry-django-aggregates 0.10.0`
  and `strawberry-django-hasura 0.6.0`.

## 2026-06-07 — Storage base addon (backend)

`angee.storage` lands the file domain as a base addon: `Backend` (credentialed
backend rows, env-ref config expansion, cached instance resolution), `Drive`
(addressable volume + content-addressed `object_key`), `Folder` (real trees and
per-user smart folders; Trash ships), `MimeType` (master-tier taxonomy seed),
`File` (per-drive content-hash dedup, DRAFT → READY/FAILED lifecycle,
soft-delete to Trash, `purge`), and `FileAttachment` (polymorphic edge).
Verified end to end: 264 backend tests, mypy/ruff/vulture clean, `angee build
--check` + `schema --check` green, and a live proxy upload through the composed
HTTP stack. Durable decisions:

- **Creating a File is not uploading — bytes are a pluggable source.** The
  factory `File.objects.draft(...)` reserves a DRAFT targeting a backend key
  (content-addressed `get_or_create`: a known hash returns the existing READY
  row, restoring it if trashed). Bytes then arrive from a source and
  `File.finalize(expected_hash=…, expected_size=…)` re-hashes, detects MIME,
  dedups, and flips to READY — source-agnostic, with the expected values
  asserted only when a source supplies them. Today the one source is a client
  upload (`File.issue_upload_token` → one REST route `PUT /storage/upload`,
  one-shot signed token = the CSRF property → `File.receive_bytes`); presigned
  S3/GCS, server-side URL fetch, and adopting bytes already on the backend are
  sibling sources that slot in at `finalize` with no spine change. The byte
  lifecycle (`receive_bytes` / `finalize` / `restore` / `purge` / `_fail`)
  lives on the row; only the factory and the token lookup are on the manager.
- **REBAC stores no storage tuples.** Every relation is field-backed
  (`// rebac:field=` over the FKs, owner = `created_by`) or const-backed
  (`admin`), plus an `operator/role`-style `storage/role` namespace
  (`storage_admin`). Per-drive `editor`/`viewer` (incl. the `auth/user:*`
  wildcard) is the grant surface; no signal tuple sync exists at all.
- **Creates are gated by their owner, not by zed.** A per-row REBAC `create`
  cannot evaluate a not-yet-inserted row, so the create factories
  `File.objects.draft` and `Folder.objects.create_in_drive` check
  `drive.has_access("write")` themselves and insert via per-instance `sudo()`
  while the ambient actor stamps `created_by`; the GraphQL mutations are thin
  dispatchers. Console backend/drive CRUD uses `crud(...,
  permission_classes=[StorageAdminPermission], write_context=…)`.
- **`SqidField` (None-safe `SqidsField`) in `angee.fields`:**
  `from_db_value` passes the `NULL` of nullable-FK joins through — the exact
  query REBAC field-backed arrows run (`parent->read`). `SqidMixin` and every
  model across iam/integrate/storage/notes now declare it; raw `SqidsField`
  is gone from source models.
- **python-magic promoted to the locked stack** for finalize MIME detection;
  it is a hard requirement (needs the system libmagic), so detection is a
  single `magic.from_buffer` call with no signature-sniff fallback.
- **Server bookkeeping never rides client data.** The one-shot proxy-token
  envelope and failure reason live in `File.upload_envelope`
  (`editable=False`, not on the GraphQL type) — `metadata` stays purely
  client-owned, so a file writer can never revive a consumed token.
- **Tree and key-space invariants are database facts:** root folder names are
  unique per drive (NULL-parent constraint arm), real folders require a drive
  (check constraint), folder moves reject cycles in `clean()`, and
  `(backend, prefix)` is unique so two drives never share a key space.
  Dedup hits and finalize races against a *trashed* row restore it instead of
  handing out a purge-doomed row or blocking the re-upload.
- **Audit-reference projections are shared, not copied.** Storage reuses
  `angee.iam.identity.user_public_id` / `user_display_label` (the home the
  knowledge work established) instead of carrying its own. `angee.mixins.actor_user_id`
  is the one reading of "current actor as a user id" (used by `AuditMixin`,
  `File.delete`, the proxy push gate). The layering test derives its addon
  list from `addons/angee/` so new base addons are guarded automatically.
- **The proxy upload view is covered and honest.** A view-level test pins
  token extraction, the streamed PUT, one-shot reuse rejection, and the
  anonymous-actor denial; the docstring states plainly that the token binds
  the PUT (single-use/CSRF) while identity is the request actor (session), not
  the token. `FileQuerySet.delete()` refuses bulk delete so soft-trash can't be
  bypassed, and `for_upload_token` pins the validated nonce so the locked
  consume binds to *that* token.
- Deferred: S3 backend (`boto3` proposed row), drive-sharing UI (grant tuples
  exist), `storage_prune` cron wiring, serving `/media/` in dev, multipart
  upload, per-request batching for `FileType.url`/`created_by_label` on long
  lists, Trash backfill for pre-addon users, the storage web addon (next
  pass).

## 2026-06-05 — Framework core review fixes

A six-reviewer pass over `angee/{base,graphql,compose}` (21 findings), executed
and verified (243 backend tests, mypy + ruff clean, `angee build --check` and
`schema --check` green). Durable decisions now in code:

- **CSRF is real.** The IAM middleware fragment installs `CsrfViewMiddleware`;
  bearer-authenticated requests are marked CSRF-exempt in the actor/auth layer
  (the DRF session-vs-token pattern), so cookie clients are protected and token
  clients keep working.
- **Compose drift is check-only on boot.** `ComposeConfig.import_models()` heals
  the runtime in place (write-only `emit_if_stale()`); the destructive
  reset/prune `emit()` is reachable only through `angee build` / `angee clean`.
  Production ASGI workers no longer pay a per-boot full re-render, and a stale
  runtime yields a clean `CommandError`, not an `ImproperlyConfigured` traceback.
- **Destructive deletes require confirmation.** The GraphQL CRUD `delete`
  resolver defaults `confirm=False`: a bare call returns a non-destructive
  `DeletePreview`; deletion needs `confirm: true`. Preview + delete run inside one
  `transaction.atomic()`.
- **Elevated writes** — `crud(..., write_context="system")` runs the
  create/update/delete body under `system_context` *after* the permission gate,
  so const-admin surfaces (IAM) use the generic CRUD instead of hand-rolled
  mutations.
- Serialization (`json_safe`) maps non-finite floats and normalizes
  `set`/`frozenset`/`bytes` so the subscription/resource wire stays valid,
  deterministic JSON. Public-id lookup is polymorphic on `SqidMixin` (no
  type-switching from outside). The Strawberry schema subclass `AngeeSchema`
  lives in `angee/graphql/schema.py`.
- **Non-findings recorded so they are not re-litigated:** unparenthesized
  `except` tuples are valid on Python 3.14 (the code uses the parenthesized form
  regardless); the select_related-on-a-REBAC-guarded-relation trap does not occur
  in `angee/graphql/` (the one guarded `select_related` runs under
  `system_context`).

## 2026-06-04 — Decomposition & pattern-standardization audit sweep

A whole-tree, addon-by-addon review against the repo's own guidelines (58
findings: 16 high / 22 medium / 20 low) plus the A1–A11 / B1–B4 library- and
pattern-consistency items. Owner-first fixes, one commit per unit; all resolved.
Headline outcomes now in code/docs:

- **Manager/QuerySet canon** documented in `docs/backend/guidelines.md`:
  chainable read scopes live on a `*QuerySet` via `Manager.from_queryset(...)`;
  factories and mutations stay on the manager that owns the write.
- `docs/stack.md` reconciled with reality — phantom locked rows demoted, the
  `pyyaml` row added, aspirational rows moved to "Proposed."
- Scattered functions folded onto their owners across base / iam / resources and
  the frontend (`AccountStatus` rollups onto the enum, `OidcIdentityResolver`,
  `DeletionPreviewNode` factories, one `ListView`, typed `DataView` / `Filter`).
- Dead/forked code removed (the operator's forked SDK client → pluggable auth on
  the single SDK client factory; dead `roles.ts` / `fixtures.ts`).

Commit map (newest→oldest): `1e2cbb1` (A1 SDK auth) · `3838048`
(web/storybook) · `e25dba7` / `429b598` (operator) · `080f76f` (integrate/notes)
· `313fae6` (packages/base) · `c026be8` (iam) · `d618b33` (base deletion) ·
`780324d` (iam AccountStatus) · `2ec6c29` (stack.md / B1–B4).

## 2026-06-04 — Repository layout split (Phase A) & framework recomposition

- **Top-level layout** (`5834a5a`): `src/angee/{base,compose}` →
  `angee/{base,compose}` (framework core) and `src/angee/{iam,resources,
  operator,integrate}` → `addons/angee/*` (base addons), with `packages/` for the
  React layer. The directories now mirror the eventual `django-angee` /
  `django-angee-addons` / `angee-react` split **without changing a single
  import**: `angee` stays a PEP 420 namespace (no `__init__.py` at `angee/` or
  `addons/angee/`), so two source roots merge into one `angee.*` namespace.
- **Django-shaped recomposition**: `angee` is now the model toolkit only
  (the `django.db` analog); the GraphQL runtime moved to its own `angee/graphql/`
  package (schema, CRUD, deletion preview, events, publishing, access); `net.py`
  moved to `addons/angee/integrate`. (`json_safe` stays the single public
  serializer in `angee/serialization.py`, consumed by both graphql and
  resources.) `tests/test_layering.py` enforces base ⊥ {graphql, compose,
  addons}, graphql ⊥ compose, and addons ⊥ compose.

## 2026-06 — Base addon lifts

The base addons reached parity with the team's prototypes and are tested end to
end. Details live in code, the addon `AppConfig` docstrings, and the agent memory
index; summarized here because the working lift plans were retired.

- **IAM** — the swappable `iam.User`, OIDC login (public + console GraphQL),
  third-party **connections** (`Vendor` / `ExternalAccount` / `OAuthClient` /
  `Credential` with a `CredentialKind` handler registry), and a Permission Hub
  console built on **roles-as-namespace** (`rebac.roles`; no `Role` model). The
  superuser ↔ `angee/role:admin` grant fires on `save()`.
- **Integrate** — a thin capability/bridge runtime seam: abstract `Capability` /
  `Bridge`, `WebhookSubscription`, and the `registry` / `scheduler` / `net` /
  `webhooks` / `events` modules. The connection models (vendor/account/client/
  credential) live in IAM, not integrate.
- **Operator** — a thin Django bridge that hands the browser a connection to the
  Go daemon, plus an 8-section console. The daemon mints scoped tokens over a
  server-side admin bearer; the console's GraphQL types are codegen'd from the
  **daemon's** introspected SDL (never hand-written); a `managed=False`
  `OperatorConnection` anchor const-gates the table-less resource to
  `angee/role:admin`.
- **Base / GraphQL** — `EncryptedField` (Fernet at rest), Relay `AngeeNode` +
  `sqid` boundary, and addon-level `AggregateBuilder` wiring.

## Deferred follow-ups

Forward-looking work consciously deferred; kept here so it survives the plans
that proposed it.

- **Generic-list title/status is a backend contract.** `@angee/base` has no owner
  for *which* row field is the "title" vs the "status" of a generic list row; a
  frontend heuristic would violate find-the-owner. The real owner is the GraphQL
  schema: it should annotate title/status fields (a backend contract change),
  then the list view reads the annotation. (Residual of the audit's pkgbase-001.)
- **Machine identity (deferred from the IAM lift).** A full machine-identity
  model (`Service` accounts, hashed `ApiKey`, `ImpersonationEvent` audit) and a
  runtime `auth/role` hierarchy (`includes` / `effective_member`) were planned but
  superseded by roles-as-namespace + the Permission Hub. If revisited: ApiKey
  tokens are **sha256-hashed, not Argon2** (a slow KDF buys nothing for
  high-entropy random tokens), and `last_used_at` is bumped via an unscoped
  `_base_manager.update()`, never `instance.save()` (which trips the write gate
  and `auto_now`). When deriving operator/edge token scope from roles, use
  `effective_member` (the authz boundary, folds in the role hierarchy), never
  `roles_of` / `roleRefs` (a direct-grants UX hint) — the latter under-grants by
  dropping implied roles.
- **Composer extraction seam (strategic).** No packaged tool fills Angee's niche —
  *deterministic build-time emission of generated Django source from
  declaratively-composed addon contracts*. The clean extraction boundary is
  everything above `AngeeRuntime.render_sources() -> dict[Path, str]` (generic
  discover / order / drift / emit / clean / sentinel behind an Emitter protocol,
  with Angee's model / REBAC / history / SDL emitters as the implementations).
  The biggest gap for a public package is entry-point discovery
  (`importlib.metadata`, as pluggy / DJP / stevedore do); today Angee discovers
  only `AppConfig`s already in `INSTALLED_APPS`.
