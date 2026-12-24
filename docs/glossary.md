# Glossary

Shared vocabulary for working in the Django / React Runtime. Terms are defined once here;
other docs link to this file instead of redefining them. This is a living
document — add a term when it first needs explaining, and keep each definition to
the smallest accurate statement.

## Composition

**Angee** — a thin composition framework that binds proven libraries into one
deterministic product surface. It owns the seams, not the concerns.

**Component** — a Python distribution authored by `pyproject.toml`. For the
current django-compose contract, each participating component provides one Django
app; models, a custom AppConfig and a provisioning hook are optional. Installed
identity, version and requirements come from native distribution metadata.

**Addon** — an Angee component advertised by an `angee.addons` entry point.
Its package declares requirements and capability facts; its Python
and web modules implement those capabilities. Installation makes it available;
project roots and their required apps determine whether it is enabled.
**Addon** is also the user-facing name;
**App** is reserved for a domain root or an included, non-flattened app in the
product rail.

**Sub-app** — an app included beneath another app without flattening. The rail
shows root apps and their sub-apps at most two levels; each app's own menu items
belong in the top bar.

**Framework addon** — a reusable capability shipped with Angee under `src/`.
Foundation primitives belong to `angee.base`, HTTP serving policy to
`angee.server`, and generic composition to the independent `django-compose`
library. There is no separate Angee core package.

**Foundation addon (`angee.base`)** — the reusable model foundation: models,
mixins, fields, managers, querysets, identity, validation, permission integration,
deployment settings and its permission-synchronization provision hook. Its
persisted Django app label is `base`.

**Consumer addon** — an addon written by a product team for a specific project,
built on top of the framework and its reusable addons.

**Composer** — the independent `django-compose` library. It resolves app
selection, emits concrete models, and publishes and verifies artifacts supplied
by capability integrations. It also owns explicit database preparation and
readiness for the verified composition. Permission, resource and web semantics
stay with those integrations. Not **Compose (a message)**. See
[The Composer](composer.md).

**Project settings** — the authored Python module selected by Django's
`DJANGO_SETTINGS_MODULE`, with optional terse `settings.yaml` loaded through
`angee.base.conf.configure`. Projects declare root `INSTALLED_APPS` and overrides;
the loader delegates app selection and contribution merging to django-compose.
Settings are not generated.

**Project** — a runnable product: project settings, consumer addons, frontend
entrypoints, and generated runtime output. A project is scaffolded from a
**project template** and owns its repository root, including the canonical
`.copier-answers.yml`.

**Project template** — the Copier template (`_angee.kind: project`) that scaffolds
a project repository: `manage.py`, `settings.yaml`, the consumer-addon namespace,
and the web package. It owns the root. A project is *run* by a **stack**, which is
a separate concern. Both the default development stack and a self-contained
instance chain the project at the stack root; the stack keeps its own
`.copier-answers.stack.yml` so the project's canonical `.copier-answers.yml`
stays the project's. The two stack layouts live in the operator's
[Concepts](https://docs.angee.ai/operator/concepts#two-stack-layouts).

**Host** — the application runtime a stack runs. `angee-django` is the first and
default Host; a project *is* the Host's source. The operator is Host-agnostic — to
it, a project is just a git Source.

**Addon contract** — the addon facts declared in `pyproject.toml`, parsed by
native metadata readers and consumed by their capability owners. Fields, executable
behavior and native library objects remain in their Python or web modules;
manifest references and conventional defaults connect those implementations.

**Seams** — the named extension points and boundaries the framework owns. The
framework owns the seams; addons own the concerns. Extension is mechanical: named
hooks, explicit owners, deterministic order, fail-fast on collisions.

## Backend

**Source model** — an abstract Django model declared in an addon. Native `Composable` class keywords (`concrete`, `extends`, `inherits`,
`demands`) select its composition role; unmarked abstract
helpers are ordinary reusable bases. Edit the source model, not emitted output.

**Concrete app** — the generated concrete model module and migration package
for a source Django app. Its models register under the source app's existing
AppConfig identity. Change the source, not the generated artifact.

**`runtime/`** — the directory of generated backend output (concrete apps,
GraphQL SDL and web artifacts). Generated models/artifacts are replaceable;
tracked native migration packages beneath it are durable project history.

**Model extension (same-row)** — a narrow abstract donor with its own
`extends="app.Model"`. The donor class precedes the
target source in the generated model's bases, adding fields or behavior to the
same database row.

**Model extension (materialized child)** — a Django multi-table-inheritance
child emitted from a narrow abstract `Composable` source declaring
`inherits="app.Model"`. It shares the concrete parent's identity and stores
kind-specific fields in its own table. Its source precedes the concrete parent
in the generated bases, so child behavior overrides through ordinary Python MRO.
In conversation, "extend a model" can mean either this child-row reading or the
same-row `extends` reading above; choose by row semantics.

**GraphQL type extension** — a Strawberry extension contribution that adds fields
to an existing GraphQL type. It is not a model `extends`; it extends the API
projection, not the Django model class.

**Child model** — the materialized-child reading of model extension. The parent
owns common identity and lifecycle; the child owns kind-specific fields,
behavior, tabs, and actions.

**Concrete kind** — a child model seen from its parent: one kind of row the
parent concept can be, sharing the parent's identity. Resource metadata lists a
parent's exposed kinds as `concrete_kinds`.

**Backend class** — an `ImplClassField` value on a concrete owner model that
selects an interchangeable strategy/client/backend while the row's persisted
shape stays the same. Its base class names the implementation registry setting.
A stored key the registry no longer names is **not registered**: the row loads,
its GraphQL read is null and the console labels it so.

**`Meta`** — Django's model options class. Keep Angee facts out of `Meta` unless
the owning library explicitly supports them, such as `rebac_resource_type`.

**REBAC** — Relationship-Based Access Control (via `django-zed-rebac`).
Authorization is structural: reads scope through the model manager, writes check
the instance. Addons keep the owning `permissions.zed` contract adjacent to the
addon (discovered by convention); `django-zed-rebac` owns sync.

**Principal** — an identity that acts: a row in the swappable
`AUTH_USER_MODEL` table and its
`auth/user` REBAC subject. The row may represent a person or a service. Every
user-backed audit and history stamps refer to that table. Changeset attribution
also accepts non-user REBAC subjects.

**Actor** — the REBAC `SubjectRef` bound to the current operation. For an
`auth/user` subject its ID is the user's database primary key; `actor_user_id`
converts it to the FK's Python type and returns no user for other subject types.

**Changeset** — attribution for one logical write, owned by
[`changeset()`](../src/angee/provenance/context.py) and stored by the
[provenance addon](../src/angee/provenance/models.py).

**Action / activity** — action uses FHIR AuditEvent's C/U/D verbs; activity
classifies the logical work, including `pull`/`push` for sync, `import` for a
one-shot import and `seed` for seed loads. The
[`Changeset` enums](../src/angee/provenance/models.py) own that vocabulary.

**Write group** — an internal ephemeral identity for nested ORM dispatch. Its
deduplication ends with the dispatch; successive writes in one changeset remain
distinct history events.

**Statement** — one source's current stance on one aspect of one subject row
(Wikibase's statement: claim, references, rank). Each canonical model declaring
`statements = StatementRecords(aspects=…)` gets a typed `<Model>Statement` table
beside its history table, read through the subject like history rows and
written only by `statements.set()` and the status verbs
([owner](../src/angee/provenance/statements.py)).

**Aspect** — a declared field group of a canonical model, optionally with a
typed member (a Handle, a counterparty), carrying its source precedence. The aspect is the unit of resolution; a value field belongs
to exactly one aspect, and consumer donors contribute aspects additively.

**Survivorship** — how an aspect's asserted normal-rank statements resolve onto
the operational row through the model's source-priority ordering. Preferred
person statements precede normal statements; the winner is marked **applied**
and its values materialise on the row. Changing precedence re-derives that row.

**SourceKind** — the assertion-time classification of the asserting principal:
`PERSON`, `SYSTEM_OF_RECORD`, `DIRECTORY`, `NETWORK`, `IMPORT`, `SEED`,
`DOCUMENT`, `EXTRACTION`, `RULE`. Resolved through
`StatementSourceMixin.source_kind` and retained on the statement; precedence is
declared per aspect, never globally.

**Authoritative** — the per-stream knob (`SyncStream.authoritative`) that makes a
`SYSTEM_OF_RECORD` source the system of record for the aspects naming its kind,
ahead of people's normal-rank statements; unset, the stream is a system of
reference below people (DAMA). A person's confirm or dismiss stays on top.

**Rank / snak / status** — a statement's three facts (Wikibase): rank
`preferred`/`normal` (a PERSON writes `preferred`; seeded install data may hold a standing decision), snak
`value`/`some_value`/`no_value`, and status `asserted`/`withdrawn`/
`quarantined`/`deprecated` — the source's current stance. Canonical candidates
are asserted; `confirm()` writes a preferred value, `dismiss()` a preferred
no-value that clears the aspect's values and keeps a removal durable.

**Applied** — the statement survivorship chose for its aspect and member: one per
current key, the row `provenance(field)` returns, flagged on the statement so a
trace is one indexed read.

**Withdraw / quarantine** — `withdraw` is a source retracting its stance
(`status=withdrawn`; the row and its history stay); `quarantined` is a stance
held back from resolution (PREMIS). Sync's quarantine of a failed inbound
application is a **SyncFailure**, not a statement status. Statements are retained
by default; only a subject whose owner admits its own hard deletion may **purge**
them (`purge_statements`), with its own withdrawn claims on other records, and only
while it holds no live claim and no other source's statement names or cites it.
The same owner may first let people's evidence citations of it **recite** the
record that replaces it (`recite_citations`); only the evidence pointer moves.

**SyncFailure** — one failed inbound application or refused write-back, retained
on its `RecordLink` (or on the `SyncStream` when no link exists) with kind, code,
source hash, mapping version, details, attempts, retry and resolution. The one
noun for that state; "discrepancy" is retired.

**Container (sync)** — a record of a parent stream that is also the partition of
a child stream: an address book holding its contacts, a calendar its events. The
child names the container's `RecordLink` (`SyncStream.container`). The container
is live while it observes a bound target with no absence counted; an unavailable
one pauses its child, and one that stops observing retires it (a terminal
`RETIRED` generation). Distinct from a composition container (a contributed UI
slot).

**Rule / Seed / Extractor** — provenance's persisted non-user principals: `Rule`
(one row per registered rule or matcher, kind RULE, created by the owning resource
declaration), `Seed` (one row per seed load, kind SEED) and `Extractor` (one row
per automated reader and what it reads for, kind EXTRACTION, its statements
unverified, its row keeping the reader's run state: `watermark` and
`basis_hash`). They assert the statements no person or integration made.

**User (row)** — the database-layer principal record. Not synonymous with "a
human" or "a login": `kind` distinguishes `person` from `service`, and only
person rows authenticate. Real-world faces link to it one way, one shape:
`parties.Person.user` for humans, `agents.Agent.user` for agents.

**Service account** — a `kind=service` user row: the database-layer principal
of an agent or automation. Non-login (unusable password, excluded from OIDC
linking and human-only member pickers). Access pickers include readable service
users; agents and workflows link one service user each by composing
[`ServiceUserMixin`](../src/angee/iam/models.py), whose sync and deactivation
verbs their saves and delete receivers call.

**Account action** — an action on a person's account (rename, deactivate, give
or reset access, set a password, send a sign-in link), named by its Zed
permission on `auth/user`. IAM owns the set and its shared refusals
([`User.account_actions`](../src/angee/iam/models.py),
`account_action_blockers`); an addon adds its own action through them, and the
`account_actions` projection offers each action exactly where it acts.

**Sign-in link** — a single-use link an administrator emails a person so they
sign in once without a password; it expires, a newer link retires it, and it
is never sent to a protected account. Its mail is the message template
`iam_messaging.sign_in_link`, sent as **System mail**. Owned by
[`angee.iam_messaging`](../src/angee/iam_messaging/README.md); a host without
that addon has none.

**Workflow principal** — the workflow's linked service user. Trigger source
grants are direct REBAC tuples for this user. Admission, source and domain checks,
and triggered runs act as it; the user who enables a trigger only authorizes
the source grants at enable time. A human-published version may run as this
principal only while its publisher can delegate every enabled trigger grant;
the same check governs child runs. System-installed versions are trusted.

**Trigger source grant** — a source-declared, listable and revocable REBAC tuple
assigned to the workflow principal when its trigger is enabled. A
`record_changed` model declares its grant scope when it opts in.

**Trigger enable preview** — the prospective source grants and the users and
groups with workflow monitoring access to runs the trigger will start. Only a
user eligible to enable the trigger may see it.

**Agent** — an autonomous capability represented by an `agents.Agent` and its
linked service-account user row. The agent acts as that ordinary `auth/user`
subject, with the grants assigned to the service user. A template declares
defaults for creating independently owned agent instances. An agent session
has its own reader, contributor and inspector grants. Each turn retains the
requester's attribution.

**Recorded session** — a conversation another AI tool held, imported into an
agent session for reading only. It has a recorder instead of an agent
(`SessionRecorder`), and nothing can continue it.

**Agent call** — one request to an agent's own model for a JSON object, with
no session, history or tools: the `agent_call` workflow step, through
`Agent.infer`. Not a turn, which belongs to a session.

**Inference role** — the purpose an inference model serves, such as mapping or
classification: an approval-policy name that carries the catalogue uses able to
serve it (`InferenceRole`). A step chooses one model per role.

**Approval lock** — the optional `ANGEE_INFERENCE_APPROVED_DEPLOYMENTS` policy
naming, per inference role, the deployments it may run. Not a row lock.

**Group** — an IAM-owned named set of principals (`auth/group`). Membership
lives in REBAC tuples and includes people and service users. The group's
canonical subject is its `#member` set. Its public display ID is separate from
the stable database primary key used by existing authorization references.

**Role** — a schema-declared reach anchor, such as `storage/role:storage_admin`.
An addon declares the permission arms that give the role meaning. Membership
is runtime data; creating a new name cannot create a permission arm. Relations
store the plain role subject, optionally constrained to a fixed role ID, and
permission arrows compute its effective members.

**Relation** — a named relationship on a resource, such as `reader` or
`editor`. The resource schema owns its allowed subject types; permissions own
computed reach. A relation-backed userset such as `auth/group#member` may be a
stored subject, while a computed permission such as `#effective_member` may not.

**Binding** — a relationship tuple granting a principal or a group's member
set a resource relation or role membership. A dynamic composite role is an IAM
group with bindings; it requires no additional role model or schema edits.

**Kind** — the IAM user's `person` or `service` value, exposed live through
`iam/kind` membership. Human-only authority requires an active person; kind
does not change the principal's `auth/user` identity.

**Resource file** — tabular data owned by an addon and imported idempotently by
tier (`master`, `install`, `demo`). Addons list resource files in their
`pyproject.toml` `[tool.angee.resources]` manifest.

**GraphQL data resource** — a list/detail/mutation metadata contract emitted from
a GraphQL schema contribution for the frontend data-view layer. It is a UI/API
surface, not an import file.

**Record edge** — a polymorphic edge model (`RecordRefMixin`, such as
`storage.File`) whose schema relations declare the record types it
may target. A data resource's `recordEdges` lists the edges its records can
carry; record surfaces for one edge apply only there.

**Related count** — the row count of one Links-tab group on a record, read
without its rows. The group's addon declares a `RelatedCount` under the group's
id whose read is the owner method the group's root lists, bounded like that
root; `related_counts` counts a record's groups in one statement. A related
count names a group, not an edge model: several groups may list one record edge.

**Merge** — folding one or more *merged records* into a *survivor* of the same
model (`MergeableMixin.merge`, the shared `merge_records` verb). Each
*reference* to a merged record, meaning a foreign key, a record edge or, for a
principal, a declared subject-reference column pointing at it, follows its merge
policy: move to the survivor, keep pointing at the
merged record, or block the merge. The merged record is then retired
(`retire_merged`): kept as a redirect to the survivor (`merged_into`, trashed on
a trash owner) when the model, its trash owner or the references naming it
retain it, otherwise deleted. A resource's `mergeable` says the verb serves it.
An actor merges through `merge`; system work folds through `fold`, inside the
caller's changeset.

**Merge maintenance** — the moves a fold makes, with the collapses and drops of
identity copies they bring (`merge_maintenance()`, set only by
`MergeableMixin._fold` around its moves). A merge re-points identity and edits
nothing, so a model whose rows refuse ordinary writes by a rule of their own (a
calendar source's replicas, which only their source writes) admits it by reading
this fact rather than carrying its own copy of the move.

**Canonical record** — the operational survivor a redirect resolves to
(`MergeableMixin.canonical()`, `objects.canonical()`): the one row readers,
writers and counts address once its duplicates are merged. A merged record stays
as evidence and reads as *merged into* its canonical record. A queryset's
`canonical()` keeps a retained redirect whose survivor that queryset does not
reach (an actor's read, a channel filter), so a reader who can see only the copy
still sees the record.

**Resource query** — the executable query contract of a data resource. The
backend finalizes `DataResourceQuery` against the composed schema; frontend
`ResourceQuery` resolves filters, selections, ordering and group axes from it.
Explicit local row declarations use the same contract and semantics.

**Group axis** — one query dimension with a stable bucket identity, optional
display label, required row selections and optional server grouping; a server
axis always carries the drill that selects one bucket, with two exceptions: an
extraction part (a weekday, a month number) has no drill and is summary-only,
and a JSON bucket that drills by containment is unavailable on a backend without
JSON containment. Labels describe buckets; identities distinguish them.

**REBAC resource** — an authorization object (`ObjectRef`) in the
`django-zed-rebac` schema. It names what an actor can read/write; it is separate
from resource files and GraphQL data resources. A model-backed resource or
subject uses its database primary key as the authorization ID. A sqid is that
key's public representation, encoded and decoded at API boundaries by the
model's public-ID field. Tableless anchors, such as roles, keep named IDs.

**Symbolic model reference** — referring to a model by symbol/string across addon
boundaries instead of importing it, to avoid import cycles.

**GraphQL contribution** — native Strawberry types exported through the
`schemas` mapping in an addon's conventional `schema.py`. Each named schema
contributes to fixed buckets, and Angee builds one Strawberry `Schema` per name.

## Workflows

**Held reply** — an outbound draft awaiting operator approval or its scheduled
release. Discarded and failed replies do not exclude another answer. See
[posts reply policy](../src/angee/posts/README.md).

**Reply hold** — a feed's operator-controlled release policy: approval-only,
release after a duration, or queue immediately. See the
[posts owner](../src/angee/posts/models.py).

**Feed stream** — an independently ordered public-feed partition driven by
integrate's shared stream engine; activity and history classify each record
against the feed's live horizon. See [public feeds](../src/angee/posts/README.md).

**Delivery settlement** — messaging's reflection of provider acceptance or refusal
into the outbound message's status, provider identity and retry schedule, with
its attempts (`delivery_attempts`) and, for whoever may act on it, why it last
failed (`delivery_error`). See [the delivery owner](../src/angee/messaging/delivery.py).

**Chatter** — a record's own `Thread`, identified by `kind=chatter` and
authorized by its stored record parent. A `source` attachment retains an
existing conversation as evidence for a record and changes nothing about who
reads it. See [the thread and source-link managers](../src/angee/messaging/managers.py).

**Messaging inbox** — a person's channel and direct conversations and their
messages, outside every record's chatter, read under `read`
(`ThreadQuerySet.inbox`, `MessageQuerySet.inbox`); `MessageInbox` owns its
search, groups and pages. Distinct from the decisions **Inbox**. See
[the inbox owner](../src/angee/messaging/inbox.py).

**Conversation kind** — the inbox's name for a thread's shape: `mail`,
`direct`, `group` and `updates` each name a `Thread.modality`
(`Thread.CONVERSATION_KINDS`), and `other` is every other shape and a message
without a thread. No kinds reads every conversation but status feeds
(`ThreadQuerySet.of_conversation_kinds`, `MessageQuerySet.of_conversation_kinds`).
Distinct from `Thread.kind`, which tells **Chatter** from a conversation. See
[the thread queryset](../src/angee/messaging/managers.py).

**Parent (access)** — the one record whose access a row follows. Generic links
use `parent`; typed policy links use `parent` or, on tree types, the container's
type name. Tree ancestry and lineage remain distinct. The interface label is
"Related to". See [parent access](backend/guidelines.md#rebac).

**Sender** — the one handle a message is from, `Message.sender`, the only place
a sender is read; the message's source keeps its `From` header. See
[the message model](../src/angee/messaging/models.py).

**Recipient** — whom a message is addressed to: one concept at two levels. As
addresses, the message's `Recipient` rows, one per mailbox of a handle and
envelope role (`to`, `cc`, `bcc`), each recording the address a compose was given for it
(`Recipient.address`, empty for one no caller handed as an address), which the message
is mailed at; as accounts, chatter's direct addressees
(`recipient_user_ids`, `suggested_recipients`). See
[messaging's contracts](../src/angee/messaging/README.md).

**Transport mailer** — the one mailer that sends, `MAILERS["transport"]`:
messaging delivers every email through it, and without it delivery is not
configured. Not Django's default mailer, which is the **System mailer**. See
[messaging's contracts](../src/angee/messaging/README.md).

**System mail** — mail the framework writes as named system work, each email
Django sends among it: one queued message written on the **System channel** by
`MessageManager.compose_as_system`, its causing actor recorded in the changeset,
and delivered through the **Transport mailer**. Nobody sends it as a person on a
channel they send from. See
[messaging's contracts](../src/angee/messaging/README.md).

**System mailer** — Django's default mailer wherever messaging is installed,
`SystemMailer`: it records each email Django sends as **System mail** and sends
nothing itself. A consumer's own mail sent straight through the **Transport
mailer** by name is a deliberate exception, outside messaging. See [messaging's contracts](../src/angee/messaging/README.md).

**System channel** — messaging's install row `messaging.system_channel` (backend
`system`), where **System mail** is written. Administrators alone read it, no
verb shares its threads or grants on its messages, and it is system-only: nobody
chooses it to send from or to watch. A person finds it in a
list of channels under the label "System mail", which the row is given once, when
it is created. See [messaging's contracts](../src/angee/messaging/README.md).

**Compose (a message)** — write one outgoing message through
`MessageManager.compose`: its row, parts, recipients, sender, thread and delivery
hand-off, decided for the caller by read on the message it answers and `reply` on
its channel, or by `reply` on the channel and post on the record it is sent on.
The console composes through the `compose_message` mutation, offers a new email
on the channels its `sendable` filter keeps (`reply` on a channel
`ChannelQuerySet.outbound_email_rule` admits), and states the recipient bound,
`MessageManager.recipient_limit`, as `message_recipient_limit`. A message
messaging wrote, rather than synced, is `Message.is_locally_written`. Its pages
write through `useComposeMessage`: **New message**, a new email
(`NewMessageAction`), and **Reply**, an answer from the box a transcript docks
under its conversation where its host opts in (`ThreadTranscript`'s `reply`).
Not the **Composer** (`django-compose`). See
[messaging's contracts](../src/angee/messaging/README.md).

**Workflow version** — an immutable published definition, including the
normalized contracts of any child workflows it awaits. A run pins one version.

**Run origin and cause** — the origin describes why a run started; exactly one
protected link identifies its parent step, prior run, or trigger event when one
caused it. A manual run has no cause. A cited cause stays retained until its
dependent effects are pruned.

**Schedule trigger** — a trigger whose source is `schedule`: the workflow tick
records the occurrences its cursor (`next_occurrence_at`) has reached, one ledger row
each, and starts one run with no subject for the latest due occurrence. Older missed
occurrences are recorded as skipped. See [the workflows README](../src/angee/workflows/README.md).

**Run hold** — a run's most urgent step hold (`error`, then `run`, then
`decision`); a run with a replacement holds nothing. The run console's Incidents view
lists runs held on `error` or `run`.

**Node** — a keyed graph declaration naming a step, its bindings and outgoing
edges in a `Definition` document.

**Step** — the Python class a node runs, with typed input, output and config.

**Step run** — one execution of a node within a workflow run. The persisted
`StepRun` is named `step_run` in code; the reverse relation is `run.step_runs`.

**Attempt** — one try of a step run, recorded by `StepAttempt` from claim to
settlement. A retry creates another attempt for the same step run.

**Settlement** — what a step returns: `Done`, `Wait`, `NextPage`, `Ask` or `Fail`. It describes the
attempt's completion or continuation, and the transition owner persists it.
The executor records retry and diagnostic facts on the attempt. The abstract
`Settlement` base is framework-internal to extend; addons return these public variants.

**Result** — what a workflow run reports, selected and projected from its
declared producer bindings by `WorkflowGraph`.

**Decision step** — one node that asks one question, holds for its verdict,
and applies the chosen alternatives as the run actor, unless the step applies
them as the person who answered. `StepRun.decision` owns the link. An
application error holds the step for retry.

**Step record** — one `StepRecord` link retaining the record and the operation
read, created, changed, deleted or called. Admission inputs use the same relation
with no step. Readers see record identities through their current read scope.

**Derived-from evidence** — a frozen fact or source link admitted through
`angee.provenance.evidence`'s standing-read check. Decisions, run inputs and
extraction retain their own edges to this shared source identity.

## Decisions

**Decision** — one immutable question concerning records, with a proposal of
alternatives and a nullable verdict. The asker consumes the answer.

**Kind** — the question content key used for its presentation.

**Proposal** — alternatives with labels, per-record actions, offered items and
continuation outcomes; `multiple` permits several choices. An alternative's offered
items are records or typed items its answerer selects a subset of.

**Verdict** — chosen alternative keys, the selected offered item keys, answerer
and answer time. No verdict means open; an empty verdict means the asking owner
withdrew the question.

**Attention** — a readable record has at least one open decision, whoever may
answer. It is derived and pays no query cost when a list does not request it.

**Inbox** — the person's readable decisions, filtered by assignment or requester
to distinguish questions they can answer from questions they issued.

## Checklists

**Checklist** — the ordered categories and items a model declares through its
`checklist()` classmethod, extended by composed donors. It holds recorded
checks only; readiness a model can compute stays a verb-eligibility condition.

**Checklist result** — one append-only outcome of one item on one record, with
its status, detail and codes, the record's content token and its evidence links. The
latest result per item wins. A result shows only when its record and every
evidence link are readable to the reader, signed in or anonymous; deleting an
evidence record deletes the results it supports.

**Content token** — the opaque string a checklist type declares through
`checklist_revision_expression()`, covering the content its checks read and
their check-logic versions. A passed result recorded against another
token reads unresolved: at once in the record's own assessment, and in a kept
checklist state once the refresh reaches the change.

**Check-logic version** — the number an addon declares for the rules it
contributes to a checklist, under its app label
(`Checklist.extend(logic_versions=...)`), and bumps when it changes one. The
content token covers the digest of every declared version
(`Checklist.logic_digest`), so a bump makes each open record's results stale
and the refresh or sweep that reaches it checks them again, keeping the earlier
results.

**Checklist selection** — which of a record's declared items run: configuration,
not content, so the content token leaves it out. A model declares the SQL value
that decides it (`checklist_selection_expression()`) and the rule that turns the
value into the items switched off, each with the codes that say why
(`checklist_switched_off()`), read as marks (`checklist_marks()`). Switching an
item off or on records that item alone.

**Mark** — a result the checklist owner records for a selection, never a check
(`ChecklistResultManager.select`, `ChecklistResult.is_mark`): status not
applicable, at the record's token, with first code `switched_off` for an item
switched off, or `switched_on` for an item switched on again that waits for its
check. An item switched on again gets its earlier settled result at the
unchanged token restored instead, when it has one (`restored_from`).

**Checklist state** — the status rule's stored answer for one record and one
checklist model (`ChecklistState`), at the content token it was assessed at,
for a model whose every token change reaches a refresh. It is derived from
results, kept by the result writers and the refresh, and rebuilt by
`manage.py checklist_states`. Lists, filters, counts, the node projection and
in-flight read it, so they lag a change of the token until the refresh; gates
read the record's assessment at its current token.

**Item rule** — `checklist_finding(key, actor=)`, the method a model implements
to return the finding for one declared item from its stored facts. It only
reads; its caller records the finding, so the checklist stays recorded.

**Finding code** — a lowercase identifier naming why a finding has its status
(`ChecklistFinding.codes`), for a program to count and branch on; the detail
says it to a person. The checklist declares the codes each item's findings may
carry (`Checklist.extend(codes=...)`), the recorder refuses any other, and no
status reads them. Distinct from a `system_context` reason, which names why a
system write happened.

**Checklist completion** — every declared item's latest result is stamped with
the record's current content token. The checklist owner tests it at each
recording and sends `checklist_completed` after commit, at least once, with the
record's model label, id and token.

**Checklist run subject** — a record whose declared items run together in one
workflow run per content token, through `ChecklistRunSubject`. It names its
check workflow, may resolve an item or ask a person about it, and asks for a
run with `refresh_checklist()`. The run is a map over the items that have no
current result; a run still open at another token is cancelled first.

**Checklist sweep** — one pass over a subject model's records that refreshes
only those whose checklist is out of date: a run open at another token, an item
switched off without its mark, or no run open and an item without a result at
the current one. A caller that changed something a token or a selection may
cover sets the model due (`ChecklistSweep.due`) with the class-level
`refresh_checklists()`, so its next sweep makes the *full pass*, reading every
offered record's token and selection; requests made before a sweep begins share
it. Any other sweep drains the records their stored states say are due, reading
no token of a record that has one.

**Item outcome** — how one item ended in its run: `done` (its last act recorded
a result at its own token), `advanced` (the token moved while it resolved or
applied an answer) or `stale` (the token had already moved, its question no
longer stood, or its record's selection switched it off). Only `done` finished
the item. The run reports every item's
outcome as its own output.

## Extraction

**Extraction** — an independent evidence domain that retains source-grounded
documents, facts and revisions against an explicit file or message target.
`workflows_extraction` is its workflow adapter; it does not own the evidence.

## Relationship Management

**Party** — the universal supertype for a person, organization, or other actor
that participates in identity, communication, and relationship facts.

**Handle** — a normalized contact point such as an email address or account.
Its ingestion keys (`platform`, `value`, `external_id`) are written once: only
the handle owner's verbs change one, and history's revert restores earlier keys
unless the restored row would be a second live handle of an address; never a
field write.
The Handle's controller records the **control** fact (who may act through it), while
**PartyStatement** records the **identity** fact (`aspect="handle"`, typed Handle
member); neither fact implies the other. A **suggestion** is an asserted
normal statement below 0.5 confidence: it awaits review and never decides which
Party the Handle reaches. A person's preferred value confirms membership; a
preferred no-value dismisses it durably. Applied directory/person statements
and confirmations publish to a card. Other sources remain inferences even at
full confidence. Reads follow Party authorization, with separate Handle and
evidence gates.

**Spelling key** — what makes two spellings one handle (`Handle.spelling_key_of`):
for an email address, the address trimmed of ASCII whitespace only, its local
part in the one case `angee.base.email_addresses.normalize_local_part` gives
(lower-cased, not case-folded, keeping a non-ASCII character whose lower case
would be ASCII or of another length, such as the Kelvin sign), and its domain
in one spelling, each label read through IDNA 2003 into Unicode (the
domain-spelling rule, `Handle.normalize_email_domain`), so the spellings the
email backend sends as one domain are one; none for a value
with no `@`, which is no address, nor on any other platform, where the value
itself is the address. A live email handle is unique by it.

**Person-matching key** — what groups the handles of probably one person
(`Handle.normalize_value`), stored as a handle's `normalized_value`: derived from
its value, for an email address its spelling key with Gmail's dots and plus-tags
dropped, a phone number in E.164 (else its bare digits, a fallback that names no
one number), and on any other platform the value trimmed and lower-cased. It is read where a
person is looked up or suggested and decides which spellings or aliases a person
may merge. Which handle an address lands on is the spelling key's, except at two
sites still open for a ruling, where it picks the handle a provider's alias lands
on: a directory adoption's handle that found the person, and a claimant's email
handle.

**Domain key** — an organization's domain in the one spelling the domain-spelling rule
gives (`Handle.normalize_email_domain`), stored as `Organization.domain_key`
beside the domain as typed; `Organization.domain_filter` finds an organization
by any spelling of its domain through it. Several organizations may share one.

**Space** — a shared, governed roster (`spaces.Group`, `spaces/group`). Its
roster roles participate in access control: a roster row is suggested,
confirmed or dismissed (`Membership.status`), and only a confirmed row grants
its role. It is distinct from an IAM group, which is a set of authorization
principals.

**Relationship** — the single typed Party-to-Party factual edge, including
employment as one relationship kind rather than a separate identity model.
It remains canonical for tracked or free-text, time-bounded counterparties;
its asserted values live in its own statement table. Address is likewise a
canonical, referencable subject with independently retained source assertions.

**same_as** — a symmetric identity statement on an ordered pair of records of
one model (Party, and messaging's Thread and Message). Preferred no-value keeps
both directions separate and refuses their merge. For a Party a preferred value
awaits a merge action whose input chooses the survivor; survivorship never
merges rows. For a channel copy of a message or thread the applied statement
itself folds the newer copy into the older as a retained redirect.
The pointing model's **merge_contract** owns statement union and retained
supersession through the existing reference dispatcher.

**Revert** — a Changeset restoring each row's pre-boundary state and re-running
survivorship after refusing later touches. Created subjects use trash where
available; their statements withdraw rather than disappear. A **document** is
the deterministic changeset/history export consumed by a future archive sink.

**posts** — the public-post and engagement overlay on `messaging`. A Feed is a
Channel child, so posts use the same channel-scoped message identity and access.

## Message templates

**Message template** — one row of outgoing mail's text for one kind, key and
language (`messaging_templates.MessageTemplate`). A sender renders the row a
recipient reads; messaging delivers what is sent. See
[the message templates README](../src/angee/messaging_templates/README.md).

**Send a message template as system work** — render an effective message
template for one address as named system work and record it on messaging's
system channel (`MessageTemplateManager.send_as_system`); the row's language is
the mail's, the caller's own gate authorised the send, and the key's shipped
template declares the values every mail of it is useless without (`must_print`),
which each body must print, whichever row renders. See
[sending as system work](../src/angee/messaging_templates/README.md#sending-as-system-work).

**Test send** — an administrator's send of a message template with its sample
to their own account address (`MessageTemplateManager.send_test`): decided by
the row's `preview` alone and projected as `can_send_test`, then sent as named
system work on messaging's system channel with a `[Test] ` subject, the
administrator recorded as who caused it. See
[a test send](../src/angee/messaging_templates/README.md#a-test-send).

**Layout / template / block / part** — a message template's four kinds, written
once. A **template** is the mail itself, with its subject, preheader and the
**layout** it sits in, the HTML that wraps templates; a **block** (a styled
piece) and a **part** (a piece of wording) are what rows include by name. What
differs by kind is the kind's handler. See
[the rows](../src/angee/messaging_templates/README.md#the-rows).

**Shipped default / override** — a **shipped default** (a baseline) is a row an
addon ships in its `install` resources, written only by a resource load. The
deployment's **override** is its own row with the default's kind, key and
language (`overrides_default`); deleting it resets to the default. A row says
whether its reader may start or keep an override (`can_override`,
`can_keep_override`), as the verbs decide. See
[shipped defaults, overrides and reset](../src/angee/messaging_templates/README.md#shipped-defaults-overrides-and-reset).

**Preview (message templates)** — a row rendered with its sample, with what a
sender should know about it. A preview with a **patch** renders the open form's
unsaved edits as Save would write them: it needs `write` as well as `preview`
and whatever Save's gates ask of the columns it edits, refuses what Save would
refuse (what Save's validation refuses as `save_refused`, in Save's words and
under its fields; an edit Save admits but its sample cannot render is a
`render_error`), and saves nothing. See [rendering](../src/angee/messaging_templates/README.md#rendering).

**Backlinks (message templates)** — the rows, in any language, naming a message
template's kind and key: a template its layout, any row a block or part it
includes. It is the Links rule's **Backlinks**, incoming references
([context aside](frontend/guidelines.md#context-aside)), read for one record's page. See
[the console](../src/angee/messaging_templates/README.md#console).

## Frontend

**Files / `storage`** — **Files** is the user-facing product name; `storage` is
the technical addon, route, model, and i18n namespace.

**AI / `Inference*`** — **AI** is the user-facing product name; `Inference*`
names the technical models, resources, routes, and APIs behind it.

**Permissions / `iam`** — **Permissions** is the user-facing product name;
`iam` is the technical addon, route, model, and i18n namespace.

**`defineAddon`** — the frontend entry point an addon uses to contribute routes,
views, container children, and other UI to the composition.

**`createApp`** — the frontend entry point the host uses to compose addons into the
running app.

**App** — a top-level menu root, with the `home`, `brand` and `theme` it shows
when selected. A **named app** is a deployment's rail of roots
(`ANGEE_UI.shell.apps`).

**Selection** — the app the console shows: `?app=`, else the hostname's
`ANGEE_UI.shell.hosts` entry, else `ANGEE_UI.shell.app` picks a root or a named
app, whose **rail** of roots the rail, palette and menus follow; nothing
selected, or a named app without a rail, shows every root.
It shapes navigation and identity, never which routes open.

**Site** — the deployment's static page head (`ANGEE_UI.shell.site`): title,
description, icon, touch icon and link-preview image, one for every ingress
alias, written by the web build before JavaScript runs and independent of the
selection. Its files are **named assets** an addon declares in its
`web/package.json` `angee.assets`.

**Standalone page** — a static HTML entry of the web build that loads none of the
app, answering browser navigations on the path prefixes its addon declares in
`web/package.json` `angee.pages`. The composer projects its ingress routes; every
other request on those paths reaches Django.

**Aggregator** — an addon that places other addons' apps under its own menu root
(`include`), like the `angee.pm` suite. A **flattened** include shows the app's
items as the aggregator's own while the app keeps its routes and words.

**Mount** — a menu node that borrows another addon's page (`mount: "<route>"`):
an alias route named after the node, under the node's app, reusing the page.
Unlike an include, which absorbs an app and takes it off the rail, the source
app keeps its page.

**Layer** — one composed addon manifest, ordered by its addon dependencies; the
deployment layer comes last. Menus and containers resolve layer by layer.

**Container** — a named, ordered list on a node that the node's owner renders,
addressed `node#name` (`form#sections`, `projects.Task#actions`,
`record#aside`). Its entries are **children**, one addressed
`node#name/id`. An addon declares children in its own namespace and alters or
narrows its dependencies' children. Add a child before copying or forking a
component.

**Token** — a semantic styling value (Tailwind). Theme by overriding tokens rather
than passing color props or one-off variants.

**Theme** — a named visual implementation contributed by an installed addon.
It may provide semantic token layers, bounded options, scoped CSS and the images
and fonts that CSS references (theme assets, not a site's named assets). Its
stable ID is stored as an appearance preference.

**Theme addon** — the ordinary Angee addon that distributes one or more themes.
Installing it adds choices to the composed catalogue; installation does not
activate a theme.

**Appearance** — the effective presentation and the user or host settings that
select it: a theme, a color-scheme preference and that theme's supported options.
The host's options may come at run time from one installed **host appearance**
source ([host and user precedence](frontend/appearance.md#host-and-user-precedence)).

**Brand kit** — a deployment's brand facts, one `angee.brandkit` row per kit; once
any exists, exactly one is the **default kit**. A theme owns structure and applies a
kit, unless its options decline the host appearance source (see the
[brand kit README](../src/angee/brandkit/README.md)).

**Color scheme** — the light or dark rendering of a theme. A preference may be
`light`, `dark` or `system`; the resolved DOM state is always `light` or `dark`.

**Template** — a reusable scaffold or content/layout structure, such as a
project template or dashboard template. A visual design selected at runtime is
a theme rather than a template.

**Rendered binding** — the single rendered (styled) Angee binding over Refine
state, owned by `@angee/ui`.

**Idempotency key (client)** — the request identity a keyed write carries, one
per **draft**: what one surface writes to one target (a record's chatter box,
the dialog for one action on one record, a new-record form), named by its
**draft scope**, which one surface holds at a time; a create form's scope
names the surface hosting it. `useIdempotencyKeys` mints the key at the
draft's first attempt and keeps it for the app runtime until a confirmed
answer ends the draft, so every retry of it, edited or not, is written once by
the server; a conflict (the key spent on other content) starts a new draft.

**Settings place** — the one synthetic destination in every console that groups
every menu node declared with `group:"platform"`, at any depth. Its rail entry
sits below the scrolling list; the chooser exposes one Settings entry. Inside it, the expanded rail shows
the contributing platform roots and a back header; their menu items live in the
top bar.
