# Framework refactoring plan — task inventory (21 Dec 2026)

Status: draft for team review. This lists what has to be brought to the target shape in `angee-django`, package by package. It does not yet assign owners or dates.

## Target

By 15 January 2027 `angee-django` is refactored and in good technical shape, with the example app showing every module working. Breaking the external API is allowed, so `angee-arp` and fyltr are out of scope.

Good shape means:

- Base defines one right way to do each common task, using standard Django shapes: models, mixins, querysets and managers. Helpers are allowed only where they reuse shared behaviour and Django offers no better home.
- Each dependent package defines one right way to do its own tasks. Code common to several packages moves to base or a shared parent.
- A rule that holds on a single save holds on bulk writes too.
- Packages follow single responsibility.

## How to read this

- **Scope:** the 29 packages that at least 5 other packages depend on, in dependency-layer order. Clean a package after the layers above it.
- **Task id:** two-letter package code plus a number, for example `BS-06` (base) or `KN-03` (knowledge).
- **Size:** S is small and self-contained; M has 6–15 dependent addons, one open design question, or 500–1500 lines; L has more than 15 dependent addons, more than 1500 lines, or a pattern that needs redesign.
- **Each task means:** settle the pattern, change the code and every usage, and verify. The sentences under a task say what is there today and what to aim for.
- **Totals:** 372 tasks — 71 L, 171 M, 130 S.

- **Where the code is today:** a task marked *in `.old` only* has no code in the current package; its feature exists only in the `.old` snapshot and has to be ported or dropped. *Partly in `.old`* means the current package has the feature but some of it was left behind in the snapshot. Unmarked tasks work on code that is in the current tree. The marks apply to `base`, `graphql`, `iam` and `server`, the four packages that have a snapshot.

  In `.old` only (20): BS-27, BS-28, BS-29, GQ-10, GQ-11, GQ-12, GQ-13, GQ-14, GQ-15, GQ-16, GQ-17, GQ-18, GQ-19, IA-13, IA-14, IA-15, IA-16, IA-17, SV-05, SV-06.

  Partly in `.old` (17): BS-01, BS-02, BS-03, BS-04, BS-05, BS-06, BS-09, BS-10, BS-11, BS-14, BS-16, BS-18, BS-21, GQ-01, GQ-05, IA-02, IA-03.

### How this was produced, and its limits

The lists come from a static scan on `feature/base-refactor`: every class and public function declared in each package, the package layout, permissions, schemas and web sources, plus a count of which addons import each name. Nothing was executed. Sizes are estimates from import counts and line counts. Descriptions name what a reader of the code saw; method bodies were sampled, not read exhaustively, and most TypeScript was sized by line count. Treat a description as a starting point and confirm it in the code.

One finding shapes the whole plan: 42 of the 64 addons that import base still import modules that no longer exist there (`angee.base.fields.*` submodules, `signals`, `locks`, `preflight`, `grants`, `hooks`, `lineage`, `rebac_schema`, `models.rules`, `models.persistence`), and many import removed `angee.graphql.*` and `angee.iam.*` modules too. Until a base task gives each of those a new home, the addons that use them cannot import.

## Packages

| Code | Package | Layer | Needed by | Tasks | L | M | S |
|---|---|---|---|---|---|---|---|
| BS | [base](#bs--base) | 0 | 96 | 30 | 7 | 16 | 7 |
| SV | [server](#sv--server) | 1 | 93 | 6 | 0 | 0 | 6 |
| RS | [resources](#rs--resources) | 1 | 79 | 11 | 0 | 5 | 6 |
| JB | [jobs](#jb--jobs) | 1 | 65 | 6 | 0 | 1 | 5 |
| WB | [web](#wb--web) | 2 | 90 | 13 | 8 | 4 | 1 |
| GQ | [graphql](#gq--graphql) | 2 | 82 | 19 | 8 | 5 | 6 |
| IA | [iam](#ia--iam) | 3 | 78 | 17 | 2 | 6 | 9 |
| TL | [timeline](#tl--timeline) | 3 | 74 | 6 | 0 | 1 | 5 |
| SC | [scheduling](#sc--scheduling) | 3 | 29 | 5 | 0 | 3 | 2 |
| PV | [provenance](#pv--provenance) | 4 | 73 | 16 | 4 | 6 | 6 |
| MC | [mcp](#mc--mcp) | 4 | 17 | 6 | 0 | 1 | 5 |
| IN | [integrate](#in--integrate) | 5 | 60 | 23 | 7 | 14 | 2 |
| TG | [tags](#tg--tags) | 5 | 48 | 7 | 0 | 3 | 4 |
| DC | [decisions](#dc--decisions) | 5 | 21 | 12 | 0 | 6 | 6 |
| DB | [dashboards](#db--dashboards) | 5 | 17 | 9 | 0 | 4 | 5 |
| MN | [money](#mn--money) | 5 | 5 | 4 | 0 | 1 | 3 |
| ST | [storage](#st--storage) | 6 | 47 | 12 | 1 | 7 | 4 |
| IV | [integrate-vcs](#iv--integrate-vcs) | 6 | 19 | 8 | 0 | 2 | 6 |
| OP | [operator](#op--operator) | 6 | 18 | 7 | 0 | 3 | 4 |
| WF | [workflows](#wf--workflows) | 6 | 11 | 20 | 6 | 13 | 1 |
| PT | [parties](#pt--parties) | 7 | 41 | 20 | 6 | 12 | 2 |
| AG | [agents](#ag--agents) | 7 | 16 | 21 | 2 | 12 | 7 |
| MS | [messaging](#ms--messaging) | 8 | 36 | 23 | 13 | 10 | 0 |
| KN | [knowledge](#kn--knowledge) | 9 | 19 | 14 | 2 | 10 | 2 |
| CL | [calendar](#cl--calendar) | 9 | 5 | 14 | 2 | 10 | 2 |
| EX | [extraction](#ex--extraction) | 9 | 5 | 10 | 0 | 2 | 8 |
| PS | [posts](#ps--posts) | 9 | 5 | 10 | 0 | 5 | 5 |
| PJ | [projects](#pj--projects) | 10 | 12 | 16 | 3 | 8 | 5 |
| SP | [spaces](#sp--spaces) | 10 | 8 | 7 | 0 | 1 | 6 |

## Base in seven chunks

Base tasks are grouped so that tasks which must change together sit in one chunk. Splitting them would force a temporary workaround in the addons: usages moved to the new shape for one task while still calling the old shape of its neighbour. Weight counts L as 3, M as 2 and S as 1. Eugenij keeps one chunk, the mechanics with open design questions, and reviews every pull request. Saiful and Andrei have three chunks each.

| Chunk | Owner | Theme | Tasks | Weight |
|---|---|---|---|---|
| 1 | Eugenij | Access, concurrency and the write pipeline | BS-05, BS-10, BS-06, BS-07, BS-08 | 13 |
| 2 | Andrei | Record and identity | BS-30, BS-01, BS-02, BS-27, BS-28 | 9 |
| 3 | Andrei | State and structure | BS-12, BS-13, BS-14, BS-15 | 7 |
| 4 | Andrei | Pipeline users: stamps, ownership, guards, trash | BS-03, BS-04, BS-09, BS-11 | 8 |
| 5 | Saiful | Configuration and values | BS-19, BS-20, BS-21, BS-22, BS-23 | 8 |
| 6 | Saiful | Checks and tooling | BS-29, BS-26, BS-25, BS-24 | 7 |
| 7 | Saiful | References, merge and notifications | BS-16, BS-17, BS-18 | 8 |

**Chunk 1 — Access, concurrency and the write pipeline (Eugenij).** The four mechanics with open design questions, kept with the reviewer: who may read and write a row (ReBAC), how concurrent writers are kept apart (revisions, row and advisory locks), and what happens when a row is written, singly or in bulk. Composite input writes stay here because a parent saved with its lines is part of the same pipeline. Every other chunk hooks into this one.

- `BS-05` (L) ReBAC integration
- `BS-10` (M) Concurrency
- `BS-06` (L) Save pipeline
- `BS-07` (L) Bulk and set writes
- `BS-08` (M) Composite input writes

**Chunk 2 — Record and identity (Andrei).** The record classes every model inherits, public ids, the queryset helpers and the actor helpers. Starts with BS-30, which traces imports that exist in neither version and can add scope to any chunk. Mostly restore-and-repoint work on mixins and querysets, so it can start on day one.

- `BS-30` (S) Untraced imports
- `BS-01` (M) Record base classes
- `BS-02` (M) Public identity
- `BS-27` (M) Queryset toolkit
- `BS-28` (M) Actor and subject helpers

**Chunk 3 — State and structure (Andrei).** Mechanics that shape a record's lifecycle and position: state fields and guarded transitions, stages (moving out to Work), hierarchy and manual ordering. State, stages and ordering can start on day one; hierarchy enforces its rule in save and queryset overrides and so follows the BS-06 design.

- `BS-12` (L) State and transitions
- `BS-13` (S) Stages
- `BS-14` (M) Hierarchy
- `BS-15` (S) Manual ordering

**Chunk 4 — Pipeline users: stamps, ownership, guards, trash (Andrei).** The mixins that today enforce their rule in a `save()` override: timestamps and actor stamps, ownership, immutable and system-owned fields, trash and archive. All of them move onto the hooks BS-06 and BS-07 define, so they change in the same way and belong to one person. Starts once the BS-06 design note exists.

- `BS-03` (M) Timestamps and actor stamps
- `BS-04` (M) Ownership
- `BS-09` (M) Write restrictions
- `BS-11` (M) Archive and trash

**Chunk 5 — Configuration and values (Saiful).** Pluggable implementations and their typed config, the JSON and form-spec contract they validate against, value fields, query helpers and the error vocabulary. Few ties to the write path; can start on day one.

- `BS-19` (L) Pluggable implementations
- `BS-20` (M) JSON, schema validation and form spec
- `BS-21` (S) Value fields
- `BS-22` (S) Query helpers
- `BS-23` (S) Errors

**Chunk 6 — Checks and tooling (Saiful).** The system checks (restore the old runtime checks, then add pattern enforcement), the testing toolkit and project composition. Can start on day one with BS-29; BS-25 and BS-26 stay open until the other chunks close, since each task adds its own helper and check.

- `BS-29` (M) Runtime contract checks
- `BS-26` (M) Pattern enforcement checks (to add)
- `BS-25` (M) Testing toolkit
- `BS-24` (S) Project composition and typing

**Chunk 7 — References, merge and notifications (Saiful).** How records point at each other and what happens on delete or merge. Merge re-points references, so BS-16 and BS-17 cannot be split; delete and merge are announced through change notifications, which also absorb the removed `signals` module. BS-18 can start any time; the other two need the scoped querysets of BS-05.

- `BS-16` (L) Generic record references and deletion policy
- `BS-17` (L) Record merge
- `BS-18` (M) Change notifications

Order: chunks 2, 3, 5 and 6 start on day one. Within chunk 1, the design note for BS-06 should come out first, because chunk 4, BS-14 and BS-19 cannot be finalised without it. Chunk 7 can begin with BS-18; BS-16 and BS-17 follow BS-05.

Ties that cross chunks, to plan for:

- `BS-27` queryset helpers (chunk 2) include `require_rebac_queryset` and `row_lock_queryset`, which belong to the design of `BS-05` and `BS-10` (chunk 1). Agree their names and shape with Eugenij before restoring them.
- `BS-01` record classes (chunk 2) carry the scoped manager defined by `BS-05` (chunk 1).
- `BS-28` actor helpers (chunk 2) are what the `BS-03` stamps (chunk 4) read the acting user from.
- `BS-12` transitions (chunk 3) take locks from `BS-10` (chunk 1) and write guarded fields from `BS-09` (chunk 4).
- `BS-19` (chunk 5) moves implementation defaults out of `save()` and uses held values from `BS-09` (chunk 4); both parts wait for `BS-06`.
- `BS-16` and `BS-17` (chunk 7) need the scoped querysets of `BS-05` (chunk 1).

## Tasks

### BS — base

Layer 0. 96 packages need it. 30 tasks.

#### BS-01 · Record base classes: AngeeModel, AngeeDataModel, mixin order (M, chunk 2, partly in `.old`)

Confirm `AngeeModel` (permission-scoped record) and `AngeeDataModel` (adds a public id) as the only two record bases and document the order in which opt-in mixins compose with them. Check every addon model inherits one of the two and that no addon rebuilds the base stack by hand.

**Part of this is only in the snapshot:** base.old/models/base.py (862 lines, 76 now).

#### BS-02 · Public identity: SqidField, SqidMixin, public-id resolvers (M, chunk 2, partly in `.old`)

Keep `SqidField`, `SqidMixin` and `PublicIdentity` as the single owner of public ids. Collapse the generic helpers (`public_id_of`, `public_id_for`) to `instance.public_id` for known records and keep generic conversion only at heterogeneous boundaries; never substitute a raw key for a public id. Repoint the 4 addons importing the removed `angee.base.fields.identity`.

**Part of this is only in the snapshot:** `base.old/fields/identity.py`, `base.old/models/identity.py`.

#### BS-03 · Timestamps and actor stamps: TimestampMixin, CreatedAtField, AuditMixin (M, chunk 4, partly in `.old`)

`TimestampMixin`, `CreatedAtField` and `AuditMixin` each override `save()` to stamp times and the acting user. Move the stamping onto the BS-06 pipeline so it also holds on bulk writes, then delete hand-written `updated_at`/`updated_by` additions to `update_fields` in addons. Preserve imported creation times (knowledge, parties ingest).

**Part of this is only in the snapshot:** base.old/models/timestamps.py (`update_fields_with_auto_now`).

#### BS-04 · Ownership: OwnerMixin, ItemOwnershipMixin (M, chunk 4, partly in `.old`)

`OwnerMixin.save()` fills the owner from the acting user and `ItemOwnershipMixin` lets a container keep ownership. This is the 'default on save' case: express it through the BS-06 defaults hook instead of a `save()` override, and check the 15 addons using it do not set the owner themselves.

**Part of this is only in the snapshot:** base.old/models/ownership.py (`OwnerQuerySet`; 332 lines, 86 now).

#### BS-05 · ReBAC integration: scoped manager/queryset, schema glue, checks, sharing, parent access, roles, grants, preflight (L, chunk 1, partly in `.old`)

One place for actor-scoped reads (`AngeeManager`, `AngeeQuerySet`), schema glue (`rebac.py`), permission system checks, direct sharing (`SharingMixin`), access through a parent (`ParentAccessMixin`) and role namespaces (`role_anchor`). Give the removed `rebac_schema`, `grants`, `preflight` and `build` modules a home or an explicit replacement, since about 25 addons still import them. Includes the oversized ReBAC SQL problem: set a query-size and query-count budget and test it.

**Part of this is only in the snapshot:** `base.old/preflight.py`, `base.old/rebac_schema.py`, base.old/models/parent_access.py (478 lines, 99 now).

#### BS-06 · Save pipeline: validation, defaults, computed fields (L, chunk 1, partly in `.old`)

Design the single authorised way to run validation, defaults and computed (stored, dependent) fields when a row is written. Today this lives in `save()` overrides in six base mixins and 65 addon overrides, plus 52 `clean()` methods; `PersistenceMixin` and `PersistenceRulesMixin` were removed without a replacement. Decide declaration syntax, cross-model dependencies and the signals-versus-in-model question, then migrate every override.

**Part of this is only in the snapshot:** `base.old/models/persistence.py`.

#### BS-07 · Bulk and set writes: update, bulk create/update/delete with the same rules (L, chunk 1)

`GuardedWrites` makes `update` and `bulk_create` keep the same invariants as a single save. Extend it so every BS-06 rule (validation, defaults, computed fields, stamps) applies on `update`, `bulk_create`, `bulk_update` and delete, then replace per-row `for x in xs: x.save()` loops in addons. Tags, scheduling and knowledge document that bulk writes currently bypass their rules.

#### BS-08 · Composite input writes: addon input extensions, nested lines (M, chunk 1)

`InputExtensionsMixin.save_input` writes a row plus addon-owned inputs in one transaction and `NestedLinesMixin.replace_lines` writes a parent with its owned child lines. The audit recommends dropping the universal input splitter for explicit model or manager writes inside the parent transaction. Settle one pattern for parent-with-lines writes; it is the invoice case the ERP needs.

#### BS-09 · Write restrictions: immutable fields, system-owned rows, append-only, held values (M, chunk 4, partly in `.old`)

`ImmutableFieldsMixin` (write-once fields), `RowLockMixin` (system-owned rows and fields), `AppendOnlyModel` (insert-only history) and `HeldValueMixin` (keep a retired value) all guard writes in their own way. Align them on the BS-06/BS-07 hooks so single and bulk writes are refused identically, and restore or replace the removed `system_write_reason` and `lock_binding_targets`.

**Part of this is only in the snapshot:** base.old/models/locks.py (`RowLockQuerySet`, `require_revision`).

#### BS-10 · Concurrency: revisions, optimistic lock, advisory lock (M, chunk 1, partly in `.old`)

`RevisionMixin` and `OptimisticLockMixin` detect stale writes; row locks cover delete and merge. The old `angee.base.locks` (`AdvisoryLock`, `task_locks_are_cross_process`) is gone but 10 addons import it: restore it as the one advisory-lock primitive or replace it, and document when to use a revision, a row lock or an advisory lock.

**Part of this is only in the snapshot:** base.old/locks.py (`AdvisoryLock`).

#### BS-11 · Archive and trash: mixins, default-subset managers (M, chunk 4, partly in `.old`)

`ArchiveMixin` and `TrashMixin` are two separate mechanisms with their own querysets and `TrashManager`. Decide whether they become one 'default subset' mechanic (default manager hides, an explicit manager shows all) and apply the result to the 19 addons that reference trash or archive fields, removing local copies of the filtering.

**Part of this is only in the snapshot:** base.old/models/trash.py (325 lines, 80 now).

#### BS-12 · State and transitions: StateField, ToneField, StateTransitions (L, chunk 3)

`StateField`, `ToneField`, `StateTransitions`, `@transition` and `save_state` own finite states and guarded transitions. 26 addons still import `StateField` from the removed `angee.base.fields.state`: repoint them, and check that state changes go through declared transitions rather than direct assignment or logic in `save()`.

#### BS-13 · Stages: Stage, StagedModelMixin (move to Work) (S, chunk 3)

`Stage`, `StagedModelMixin` and `StageTone` implement user-named pipeline stages and are used only by Work. Move them to the Work addon as the audit recommends, keeping the concrete model label and relationships; base keeps only generic ordering and state.

#### BS-14 · Hierarchy: HierarchyMixin, subtree querysets (M, chunk 3, partly in `.old`)

`HierarchyMixin` and `HierarchyQuerySet` provide materialised paths and guarded subtree moves, enforced in `save_base` and in `update`/`bulk_create` overrides. Fit the enforcement into the BS-06/BS-07 hooks and check the 6 addons with trees (knowledge pages, tasks, groups, folders) use it instead of local parent logic.

**Part of this is only in the snapshot:** base.old/models/hierarchy.py (827 lines, 604 now).

#### BS-15 · Manual ordering: FractionalRankField (S, chunk 3)

`FractionalRankField` gives manual ordering within a unique group. Repoint the 5 addons importing the removed `angee.base.fields.ordering` and check that reordering code in projects and tags uses the field's `stage_moves` and rank helpers instead of its own arithmetic.

#### BS-16 · Generic record references and deletion policy: RecordRefMixin, RecordRef, DerivedFrom (L, chunk 7, partly in `.old`)

`RecordRefMixin`, `RecordRef`, `generic_pointer_model/target`, `retained_set_null`, `delete_record_refs` and `DerivedFrom` define generic edges to any record and what happens when the target is deleted. Restore or replace the removed `RetainedGenericRelation`, `canonical_link_path`, `lineage.*` and `starts_delete` (13 addons), and make addon `delete()` overrides and delete-refusal signals use this one policy.

**Part of this is only in the snapshot:** base.old/fields/relations.py (`RetainedGenericRelation`).

#### BS-17 · Record merge: MergeableMixin, MergePolicy, reference contracts (L, chunk 7)

`MergeableMixin`, the merge querysets and manager, `MergePolicy`, `MergeContractMixin` and the `Reference` classes fold records into a survivor and re-point what refers to them. Depends on BS-16. Check every mergeable model (parties, tasks, tags) declares its policies through the contract and carries no merge logic of its own.

#### BS-18 · Change notifications: ModelChange, publish/mute/collect, observers (M, chunk 7, partly in `.old`)

`changes.py` (`ModelChange`, `publish_change`, `publish_bulk_update`, `mute_changes`, `collect_changes`, `connect_observers`) is how writes are observed and delivered on commit. 12 addons still import `connect_for_models` from the removed `angee.base.signals`. Make this the only place for model-change signals and define when an addon may connect a raw Django signal.

**Part of this is only in the snapshot:** base.old/signals.py (`connect_for_models`, `starts_delete`).

#### BS-19 · Pluggable implementations: ImplBase, registry, ImplClassField, ImplDefaultsMixin, hooks (L, chunk 5)

`ImplBase`, the registry functions, `ImplClassField` and `ImplDefaultsMixin` let a row pick a non-model implementation class by key, with typed config. Repoint the 17 addons importing the removed `angee.base.fields.implementation`, give the removed `hooks.*` (4 addons) a home next to `get_callable(s)`, and move the defaults materialisation out of `ImplDefaultsMixin.save()` onto BS-06.

#### BS-20 · JSON, schema validation and form spec (M, chunk 5)

`json.py` (canonical form, hashing, bounds), `json_schema.py` (validation, local references) and `form_spec.py` (typed configuration projected to a form) are the shared JSON contract. Move presentation hints and widgets to web as the audit recommends, and pull duplicated schema or pointer helpers from workflows and extraction into here.

#### BS-21 · Value fields: Email, Color, ModelLabel, Encrypted, DiagnosticText (S, chunk 5, partly in `.old`)

`EmailField`, `ColorField`, `ModelLabelField` and `EncryptedField` now live in one `fields.py`. Repoint the addons importing the removed `fields.text`, `fields.email` and `fields.encrypted` submodules, restore or drop `DiagnosticTextField` and `strip_null_bytes`, and take generic fields found in addons (parties country and language codes) if they qualify.

**Part of this is only in the snapshot:** base.old/fields/text.py (`DiagnosticTextField`, `strip_null_bytes`).

#### BS-22 · Query helpers: keyset pagination, SQL expressions (S, chunk 5)

`KeysetQuerySet`, `KeysetOrder` and the page-size bounds are the one keyset pagination; `expressions.py` holds the shared SQL expressions. Check agents, messaging and timeline page through these rather than local cursors, and that no addon redefines the expressions.

#### BS-23 · Errors: DomainError, validation error mapping (S, chunk 5)

`DomainError` (stable codes clients match on), `StaleRevisionError`, `TransitionNotAllowed`, `django_validation_errors` and `exception_text` are the error vocabulary. Check addons raise these, or subclasses with their own code, instead of bare exceptions, and that GraphQL maps them in one place.

#### BS-24 · Project composition and typing: app config, settings, addon discovery, mypy plugin (S, chunk 6)

`BaseConfig`, `conf.configure`, `autoconfig`, `addons.addon_modules` and the mypy plugin compose a project from addons. Mostly infrastructure: verify it after the other tasks land, and remember the plugin and test fixtures are loaded by string, so they look unused to an import scan.

#### BS-25 · Testing toolkit (M, chunk 6)

`base/testing/*` holds host composition, fixtures, permission helpers, query capture, lock races, migration and table probes, used by 21 addons. Keep it in step with every base task so addon suites test through the same helpers, and add assertions for the new patterns (for example bulk writes obey save rules).

#### BS-26 · Pattern enforcement checks (to add) (M, chunk 6)

Add Django system checks that fail when an addon bypasses an authorised base pattern: a `save()` override on a record model, a queryset that skips the guarded writes, a raw signal where change notifications apply. Only permission checks exist today. Add one check as each base task closes, so agents writing addons get immediate feedback.

#### BS-27 · Queryset toolkit: require_rebac_queryset, row_lock_queryset, prefetched, reader_queryset, unscoped and closed-update querysets (M, chunk 2, in `.old` only)

`base.old/querysets.py` had 21 names and one survives. Addons still import `require_rebac_queryset` (9), `row_lock_queryset` (9), `prefetched` (8), `reader_queryset` (7), `ReaderMemo` (6), `AngeeUnscopedQuerySet` (6), `ClosedUpdateQuerySet` and `OwnerQuerySet` (5). Decide for each: restore on the new querysets, replace with a BS-05 or BS-07 mechanic, or drop, then repoint the callers.

**Code to port lives only in the snapshot:** `base.old/querysets.py`.

#### BS-28 · Actor and subject helpers: instance_actor, user_subject_ref, record_display_label, RecordAccessSubjectRefused (M, chunk 2, in `.old` only)

`instance_actor` (10 addons), `user_subject_ref` (4), `subject_reaches_user`, `record_display_label` (5) and the refusal `RecordAccessSubjectRefused` (4) no longer exist. They decide who is acting on a record and how a record is labelled. Give them one home next to `actor_user_id` and the ReBAC glue, or replace them with model methods, and repoint the callers.

**Code to port lives only in the snapshot:** `base.old/models/identity.py`, `base.old/models/base.py`, `base.old/exceptions.py`.

#### BS-29 · Runtime contract checks: reference, ownership, parent, impl-key, router and caveat checks (M, chunk 6, in `.old` only)

`base.old/checks.py` was 673 lines; 309 remain and only permission checks survive. Gone: `check_reference_permissions`, `check_stored_impl_keys`, `check_ownership`, `check_parent_record_refs`, `check_parent_permissions`, `check_parent_permission_drift`, `check_database_routers`, `check_rebac_caveats`. Restore the ones whose contract still exists in the new base; they are the starting list for BS-26.

**Code to port lives only in the snapshot:** `base.old/checks.py`.

#### BS-30 · Untraced imports: names from grants, hooks, lineage, build, cache found in neither version (S, chunk 2, in neither version)

21 of the 75 missing base names are declared in neither `base` nor `base.old` (for example from `grants`, `hooks`, `lineage`, `build`, `cache`). They come from a layout older than the snapshot. Trace each in git history, record what it did, and assign it to the base task that should own it or mark it dropped. Do this before the other chunks start, since it can add scope to them.

**Not in the snapshot either:** trace in git history.

### SV — server

Layer 1. 93 packages need it. 6 tasks.

#### SV-01 · ASGI host and root URLs: _Application addon mounts, lifespans, readiness and CSRF views (S)

Already rewritten on the new layout: server/asgi.py (104 lines) builds _Application from addon `asgi` modules via angee.base.addons, server/urls.py and views.py hold readiness and CSRF. Nothing to restructure; verify mounts/lifespans against the addons that contribute them and note that the old graphql ASGI/websocket mount (graphql.old/asgi.py, consumers.py) has no counterpart yet.

#### SV-02 · Public origin: configured_public_origin, CSRF trust autoconfig, system check (S)

server/origins.py, checks.py and autoconfig.py are small and consistent (PublicOriginUnavailable is a base DomainError, BS-23). Only verify. server.old/ingress.py (AnonymousIngressPolicy, guard_anonymous_ingress) was dropped and one addon still imports angee.server.ingress: decide whether to restore it here or move it to its consumer.

#### SV-03 · Project CLI and serving: ServerManagementUtility, execute, runserver, serve (S)

server/management/__init__.py (_Dispatch, ServerManagementUtility, execute) plus runserver.py and serve.py are already in target shape. Verify the PROCESS_COMMANDS/BOOTSTRAP_COMMANDS split still matches the compose management commands and that `serve` and `runserver` start the same ASGI application.

#### SV-04 · Web statement timeout: per-connection PostgreSQL bound on ASGI start (S)

server/signals.py (63 lines) connects bound_web_statements once from asgi.py with a dispatch uid. In target shape; verify it only binds web connections (not Celery or management commands) and that the timeout setting is declared in server/autoconfig.py.

#### SV-05 · Anonymous ingress guard: guard_anonymous_ingress, policy, rate limit, token hook (S, in `.old` only)

`server.old/ingress.py` (207 lines) checked unauthenticated JSON submissions before elevation: size, media type, rate limit and a token hook. One addon still imports it; check whether it is webforms. Restore it as a small view decorator or middleware, or move it into the addon that owns the endpoint.

**Code to port lives only in the snapshot:** `server.old/ingress.py`.

#### SV-06 · Small pieces: profiler access rule, serving checks, signal receivers (S, in `.old` only)

`profiling.py` (who may open django-silk's recorded requests), two serving checks and three signal receivers no longer exist. Restore each only if a deployment still needs it; otherwise record it as dropped.

**Code to port lives only in the snapshot:** `server.old/profiling.py`, `server.old/checks.py`, `server.old/signals.py`.

### RS — resources

Layer 1. 79 packages need it. 11 tasks.

#### RS-01 · Model contract: ResourceLoadMixin, catalogue tiers, after_resource_load hook, checks (M)

resources/mixins.py ResourceLoadMixin declares catalogue tiers, a model check() and the after_resource_load hook; check_resource_load_mixins is registered in apps.py. Uses only Django and resources.tiers, so no repointing. Verify the hook is the only post-load extension point (compare ResourceEntryKind.after_load in kinds.py) and that catalogue rows are protected through BS-09 system-row rules, not a separate guard.

#### RS-02 · Declarations: ResourceEntry, EntryGraph, ResourceGroup, manifest, retired models (M)

resources/entries.py is 826 lines: ResourceEntry parsing/reading, EntryGraph ordering, GrantRow/GrantGroup, ResourceGroup, result dataclasses and module-level normalisers (_resource_entry, _resource_adopt_value, ...). Imports angee.base.fields.text, which no longer exists (fields are in angee.base.fields). Repoint, and split file reading (structured/tabular) from the declaration dataclasses and graph.

#### RS-03 · Import pipeline: AngeeResource, BaselineResource, XrefInstanceLoader, build_resource (M)

resources/loader.py is 1005 lines; AngeeResource carries about 20 private adoption helpers (_adopt_identity, _row_matches_condition). It imports update_fields_with_auto_now and ClosedUpdateQuerySet, which the new base does not define, and _restore_auto_fields writes auto_now columns with queryset.update(), bypassing save. Adopt BS-03 and BS-07/BS-09 for those writes, use StateTransitions (BS-12) as-is, and extract adoption matching into its own class.

#### RS-04 · Load orchestration: ResourceManager validate/load/diff/upsert_target, no-database checks (M)

resources/managers.py is 755 lines; ResourceManager mixes ledger writes (upsert_target, bind_instance), xref resolution, validation and load/diff orchestration. Imports missing angee.base.fields.identity/.text and update_fields_with_auto_now; check whether lock_if_supported exists in new base (BS-10). Keep ledger queries on the manager and move orchestration (_import_groups, _run_post_load_hooks, diff_addons) to a service class.

#### RS-05 · Ledger: Resource model, ResourceQuerySet, ResourceTier, move_seed_ledger, merge guard (S)

resources/models.py Resource is a plain AngeeModel with StateField tier and no save() override; ResourceQuerySet (seeding, seeded_target_keys, retired_seed_keys) sits in managers.py. Imports missing angee.base.fields.state/.text and angee.base.models.base. Repoint, check tier needs StateField (BS-12) or just a choices field, and confirm seeded_record_merge_guard still plugs into ANGEE_MERGE_GUARDS (BS-17).

#### RS-06 · Xref resolution and import widgets: resolve_xref, Xref/RecordRef/ContentType/JSON widgets (M)

resources/widgets.py (345 lines) has XrefWidgetMixin plus FK/M2M/RecordRef/ContentType/JSON widgets and three overloaded resolvers (resolve_xref, resolve_ledger_xref, split_xref). RecordRefField.save() at line 83 is an import-export field hook, not a model save. Repoint angee.base.fields.text, verify RecordRef handling against BS-16, and check whether resolve_xref and ResourceManager.resolve duplicate each other.

#### RS-07 · Grant fixtures: GrantRow, GrantGroup, materialize_grant_groups (S)

resources/grants.py imports write_grants from angee.base.grants and RecordRef/canonical_subject_ref from base.models.identity; none exist there now (RecordRef is in base.models.refs, canonical_subject_ref in base.rebac, write_grants has no equivalent). materialize_grant_groups dedupes, reads existing tuples, then writes the missing ones: rebuild that on the BS-05 grant-writing API and keep the no-op-on-reload behaviour.

#### RS-08 · Pluggable sources and entry kinds: ResourceSource, PathSource, ResourceEntryKind (S)

resources/sources.py (ResourceSource, PathSource) and kinds.py (ResourceEntryKind) are ImplBase registries with check_impl_registry checks, already on the new angee.base.implementations (BS-19). In target shape; verify that integration addons registering extra sources or kinds still match the classmethod signatures (normalize, materialize_entry, read, after_load).

#### RS-09 · Catalogue build integration: CatalogueIntegration model declarations (S)

resources/build.py CatalogueIntegration (60 lines) produces model declarations and retired primary keys for the composer. Imports only resources.mixins and tiers. Verify against BS-24 that the ModelDeclaration/ModelComposition types it returns match the current compose API; no restructuring expected.

#### RS-10 · CLI and lifecycle: resources command, app provision/checks, signals, exceptions (S)

management/commands/resources.py (123 lines) dispatches validate/load/diff to Resource.objects; apps.py registers four checks and compose_provision; signals.py has pre_load; exceptions.py defines ResourceLoadError and DatabaseRequired as RuntimeError. Check whether the exceptions should derive from base DomainError (BS-23) and whether pre_load fits BS-18 or should stay a plain Django signal.

#### RS-11 · Testing: concrete Resource ledger app for addon suites (S)

resources/testing provides a concrete Resource ledger (db_table test_resources_resource) and re-exports ContentTypeRow from resources/tests/models.py, so a shipped testing package depends on the tests package. Move ContentTypeRow into testing/, align with BS-25 conventions, and verify addon suites install angee.resources.testing rather than declaring their own ledger.

### JB — jobs

Layer 1. 65 packages need it. 6 tasks.

#### JB-01 · Task submission: enqueue_task after commit (M)

enqueue.py (39 lines) sends one named Celery task in transaction.on_commit and is the single submission path. It looks fine. Verify other addons call enqueue_task and do not call celery_app.send_task or .delay() directly, and check whether it should connect to BS-18 on-commit change notifications.

#### JB-02 · Celery app and settings: celery.py, autoconfig, JobsConfig, celery management command (S)

celery.py, autoconfig.py, apps.py and the celery management command are small settings and wiring files with no logic. Verify only; check that settings are contributed the BS-24 way and JobsConfig.ready() only connects signals.

#### JB-03 · Beat schedule: DatabaseScheduler, periodic_now (S)

scheduler.py (69 lines) subclasses django-celery-beat's DatabaseScheduler to prune rows no longer declared in code and keep the last schedule on a database error; periodic_now is a small time helper. It looks fine. Verify only.

#### JB-04 · Worker gate and task scope: RequireProvisioned bootstep, evaluator scope signals (S)

signals.py imports ensure_evaluator_scope from angee.base.querysets, where it no longer exists. Repoint to the BS-05 evaluator scope API (or rebac's own evaluator_scope) so tasks and requests open the scope the same way. bootsteps.py (14 lines) is fine.

#### JB-05 · Time budgets: task_time_budget, task_claim_lease (S)

timeouts.py (28 lines) derives two time budgets from the Celery limits. It looks fine. Verify callers (workflows execution, integrate) use these functions and do not compute their own budgets from the settings.

#### JB-06 · Testing helpers and skill docs: capture_task_sends, capture_tasks, jobs-tasks skill (S)

testing.py (47 lines) patches celery_app.send_task and exposes a pytest fixture; skills/ is documentation. Check whether the fixture should be re-exported from the BS-25 testing toolkit, and update the jobs-tasks skill text for any renamed API.

### WB — web

Layer 2. 90 packages need it. 13 tasks.

#### WB-01 · Web runtime manifest build: WebRuntime, WebIntegration, tailwind sources, pages caddy (M)

src/angee/web/build.py (511 lines) is the whole Python side: WebRuntime mixes manifest building, package.json parsing/validation (_package_document, _asset_entries, _page_entries, _codegen_entry), tailwind source CSS and Caddy page config in one class. It imports no angee.base modules, so nothing needs repointing. Split the package-declaration parsing from the three renderers and verify WebIntegration output is unchanged (BS-24).

#### WB-02 · @angee/app shell: createApp, defineAddon, route tree, menus, containers, providers (L)

packages/app: create-app.tsx (1170 lines), define-addon.ts (578), resource-projection.ts (650) and menus.ts (442) carry the shell; create-app.test.ts is 2707 lines and architecture-guardrails.test.ts 1861. Split create-app.tsx by concern (providers, route tree, containers, error reporting) and check whether resource-projection.ts duplicates projection logic in @angee/metadata (projection.ts). Only file sizes and names were sampled.

#### WB-03 · @angee/app auth and tooling: LoginPage, OAuthCallback, web-codegen, vite/vitest config (M)

packages/app/src/auth (LoginPage.tsx 477 lines, OAuthCallback, UsernamePasswordForm) is tested; config/vite.ts is 1103 lines with no test file beside it (covered indirectly by src/web-codegen-vite.test.ts, 935 lines), and web-codegen.mjs / shell-settings.mjs are untyped .mjs with hand-written .d.mts. Split vite.ts into codegen plugin, prebundle and server config; check whether the .d.mts files still match the .mjs exports.

#### WB-04 · @angee/metadata: resource and field metadata, permissions, query/filter model, invalidation (L)

packages/metadata is small (5.7k lines, 37 files) and nearly every module has a test. query.ts (959 lines) holds the whole query/filter model and artifact.ts (471) the artifact reader. Mostly verify: after the graphql web resource contract changes (resource_metadata projection), update artifact-schema.ts/fields.ts to the new field and permission shapes; split query.ts only if the filter model and sort/group model separate cleanly.

#### WB-05 · @angee/refine: data provider, dialect hooks, operations, batching, router, transport auth (L)

packages/refine: provider.ts (728), operations.ts (680), dialect/hooks.tsx (599) and dialect/authored-hooks.tsx (450) expose two parallel hook families (useAngee* for resources, useAuthored* for hand-written documents), Check that batching (query-batch.ts), keyset feed and invalidation (query-invalidation.ts) are implemented once and shared by both families; update operations.ts for the new Hasura write/ActionResult shapes.

#### WB-06 · @angee/ui primitives: ui/ components, lib helpers, theme tokens, runtime contexts, i18n (L)

packages/ui/src/ui has 54 primitive files (11.3k lines), lib 32, theme 8, runtime 9. Sampled coverage: about 36 primitives have no test (dialog, field, input, popover, number-field, combobox) and about 25 have no story named after them (card, dialog, select, table, tabs, tree). Add the missing stories/tests, and check whether menu-parts.tsx, dropdown-menu, context-menu and action-menu share one item implementation.

#### WB-07 · @angee/ui chrome and layouts: AppRail, TopBar, Spotlight, Breadcrumb, page, toolbars (L)

packages/ui/src/chrome (29 files, 4.6k lines), layouts, page and toolbars. AppRail.tsx (482), AppRailTree.tsx (389), AppChooser.tsx (386) and menu-tree.ts (596) all walk the menu tree; check whether tree traversal lives only in menu-tree.ts. There are two page folders, src/page (PageHeader, SplitPanes) and src/views/page (Field, Column, Action declarations),; rename one. Sampled by file list only.

#### WB-08 · @angee/ui resource views: list, board, grouped, search, selection, bulk, trash/archive (L)

packages/ui/src/views/resource is 19.3k non-test lines in 55 entries, flat resource-view-*.ts files beside list-view/, surface/, model/ folders. resource-view-utils.ts is a 7-line re-export of utils/ beside resource-view-utilities.tsx; ListView.tsx, List.tsx, RowsListView.tsx, GroupedList.tsx (764) and ResourceList.tsx are five list entry points. trash.tsx (471) and archive.tsx (93) each define Bulk*/Selection* actions; give them one shared shape.

#### WB-09 · @angee/ui record forms: form views, widgets, relation views, access views (L)

packages/ui/src/views/form is 11.4k non-test lines: use-form-view-save.ts (1245), form-view-model.ts (1104), form-view-surface.ts (1059), form-view-body.tsx (938), validation-errors.ts (703). Split save into payload building, nested-lines writes and error mapping (BS-08 inputs, graphql ActionResult errors). Check FormView, MutationDialog and ActionFormDialog share one submit path. Widgets, relation and access views sampled by size only.

#### WB-10 · @angee/ui specialised views: gantt, calendar, tree, graph editor, gallery, dashboard (L)

gantt is the outlier: gantt-view.tsx is 4419 lines, gantt.tsx 1813, gantt-dnd.tsx 1005 (10.6k lines, only 5 test files). Split gantt-view.tsx into data mapping, toolbar and surface, and check whether its drag code reuses lib/dnd.ts. Dashboard code is in two folders (src/dashboard 2.5k lines and src/views/dashboard 90 lines); merge or document. Check calendar, tree and graph props follow the same collection-surface contract as list/board.

#### WB-11 · @angee/ui shared blocks: communication/chat, feedback, fragments, preview (M)

packages/ui/src/communication/message/index.tsx (1034 lines) and chat/index.tsx (475) each hold a whole feature in one index file while their tests are already per component (MessageRow.test, ReactionBar.test, ChatBar.test). Split the two index files into the components the tests name. fragments (27 files), feedback and preview are small and tested; ModalsHost.tsx (401) is the only large one. Sampled by file list and sizes.

#### WB-12 · Storybook: component stories, design-system pages, catalog (M)

packages/storybook has about 135 story files; stories.test.tsx composes and renders only this package's own stories, and its header says addon stories needing generated documents are not imported, so the 13 src/angee/*/web/src/*.stories.tsx files are untested. No story is named after card, dialog, select, table, tabs or tree. Add missing stories and decide how addon stories get a smoke test.

#### WB-13 · E2E toolkit: auth, GraphQL client, page objects, record-access helpers (S)

packages/e2e is 504 lines: auth.ts, graphql.ts, record-access.ts, env/config and a PageObject base in pom.ts that only has goto(); no concrete page objects for list, form or login ship here. auth.ts has no test. Verify GraphQL documents in graphql.ts/record-access.ts against the refactored schema, and check whether shared page objects for the reusable views should live here for the example app's e2e run.

### GQ — graphql

Layer 2. 82 packages need it. 19 tasks.

#### GQ-01 · Hasura resource API: hasura_model_resource, AngeeHasuraWriteBackend create/update/delete (L, partly in `.old`)

graphql/data/hasura.py is now 79 lines (was 3040 in graphql.old): the backend does full_clean()+save()/delete() and leaves rules to the model (BS-05, BS-06). 20 addons still import removed names (public_pk_decoder, declared_hasura_resource_fields, CreationClaim, HierarchyWriteBackend, SortAlias, HasuraLines). Per name: re-add a thin version here, replace with a base mechanic (BS-08 nested lines, BS-14 hierarchy), or delete at the call sites.

**Part of this is only in the snapshot:** graphql.old/data/hasura.py (3,040 lines, 79 now).

#### GQ-02 · Node identity and scalars: AngeeNode public id, register_field_type (L)

graphql/node.py is 14 lines (AngeeNode.id = public_id) and field_types.py registers five scalars. Removed and still imported widely: angee.graphql.ids (PublicID in 30 addons, require_instance_for_id, optional_public_id), NODE_DISPLAY_NAME_DESCRIPTION, ReferenceDisplayRead. Define the single id-argument pattern on top of BS-02 (instance_from_public_id, with_public_id) and repoint every resolver to it. A required id that resolves to nothing raises ObjectDoesNotExist (BS-23), not the old ValidationError(code="not_found"); the per-call `not_found=` wording then reaches no one, so drop it.

#### GQ-03 · Action outcomes: ActionResult, validation errors, ActionQuery selection limit (L)

graphql/actions.py keeps only ActionResult, from_validation_error and ActionQuery (44 lines, was 400). Addons still import action_guard (20 addons), session_user (17), authorized_action_target/authorized_permission_target (13 each), resolve_action_target, ActionSelectionInput, many_actions. Decide the one action shape: model method raises, resolver maps errors (BS-23) and loads the target through the scoped manager (BS-05); then rewrite callers.

#### GQ-04 · Related counts: RelatedCount declarations, count_related, RelatedCountQuery, check (M)

graphql/related_counts.py (161 lines) is rewritten: RelatedCount declarations come from the ANGEE_GRAPHQL_RELATED_COUNTS hook, count_related runs one annotated query, check_related_counts is registered in apps.py. Verify counts go through the actor-scoped queryset (BS-05) and that addons declaring counts use the new declaration signature.

#### GQ-05 · Schema assembly and serving: AngeeSchema, schema_parts, build_schema, endpoint, urls (S, partly in `.old`)

graphql/schema.py (91 lines) assembles schema_parts from addon `schema` modules; views.py and urls.py serve it. 24 addons still import GraphQLSchemas, 13 import SCHEMA_PART_KEYS, and `changes`/subscriptions (23 addons), publishing and capabilities (permissions_field in 15) are gone. Settle the addon contribution format (the `schemas` dict used in iam/schema.py) and decide where subscriptions and permission fields live before repointing.

**Part of this is only in the snapshot:** graphql.old/schema.py (`GraphQLSchemas`; 870 lines), `graphql.old/views.py`.

#### GQ-06 · Schema snapshot: SchemaIntegration SDL artifact, schema drift-check command (S)

graphql/sdl.py SchemaIntegration renders SDL and metadata artifacts; management/commands/schema.py --check compares them with COMPOSE_OUTPUT_DIR. In target shape. Verify one addon importing the old GraphQLSdl name is repointed and that the check fails on a stale *.metadata.json as well as *.graphql.

#### GQ-07 · Web resource contract: resource_metadata projection of Hasura resources (S)

graphql/data/metadata.py is 171 lines (was 1222 plus contracts.py and resource_fields.py): resource_metadata projects a HasuraResource and reads ArchiveMixin/TrashMixin (BS-11). Removed names still imported: resource_field_widget, DataResource* contracts, data_resource_contributions, status_display, money_currency_field. Check with the @angee/metadata consumer which keys the web side still needs before restoring any.

#### GQ-08 · Trash mutations: TrashMutation trash_record, restore_record (S)

graphql/trash.py (63 lines) is in target shape: one _change_trash locks the row through including_trashed().with_action('delete').trash_targets() and calls record.trash()/restore() (BS-11). Verify the queryset methods exist on base TrashQuerySet (check with_action), and that graphql.old/deletion.py consumers (DeletePreview in 8 addons, delete_by_public_id) get a replacement or are removed.

#### GQ-09 · Implementation choices: ImplChoice, ConsoleImplChoicesQuery, ImplementationChoicesMixin (S)

graphql/impl.py and mixins.py wrap base ImplChoice/impl_choices and readable_impl_defaults (BS-19) with an admission hook setting. In target shape. Verify the one caller of the removed angee.graphql.checks.check_impl_choices_admission now relies on check_callable_settings in apps.py.

#### GQ-10 · Test toolkit: execute_schema, addon_schema, result_data, schema_addon, measure_graphql_document, graphql_request (L, in `.old` only)

`graphql.old/testing` is the most-used part of the old package: `execute_schema` (39 addons), `addon_schema` (34), `result_data` (34), `schema_addon` (20), `measure_graphql_document` (14), `graphql_request` (11). The new package has no testing module, so addon suites that test through GraphQL cannot run. Rebuild it on the new schema assembly first; most other tasks are verified through it.

**Code to port lives only in the snapshot:** `graphql.old/testing/`.

#### GQ-11 · Change subscriptions: changes, ChangePayload, publishers, WebSocket consumer and routes (L, in `.old` only)

`subscriptions`, `events`, `publishing`, `consumers`, `asgi` and `middleware` delivered model-change events over WebSocket; `changes` is imported by 23 addons, `connect_publishers` by 4. None of it exists in the new package. Rebuild it as the transport adapter over BS-18 change notifications, with read gating applied to payloads.

**Code to port lives only in the snapshot:** `graphql.old/subscriptions.py`, `graphql.old/events.py`, `graphql.old/publishing.py`, `graphql.old/consumers.py`, `graphql.old/asgi.py`, `graphql.old/middleware.py`.

#### GQ-12 · Action guards and targets: action_guard, session_user, authorized_action_target, resolve_action_target (L, in `.old` only)

`ActionResult` survives (GQ-03), but `action_guard` (20 addons), `session_user` (17), `authorized_action_target` (13), `authorized_permission_target` (13) and `resolve_action_target` (7) do not. Define the one way a mutation resolves its target, checks permission and reports refusal, then repoint every addon action mutation.

**Code to port lives only in the snapshot:** `graphql.old/actions.py`.

#### GQ-13 · Guard-aware relation fields: actor_scoped_to_one, actor_scoped_to_many, RecordReferenceNode (L, in `.old` only)

`graphql.old/relations.py` (539 lines) provided `actor_scoped_to_one` (18 addons), `actor_scoped_to_many` (8) and `RecordReferenceNode` (6), which stop a related record leaking past the reader's permissions. Restore them on the new node types or prove the scoped managers of BS-05 already give the same guarantee, with a test for each relation kind.

**Code to port lives only in the snapshot:** `graphql.old/relations.py`.

#### GQ-14 · Permission answers: permissions_field, held_permissions, PermissionsExtension (M, in `.old` only)

`graphql.old/capabilities.py` exposed what the current actor may do on a record: `permissions_field` (15 addons), `held_permissions` (8), `PermissionsExtension` (5), `permission_expression` (5). The web UI reads these to show or hide actions. Restore as one field on `AngeeNode`, computed in bulk for lists.

**Code to port lives only in the snapshot:** `graphql.old/capabilities.py`.

#### GQ-15 · Public-id helpers for resolvers: require_instance_for_id, optional_public_id, instance_for_id, public_pk_decoder (M, in `.old` only)

`graphql.old/ids.py` and the Hasura bridge provided `require_instance_for_id` (15 addons), `optional_public_id` (9), `instance_for_id` (5) and `public_pk_decoder` (20). GQ-02 covers `AngeeNode` only. Replace them with thin wrappers over the BS-02 resolvers (`instance_from_public_id`) so there is one decode path, and repoint the callers.

**Code to port lives only in the snapshot:** `graphql.old/ids.py`, `graphql.old/data/hasura.py`.

#### GQ-16 · Delete preview: DeletePreview, delete_by_public_id, preview metadata (M, in `.old` only)

`graphql.old/deletion.py` (620 lines) built the confirmation that shows what a delete will take with it: `DeletePreview` (8 addons), `delete_by_public_id` (3). Rebuild it on the BS-16 deletion policy so the preview and the real delete use the same collector.

**Code to port lives only in the snapshot:** `graphql.old/deletion.py`.

#### GQ-17 · Resource metadata projection: resource fields, query contract, widgets, pydantic resources, lookups (L, in `.old` only)

`data/contracts`, `data/metadata`, `data/resource_fields`, `data/query`, `data/final_schema`, `data/pydantic_resource` and `data/lookups` were about 3,300 lines; GQ-07 covers the small part that is left. Still imported: `declared_hasura_resource_fields` (10), `declared_hasura_write_relation_fields` (4), `resource_field_widget` (3). This generates list and form views from the backend; decide how much moves to web (BS-20) and restore the rest.

**Code to port lives only in the snapshot:** `graphql.old/data/contracts.py`, `graphql.old/data/metadata.py`, `graphql.old/data/resource_fields.py`, `graphql.old/data/query.py`, `graphql.old/data/final_schema.py`, `graphql.old/data/pydantic_resource.py`, `graphql.old/data/lookups.py`.

#### GQ-18 · Read gating, sharing and merge verbs: ChangeReadGate, record sharing mutations, merge mutation (M, in `.old` only)

`access.py` (`ChangeReadGate`, 4 addons), `sharing.py` (GraphQL for direct record sharing) and `merge.py` (the shared merge verb) are gone. The IAM admin pages already fail on missing `record_access` operations. Restore them as thin verbs over BS-05 `SharingMixin` and BS-17 `MergeableMixin`, next to the trash mutations of GQ-08.

**Code to port lives only in the snapshot:** `graphql.old/access.py`, `graphql.old/sharing.py`, `graphql.old/merge.py`.

#### GQ-19 · Small pieces: error classification, InputReference, introspection helpers, checks, settings (S, in `.old` only)

Gone without replacement: `errors.py` (classifying domain and framework exceptions for responses), `inputs.py` (`InputReference`, 4 addons), introspection helpers (3 names still imported), two GraphQL system checks and the settings fragment. Restore each only where a caller remains, and map errors through BS-23.

**Code to port lives only in the snapshot:** `graphql.old/errors.py`, `graphql.old/inputs.py`, `graphql.old/introspection.py`, `graphql.old/checks.py`, `graphql.old/autoconfig.py`.

### IA — iam

Layer 3. 78 packages need it. 17 tasks.

#### IA-01 · Testing toolkit: create_user, create_platform_admin, stable_user_factory, can, fresh (L)

iam/testing/__init__.py is 57 lines: create_user, create_platform_admin, fresh, can, stable_user_factory. iam's own tests import angee.graphql.testing.documents/schemas, which no longer exist (execute_schema is imported from 39 addons, addon_schema from 34), and other addons import the removed iam.testing.fixtures (iam_admin, LOGIN) and testing.roster. Rebuild the shared GraphQL test helpers once (BS-25) and repoint all suites; this is the large part.

#### IA-02 · User model: User, UserQuerySet, UserManager, kind/audience, preferences, subjects (M, partly in `.old`)

iam/models.py (485 lines) holds User, UserQuerySet, UserManager on AngeeDataModel + RevisionMixin (BS-01, BS-10). No save()/delete() override. Check that manageable_by/may_run/viewable_by/colleagues_of belong on the queryset rather than repeating ReBAC rules (BS-05), that update_preferences validates through the save pipeline (BS-06), and repoint importers of the removed angee.iam.identity helpers (user_public_id in 9 addons, user_label).

**Part of this is only in the snapshot:** iam.old/models.py (1,488 lines, 485 now).

#### IA-03 · GraphQL identity types and people reads: UserType, GroupType, CurrentUserType, colleagues (M, partly in `.old`)

iam/schema.py (378 lines) defines CurrentUserType, UserType, GroupType, ViewablePersonType and the people queries on AngeeNode with hasura_model_resource. Verify field-level read rules (read__email in permissions.zed) are enforced by the model layer, not in resolvers, and that subject label lookups (User.objects.subject_labels) are one query. Old IAMPrincipalGrantType and iam.roles (1234 lines) are gone; one addon still imports them.

**Part of this is only in the snapshot:** iam.old/schema.py (1,235 lines).

#### IA-04 · Groups and roles: Group, Role, IAMProtected, admin_role, group member mutations (S)

Group, Role and IAMProtected in iam/models.py are plain AngeeModel/AngeeDataModel records; membership is the `members` relation mirrored into ReBAC by permissions.zed. add_group_member/remove_group_member in schema.py should call a model/manager method, not edit the m2m in the resolver: check where the write lives. Repoint importers of platform_admin_role, subject_has_role, subject_permitted (old iam.roles).

#### IA-05 · Service accounts: ServiceUserMixin, upsert_service_account (S)

ServiceUserMixin.sync_service_user/deactivate_service_user and UserManager.upsert_service_account (iam/models.py:168) do a get_or_create then a field-diff save with a hand-written update_fields list. Move the changed-fields save onto the base save pattern (BS-03, BS-06) and verify the addons that own service users all go through this one method.

#### IA-06 · Authentication: ModelBackend, login/logout, change password, first-admin provision (S)

iam/backends.py ModelBackend (31 lines), login/logout/change_password in schema.py and first-admin creation in apps.py compose_provision are small and clear. Verify. The old iam.auth module (authenticate_once, SESSION_BACKEND, mark_spent_credential) is gone and 2 addons still import it: check whether the OIDC integration needs a public replacement.

#### IA-07 · Account actions: UserAccountAction, set active, rename, issue/reset/set password (S)

Account actions are model methods on User (set_active, rename, issue/reset/set password) sharing lock_for_account_action and _save_action, guarded by expected_revision (BS-10) and per-action ReBAC permissions. Shape is right. Check that _save_action's manual `user.save(update_fields=...)` under system_context matches the base write-restriction pattern (BS-09), and restore or drop check_account_actions (iam.checks is missing but a test imports it).

#### IA-08 · View-as: ViewAsMiddleware, ViewAsReadOnlyExtension, IAMViewAsQuery, admit_view_as (S)

iam/middleware.py ViewAsMiddleware binds request.view_as after User.objects.admit_view_as; ViewAsReadOnlyExtension in schema.py blocks mutations. It imports graphql_endpoint and the iam `schemas` dict at module import, coupling middleware to schema assembly: check whether GUARDED_SCHEMAS can be computed lazily. Repoint the addon importing the removed angee.graphql.view_as.ViewAs.

#### IA-09 · ReBAC and guards: permissions.zed, PlatformAdminPermission, is_platform_admin, autoconfig (S)

iam/permissions.zed defines angee/role, auth/group, auth/user, iam/audience, iam/protected; iam/permissions.py has is_platform_admin and PlatformAdminPermission; autoconfig sets backends. Verify against BS-05 that no resolver re-implements these rules and that callers of the old is-admin helpers (iam.roles.platform_admin_role, subject_has_role) use is_platform_admin or User.is_admin.

#### IA-10 · Web sign-in and account UI: IamLoginPage, account-actions, ChangePasswordMenuItem (S)

iam/web/src: IamLoginPage.tsx (54 lines), account-actions.tsx (249), ChangePasswordMenuItem.tsx (20), each with a test. Only verify that documents.ts matches the rewritten iam/schema.py mutations (login, changePassword, setUserActive, renameUser, issue/reset/setUserPassword) and that expected_revision is passed on every account action.

#### IA-11 · Web sharing components: ShareAccess, PrincipalAccess, SubjectControl, assignment subjects (M)

iam/web/src ShareAccess.tsx (407 lines) and PrincipalAccess.tsx (172) are the sharing UI; SubjectControl and assignment-subjects supply pickers. The backend sharing API they called (graphql.old/sharing.py, IAMPrincipalGrantType, principal_record_grants) is gone: define the GraphQL surface over base sharing (BS-05 grant_record_access/list grants) first, then check ShareAccess and PrincipalAccess for duplicated subject-row rendering.

#### IA-12 · Web admin pages: Users, Groups, Roles, Grants, Relationships, Schema, Overview (M)

iam/web/src/views: SchemaPage.tsx is 490 lines, OverviewPage.tsx 184, the rest under 80. Users/Groups/Roles/Grants/Relationships pages share list-config.ts and identity-rows.ts. Check that Grants, Relationships, Schema and Overview pages still have backend queries after the iam.roles and iam_console changes, split SchemaPage if it mixes fetching and rendering, and add tests for RolesPage, GroupsPage, RelationshipsPage (none today).

#### IA-13 · Role and grant computations: platform_admin_role, subject_has_role, principal grants, role/grant/member rows (L, in `.old` only)

`iam.old/roles.py` is 1,234 lines with 44 names and none survive: `platform_admin_role`, `subject_has_role`, `subject_permitted`, `principal_record_grants`, the role, grant and group-member rows, and the guest-grant guards. IA-04 and the admin pages of IA-12 depend on it; those pages currently fail with 14 GraphQL document errors. Rebuild the minimum the admin pages and other addons call, on top of BS-05 grants.

**Code to port lives only in the snapshot:** `iam.old/roles.py`.

#### IA-14 · Subject identity and user labels: user_public_id, user_label, user_display_label, label expressions (M, in `.old` only)

`iam.old/identity.py` provided `user_public_id` (9 addons), `user_label` (3), `user_display_label` (2), `group_subject_type` and label expressions for querysets. Put them on the `User` model and its queryset as methods and annotations, and repoint the callers. Pairs with BS-28.

**Code to port lives only in the snapshot:** `iam.old/identity.py`.

#### IA-15 · Audit user references in GraphQL: AuthoredRefMixin, TrashedRefMixin, user label prefetch (M, in `.old` only)

`iam.old/audit.py` projected 'created by' and 'trashed by' onto any GraphQL type: `AuthoredRefMixin` (6 addons), `TrashedRefMixin` (4), `user_label_prefetch`. Restore as type mixins over BS-03 `AuditMixin` and BS-11 trash stamps, with the user labels fetched in one query per list.

**Code to port lives only in the snapshot:** `iam.old/audit.py`.

#### IA-16 · Sign-in hardening and account signals: authenticate_once, spent credentials, sign-in receivers, checks (S, in `.old` only)

Gone: `authenticate_once`, `mark_spent_credential`, `can_authenticate_user`, the sign-in and account-deletion receivers, the session middleware and the sealed account-permission checks. Check which of these Django or django-axes already cover after the IAM rewrite, restore the rest, and confirm with whoever did the rewrite which removals were intended.

**Code to port lives only in the snapshot:** `iam.old/auth.py`, `iam.old/signals.py`, `iam.old/middleware.py`, `iam.old/checks.py`.

#### IA-17 · Testing fixtures: contract-campaign fixtures and the roster test app (S, in `.old` only)

`iam.old/testing/fixtures.py` and the roster test app are each still imported by one addon. Fold what is still needed into the IA-01 testing toolkit and delete the remaining imports.

**Code to port lives only in the snapshot:** `iam.old/testing/fixtures.py`, `iam.old/testing/roster/`.

### TL — timeline

Layer 3. 74 packages need it. 6 tasks.

#### TL-01 · Kind contract: TimelineKind, Presentation, timeline_kinds hook, actor_label (M)

kinds.py is clean (ABC TimelineKind, Presentation dataclass, lru_cached timeline_kinds registry) but imports resolve_hooks from angee.base.hooks, which no longer exists. Repoint to the BS-19 hook/pluggable mechanism (check what replaces resolve_hooks; the new base has no hooks module yet) and keep the ANGEE_TIMELINE_KINDS setting and duplicate-id check.

#### TL-02 · Timeline read: Timeline lines/counts/attention/page via one SQL union, Page/Entry (S)

reading.py (272 lines) builds one CTE union and hydrates per kind with in_bulk; no per-row queries seen. Only repoint imports: generic_pointer_target moved from angee.base.fields.relations to angee.base.models.merge_references, PublicID from the removed angee.graphql.ids to the graphql node identity module; public_id_for and KeysetOrder/keyset_signer still resolve (BS-02, BS-22). Verify the single-statement tests still pass.

#### TL-03 · Change invalidation: events queue and broadcast, model-change wiring in apps (S)

apps.py wires four receivers through connect_for_models from the removed angee.base.signals and check_hooks from removed angee.base.hooks; events.py needs RecordRef (now models.refs), generic_pointer_model (now models.merge_references) and broadcast_group (angee.graphql.publishing is gone). before_save re-reads the previous row and queue_updates loops per instance; move to the BS-18 observer API and check whether the bulk path can batch.

#### TL-04 · GraphQL: TimelineQuery timeline/attention, TimelineSubscription (S)

schema.py (117 lines) imports PublicID and require_instance_for_id from the removed angee.graphql.ids, subscribe_group from the removed angee.graphql.subscriptions and RecordRef from models.identity (now angee.base.models.refs). Repoint to the new graphql node identity (BS-02) and whatever replaces subscribe_group; check that the subscription still rechecks record read access on delivery. No logic change expected.

#### TL-05 · Web: RecordTimelinePane, useTimelineFeed, NeedsYouChrome (S)

web/src is about 270 lines: RecordTimelinePane.tsx (115), useTimelineFeed.ts (31), NeedsYouChrome.tsx (37). It already uses the shared TimelineRail from @angee/ui and keysetFeedRows from @angee/refine. Looks fine; regenerate documents.console.ts after the schema is rebuilt and verify the existing useTimelineFeed test. There is no test or story for RecordTimelinePane itself.

#### TL-06 · Testing: assert_occurs, assert_branch_omitted, read_timeline (S)

testing.py (71 lines) imports addon_schema, execute_schema and result_data from the removed angee.graphql.testing package and changeset from angee.provenance.context; public_id_of and statement_startswith still resolve in the new base. Repoint to the new GraphQL test helpers (check where they land, BS-25). The tests/ folder exercises provenance, messaging, workflows and nexus kinds, so the suite needs those addons refactored first.

### SC — scheduling

Layer 3. 29 packages need it. 5 tasks.

#### SC-01 · Recurrence: Recurrence RRULE value, bounded expansion, utc_stamp, moment_after (M)

recurrence.py (747 lines) is a pure value object over dateutil rrule; it imports only angee.scheduling.zones and writes no rows. It looks fine. Verify only, and check whether the module-level private helpers (lines 86-450) should be grouped so the file is easier to read.

#### SC-02 · Due rules: DueRule, Term, Anchor, Offset, Align, Repeat, Counter, Due, DueStatus (M)

due.py (767 lines) holds pydantic value classes and imports django_validation_errors from angee.base.exceptions, which exists. No ORM writes. It looks fine; check that pydantic-to-Django error conversion uses the single BS-23 helper everywhere and is not repeated in fields.py.

#### SC-03 · Model fields: RecurrenceField, TimeZoneField, DueRuleField (M)

fields.py (149 lines) defines RecurrenceField, TimeZoneField and DueRuleField and registers GraphQL types through angee.graphql.field_types, which exists. DueRuleField normalizes in to_python, get_prep_value and pre_save, so bulk writes are covered. Check the JSON field against BS-20/BS-21 so validation is not done a second way, and repoint the test that imports the missing graphql.data.resource_fields.

#### SC-04 · Time zones: get_zone_names, get_zone_info, validate_zone_name, require_aware (S)

zones.py (90 lines) wraps zoneinfo with cached name lookup, validation and require_aware. No base imports and no smell. Verify only; check whether require_aware duplicates an aware-datetime guard elsewhere in base.

#### SC-05 · Addon contract: SchedulingConfig, README (S)

apps.py (64 lines) and README describe the addon contract; there are no models, so no migrations or ReBAC. Verify the README matches the public names after any renames and that the app declares its dependencies the BS-24 way.

### PV — provenance

Layer 4. 73 packages need it. 16 tasks.

#### PV-01 · History capture core: ModelHistory, HistoryMixin, ModelHistoryManager, HistoryQuerySet (L)

history.py and querysets.py are the capture core: HistoryMixin overrides save_base()/delete() to require a changeset and record baselines; HistoryQuerySet overrides update/bulk_create/delete so set writes capture the same versions. Keep the behaviour, but hook capture into the BS-06/BS-07 pipeline instead of its own save_base wrapper, and check whether bulk_update is covered.

#### PV-02 · Angee history adapters: contrib HistoryMixin/ModelHistory, AngeeHistory managers/querysets (L)

contrib/angee/{history,querysets,managers}.py import missing angee.base.lineage, .preflight, .models.persistence and AngeeUnscoped*/MergeableUnscoped*/row_lock_paths. HistoryMixin.initialize_rows/save_update hook the old persistence pipeline. Repoint to BS-05/BS-06/BS-07/BS-17 and fold the three querysets with identical capture_queryset/keys/batches bodies into one mixin.

#### PV-03 · History revert and redaction: authorize_revert, stage_revert, revert_row, revert_blockers (M)

Revert lives on ModelHistory in contrib/angee/history.py (694 lines): revert_blockers, redacted, snapshot_allows, authorize_revert, stage_revert, revert_row, plus HistoryMixin.admitted_reverts/revertable_changesets. It uses candidate_relationships from the missing angee.base.preflight; repoint to BS-05. Move revert to its own module so the history declaration is not also the revert service.

#### PV-04 · Changeset context: changeset(), current/require_changeset, write_group, boundary rows (L)

context.py (389 lines) owns changeset(), current/require_changeset, the lazy boundary row and write_group; no angee.base imports, looks fine. Verify that BS-06 single saves and BS-07 bulk/set writes reach current_changeset(required=True, record=True) through one place, and resolve the two classes named ChangesetRequired (context.py and contrib/angee/exceptions.py).

#### PV-05 · Changeset storage: Changeset, ChangesetQuerySet/Manager claims, creation_fingerprint (M)

Changeset.save() in models.py writes actor grants inline via write_grants from the missing angee.base.grants; the file also imports missing fields.state, AngeeUnscopedManager and instance_actor. Move the insert-time grant to the BS-05 grants hook and state to BS-12. managers.py (claim, claim_created, replay_created) and creation_fingerprint read fine; repoint only.

#### PV-06 · Attribution entrypoints: HTTP/ASGI middleware, Celery Task, management/merge context, signals (S)

middleware.py (sync and ASGI), tasks.py (Celery Task), contrib/angee/context.py (management_context, merge_context) and signals.py (capture_merge on pre_merge, capture_resource_load on pre_load) are small and each only opens changeset(). Verify they still connect after BS-17/BS-18 change the merge and resource-load signals.

#### PV-07 · Statements engine: Statement, StatementRecords, StatementManager, Aspect, StatementsMixin (L)

statements.py is 2053 lines: querysets, managers, mixins, models and the StatementRecords descriptor. StatementsMixin.save() holds the person-assertion logic behind extra kwargs; Statement.save()/delete() and _StatementQuerySet.update()/delete() stamp the changeset and refuse deletes. Split the file, move save logic to BS-06 hooks and refusals to BS-09, repoint missing fields.state, lineage, models.persistence, models.rules, ReaderMemo.

#### PV-08 · Statement pairs: StatementPair, PairAspect, StatementPairManager, pair history (M)

StatementPair, PairAspect, StatementPairManager and StatementPairHistory end statements.py, with two near-duplicate querysets (StatementPairQuerySet, _StatementPairUnscopedQuerySet) on TrashQuerySet, which base no longer exports. Move pairs to their own module on BS-11 trash and BS-17 merge; check whether PairAspect repeats StatementRecords logic.

#### PV-09 · Statement sources: SourceKind, StatementSourceMixin, StatementLinkMixin, Rule/Seed, UserSource (M)

SourceKind, StatementSourceMixin and StatementLinkMixin are in statements.py, Rule/Seed in models.py, UserSource (extends iam.User) in contrib/iam/models.py. Plain mixins, fine. Repoint after the statements split, replace instance_actor (gone from base identity) with the BS-03 actor accessor, and keep source_kind_for as the only actor classifier.

#### PV-10 · Evidence references: EvidenceReference, EvidenceFact, FactAuthority, ReferencePolicy, readable_* (M)

evidence.py (271 lines): ReferencePolicy, EvidenceReference/EvidenceFact and readable_* helpers. Imports missing angee.base.fields.relations and reader_queryset/require_rebac_queryset. Repoint to BS-05 scoped querysets and BS-16 record references; check whether readable_records duplicates a generic reference-read helper in base and drop the local one if so.

#### PV-11 · GraphQL history read: RecordHistory, HistoryQuery, field_provenance, revert_changeset (M)

schema.py (738 lines) assembles history pages in RecordHistory (_versions, _redactions, _changes, _statements, _merges) plus field_provenance and revert_changeset. Imports missing angee.graphql.ids, action_guard, DataResourceContribution/Policy, record_display_label, public_subject_ref. Repoint to the new graphql API and BS-02; move read assembly out of schema.py so GraphQL only projects.

#### PV-12 · GraphQL write adapters: ClaimingWriteBackend, ChangesetExtension, CreationKeyConflict (S)

graphql.py: ClaimingWriteBackend wraps a write backend to claim creation keys; sync/async ChangesetExtension open the boundary per operation. Imports CreationClaim, which angee.graphql.data.hasura no longer exports, and require_rebac_queryset. Repoint to the new AngeeHasuraWriteBackend create contract; check whether the __getattr__ proxy can be a subclass or backend hook.

#### PV-13 · ReBAC and checks: permissions.zed, check_changeset_middleware, check_merge_history (S)

permissions.zed and checks.py (check_changeset_middleware, check_merge_history) are small. Verify the zed definitions against BS-05 and move any check that is not provenance-specific to BS-26. tests/test_reference_permissions.py imports check_reference_permissions from angee.base.checks, which is gone; find its new home or delete the test.

#### PV-14 · Timeline kind: ChangeKind, what_happened (S)

timeline.py (90 lines) defines ChangeKind and what_happened on the timeline TimelineKind contract. Looks fine; verify against the refactored timeline kind contract (eligible/occurrences/queryset/fold/present/records) and that it reads through ChangesetQuerySet.touching rather than its own filter.

#### PV-15 · Web: RecordHistory pane, FieldProvenanceMarks, history-entries (S)

web/src has RecordHistory.tsx at 460 lines (list, entry rendering and revert action in one component), FieldProvenanceMarks.tsx and history-entries.ts, with tests for each. Split RecordHistory into pane, entry and revert pieces and check it uses the shared @angee/ui pane/timeline primitives instead of local markup; the rest only needs repointing to renamed package exports.

#### PV-16 · Testing and typing: changeset fixtures, concrete models, statement sources, mypy plugin (S)

testing/ has the captured_changeset fixture, concrete Changeset/Rule/Seed, load_statement_sources and relationship_snapshot; typing.py is a 185-line mypy plugin. Align fixtures with BS-25 and the plugin with BS-24. Tests import missing angee.graphql.testing.*, ClosedUpdateQuerySet and check_reference_permissions; repoint.

### MC — mcp

Layer 4. 17 packages need it. 6 tasks.

#### MC-01 · GraphQL tool compiler: GraphQLTool, register_graphql_tools, projections, schemas, execute_under_actor (M)

graphql.py is 900 lines: tool declaration, projection, JSON-schema generation, document building and execution in one module. It imports missing angee.graphql.access (assert_no_gated_read_fields), angee.graphql.introspection (django_model) and GraphQLSchemas from angee.graphql.schema. Repoint to the new graphql API (build_schema/schema_parts), use BS-02 for id-to-sqid projection, and split compile from execute.

#### MC-02 · Server and mount: mcp_server, mcp_app, tool_registrar, ASGI mounts and lifespans, autoconfig (S)

server.py imports optional_addon_module, which angee.base.addons no longer has (only addon_modules and addon_contribution); rewrite tool_registrar on those. asgi.py and autoconfig.py are small; verify the mounts/lifespans contribution and settings against BS-24.

#### MC-03 · Actor auth: RebacTokenVerifier, ActorMiddleware (S)

verifier.py and middleware.py call resolve_hook("ANGEE_MCP_ACTOR_VERIFIER" / "ANGEE_MCP_TOOL_ACCESS") from the missing angee.base.hooks. Move to the BS-19 pluggable-implementation mechanism (settings-named hook resolved once) and keep ActorMiddleware as the only place that enters the actor context.

#### MC-04 · Generated resource read tools: resource_tool_specs, register_resource_tools, catalogue, registrar (S)

resource_tools.py (286 lines) imports is_gated_read_axis from missing angee.graphql.access and DataResourceMetadata/DataResourceFieldMetadata from missing angee.graphql.data.contracts (graphql/data now has only hasura.py and metadata.py), plus GraphQLSchemas. Repoint to graphql.data.metadata and the BS-05 field-visibility API; the generation logic itself needs only verifying.

#### MC-05 · Tool contracts and checks: require_actor_tool, check_actor_tool_contracts, tool tags, protocol, apps (S)

apps.py builds its settings check with check_hook from the missing angee.base.hooks; checks.py (40 lines) validates actor-only tool contracts. Move both to the BS-26 check registration style and BS-19 hook check. tool_tags.py and protocol.py are constants and need no change.

#### MC-06 · Testing toolkit and skill doc: ResourceToolProbe, ResourceToolSchemas, probe_resource, mcp-tools skill (S)

testing/resources.py (147 lines) imports eight names from missing angee.graphql.data.contracts and fakes a GraphQLSchemas duck type; tests also use missing angee.graphql.testing.schemas and graphql.relations. Rebuild the probe on the new metadata types and BS-25 fixtures, then update skills/mcp-tools to match any renamed tool-declaration API.

### IN — integrate

Layer 5. 60 packages need it. 23 tasks.

#### IN-01 · Error model and retry: IntegrationError, RequestNotSentError, IntegrationFailure, backoff helpers (L)

errors.py (179 lines) is self-contained and widely imported (IntegrationError has 18 external users). No structural smell seen; check whether IntegrationError should derive from base DomainError (BS-23) so GraphQL error mapping treats it like other domain refusals, and keep doubling_backoff/transient_retry_delay as the one retry helper (grep other addons for private copies).

#### IN-02 · Credentials: Credential, CredentialManager, CredentialKind handlers, refresh and scoped tokens (L)

Credential, CredentialQuerySet and CredentialManager take ~1,150 lines of models.py; the manager repeats a 'lock row, setattr loop, save(update_fields=[..., "updated_at"])' block in upsert_for_user, store_derived, update_material and others. Move to its own module, route these through one BS-06/BS-07 write path and BS-10 locks, and repoint EncryptedField/HeldValueMixin (fields.py) to angee.base.fields.

#### IN-03 · Integration model: Integration, manager/queryset, lifecycle, capability children, save() override (L)

models.py is 7,437 lines and Integration alone is ~1,570. Integration.save() sets concrete_type and starts await_discovery() after insert: move the first to a BS-06 default/computed field and the second to the create path or a BS-18 observer so bulk inserts match. Replace missing imports (base.lineage concrete_child*, base.preflight, base.locks, ReaderBatch/ReaderMemo, instance_actor) and split the file.

#### IN-04 · Bridge base: Bridge sync queue and dispatch claims, live state, IntegrationCreateMode, merge_json_state (L)

Bridge (models.py ~4158-5249) has about 25 methods that each open system_context + transaction.atomic, lock the row, set fields and call row.save(update_fields=[...]). Extract one locked-update helper on BS-10 (AdvisoryLock and row_lock_queryset come from the missing angee.base.locks / base.querysets) and express sync stage and live retry changes as BS-12 transitions. merge_json_state does the same; fold it in.

#### IN-05 · Implementation descriptors: IntegrationImpl, BridgeImpl, LiveBridgeImpl, OAuthConnectIntent, models_with (M)

impl.py (530 lines) imports AdvisoryLock from the missing angee.base.locks and row_lock_queryset from angee.base.querysets, and reads rows through model._base_manager. Repoint to the BS-10 lock API and BS-19 ImplBase, and check whether the _base_manager reads should use the BS-05 unscoped manager. registry.models_with is small and fine; verify only.

#### IN-06 · Sync declarations: StreamDefinition, stream/link state enums, SyncFailure, SyncStateMixin, FieldMapping (M)

states.py (365 lines), mappings.py and SyncStateMixin in mixins.py. SyncStateMixin keeps failures in a JSON list and rewrites it with locked.save(update_fields=["inbound","updated_at"]) inside per-entry loops; check whether that fits BS-09 held values or stays as is. FieldMapping already extends ImplBase (BS-19). Mostly verify and repoint imports; no save() overrides here.

#### IN-07 · Stream driver: advance_stream, push_stream, reconcile_stream, sync_bridge, StreamPage, RecordChange (L)

streams.py is 1,683 lines: driver functions wrap work in system_context and call manager methods (lock_current, promote, retire_children) plus one direct locked.save(update_fields=["reconcile_state",...]) and _base_manager reads. Keep transport outside transactions as designed; split the file by pull / push / reconcile, move the stray save into SyncStreamManager, and verify bulk link writes go through BS-07.

#### IN-08 · Stream and link models: SyncStream, RecordLink, managers, LinkedRecordMixin, StatedRecordMixin, save() (L)

SyncStream/RecordLink with their querysets and managers are ~1,950 lines of models.py. RecordLink.save() fills asserted_by: make it a BS-06 default so bulk_create gets it too. Managers have per-row loops (observe, promote, mark_absent, settle); check each against BS-07. Repoint system_write_reason (missing base.models.rules), RetainedGenericRelation and generic_pointer_* (base.fields.relations) to BS-09/BS-16.

#### IN-09 · Outbound HTTP and SSRF: HttpClient, PinnedTransport, OutboundBudget, net URL checks, UrlSource, XML parser (M)

http.py (841 lines), net.py, xml.py and resource_source.py have no model code and no missing imports. HttpClient is the one outbound client (operator and integrate_vcs reuse it); verify no other addon builds its own httpx client or SSRF check, and that ValidationError subclasses here match the BS-23 error policy. Otherwise leave as is.

#### IN-10 · OAuth client registry: OAuthClient, client id/secret fields, OAuthProviderType, Vendor, oauth_clients cmd (M)

OAuthClient with queryset/manager (models.py 226-788) and fields.py. OAuthClientManager.sync_from_settings loops over settings entries saving one row at a time; move to a BS-07 upsert. fields.py imports HeldValueMixin and EncryptedField from missing angee.base.fields.held / .encrypted; both now live in angee.base.fields (BS-09, BS-21). Check whether OAuthClient's ~25 claim/param helpers belong on OAuthProviderType.

#### IN-11 · OAuth protocol and redirect flow: OAuthClientProtocol, jwt_bearer_grant, flow, state, discovery, errors (M)

oauth/client.py (750 lines), flow.py, state.py, discovery.py and errors.py are protocol code with almost no ORM use (flow.py reads the client through objects.system_context). No missing imports found. Verify the system_context read uses the BS-05 authorised form and that OAuthFlowError lines up with BS-23; otherwise leave unchanged.

#### IN-12 · External accounts and connect: ExternalAccount, manager, complete_account_connect, connect target (M)

ExternalAccount and its manager (models.py 791-1051) and connect.py. connect_oauth and link each do select_for_update().get_or_create, then a setattr loop and save(update_fields=...): one BS-07 upsert helper should replace both. ExternalAccount.insert_owner_default should become the BS-04 owner default. Repoint the missing OwnerQuerySet import (angee.base.models.ownership).

#### IN-13 · Connection discovery: ConnectionDiscovery, DerivedCredential, discovery signals, discover_connection task (M)

discovery.py holds two value classes and is fine. The discovery state machine lives on Integration (await/defer/finish/run_discovery, ~250 lines) as hand-written locked saves; check whether it can be declared as BS-12 transitions. signals.py imports connect_for_models from missing angee.base.signals; rewire its pre_delete/post_delete receivers through BS-18 (base.changes) or BS-16 deletion policy.

#### IN-14 · Sync execution and scheduling: Celery tasks, scheduler, sync_runner, sync context, preview_push command (M)

tasks.py, scheduler.py, sync_runner.py, live.py and session_runner.py import task_locks_are_cross_process from the missing angee.base.locks; repoint to the BS-10 advisory lock API. The task bodies are thin system_context wrappers over model methods, which is the intended layering. Verify scheduler.enqueue_due_bridges claims rows in one set-based query rather than per row.

#### IN-15 · Live sessions: LiveSession, BridgeSessionProcess, session runner, PairingState, session store helpers (M)

session.py (512 lines), session_process.py and session_runner.py contain no model writes; state goes through Bridge.update_live_state / record_live_session_failure. Only session_runner.py and live.py need the BS-10 lock import fixed. Verify the session store helpers in live.py (session_store_path, reset_session_store, await_session_exit) have no duplicate in the *_integrate_iphone or slack addons.

#### IN-16 · Outbound webhooks: WebhookSubscription, manager, PinnedWebhookClient, EventKind (S)

WebhookSubscription and manager (models.py 5252-5482). record_delivery / record_delivery_failure / rotate_secret call self.save(update_fields=...) directly, and deliver_event loops over subscriptions delivering one by one. Small part: move it out of models.py, use BS-04 ownership and the BS-06 save path, and check whether secret should be a BS-09 held value like other secrets.

#### IN-17 · HTTP API connection: HttpApiConnection, HttpApiImpl, connection form and page (S)

HttpApiConnection (models.py 7334-7437) validates hosts and key names in clean() with module-level regexes; no save() override. Check that clean() is actually reached on GraphQL writes under the BS-06 validation pipeline, and move the model plus HttpApiImpl next to each other outside models.py. The web form and page only need verifying.

#### IN-18 · ReBAC and app config: permissions.zed (9 types), extends, sealed credential check, apps, autoconfig (M)

permissions.zed defines 9 types plus permissions.extends.zed; checks.py (16 lines) is the sealed credential replacement check. Verify every model's rebac_resource_type and manager match BS-05 (models use AngeeHistoryManager from provenance, some with base_manager_name="unscoped_objects"), and that system_context(reason=...) call sites follow the one BS-05 form. Check apps.py/autoconfig.py against BS-24.

#### IN-19 · GraphQL accounts and credentials: account/credential/OAuth client types, connect mutations, write backend (M)

schema.py is 2,289 lines and imports missing modules: angee.graphql.ids (PublicID, require_instance_for_id), .capabilities, .deletion, .writes, .subscriptions, angee.iam.identity, plus action_guard/action_target/session_user names gone from angee.graphql.actions. Split out the account/credential/OAuth client part and repoint to the new graphql and BS-02 public-id API; CredentialWriteBackend should rely on BS-09 held values.

#### IN-20 · GraphQL integrations and sync: Integration/Bridge type mixins, capabilities, actions, streams, webhooks (M)

Second half of schema.py: IntegrationLabelMixin, BridgeTypeMixin, BridgeSyncStatusMixin, IntegrationWriteBackend and the action mutations, reused by integrate_vcs and agents. It uses held_permissions/PermissionsExtension from missing angee.graphql.capabilities and public_pk_decoder/CreationClaim from hasura. IntegrationWriteBackend plus Integration.prepare_patch hand-roll owner/config patching; use BS-08 input extensions.

#### IN-21 · Web connect UI: OAuth and account connect buttons, callback page, credential form, provider/account pages (M)

web/src/connect (about 1,000 lines; ConnectWithAccountAction.tsx 260, credential-form.tsx 191) has no oversized file. Target: confirm buttons, forms and list pages use the shared components in packages/ rather than local copies, and update documents.ts / documents.public.ts if task 19 renames GraphQL fields. Otherwise verify only.

#### IN-22 · Web console UI: integrations pages, add flow, lifecycle actions, streams, record sources, webhooks, vendors (M)

web/src console pages (IntegrationStreams.tsx 331, index.tsx 241, IntegrationLifecycleActions.tsx 139, ConditionalMutationButton.tsx 106). Check whether ConditionalMutationButton and sync-fragments duplicate something in packages/ and move them there if other addons need them; keep documents.ts in step with schema changes from task 20.

#### IN-23 · Testing toolkit: make_integration, mock_transport, OidcProvider, concrete models, adapters, JWT keys (L)

testing/ has 11 modules (integration.py, models.py, records.py, streams.py, adapters.py, http.py, oidc.py, oauth.py, jwt.py, live.py). Tests import missing angee.graphql.testing.documents / .schemas, GraphQLSchemas and AngeeUnscopedQuerySet. Rebuild the fixtures on the BS-25 toolkit, keep make_integration and mock_transport as the single helpers other addons use, and drop anything BS-25 now provides.

### TG — tags

Layer 5. 48 packages need it. 7 tasks.

#### TG-01 · Taggable contract: TaggedModel, TaggedNode, TagsInput, tags_input_extensions (M)

TaggedModel extends InputExtensionsMixin and applies a `tags` input in apply_input_extensions; TaggedNode/TagsInput/tags_input_extensions live in schema.py. This is the BS-08 pattern; verify it matches the final base API. schema.py imports base.querysets.require_rebac_queryset and base.fields.relations.canonical_link_path, neither of which exists now; repoint or replace.

#### TG-02 · Vocabulary: Tag, TagCategory, querysets, ordering, save() validation (M)

TagCategory.save() and Tag.save() each open a transaction, lock the category's filing and judge the per-record maximum when max_per_record is lowered or a tag is refiled; queryset update and bulk_update bypass this. Move the rule to a BS-06 validation step shared by both models and state it for BS-07 bulk writes. Tag ordering uses FractionalRankField, imported from the removed base.fields.ordering; repoint to base.fields and BS-15.

#### TG-03 · Assignment edge: TagAssignment, TagAssignmentManager attach/detach/set_for, category max (M)

TagAssignment.save() locks the record and tag, binds the parent, writes under parent_write and judges the category maximum; the docstring says bulk_create is not judged. attach() and set_for() call get_or_create per tag and copy() inserts per pair. Target: one judged write path that BS-07 bulk create also uses, with BS-05 parent access for bind_tag_parent. validate_persistence is a hook of the removed PersistenceMixin.

#### TG-04 · GraphQL: Tag/TagCategory/TagAssignment types, TagQuery, TagMutation tag/untag (S)

TagMutation.tag/untag delegate to TagAssignmentManager.attach/detach, which is the right layer. schema.py (300 lines) also holds the prefetch helpers and _donor_axes for taggable resources; imports of angee.graphql.ids.PublicID need repointing to the new node identity. Check whether _tag_edges_prefetch duplicates a base/graphql related-prefetch helper.

#### TG-05 · ReBAC, merge signal, compose migrations, demo resources (S)

signals.py has one pre_merge receiver (judge_merged_tags) connected in apps.ready; decide whether it stays a signal or becomes a BS-17 merge hook, consistent with other addons. compose_migrations r1_schema and parent_link (168 lines) can be squashed if the schema is reset. permissions.zed and demo resources: verify against BS-05 only.

#### TG-06 · Web: RecordTagsWidget, TagsPage, TagCategoriesPage, TagForm (S)

Web source is small: RecordTagsWidget.tsx (171 lines), three thin pages and TagForm (29-33 lines each), with tests. Verify the widget uses shared @angee/ui relation/chip components and has no local copy. No change expected beyond regenerated documents. Sizes only; not read in detail.

#### TG-07 · Testing: concrete tag models, synthetic consumer app (S)

testing/models.py declares concrete Tag, TagCategory and TagAssignment, and testing/consumer is a synthetic taggable app. Fine as is; repoint to the BS-25 toolkit and add a bulk-path case once task 3 settles how bulk_create is judged.

### DC — decisions

Layer 5. 21 packages need it. 12 tasks.

#### DC-01 · Request and proposal contracts: DecisionRequest, DecisionProposal, Alternative, RecordActions (M)

contracts.py (487 lines) holds pydantic contracts. It imports StateField from the missing angee.base.fields.state, generic_pointer_model from the missing fields.relations, effective_rebac_definition from the missing rebac_schema and require_rebac_queryset, which base.querysets no longer has. Repoint to angee.base.fields, base.models.merge_references, base.models.refs and BS-05. Check RecordActions.resolve writes records through the BS-06 pipeline.

#### DC-02 · Context contracts: DecisionContext, DecisionFact, DecisionRecordReference, fact_runs (M)

DecisionContext, DecisionFact and DecisionRecordReference extend angee.provenance evidence types and have no ORM writes. contracts.py also imports schema_parts_for and data_resource_contributions, which angee.graphql no longer exports; a contracts module should not need GraphQL schema parts. Check whether that code can move to schema.py.

#### DC-03 · Decision records: Decision, DecisionRecord, assign/verdict, append-only, optimistic lock (M)

Decision (models.py:77, about 650 lines) uses OwnerMixin, OptimisticLockMixin and AppendOnlyModel and has no save() override. OptimisticLockMixin moved to angee.base.models.revisions and RecordRef to base.models.refs; ReaderBatch/ReaderMemo/reader_queryset are gone from base.querysets. Repoint to BS-10, BS-16 and BS-05, verify append-only follows BS-09, and move reader prefetch and context helpers out of the model.

#### DC-04 · Admission and selections: DecisionManager ask/supersede/discard, DecisionQuerySet scopes (M)

DecisionManager.ask (managers.py:322) saves the decision and bulk_creates links; discard_exact and remind_due loop over rows. DecisionQuerySet already combines AppendOnlyQuerySet with AngeeQuerySet. managers.py imports platform_admin_role and subject_has_role from the missing angee.iam.roles and generic_pointer_model from the missing fields.relations. Repoint to the current iam API and BS-16, and check the loops against BS-07.

#### DC-05 · Target opt-in: DecisionTargetMixin, decision_methods, decision_guards, check (S)

mixins.py (66 lines) defines DecisionTargetMixin with decision_methods/decision_guards and a system check; no missing imports. It looks fine. Verify the check is registered the BS-26 way and that guard discovery does not duplicate the BS-12 transition guard mechanism.

#### DC-06 · ReBAC: permissions.zed for decision and record, assignee/requester relations (S)

permissions.zed is declarative. Verify the decision and record definitions match the models' rebac_resource_type and that assignee/requester relations are written through BS-05 grants. managers.py reads assignees through _base_manager in several places (lines 90, 150, 183); check each against the scoped manager pattern.

#### DC-07 · GraphQL: DecisionType, DecisionQuery, decide mutation, related counts, attention filter (M)

schema.py (241 lines) imports removed modules: graphql.ids (PublicID, require_instance_for_id), graphql.relations (RecordReferenceNode, actor_scoped_to_one/many, readable_record_references), graphql.capabilities, graphql.subscriptions, and names gone from graphql.actions and graphql.data.hasura. Repoint to the current graphql API and BS-02; resolvers already delegate to Decision methods.

#### DC-08 · Notifications and reminders: signals, remind_due, historical tasks shim (S)

signals.py only declares three Django Signals (decision_asked, decision_answered, decision_reminder_due) with a long docstring; check whether they should become BS-18 change notifications. tasks.py is a 'historical import' shim that forwards remind_due to angee.decisions_celery via module __getattr__; delete it and fix importers.

#### DC-09 · Timeline kinds: DecisionKind, DecisionReminderKind (S)

timeline.py (113 lines) defines DecisionKind and DecisionReminderKind on the timeline contract and imports generic_pointer_model from the missing angee.base.fields.relations. Repoint to angee.base.models.merge_references (BS-16); the rest looks fine and only needs verifying against the timeline addon after its own refactor.

#### DC-10 · Testing toolkit: seed_decision, concrete test models (S)

testing/ is two small files (drivers.py with seed_decision, models.py with concrete test models). Tests import removed graphql.testing modules (execute_schema, capture_broadcasts, addon_schema). Repoint to BS-25 and the current graphql testing API, and make the concrete test models use the same base mixins as real targets.

#### DC-11 · Web inbox: InboxPage, DecisionCard, DecisionContext, proposal helpers (M)

InboxPage.tsx is 108 lines, DecisionCard.tsx 241 and DecisionContext.tsx 141. Sizes are fine. Check the card, fact table and proposal controls are built from the shared packages components, and update documents.console.ts after the GraphQL task.

#### DC-12 · Web record contributions: attention, related, origin, documents, i18n (S)

attention.tsx, related.tsx and origin.tsx are small record contributions. Verify they register through the shared contribution API in packages the same way other addons do, and update documents and i18n if the schema changes.

### DB — dashboards

Layer 5. 17 packages need it. 9 tasks.

#### DB-01 · Dashboard record: Dashboard, baseline vs personal, scope, immutable fields, resource load (M)

Dashboard (models.py:711) already uses ImmutableFieldsMixin, OptimisticLockMixin, TrashMixin and OwnerMixin with DB constraints and has no save() override, but it overrides validate_persistence() and calls accepts_system_reason(), which the new base does not have. Move the baseline guard to BS-09 system rows, repoint StateField and OptimisticLockMixin (now base.fields and base.models.revisions), and keep resource load on the resources mixin.

#### DB-02 · Snapshot writes: DashboardManager create/duplicate/save_snapshot CAS, reset, conflict error (M)

DashboardManager.save_snapshot (models.py:570-710) is about 140 lines: revision compare-and-swap, then a per-widget loop of sudo(...).save() for create, update and archive. Use BS-10 for the revision check and BS-08 nested lines (or BS-07 bulk writes) for the widget set. DashboardConflictError duplicates StaleRevisionError, which schema.py imports from the wrong module; use the BS-23 error.

#### DB-03 · Snapshot validation: canonical_dashboard_snapshot, validate_dashboard_queries (S)

canonical_dashboard_snapshot and validate_dashboard_queries are about 330 lines of hand-written dict validation in models.py (lines 95-455) with private helpers. Move them to their own module, check whether BS-20 JSON schema validation can replace the manual checks, and repoint the missing angee.graphql.introspection, graphql.access and GraphQLSchemas imports.

#### DB-04 · Widgets: DashboardWidget, DashboardWidgetQuerySet, widget_visibility_answers (S)

DashboardWidget (models.py:882) uses ArchiveMixin and AuditMixin; DashboardWidgetQuerySet extends ArchiveQuerySet imported from base.models.trash, but it now lives in angee.base.querysets (BS-11). widget_visibility_answers uses the missing require_rebac_queryset and falls back to _base_manager.none(); repoint to the BS-05 scoped queryset.

#### DB-05 · Read scopes: DashboardQuerySet catalogue, target_candidates, trash_targets (S)

DashboardQuerySet (models.py:458) has three scope methods on top of TrashQuerySet and looks fine. TrashQuerySet must be imported from angee.base.querysets, not base.models.trash. Verify the scopes filter through the ReBAC scoped queryset (BS-05) and that the manager and queryset move out of models.py into managers.py like other addons.

#### DB-06 · ReBAC: permissions.zed for dashboard and widget (S)

permissions.zed is declarative. Verify the dashboard and widget definitions match rebac_resource_type and the rebac_grantable map on Dashboard, and that the sudo(reason=...) saves in the manager are the only elevated writes. models.py imports effective_rebac_definition from the missing angee.base.rebac_schema; it is now in base.models.refs.

#### DB-07 · GraphQL: dashboard types, payloads, DashboardQuery, DashboardMutation (M)

schema.py (482 lines) imports removed modules: graphql.ids, graphql.capabilities, graphql.subscriptions, iam.audit.TrashedRefMixin, iam.identity, and session_user from graphql.actions. Repoint to the current graphql API and BS-02/BS-11. The summary paging helpers (_summary_version, _summary_cursor, _summary_offset) hand-roll a cursor; check against BS-22 keyset pagination.

#### DB-08 · Web dashboard page: DashboardPage, store, CaptureDashboardAction, documents, i18n (M)

DashboardPage.tsx is 214 lines and store.ts 291. Sizes are fine. Check the store's save/conflict handling against the shared optimistic-lock handling in packages, that the grid and widget frames come from shared components, and update documents.console.ts after the GraphQL task.

#### DB-09 · Web catalogue and diagnostics: DashboardCataloguePage, DiagnosticsPage, index (S)

DashboardCataloguePage.tsx (190 lines), DiagnosticsPage.tsx and index.tsx are small. Verify the catalogue list uses the shared list/pagination components and follows the paging change if summaries move to BS-22.

### MN — money

Layer 5. 5 packages need it. 4 tasks.

#### MN-01 · Currency catalogue: Currency, CurrencyQuerySet, round/convert, master currency resources (S)

Currency has no save override; round() and convert() are plain model methods. models.py imports angee.base.models.persistence.PersistenceMixin and base.models.trash.ArchiveQuerySet; persistence is gone and ArchiveQuerySet now lives in base.querysets. Repoint, verify BS-11 archive and the resources load of master currencies. Otherwise fine.

#### MN-02 · Exchange rates: CurrencyRate, rate_for, context rates, reference currency, save() (M)

CurrencyRate.save() normalises date/rate/priority, validates positivity, then locks the stored row and enforces identity immutability field by field; CurrencyRateQuerySet.update() refuses the same identity fields again, and bulk paths are unguarded. Replace both with a BS-09 immutable-fields declaration and BS-06 validation. rate_for and canonical_currencies are query logic and stay on the queryset.

#### MN-03 · MoneyField and rounding: MoneyField currency path, RoundingMode, round_to_increment (S)

fields.py (142 lines) and rounding.py (99 lines) are self-contained: MoneyField checks its currency path in a system check and registers a GraphQL wire type. It imports angee.graphql.field_types.register_field_type, which still exists, and provenance StatementField. Verify only; check whether MoneyField should be listed with BS-21 value fields.

#### MN-04 · GraphQL, permissions and web: Currency/Rate types, permissions.zed, money widget (S)

schema.py (109 lines) uses hasura_model_resource, AngeeHasuraWriteBackend and AngeeNode, which resolve, plus public_pk_decoder, which is not defined in graphql/data/hasura.py now. Repoint that one name. permissions.zed and the money widget (135 lines, with tests) look fine; verify the widget against @angee/ui form widgets.

### ST — storage

Layer 6. 47 packages need it. 12 tasks.

#### ST-01 · File model: File, Blob, FileQuerySet, FileManager draft/ingest/index_external, trash, purge (L)

models.py is 2367 lines. File.save() locks the row, enforces ready-content immutability and binds the blob; File.delete() becomes a permission-checked trash; _ReadyFileContentWrites repeats the immutability rule for update()/bulk_create(). Split the file, move the guard to BS-09 and trash to BS-11, and repoint missing fields.state, models.rules, preflight, OwnerQuerySet, TrashQuerySet, row_lock_queryset.

#### ST-02 · Drives and backends: Backend, Drive, DriveManager, StorageBackend, LocalBackend (M)

Backend, Drive, DriveQuerySet/DriveManager are in models.py; backends.py (StorageBackend, LocalBackend) is clean. DriveQuerySet composes OwnerQuerySet, which base ownership no longer exports, and the backend class field comes from the missing angee.base.fields.implementation. Repoint to BS-04, BS-11 (ArchiveMixin), BS-19 and move both models to their own module.

#### ST-03 · Folders: Folder, FolderManager, FolderQuerySet, smart Trash folder signal (M)

Folder.save() calls _validate_drive() when drive/parent/is_virtual are written and clean() repeats it; FolderQuerySet.prune_missing walks folders in Python. signals.py creates each user's Trash smart folder on User post_save, opening its own changeset and swallowing DB errors. Move validation to BS-06, keep hierarchy on BS-14, check whether the Trash folder can be created lazily.

#### ST-04 · Upload/download protocol: proxy views, tokens, uploads helpers, upload exceptions (M)

views.py (upload/download proxy), uploads.py (hashing, MIME detection, CappedReader, DownloadTokenSigner) and exceptions.py have no base dependencies. Token issue/consume lives on File and FileManager.for_upload_token/for_download_token in models.py; move it beside uploads.py. BS-23 already replaced UploadError with Django's own types, so schema.py no longer re-raises it.

#### ST-05 · GraphQL: file/drive/folder types, StorageQuery, upload mutations, FolderWriteBackend, counts (M)

schema.py (615 lines) imports missing angee.graphql.ids, .capabilities, .relations, .subscriptions, .view_as, angee.iam.audit, and HierarchyWriteBackend, CreationClaim, public_pk_decoder, action_guard, resolve_action_target. Repoint to the new graphql API; FolderWriteBackend._create_row should become the BS-08/BS-14 create hook and related_counts() the new RelatedCount form.

#### ST-06 · Testing toolkit: drive, image_drive, proxy_upload (M)

testing.py (91 lines) has three fixtures: drive, image_drive, proxy_upload. Fine; align with BS-25. Fix test suites importing missing angee.graphql.testing.*, angee.graphql.data.resource_fields, GraphQLSchemas, ARCHIVE_FLAG_FIELD and RecordAccessSubjectRefused.

#### ST-07 · Archives: BoundedReader, archive_entries, extract_archive, stage_subtree (S)

archives.py (176 lines): BoundedReader, archive_entries, extract_archive, stage_subtree. No model or base dependencies. Looks fine; check whether BoundedReader and uploads.CappedReader are the same byte-budget reader written twice and merge them if so.

#### ST-08 · MIME catalogue and install resources: MimeType, default backend and drive (S)

MimeType (ResourceLoadMixin) is in models.py with install/master resource files; FileManager._cached_mime_row does lookups with a caller-passed dict cache. Move MimeType to its own module, verify the resources load through the refactored resources contract, and replace the hand-passed cache with one lookup helper on the MimeType manager.

#### ST-09 · ReBAC: permissions.zed, permissions.extends.zed, parent read admission (S)

permissions.zed and permissions.extends.zed (107 lines) define drive/folder/file relations; File sets direct_permissions and rebac_grantable by hand and uses ParentAccessMixin. Verify against BS-05. File.delete() re-checks has_access('delete') manually because soft-trash bypasses the library gate; that check should come from BS-11.

#### ST-10 · Maintenance: storage_prune command, compose migrations and cutovers (S)

storage_prune (69 lines) calls FileQuerySet.stale_drafts/expired_trash and purge(), which deletes one row per transaction by design because of backend bytes. Keep it and record it as an allowed exception to BS-07. Check whether the four compose migrations (r1_schema, r1_cutover, r1_cutover_schema, parent_link) are still needed on the refactor branch.

#### ST-11 · Web explorer: StoragePage, StorageExplorer, FileBrowserContent, forms, settings (M)

web/src/views: StoragePage, StorageExplorer (270 lines), FileBrowserContent, StorageListContent, file/folder forms, settings. Sizes are fine; sampled by size and names only. Check that the explorer uses shared @angee/ui list/tree/selection views and that the forms follow the standard form declaration. StoragePage.native.test.tsx (497 lines) will need repointing.

#### ST-12 · Web data and panes: use-upload, file/folder actions, RecordFilesPane, FileBeside, previews (M)

web/src/data (use-upload.ts 226 lines, use-file-actions, use-folder-actions, file-rows, documents), panes RecordFilesPane/FileBeside/FileAttachedToPane and previews/. Sampled by size and names only. Check that actions use shared @angee/refine operation hooks rather than hand-written mutations and that the record panes share one pane shell with other addons.

### IV — integrate-vcs

Layer 6. 19 packages need it. 8 tasks.

#### IV-01 · VCS backend contract: VCSBackend, LocalVCSBackend, RepoDescriptor, TreeEntry, source path helpers (S)

backend.py (305 lines): VCSBackend extends BridgeImpl + HttpClientMixin, LocalVCSBackend reads a working tree; no ORM code and no missing imports. Verify it still matches BridgeImpl after integrate task 5 and that source_path/tree_entries stay the only path-safety helpers used by github and platform VCS addons.

#### IV-02 · VcsBridge: Bridge child with discover, sync, webhook verify, repository search and import (S)

VcsBridge (models.py 36-140) is a Bridge child with thin methods delegating to the backend and managers; sync() wraps source refresh in system_context. Repoint ImplClassField, StateField and EncryptedField from the missing angee.base.fields.implementation/.state/.encrypted to angee.base.fields, and follow whatever Bridge base changes integrate task 4 makes.

#### IV-03 · Repository inventory: Repository, Source, RepositoryManager reconcile/add, RepoVisibility (M)

RepositoryManager.reconcile already does bulk_create(update_conflicts=True) then a set delete, but sets created_at/updated_at by hand and add() separately uses update_or_create. Replace with the BS-07 upsert so stamps (BS-03) and guards apply the same way on both paths. Source.complete_sync calls self.save(update_fields=...) under system_context; route through the same path.

#### IV-04 · Source outputs: VcsOutput, VcsOutputManager, Template, TemplateManager, copier parser, contract check (M)

TemplateManager.sync_from_source repeats the RepositoryManager pattern (bulk_create with hand-set timestamps, exclude(...).delete(), then source.complete_sync). registry.py's VcsOutputManager/VcsOutput contract is also implemented by agents.SkillManager, which loops row by row: give VcsOutputManager one shared BS-07 reconcile method that all three use.

#### IV-05 · ReBAC and app config: permissions.zed (4 types), apps, autoconfig (S)

permissions.zed has 4 types; apps.py (19 lines) registers the source-kind contract check and autoconfig.py is 16 lines. Managers are plain AngeeManager. Verify resource types and manager choice against BS-05 and move check_source_kind_contracts to the BS-26 check style if that defines one; no other change expected.

#### IV-06 · GraphQL: bridge/repository/source/template types, VCSConsoleQuery, VCSActionMutation, RepoCandidate (S)

schema.py (324 lines) imports PublicID from missing angee.graphql.ids, changes from missing angee.graphql.subscriptions, and action_target / public_pk_decoder which no longer exist in graphql.actions / graphql.data.hasura. Repoint to the new graphql API and BS-02 resolvers, and follow the integrate schema mixins (IntegrationLabelMixin, IntegrationWriteBackend) once integrate task 20 lands.

#### IV-07 · Web UI: bridges, repositories, sources, templates pages, repository picker and add control (S)

web/src is under 1,000 lines (RepositoryPicker.tsx 181, AddRepositoryControl.tsx 124). No smell seen. Check whether RepositoryPicker's typeahead should use a shared picker from packages/, and update documents.ts after the schema task; otherwise verify only.

#### IV-08 · Testing toolkit: StubVCSBackend, make_vcs_bridge, VcsSuiteConfig (S)

testing.py (112 lines): StubVCSBackend keeps canned data on VcsBridge.config and make_vcs_bridge builds on integrate.testing.records.make_integration. Fine as is; re-verify after integrate task 23 moves fixtures onto BS-25 and confirm dependants (platform_integrate_vcs, agents) import from here rather than copying the stub.

### OP — operator

Layer 6. 18 packages need it. 7 tasks.

#### OP-01 · Daemon client: OperatorDaemon REST calls, token minting, error classes, WorkspaceStatus, RemoteFile (M)

daemon.py (580 lines) is one OperatorDaemon class with ~20 REST verbs over integrate's HttpClient plus Django cache for minted tokens; no ORM and no missing imports. Check whether OperatorDaemonError/NotFound/Conflict should sit under the BS-23 error base. Otherwise leave the shape and only verify callers (agents provisioning, platform_integrate_operator).

#### OP-02 · ReBAC anchor and config: table-less OperatorConnection, permissions.zed, autoconfig (S)

models.py is 30 lines: OperatorConnection is a managed=False AngeeModel used only as a ReBAC type anchor, but its docstring also describes an OperatorRole anchor that is not defined in the file. Switch to base role_anchor (BS-05, angee.base.models.roles) if it fits, fix the docstring, and confirm permissions.zed and autoconfig.py (BS-24) still match.

#### OP-03 · GraphQL bridge: OperatorQuery, OperatorConnectionInfo endpoint and bearer (S)

schema.py (73 lines) checks read on operator/connection by calling rebac check_field_access directly and mints a per-actor token. No missing imports. Check whether the new angee.graphql offers a standard permission class or action guard for this and use it; otherwise verify only.

#### OP-04 · Daemon SDL export: operator_schema command, operator.graphql snapshot (S)

management/commands/operator_schema.py (66 lines) fetches the daemon SDL through OperatorDaemon.introspect_sdl and writes the snapshot with django_compose atomic_write. No change expected; verify the command runs against the refactored settings (BS-24) and that the snapshot path still matches what the web codegen reads.

#### OP-05 · Web data layer: daemon client and provider, token, transport, subscriptions, snapshot cache, documents (M)

web/src/data: documents.daemon.ts (501 lines) and transport.tsx (382) are the largest files; client, provider, token, subscription and snapshot-cache are separate small modules with tests. Check whether transport.tsx and document-subscription.ts duplicate the shared GraphQL client/subscription code in packages/; if so reuse it, else leave.

#### OP-06 · Web shell: addon registration, runtime, i18n, glyph, shared row, verb and status parts (S)

web/src index.ts (128), runtime.ts (77), i18n.ts (222), OperatorGlyph and views/parts (operator-rows.tsx, daemon-verbs.ts). No smell seen. Verify addon registration follows the same pattern as other addons' index files and that row/status parts use shared components from packages/.

#### OP-07 · Web pages: overview, services, workspaces, sources, templates, secrets, GitOps, operations, logs (M)

views/sections: OperationsPage.tsx (244), WorkspaceCreateDialog.tsx (228), logs.tsx (170), WorkspacesPage, SecretsPage and others, all under 250 lines. Check for visual bugs and for locally built tables, dialogs or drawers that should come from packages/; no backend dependency beyond the daemon documents.

### WF — workflows

Layer 6. 11 packages need it. 20 tasks.

#### WF-01 · Step contract: Step, StepMode, RetryPolicy, Settlement family, StepContext, status enums (L)

steps.py (583 lines), context.py, values.py and states.py are plain contracts with no model writes. steps.py imports strip_null_bytes from the missing angee.base.fields.text and stored_rows_current from angee.base.checks (name gone); context.py uses the missing require_rebac_queryset and row_lock_paths. Repoint these to BS-20/BS-26/BS-05 and BS-10; check whether StepStatus (values.py) and StepRunStatus (states.py) duplicate each other.

#### WF-02 · Graph declaration and planning: WorkflowGraph, NodeDeclaration, bindings resolution (M)

graph.py (358 lines) and bindings.py are pure Python with no base imports and look fine. Only verify they stay free of ORM access and that nothing in models.py or managers.py re-implements graph planning or binding resolution that already lives here.

#### WF-03 · Schema algebra and format text: schemas.py assignability/compose, render_format_text (M)

schemas.py (525 lines) and formatting.py are pure JSON-schema algebra and text rendering. Check whether assignability/compose overlaps with angee.base.json_schema (BS-20) and move shared parts to base; otherwise leave the code and only verify imports.

#### WF-04 · Definition and publication contracts: Definition, Node, Issue, extensions, ReferenceAdmission (L)

definition.py is 1721 lines and imports ModelLabelField and generic_pointer_model from the missing angee.base.fields.text and .fields.relations (both now in angee.base.fields and base.models.merge_references). Repoint, then split the file by concern (definition/node contracts, issues, extensions, ReferenceAdmission) and keep validation in the contracts, not in the managers that call them.

#### WF-05 · Workflow and version records: Workflow, WorkflowVersion, draft save/publish, publication hold (L)

Workflow.save() (models.py:291) locks the stored row, refuses publication_hold writes and renames the service principal; _WorkflowPublicationWrites (managers.py:162) repeats the hold guard in update() and bulk_create(). Move the hold to one BS-09 held-value/write-restriction declaration that single and bulk paths share (BS-07), the service-account check to BS-06 validation, and replace the missing AdvisoryLock import with BS-10.

#### WF-06 · Run and step rows: WorkflowRun, StepRun, StepAttempt, StepRecord, managers, run graph (L)

models.py (2218 lines) and managers.py (1770) hold WorkflowRun, StepRun, StepAttempt, StepRecord plus the run graph dataclasses. They import the missing PersistenceMixin, StateField module, RecordRef, ReaderBatch/ReaderMemo/InstancePrefetch, row_lock_paths and update_fields_with_auto_now. Repoint to BS-06, BS-12, BS-16, BS-05, BS-10 and BS-03, move run graph building out of models.py, and check that status changes go through BS-12 transitions.

#### WF-07 · Executor and delivery: WorkflowExecutor, WorkflowScheduler, limits, transactions, shims (M)

execution.py (390 lines), scheduling.py and transactions.py are small and focused; execution.py imports the missing ensure_evaluator_scope (BS-05). runner.py, delivery.py and tasks.py are 'historical import' shims with module __getattr__; breaking API is allowed, so delete them and fix the importers. Check whether transactions.py (sqlstate, statement timeout, savepoint isolation) belongs in base next to BS-10.

#### WF-08 · Triggers: TriggerSource, RecordChanged, Schedule, Trigger/TriggerEvent, grant delegation (L)

triggers.py is 957 lines. Trigger.save() (models.py:2092) calls clean(), a ReBAC write check and skips pending events; Trigger.clean() re-reads the stored row to restore engine-owned fields; TriggerQuerySet blocks update()/bulk_create() unless sudo. Express this as BS-09 held values plus BS-06 validation so bulk paths obey the same rule (BS-07). Replace the missing write_grants, connect_for_models and angee.iam.identity imports with BS-05/BS-18.

#### WF-09 · Watches and run subjects: StepWatch, StepWatchManager, RunSubject, merge guard (M)

StepWatch (models.py:1802) saves with update_fields_with_auto_now, a helper that no longer exists in base timestamps (BS-03). StepWatchManager and unfinished_run_merge_guard live in managers.py; subjects.py still documents PersistenceMixin.lock_subject(). Repoint the lock to BS-10, register the merge guard through BS-17, and verify StepWatch uses BS-16 record references.

#### WF-10 · Built-in steps: AwaitRun, Map, TransformData, ReadTable (M)

awaits.py, maps.py and transform_steps.py are small step classes built on the Step contract with no missing base imports. Verify they hold no direct ORM writes outside StepContext and that ReadTable reads through the scoped queryset (BS-05) after the context.py repoint.

#### WF-11 · Decision steps: DecisionStep, AskDecision, apply_proposals, WorkflowDecision (M)

decision_steps.py imports the missing angee.base.models.persistence.PersistenceMixin and the missing row_lock_queryset/require_rebac_queryset; apply_proposals branches on isinstance(record, PersistenceMixin). Repoint to the BS-06 save pipeline and BS-10 row locks so every record is written one way. WorkflowDecision (models.py:1174) is a Composable extension of decisions.Decision; check it still composes after the decisions refactor.

#### WF-12 · Lifecycle signals: decision wake, principal deactivation, grant revoke, run cleanup, notify (M)

signals.py (129 lines) connects receivers through the missing angee.base.signals.connect_for_models. Move them to BS-18 change observers (angee.base.changes.connect_observers), keep receivers one line into a manager method, and check whether isolated_run_cleanup and notify_run_state_after_commit duplicate a base on-commit helper.

#### WF-13 · ReBAC: permissions.zed (10 definitions), extends, admin grants, service principal (M)

permissions.zed and permissions.extends.zed are declarative. Verify each of the 10 definitions matches a model's rebac_resource_type and that admin grants and the service principal are written through BS-05 grants, not the removed write_grants helper. resources.py and triggers.py import composed_rebac_schema/effective_rebac_definition from the missing angee.base.rebac_schema; repoint to angee.base.rebac and base.models.refs.

#### WF-14 · Resources and checks: definition/trigger/extension resources, system checks, migrations (M)

resources.py (338 lines) imports ModelLabelField from the missing fields.text and composed_rebac_schema from the missing rebac_schema; the two system checks call stored_rows_current, which angee.base.checks no longer has. Repoint to BS-21, BS-05 and BS-26. The two compose_migrations are one-off data moves; check whether they can be dropped now that the API may break.

#### WF-15 · GraphQL execution: run/step/trigger types, run graph, WorkflowActionMutation, related counts (L)

schema.py is 1375 lines and imports many removed graphql modules: ids (PublicID, require_instance_for_id), relations (RecordReferenceNode, actor_scoped_to_one/many), capabilities, subscriptions, plus action_guard and authorized_*_target from actions. Repoint to the current angee.graphql API and BS-02 public-id resolvers, then split execution types from studio and timeline. Resolvers should only call manager methods.

#### WF-16 · GraphQL studio and timeline: WorkflowStudioQuery/Mutation, RecordTimelineQuery, RunKind (M)

WorkflowStudioQuery/Mutation and RecordTimelineQuery sit at the end of schema.py (from line 1026); timeline.py imports the missing angee.graphql.relations.with_record_reference_access. Move the studio and timeline GraphQL into their own modules, repoint to the current graphql record-reference API (BS-16), and verify draft save/publish resolvers only delegate to WorkflowManager.

#### WF-17 · MCP tools and skill docs: six workflow tools, workflow-definitions skill (S)

mcp_tools.py (74 lines) registers six tools through the GraphQL tool seam and holds no logic; skills/workflow-definitions is documentation. Only verify the tool documents still match the schema after the GraphQL task, and update the skill text for any renamed API.

#### WF-18 · Testing toolkit: drivers, fixtures, FakeScheduler, fixture steps, concrete test models (M)

testing/ has 11 small modules; review.py and triggers.py import GraphQLSchemas and schema_addon from graphql modules that no longer export them. Repoint to the current graphql testing API and BS-25, and check whether drivers.py, fixtures.py or concurrency.py duplicate helpers in angee.base.testing (locks, signals, tables). The concrete test models should use the same base mixins as the real ones.

#### WF-19 · Web studio: WorkflowStudio, studio-state, WorkflowsPage, story fixtures (M)

WorkflowStudio.tsx is 1021 lines and studio-state.ts 437; studio-story-fixture.ts is 987 lines of fixture data. Split WorkflowStudio.tsx into smaller components, keep state logic in studio-state.ts, and replace any locally built form, list or dialog parts with the shared components in angee-django/packages. Update GraphQL documents if the studio schema changes.

#### WF-20 · Web runs, triggers, timeline: RunsPage, RunGraph, StepRuns, TriggersPage, RecordTimeline, i18n (M)

RunsPage, RunGraph, StepRuns, TriggersPage and RecordTimeline are each under about 300 lines. Check that status tones (status-tones.ts, run-status.tsx) and list/detail layouts come from the shared packages and are not re-implemented here, and update documents.console.ts and i18n.ts after the GraphQL task.

### PT — parties

Layer 7. 41 packages need it. 20 tasks.

#### PT-01 · Party records: Party, Person, Organization, PartyQuerySet scopes, domain key in save() (L)

Party is about 690 lines of models.py and mixes locking, merge field logic, identity apply and backdating. Organization.save() (models.py:912) computes domain_key and its docstring admits update() and bulk_update() leave the key stale. Make domain_key a BS-06 computed field that BS-07 bulk writes also apply, repoint the missing angee.base.lineage helpers (concrete_child, most_derived_concrete), and move merge logic behind BS-17.

#### PT-02 · Handles: Handle, HandleQuerySet/Manager, normalization keys in save(), upsert, holders (L)

Handle.save() (models.py:1350) computes spelling_key/normalized_value and refuses a second live email handle; it resets _allowed_immutable_fields by hand with a 'debt at angee.base' comment. HandleManager.upsert raises TypeError if a caller passes the keys, and _write_keys updates through _base_manager. Move the keys to BS-06 computed fields, the uniqueness refusal to validation, and use the BS-09 public API so bulk paths are covered.

#### PT-03 · Handle statements and claims: PartyStatementQuerySet, statement mixins, assert/propose verbs (L)

PartyStatementQuerySet (managers.py:1240) and PartyStatementMixin/PartyAspectMixin (mixins.py) build on angee.provenance statements. The assert/propose verbs (assert_handle, propose_manual_contact, propose_claimed_handle_as_system, claimant_as_system) are PartyManager methods mixed with unrelated code and often read through _base_manager. Group them in one statement manager and check each _base_manager read against the BS-05 scoped/sudo pattern.

#### PT-04 · Same-as review and merge: pairs, duplicate sets, previews, merge_duplicates, IdentityBasis (L)

Same-as pairs, duplicate sets, previews and merge_duplicates take roughly managers.py 3044-3700 inside the 3400-line PartyManager, with IdentityBasis and the pair/outcome value classes at module level. Move this into its own module on top of BS-17 (MergeableQuerySet now lives in angee.base.models.merge, not base.querysets), and replace the missing row_lock_queryset with BS-10.

#### PT-05 · Suggestions: reconcile_suggestions, signature and display-name mining, hourly task, providers (M)

reconcile_suggestions, _reconcile_signatures, _reconcile_display_names and reconcile_same_as sit in PartyManager (managers.py:2526-3030); tasks.py guards the hourly task with the missing angee.base.locks.AdvisoryLock, and apps.py/managers.py use the missing angee.base.hooks (check_hooks, resolve_hooks) for providers. Move the suggesters to their own module, use the BS-10 advisory lock and BS-19 hooks, and check per-row statement writes can be bulk (BS-07).

#### PT-06 · Account and email lookup: people_for_emails, EmailLookup, for_user, account signal receivers (M)

for_user, follow_user_name, people_for_emails, lookup_emails and EmailLookup are in PartyManager (managers.py:3705-4090). signals.py imports person_created from the missing angee.iam.events and connects a raw post_save on the user model. Repoint to the current iam event and BS-18 observers, keep receivers as one call into the manager, and move the email lookup code to its own module.

#### PT-07 · Addresses: Address, AddressManager, land_addresses, primary demotion in save() (M)

Address.save() (models.py:1875) demotes other primary addresses inside a transaction; AddressManager is defined in models.py (line 1596) instead of managers.py. Move the manager, and make primary demotion a rule the save pipeline and bulk writes both apply (BS-06/BS-07) instead of a save() override. land_addresses writes row by row; check whether it can use the bulk path.

#### PT-08 · Circles and folders: Circle, CircleMember, MembershipDecisionMixin, Folder, ingest_addressbook (M)

Circle uses HierarchyMixin (BS-14) and CircleQuerySet; Folder uses StatedRecordMixin; CircleMember uses MembershipDecisionMixin from mixins.py. No save() overrides here. Repoint imports (ArchiveQuerySet moved from base.models.trash to base.querysets), verify Circle follows the BS-14 pattern, and check that FolderManager.ingest_addressbook does not duplicate the contact ingest path.

#### PT-09 · Relationships: RelationshipKind, Relationship, RelationshipManager, kind catalogue data (M)

Relationship.clean() and Relationship.save() (models.py:2307, 2314) both call kind.validate_ends, and save() re-reads kind and both parties through _base_manager. Keep one validation in the BS-06 pipeline so bulk writes are covered. RelationshipManager.land_acquaintance/land_employment call get_or_create per row, one through _base_manager; check against BS-07 upsert. The kind catalogue data under resources/ only needs verifying.

#### PT-10 · Directory backends: DirectoryBackend, Parsed* values, projections, Directory, connect (L)

backends.py is 1199 lines: Parsed* value classes, projection functions, DirectoryMapping, DirectoryConfig and DirectoryBackend (about 700 lines). It depends on angee.integrate, not on missing base modules. Split values/projections from the backend, check DirectoryMapping against BS-19 (ImplBase), and verify the ImplClassField import in models.py moves from the missing fields.implementation to angee.base.fields.

#### PT-11 · Contact ingest: ingest_contact/organization/connections, adoption, withdraw, avatars (L)

Contact ingest is about 1400 lines of PartyManager (managers.py:3787-5250): ingest_contact, _ingest_contact, ingest_organization, ingest_connections, adoption blockers, withdraw, avatars. It mixes locking, lookups and per-contact writes with many _base_manager reads. Extract it into its own ingest module or manager, use BS-10 for locks and BS-07 for multi-row writes, and replace the missing auto_now_stamps with BS-03.

#### PT-12 · Field mappings: DirectoryMapping, PartyFieldMapping, mapping system check (M)

mappings.py (240 lines) and checks.py (100) are small. mappings.py imports EmailField from the missing angee.base.fields.email and concrete_child from the missing angee.base.lineage. Repoint to angee.base.fields (BS-21) and the new lineage helper, and check whether the mapping system check should be registered through BS-26.

#### PT-13 · Code fields: CountryCodeField, LanguageCodeField, LanguageCodesField, normalizers (S)

fields.py (178 lines) defines CountryCodeField, LanguageCodeField and LanguageCodesField with their normalizers and imports nothing missing. It looks fine. Check whether these generic code fields belong in base value fields (BS-21) since they are not party-specific, and verify normalization runs in the field (to_python/pre_save) so bulk writes get it too.

#### PT-14 · ReBAC: permissions.zed (11 definitions), extends for files/tags, provenance rule (M)

permissions.zed (11 definitions) and permissions.extends.zed are declarative. Verify each definition matches a model's rebac_resource_type and that the many _base_manager and sudo(reason=...) reads in managers.py follow the BS-05 scoped manager pattern. schema.py imports public_subject_ref from base.models.identity; it now lives in angee.base.rebac.

#### PT-15 · GraphQL record types: Party/Person/Organization/Handle/Address/Circle/Relationship, tags (M)

schema.py is 1258 lines and imports removed graphql/iam modules: graphql.ids, graphql.relations, graphql.capabilities, graphql.subscriptions, iam.audit.AuthoredRefMixin, iam.identity.user_public_id, and concrete_child_* from the missing base.lineage. Repoint record types to the current graphql API and BS-02 resolvers, and keep resolvers to queryset/manager calls only.

#### PT-16 · GraphQL review and identity: PartiesReviewQuery, PartiesIdentityMutation, people workbench (M)

PartiesReviewQuery, PartiesIdentityMutation and the people workbench share schema.py with the record types and use the missing action_guard, authorized_action_target and session_user from angee.graphql.actions. Move them to a separate review module, repoint to the current actions API, and verify each mutation is one call into the merge/review manager code from the same-as task.

#### PT-17 · Maintenance: repair_keys, four management commands, backdate, address-book migration (M)

repair_keys (managers.py:449), HandleManager.renormalize_handles and OrganizationManager.renormalize_domains exist to fix keys that bulk writes left stale, updating row by row through _base_manager. Once keys are BS-06 computed fields applied on bulk paths, check which of the four commands and the addressbook_links compose migration are still needed, and delete the rest.

#### PT-18 · MCP tools and testing toolkit: register, existing_contact, merge helper, PersonFavourites (S)

mcp_tools.py (144 lines) registers tools over the GraphQL tool seam; testing/ has three small modules. Verify tool documents after the GraphQL tasks and repoint tests that import removed graphql.testing modules (execute_schema, addon_schema, capture_broadcasts) to BS-25 and the current graphql testing API.

#### PT-19 · Web records UI: people, organizations, circles, folders, directories, forms, picker, i18n (M)

About 30 components under web/src, most below 250 lines; documents.ts is 414 lines. Check that the forms (PartyForm, PersonForm, OrganizationForm, FolderForm, DirectoryForm) and PartyPicker are built from the shared packages components and do not duplicate each other, and update documents.ts and i18n.ts after the GraphQL tasks.

#### PT-20 · Web merge and review UI: DuplicatesDialog, MergePage, merge-selection, ReviewPage, identity (M)

DuplicatesDialog.tsx is 801 lines and MergePage.tsx 477; merge-selection.tsx and merge-into.ts carry related logic. Split DuplicatesDialog into smaller components, check whether a generic merge UI belongs in the shared packages for other BS-17 mergeable records, and update documents after the review GraphQL task.

### AG — agents

Layer 7. 16 packages need it. 21 tasks.

#### AG-01 · Inference catalogue: InferenceProvider, InferenceModel, manager, inference_model_field, usage helpers (M)

InferenceProvider, InferenceModel and manager (models.py 465-1027). InferenceModel.configure loops over values with setattr then saves, and sync_from_provider/add_catalogue write specs one by one; move to BS-07 upsert and the BS-06 write path. Repoint ImplClassField/StateField/DiagnosticTextField (missing angee.base.fields.* submodules) and instance_actor. inference_model_field is used by other addons; keep its signature.

#### AG-02 · Inference backends: InferenceBackend, SDKInferenceBackend, ManualInferenceBackend, diagnostics, checks (M)

backends.py (391) and sdk_backends.py (242) hold the backend strategy classes on ImplBase + OAuthConnectIntent, with no ORM writes or missing imports. Verify against BS-19 and the integrate impl changes; move checks.py (approved-deployments setting check) to the BS-26 style. TransientInferenceError: check whether it should share a base with integrate's transient error helpers.

#### AG-03 · Agent model: Agent, AgentManager, lifecycle enums, save() service-user and reader sync, delete blockers (L)

Agent.save() (models.py 1932) re-reads and locks the row, clears a workspace conflict on rename, calls sync_service_user() and sync_resource_reader_role(); none of it runs on bulk or queryset writes. Move the rename/conflict rule to BS-06 computed fields and the two syncs to BS-18 observers. The 15 mark_* methods already use @transition (BS-12); delete blockers belong to BS-16. Agent is ~1,050 lines; split out provisioning inputs.

#### AG-04 · Sessions and turns: AgentSession, AgentTurn, querysets, manager, statuses, result pages (L)

AgentSession/AgentTurn (models.py 2824-3845) build on ClosedUpdateQuerySet, AngeeUnscopedQuerySet/Manager, lock_binding_targets and RecordRef-from-identity, none of which exist in the new base. Map them to BS-09 append-only / immutable, BS-05 unscoped manager, BS-10 locks and BS-16 refs (RecordRef is now in base.models.refs). AgentTurn.append_updates and the claim/settle methods must keep their row locking.

#### AG-05 · Turn execution: run_next_turn, SessionRunner, TurnOutcome, run_session task (S)

sessions.py (106), runners.py (53) and tasks.py (12) are small and contain no direct ORM writes; run_next_turn goes through AgentSession.claim_turn / settle_turn. No missing imports. Verify after task 4 that the claim and settle signatures are unchanged or update the three call sites.

#### AG-06 · MCP and skill catalogue: MCPServer, MCPTool, Skill and their managers, placement/transport enums (M)

MCPServer, MCPTool, Skill and managers (models.py 1030-1587). SkillManager.sync_from_source loops over descriptors row by row while the sibling TemplateManager in integrate_vcs uses bulk upsert; adopt the shared VcsOutputManager reconcile (BS-07). MCPToolManager.sync_builtin also loops over registered tools. MCPServer.clean() queries other tables through _base_manager; check it against BS-06 validation.

#### AG-07 · Tool grants: tool grant policy, allowed_tools, reader role sync, ToolRole anchor (M)

grants.py and reader_role.py import write_grants from the missing angee.base.grants; reader_role.sync_resource_reader_role is called from Agent.save(). Repoint to the BS-05 grant-writing API, trigger the role sync from a BS-18 observer on the policy fields instead of save(), and keep ToolRole on base role_anchor (already used).

#### AG-08 · MCP integration: specialist messaging tools registrar, bearer-to-actor verifier (S)

mcp_tools.py (48) and mcp_verifier.py (86) plug into the mcp addon's registrar and ANGEE_MCP_ACTOR_VERIFIER hook. No missing imports here, but both depend on mcp tasks 1 and 3; update the GraphQLTool declarations and the verifier registration once those settle. MCPServer.parse_bearer / accepts_bearer_digest stay the only bearer logic.

#### AG-09 · View context: record_view_context, admitted/render view context, session_access_evidence (S)

context.py (179 lines) imports PrincipalGrantPage / principal_record_grants from missing angee.iam.roles and require_rebac_queryset from angee.base.querysets (name gone). Repoint to BS-05 scoped-queryset and sharing (base.models.sharing RecordGrant) APIs; the identity-only envelope logic itself needs verifying, not redesign.

#### AG-10 · Agent runtimes: AgentRuntime, OpenCodeRuntime, ClaudeCodeRuntime, NoRuntime, operator_secret_ref (S)

runtimes.py (380 lines): AgentRuntime, OpenCodeRuntime, ClaudeCodeRuntime and NoRuntime on ImplBase, no ORM and no missing imports. Verify against BS-19 after ImplClassField is repointed in models.py; no restructuring expected.

#### AG-11 · Operator provisioning: provision, adopt, replace, reprovision, deprovision agent (M)

provisioning.py (641 lines) has five verbs (provision, adopt, replace, reprovision, deprovision) that share plan gathering, daemon calls and Agent.mark_* transitions. Check the verbs for repeated error-handling and instance-recording blocks and fold them into the existing _RenderPlan/_CreatedInstances helpers; replace AdvisoryLock use (Agent.provisioning_lock, missing angee.base.locks) with BS-10.

#### AG-12 · ACP server: SessionAgent v1/v2, AgentACPConsumer, WebsocketTransport, ASGI route, protocol (M)

acp_server.py (885 lines) imports classify_error from missing angee.graphql.errors and subscribe from missing angee.graphql.subscriptions. Repoint to BS-23 error classification and BS-18 change notifications (base.changes). consumers.py and asgi.py are small; verify the Channels consumer still gets the actor pinned the BS-05 way.

#### AG-13 · Lifecycle signals: delete refusals, service-user deactivation, session access publishing (S)

signals.py imports connect_for_models from the missing angee.base.signals and record_access_granted / record_access_revoked, which angee.base.models.base no longer exports. Express the delete refusals as BS-16 deletion policy, the service-user deactivation and session-access publishing as BS-18 observers, and take the access-change events from the BS-05 sharing API.

#### AG-14 · ReBAC and app config: permissions.zed (9 types), apps, autoconfig, constants (M)

permissions.zed defines 9 types; constants.py, apps.py and autoconfig.py (66 lines) are small. Verify each model's rebac_resource_type, manager and base_manager against BS-05, especially the transcript models that used the removed unscoped base manager, and settings composition against BS-24.

#### AG-15 · Resources and migrations: AgentResource, MCPServerKeyResourceKind, YAML seeds, compose migrations (S)

resources/__init__.py (85 lines: AgentResource, MCPServerKeyResourceKind), YAML seeds under resources/install and demo, and two compose migrations. Seeds load through ResourceLoadMixin; verify they still load once Agent.save() side effects move out (task 3), since seeded agents must still get a service user and reader role. Migrations: leave untouched unless model fields are renamed.

#### AG-16 · GraphQL catalogue: provider/model/skill/MCP types, model write backend, inference connect and actions (M)

schema.py (993 lines), catalogue half: provider/model/skill/MCP types, InferenceModelWriteBackend and connect/action mutations. Imports missing angee.graphql.ids, .capabilities (permissions_field), .subscriptions, .relations, and action_guard/action_target names. Repoint to the new graphql API; InferenceModelWriteBackend dispatches to InferenceModel.configure and should become a BS-08 input extension.

#### AG-17 · GraphQL agents and chat: Agent/Session/Turn types, AgentSessionQuery, chat targets, AgentActionMutation (M)

schema.py, agents/chat half: Agent/Session/Turn types, AgentSessionQuery, chat targets, AgentActionMutation. Imports public_subject_ref from angee.base.models.identity (now in angee.base.rebac), IAMPrincipalGrantType missing from iam.schema, and ActionTargetUnavailable / authorized_permission_target / session_user gone from graphql.actions. Repoint, and split schema.py into catalogue and chat modules.

#### AG-18 · Web ACP client: acp-client, transport, session, log, useAcpRuntime (M)

web/src ACP client: useAcpRuntime.ts is 955 lines, with acp-log.ts 296, acp-client.ts 184, acp-session.ts 85 and acp-transport.ts 46. Split useAcpRuntime.ts by concern (connection lifecycle, message mapping, replay) without changing behaviour. acp-test-agent.ts and acp-test-providers.tsx are test doubles living in src; move them next to the tests.

#### AG-19 · Web chat UI: AgentChat, chatter pane, chooser, sessions page and rail, slash commands, widget (M)

web/src chat UI: AgentChat.tsx is 815 lines; the rest (AgentChooser, AgentChatterPane, RoutedAgentChat, slash-commands, sessions page and rail, widget) are under 200 each. Break AgentChat.tsx into message list, composer and tool-call parts, and use shared chat/message components from packages/ where they exist.

#### AG-20 · Web admin UI: agents, inference, MCP, skills, sources pages, provisioning, data access, actions (M)

web/src admin pages: AgentDataAccess.tsx 218, AgentsPage.tsx 193, AgentProvisioning.tsx 172, agent-actions.tsx 144 plus inference, MCP, skills and sources pages. No oversized file. Verify list/form pages use shared components from packages/ and update documents.ts (188 lines) after the two schema tasks.

#### AG-21 · Testing toolkit: FakeRunner, concrete models, StubInferenceBackend, make_provider, console_schema (S)

testing/: models.py (concrete models), drivers.py (FakeRunner), providers.py (StubInferenceBackend, make_provider), roles.py and schemas.py. schemas.py imports missing angee.graphql.testing.schemas plus GraphQLSchemas / SCHEMA_PART_KEYS, and tests import missing graphql.testing.documents and graphql.publishing. Rebuild console_schema on the new build_schema and BS-25 helpers; the fakes themselves are fine.

### MS — messaging

Layer 8. 36 packages need it. 23 tasks.

#### MS-01 · Threaded record mixin: ThreadedModelMixin chatter hooks, save/delete overrides, chatter_record (L)

mixins.py ThreadedModelMixin.save() subscribes the creator after insert and delete() checks `delete` access then runs the whole collector under system_context; QuerySet.delete() skips both. Move the after-create step to a BS-18 observer and the delete authorization/cascade to the BS-16 deletion policy so bulk and single paths agree. chatter_record stays; repoint fields.relations imports to base.models.merge_references.

#### MS-02 · Channel backend contract: ChannelBackend, Live/Manual backends, Parsed* shapes, delivery errors (M)

backends.py (514 lines) holds the Parsed* dataclasses, delivery errors and ChannelBackend/Live/Manual classes; no model writes. Mostly fine: repoint `angee.base.fields.text.strip_null_bytes` (module gone), check ChannelBackend against BS-19 ImplBase/BridgeImpl, and move the delivery/config errors onto BS-23 base errors if they duplicate them.

#### MS-03 · Message model: Message, MessageQuerySet scopes, trash, save/delete overrides, WebformSubmission (L)

models.py Message.save() rewrites update_fields to keep original_author_id out of full saves, and Message.delete() locks, authorizes and removes MessageEdge rows by hand; _MessageGraphDeletes.delete() in managers.py re-implements it with a per-row loop. Target: BS-09 held/immutable value for original_author, BS-16 deletion policy for edge cleanup, BS-11 for trash. Repoint the missing base imports.

#### MS-04 · Thread model: Thread, ThreadQuerySet/Manager, RFC-5322 resolve, chatter threads, ChatterHistory (L)

Thread.save() refuses an owner on channel threads and forces ownerless on insert; Thread.delete() locks, authorizes and deletes messages itself. Move the owner rule to BS-06 validation/BS-04 ownership defaults and the teardown to BS-16. ThreadManager (lines 1078-1497 of managers.py) plus ThreadQuerySet should move out of the 6536-line managers.py into a thread module; resolve/ensure_chatter logic stays in the manager.

#### MS-05 · Thread-parent access: ThreadParentMixin, ThreadBindingMixin, ThreadBinding* locked batch writes (L)

ThreadBindingMixin extends the missing base.models.rules.PersistenceRulesMixin and uses lock_binding_targets; ThreadBindingWrites.bulk_create is mixed into four queryset classes (scoped, unscoped, history, history-unscoped) to repeat the lock. Rebuild on BS-05 parent access plus BS-07 bulk writes so one base hook locks parents for single and bulk inserts, and drop the four duplicated queryset variants.

#### MS-06 · Ingest write path: MessageManager ingest, normalize_subject, backup_ingest, identity, evidence (L)

MessageManager.ingest/_ingest_one/_build_parts/_write_recipients (managers.py ~5075-5730) is one 650-line block with per-message row writes; backup_ingest.py wraps it in batches. Split ingest into its own module, keep the manager method as the entry point, and move per-row saves to BS-07 bulk writes where the rules allow. identity.py and evidence.py are small helpers: check for duplicates of base/provenance helpers, otherwise leave.

#### MS-07 · Outgoing compose: MessageManager.compose, _Outgoing, Recipient, reply envelope/addressees (L)

compose, compose_as_system, _validate_outgoing, _write_outgoing and _land_addressees sit in MessageManager (managers.py ~3301-3955); Recipient.save() calls _require_its_address() before super. Move the Recipient check to BS-06 validation, write outgoing rows through BS-08 composite input writes, and extract compose into its own module. ReplyEnvelope/ReplyAddressees dataclasses in models.py are fine; move them next to compose.

#### MS-08 · Delivery pipeline: admission, claims, retries, reconciliation, held release, Celery tasks (M)

Delivery state changes (claim_delivery, record_delivery, _mark_delivery_uncertain, release_held_messages, managers.py ~3956-4515) are hand-written status updates on MessageManager; delivery.py and tasks.py are thin. Express the status moves as BS-12 transitions and the claims/reconciliation lock as BS-10; repoint `angee.base.locks.task_locks_are_cross_process` (module gone).

#### MS-09 · Email transport: AnymailEmailChannelBackend, SystemChannelBackend, SystemMailer, settings, checks (M)

email.py (625 lines) holds AnymailEmailChannelBackend, SystemChannelBackend, SystemMailer and ten private address helpers (_mailbox, _address, _dedupe, _bare_address...). Repoint `base.fields.email.EmailField` and `base.fields.text` to base.fields, and check the address helpers against EmailField normalisation and parties handle code for duplication. checks.py and the settings wiring only need verifying against BS-26.

#### MS-10 · Body content: Part, Fragment, managers, content-addressed writes, authorship locks, expressions (L)

Fragment.save() and Part.save() carry logic: Fragment refuses content edits, Part reads its previous row, locks files and invalidates author proof. _FragmentContentWrites and _PartContentWrites repeat the same rules in update()/bulk_create() across scoped and unscoped querysets. Target: BS-09 immutable/append-only for Fragment, BS-06/BS-07 hooks for Part so one rule covers save and bulk; authorship.py receivers via BS-18.

#### MS-11 · Message graph and marks: MessageEdge, Reaction, MessageStar and their managers (M)

MessageEdgeManager, ReactionManager and MessageStarManager (managers.py 2519-2613, 6385-6536) are small and build on ThreadBindingManager. Mostly repointing: follow task 5's new base for thread-bound rows, replace MergeableQuerySet import with base.models.merge, and check that relate/attribute/set_starred use BS-07 upsert instead of get-then-save loops. posts.land_relations calls relate() once per edge.

#### MS-12 · Followers and notifications: ThreadFollower, ThreadNotification, MessageSubtype, audience, fanout (L)

ThreadFollowerManager and ThreadNotificationManager (managers.py 1633-2425) hold subscribe, mark_read, fanout_for_message and end_unreadable_*; events.py reacts to the missing base.models.base.record_access_revoked signal and uses the missing base.signals.connect_for_models. Repoint to BS-05 grant revocation plus BS-18 observers, replace ReaderMemo/InstancePrefetch imports (gone from base.querysets), and check fanout for per-recipient inserts (BS-07).

#### MS-13 · Channels and pairing: Channel, ChannelQuerySet/Manager, system channel, live sessions (M)

Channel inherits integrate.Integration; ChannelQuerySet/ChannelManager (managers.py 292-616) own system_channel, pairing resume and purge, and session.py (321 lines) holds live sessions. Repoint ImplClassField/StateField imports to base.fields and pairing state changes to BS-12; check whether purge and _channel_cascade_children hand-roll what BS-16 deletion policy provides. Depends on the integrate addon refactor landing first.

#### MS-14 · Source copies and record links: SourceCopyMixin, ThreadAttachment, FileSourceThreads (M)

source_copies.py SourceCopyMixin builds on MergeableMixin and StatementsMixin; ThreadAttachment uses RecordRefMixin and ThreadAttachmentManager binds/unbinds source threads with its own _lock_ends. Adopt BS-16 generic references and BS-17 merge as they stand in base, replace _lock_ends with the BS-10 lock helper, and verify FileSourceThreads (extends storage.File) still composes. Little logic should change.

#### MS-15 · Inbox explorer: MessageInbox, navigator, groups, results, related, transcript (L)

Read-only explorer split over inbox.py, inbox_navigator.py, inbox_groups.py, inbox_results.py, inbox_related.py, inbox_transcript.py (~2000 lines), no writes. Repoint MergeableQuerySet and relation_read_queryset imports (gone from base.querysets) to BS-17/BS-05, use BS-22 keyset pagination where files build their own cursors, and move repeated scope/filter helpers onto MessageQuerySet.

#### MS-16 · ReBAC permissions: 12 messaging definitions, thread/integration parents, storage/tags extends (M)

permissions.zed (157 lines, 12 definitions) and permissions.extends.zed. Structure looks fine; verify every definition still matches a model after the split, that thread-parent and integration-parent relations line up with BS-05 ParentAccessMixin.parent_permissions on Message/Part/Recipient, and that no model checks access in Python (has_access in save/delete) for a rule the schema already states.

#### MS-17 · GraphQL node types: Channel/Thread/Message/Part/Fragment types, Record* projections, write backends (L)

schema.py is 2517 lines with 59 classes and imports many missing graphql modules (capabilities, deletion, ids, relations, subscriptions, iam.audit, data.hasura.public_pk_decoder, actions.action_guard). Split node types into their own module, rebuild on the current angee.graphql node/actions/hasura API with BS-02 public-id resolvers, and move _with_fragment_counts and _message_access caches to queryset annotations or prefetches.

#### MS-18 · GraphQL record chatter API: Record* inputs/payloads, thread read, post/edit/trash/react/follow (L)

Record* inputs, payloads and mutations in schema.py (~921-1250, 2278-2500) carry helpers such as _moderate_record_message, _record_thread_payload and _users_from_public_ids. Move business logic to MessageManager/ThreadFollowerManager methods, resolve users through BS-02 instances_from_public_ids, map failures with BS-23 errors instead of RecordErrorPayload plumbing per mutation, and keep resolvers thin.

#### MS-19 · GraphQL inbox API: message feed, compose, delivery verbs, source copies, pairing, related_counts (M)

MessagingQuery (schema.py 1276-1810), _InboxWriteBackend and the compose/delivery/pairing mutations. Repoint ActionSelectionInput, many_actions and validate_action_selection (missing from graphql.actions; also imported by managers.py, which is the wrong layer) and move that selection handling out of the manager. related_counts() should use the current graphql.related_counts API unchanged. Make the inbox arguments that take fixed values (`lens`, `axis`, `sort`, `kinds`, `direction` and the like) GraphQL enums, so the schema refuses a bad value; today they are free strings that the inbox files check with `ValueError`.

#### MS-20 · Timeline, resources, migrations: Comment/ConversationKind, MessageResource, YAML, compose_migrations (M)

timeline.py and resources.py are small and look fine; verify against the timeline/resources addons. compose_migrations import the missing base.fields.state and base.querysets.MergeableQuerySet, so they fail at import: repoint to base.fields.StateField and base.models.merge. Check whether parent_link.py (540 lines) and participants_to_recipients.py are still needed once the API break is accepted.

#### MS-21 · Test toolkit: testing/ fixtures, chatter test app and models, campaign, pairing, schemas (M)

testing/ (fixtures.py, models.py, chatter/models.py, campaign.py, pairing.py, schemas.py) imports missing graphql.testing.schemas and base.fields.state; tests also import graphql.testing.documents, GraphQLSchemas and base.build. Rebuild the fixtures on the BS-25 testing toolkit, repoint the test app models to the new mixins from tasks 1 and 5, and delete helpers BS-25 already provides.

#### MS-22 · Web record chatter UI: RecordChatterPane, RecordThreadConversation, ThreadTranscript, followers (L)

web/src: RecordThreadConversation.tsx is 1174 lines and ThreadTranscript.tsx 612; the rest (RecordChatterPane, RecordThreadStream, FollowRecordChrome, AccessFollowers) are small. Split RecordThreadConversation into composer, message list and message actions, move data calls into hooks, and use shared packages/ components instead of local copies. Update documents.ts for the new record chatter GraphQL shape from task 18.

#### MS-23 · Web inbox and channels UI: Messages/Threads pages, compose, reader, previews, pairing dialog (L)

web/src inbox side: MessagesPage, ThreadsPage, MessageForm (240), MessageReader, PairingDialog (329), ConnectChannelAction, channel-bridge-addon, previews; documents.ts is 870 lines for the whole addon. Split documents.ts per surface (inbox, chatter, channels), check PairingDialog/usePairingConnect against the shared integrate pairing UI in packages/, and update queries for the task 19 API. No visual redesign.

### KN — knowledge

Layer 9. 19 packages need it. 14 tasks.

#### KN-01 · Vault: Vault, VaultQuerySet/Manager, owner and trash, retrieval class selection (M)

Vault/VaultQuerySet/VaultManager in models.py (2007 lines, all models in one file). _create_for_actor calls bulk_create([vault]) to skip OwnerMixin's default, then sends post_save by hand. Replace with a BS-04 ownerless create path and BS-18 notifications; repoint TrashQuerySet (now base.querysets), ImplClassField (base.fields) and preflight imports to BS-05. Split models.py per model while here.

#### KN-02 · Page tree: Page, PageQuerySet/Manager, hierarchy, optimistic lock, trash/restore, title rules (L)

Page uses HierarchyMixin, TrashMixin and OptimisticLockMixin; Page.trash()/restore() cascade over the subtree by hand and PageManager.create_markdown_pages takes select_for_update with missing row_lock_paths/row_lock_queryset. Adopt BS-14, BS-11 (check whether base offers subtree trash/restore) and BS-10 (OptimisticLockMixin now in base.models.revisions). Title-uniqueness checks move to BS-06.

#### KN-03 · Markdown body: MarkdownPage, hash in save()/update(), section edits, outline, edit errors (L)

MarkdownPage.save() derives body_hash, word_count and widens update_fields; MarkdownBodyWritesQuerySet.update() repeats the same derivation for bulk writes. Declare both as BS-06 computed fields so save, update and bulk_update share one rule (BS-07), and drop the save()/update() overrides. Section edit methods (write_body, patch_section, append) stay on the manager; StaleBodyError and edit errors move onto BS-23/BS-10 errors.

#### KN-04 · Contribution and cloning: create_from, offer/copy_contribution, ContributionOffer, PageRevision (M)

create_from, offer_contribution, copy_contribution and _copy_tree_in (models.py ~225-345, 645-845) clone trees; _copy_bodies inserts one row per body and signals.send_created_batch fires post_save per instance with custom kwargs. Use BS-07 bulk writes with base-sent notifications (BS-18), replace base.lineage.concrete_child* (module gone), and check whether ContributionPageRevision duplicates BS-10 revisions.

#### KN-05 · Wikilinks and backlinks: markdown.py parsing, Link, LinkManager, rebuild signals (M)

markdown.py (180 lines) parsing is fine. signals.py connects post_save and bulk_updated receivers through the missing base.signals.connect_for_models and passes a private knowledge_backlinks_rebuilt flag to skip rebuilds. Rebuild on BS-18 observers with one receiver for single and bulk changes and no private flag. LinkManager.rebuild_many/refresh_targets already batch; verify only.

#### KN-06 · Record bindings: RecordBinding, queryset/manager, party folders, sourced pages, notes (M)

RecordBindingManager.create() is overridden to route into upsert() and rejects unknown fields; party_folder, write_sourced_page and create_note lock rows with the missing row_lock_queryset. RecordBinding should rest on BS-16 RecordRefMixin as is; replace the create() override with an explicit upsert on BS-07, use the BS-10 lock helper, and check whether RecordBinding.clean belongs in BS-06 validation.

#### KN-07 · Retrieval: RetrievalBackend, LexicalRetrievalBackend, Hit/Failure/Result, vault search (M)

retrieval.py (139 lines): RetrievalBackend extends ImplBase and Vault picks it through ImplClassField. Looks fine. Repoint the ImplClassField import from base.fields.implementation to base.fields, verify against BS-19, and check that VaultQuerySet.search_passages (a per-vault loop capped by MAX_SEARCH_VAULTS) reads vaults through the BS-05 scoped queryset only once.

#### KN-08 · Markdown directory import: import_markdown, MarkdownImportSource/Entry, management command (M)

import_markdown.py (331 lines) with MarkdownImportSource/Entry models and the management command. The models are plain Composable + models.Model, not AngeeModel: check whether they should take BS-01 base classes. _claim_pages and _apply_body write per file; route creates through PageManager.create_markdown_pages (BS-07) and keep the directory walking code as is.

#### KN-09 · ReBAC permissions: 5 knowledge definitions, extends over messaging/storage/tags (M)

permissions.zed (85 lines, 5 definitions) and permissions.extends.zed (112 lines, larger than the base file). Verify definitions against the models after the split, that page access derives from vault/parent the way BS-05 and BS-14 expect, and that the extends over messaging/storage/tags still name relations that exist after those addons are refactored.

#### KN-10 · GraphQL schema: node types, KnowledgeQuery/Mutation, write backends, PageTags, related_counts (M)

schema.py (937 lines) imports missing modules: graphql.capabilities, ids, relations, subscriptions, data.contracts, iam.audit, iam.identity, base.fields.identity, plus hasura names HierarchyWriteBackend and CreationClaim. Rebuild on the current angee.graphql API with BS-02 public ids and BS-14 hierarchy writes, import StaleRevisionError from base.exceptions, and keep resolvers calling manager methods only.

#### KN-11 · MCP tools: GraphQL-backed knowledge tools registration (S)

mcp_tools.py (131 lines) registers tools that call the GraphQL schema through angee.mcp.graphql; imports resolve today. Only update the documents and field names once task 10 changes the schema, and verify the tool tags.

#### KN-12 · App wiring and fixtures: apps, autoconfig, demo/install YAML, testing.vault_for (M)

apps.py, autoconfig.py, demo/install YAML and testing.py (13 lines, vault_for) are small. apps.ready wiring must switch from signals.connect() to the BS-18 registration from task 5; check the YAML against renamed fields; move vault_for onto BS-25 fixtures if base offers an owner-create helper. tests import missing graphql.testing.schemas/documents and base.preflight.

#### KN-13 · Web page views: KnowledgePage, KnowledgePageView, search, settings, children, data hooks (M)

web/src views (KnowledgePage 199 lines, KnowledgePageView, KnowledgeSearch, settings, PageChildren) and data hooks (documents.ts 214, use-page-submit, page-source). Files are small. Update documents for the task 10 schema, make page save send the BS-10 revision/body-hash token the new API expects, and replace local tree/list pieces with shared packages/ components where one exists.

#### KN-14 · Web record panes: RecordPagesPane, RecordNotesStream, PageReferencePreview (S)

RecordPagesPane.tsx (199), RecordNotesStream.tsx (151) and PageReferencePreview.tsx (49). Check both panes against the shared record-pane components in packages/ and the messaging RecordThreadStream for duplicated stream/list code; update queries for the record binding API from tasks 6 and 10.

### CL — calendar

Layer 9. 5 packages need it. 14 tasks.

#### CL-01 · Choices: OverlapPolicy, EventStatus/Transparency/Visibility, AttendeeRole/Response (S)

choices.py (56 lines) defines TextChoices only. Fine as is; verify the status/response choices are used through BS-12 StateField where models.py still imports the missing base.fields.state.

#### CL-02 · Calendar model: Calendar, queryset/manager, mirror, ensure_personal, zone-follow in save() (L)

Calendar.save() locks the row, compares the previous timezone and runs _follow_zone, which loops over events doing one UPDATE each and rebases overrides. Move the zone-change reaction to a BS-06 save-pipeline hook (or BS-18 observer) so bulk updates of timezone obey it, and batch the event rewrite with BS-07. ArchiveMixin (BS-11) and OwnerMixin (BS-04) only need verifying. Split the 2150-line models.py.

#### CL-03 · Event model: CalendarEvent, recurrence, overrides, overlap check, clean, save() override (L)

CalendarEvent.save() is about 65 lines: follows the event's own zone, places all-day dates, refuses read-only calendars, validates the rule, derives series_end, edits update_fields, locks the calendar, rebases overrides and checks overlap. Split into BS-06 validation, defaults and computed fields (series_end), BS-09 write restriction (read-only replica) and BS-10 locking; QuerySet.update and bulk paths skip all of it today.

#### CL-04 · Occurrence expansion: EventMoment, EventOccurrence, queryset moments/occurrences, redaction (M)

EventMoment/EventOccurrence dataclasses and CalendarEventQuerySet.moments/occurrences are read-only expansion in models.py with module helpers (_midnight, _clamped, _row_moments, _intervals_meet). Move them to an occurrences module, keep the queryset methods as entry points, and check the redaction rule runs through the BS-05 scoped queryset instead of a separate access test.

#### CL-05 · Attendees: EventAttendee, handle collapse/merge, save() override (M)

EventAttendee.save() and clean() both call _refuse_read_only(), and merge_collapse saves with the missing update_fields_with_auto_now. Replace the save() override with the same BS-09 write restriction as task 3, use BS-03 timestamps for update_fields, and keep collapse/merge_collapse on BS-17 merge. ImmutableFieldsMixin use is already the base pattern.

#### CL-06 · Source ingest: CalendarEventManager project_events/prepare/linked/ingest, attendee handles (M)

CalendarEventManager.ingest and _ingest_attendees write one row at a time: event.save() per event, then row.delete()/row.save() per attendee in loops. Move to BS-07 bulk create/update/delete that still runs the event rules from task 3, and drop update_fields_with_auto_now (gone from base.models.timestamps) in favour of BS-03. project_events/prepare/linked are pure mapping; leave.

#### CL-07 · Calendar sources: CalendarSource, manager subscribe, publish, sync, unsubscribe, purge tasks (M)

CalendarSource (Bridge over integrate.Integration) with subscribe, publish, sync_now, unsubscribe, purge, purge_unsubscribed; tasks.py uses the missing angee.base.locks.AdvisoryLock and models.py the missing angee.base.cache.increment_window. Repoint to BS-10 advisory lock, find a home for the rate window, express subscribe/unsubscribe status as BS-12, and check purge loops over calendars for BS-07 set deletes.

#### CL-08 · Backend contract: CalendarBackend, PublishingCalendarBackend, ManualCalendarBackend, _EventsPage (M)

backends.py (1074 lines) holds CalendarBackend (lines 463-971), PublishingCalendarBackend and ManualCalendarBackend on BridgeImpl. Verify against BS-19 and the integrate refactor. Split the file: backend classes separate from the parsed shapes and iCalendar helpers (task 9). Check whether CalendarBackend writes models directly; any such write should go through the task 6 manager.

#### CL-09 · Parsed event mapping: ParsedCalendar/Event/Attendee, keys, rules, projections, payloads (M)

ParsedCalendar/ParsedEvent/ParsedAttendee and about 15 module functions (series_key, instance_key, event_projection, event_payload, canonical_rule, cancelled_instances...) at the top of backends.py. Pure functions; move to their own module and check canonical_rule/series_rule against angee.scheduling.recurrence for duplicated rule handling. No base pattern involved beyond BS-20 if payloads need schema validation.

#### CL-10 · Delete refusals: signals.py receivers plus delete_blocker on calendar, event, attendee (M)

signals.py connects a pre_delete receiver through the missing base.signals.connect_for_models and calls a per-model delete_blocker() on Calendar, CalendarEvent and EventAttendee, with a WeakKeyDictionary cache per queryset. Replace with the BS-16 deletion policy (or BS-09 if it covers delete refusal) so base asks one hook for single, cascaded and queryset deletes; then delete signals.py.

#### CL-11 · ReBAC permissions: 4 calendar definitions, extends over messaging/storage/tags (M)

permissions.zed (65 lines, 4 definitions) and permissions.extends.zed (111 lines). Verify definitions against models, and that read-only replica and source-owned rules live in one place: today takes_write()/is_writable in Python decide writability alongside the schema. Check extends over messaging/storage/tags once those addons change.

#### CL-12 · GraphQL schema: node types, event_occurrences, reschedule, personal calendar, source verbs (M)

schema.py (460 lines) imports missing graphql.capabilities, ids, relations, subscriptions and names action_guard, authorized_action_target, session_user, CreationClaim, public_pk_decoder. Rebuild on the current angee.graphql API with BS-02 ids; keep event_occurrences, reschedule and the source verbs as thin calls into queryset/model methods and map ValidationError codes through BS-23.

#### CL-13 · App wiring: apps, autoconfig, publish-target check, demo resources and grants (S)

apps.py, autoconfig.py, checks.py (28 lines) and demo resources are small. apps.ready must stop calling signals.connect() once task 10 lands; verify the publish-target check under BS-26 naming and the demo grants against BS-05 grant loading.

#### CL-14 · Web UI: CalendarPage, CalendarPicker, event/calendar/source forms, sources page, documents (M)

web/src is under 700 lines: CalendarPage (177), CalendarPicker (102), CalendarEventForm (91) and small source/calendar forms. Update documents.console.ts for the task 12 schema and check the forms and picker use shared packages/ form and list components. No structural change expected.

### EX — extraction

Layer 9. 5 packages need it. 10 tasks.

#### EX-01 · Evidence models: Extraction, ExtractionSource/Page/Part, ExtractionLineage, RetainedEvidence (M)

models.py (793 lines): RetainedEvidence(AppendOnlyModel) and five models. Extraction carries ~300 lines of authority/document-mapping logic (preserve_authority, fresh_authority_matches, implicit_identity_correspondence); move it out of the model. Repoint missing fields.state (BS-12), fields.implementation (BS-19), RecordRef (base.models.refs); check whether validate_persistence_operation still exists in BS-09.

#### EX-02 · Retention manager: ExtractionManager retain_result, current_for*, discard, EvidenceQuerySet (M)

managers.py is 1047 lines, nearly all ExtractionManager: retain_result (~270 lines) and _retain_prepared (~130) mix validation, locking, hashing and inserts. Split into a retention service and a thin manager; keep child inserts on owner_bulk_create (BS-07/BS-09). Repoint missing base.fields.text and base.models.rules.lock_binding_targets (BS-10). discard_exact checks access per revision in a loop; check for a set-level check.

#### EX-03 · Acquisition: prepare_pages, Part/Page carriers, PreparedDocument, config bounds (S)

acquisition.py (380 lines) is pure pydantic carriers plus prepare_pages and a small HTML-to-text parser; no model writes. Looks fine. Verify actor_user_id still comes from base identity (BS-03) and that config bounds are read in one place (ExtractionConfig), not re-read in managers.py.

#### EX-04 · Contracts and enums: Source, DocumentPart, Result, outcomes, refs, roles, error codes (S)

contracts.py and enums.py are dataclasses, pydantic models and enums with no persistence. Fine as is; only repoint public_id_of to BS-02 if it moves, and check that ExtractionStatus as a StateField choice matches the BS-12 state declaration once models.py is ported.

#### EX-05 · Profiles: ExtractionProfile registry, PlainText/Unconfigured profiles, EvidenceLayout (S)

profiles.py registers ExtractionProfile on ImplBase with Unconfigured/PlainText implementations and EvidenceLayout; autoconfig.py lists them. Already on the new angee.base.implementations (BS-19). Verify the model-side ImplClassField import (currently the missing angee.base.fields.implementation) resolves to the same registry.

#### EX-06 · Inference: recognize_page, map_parts, derive_text_claims (S)

inference.py (142 lines) has recognize_page, map_parts and derive_text_claims over the agents InferenceBackend; stateless functions. Fine; verify only that error mapping to PipelineError/ExtractionErrorCode happens here once and is not repeated in managers.retain_result.

#### EX-07 · JSON pointers: json_pointer_value, set_json_pointer, result_selectors (S)

pointers.py (132 lines) implements json_pointer_value, set_json_pointer and result_selectors locally. Base has no JSON-pointer helper. Decide whether these become the single implementation in BS-20 (angee.base.json); check other addons for their own pointer walkers before moving.

#### EX-08 · GraphQL: Extraction, Source, Page, Part read types (S)

schema.py (200 lines) exposes four read types. It imports missing angee.graphql.ids (PublicID, optional_public_id) and angee.graphql.relations (RecordReferenceNode), and FileType from storage. Repoint to the new graphql node/identity API (BS-02, BS-16); resolvers are read-only and should need no other change.

#### EX-09 · ReBAC and migrations: permissions.zed, extends, parent_link, r1_schema (S)

permissions.zed/.extends.zed (110 lines) and two compose migrations (parent_link.py is 255 lines of RunSQL steps, r1_schema.py 138). Verify the zed parent relations against BS-05 parent access; check whether the cutover migrations are still needed on the refactor branch or can be squashed, since breaking changes are allowed.

#### EX-10 · Testing: evidence fixture, NotesProfile, testing app (S)

testing/ has the evidence fixture, NotesProfile and a testing app; small and fine. Tests import missing angee.graphql.testing.{documents,schemas}, angee.graphql.capabilities, base.fields.state and query_batch_size; repoint them to BS-25 and the new graphql test helpers.

### PS — posts

Layer 9. 5 packages need it. 10 tasks.

#### PS-01 · Feed backend contract: FeedBackend, Manual/FeedChannel backends, ParsedPost shapes, quota hooks (M)

backends.py (593 lines): FeedBackend on BridgeImpl + HttpClientMixin (lines 135-538), ManualFeedBackend, FeedChannelBackend and Parsed* dataclasses. No missing imports. Verify against BS-19 and the messaging ChannelBackend contract (task 2 there), and check that quota hooks call QuotaManager.consume instead of touching Quota rows.

#### PS-02 · Feed model: Feed composable on channel, reply hold, live_since signal, validate_reply_hold (M)

Feed composes onto messaging.Channel. signals.py connects integrate.discovery_finished at import time and Feed.discovery_finished() locks the row and saves live_since by hand. Wire the receiver in apps.ready through BS-18, repoint ImplClassField to base.fields, and move validate_reply_hold into BS-06 field validation. Depends on messaging Channel (task 13 there).

#### PS-03 · Public post composables: ThreadPublic, MessagePublic, reply_to_comment, CommentAnswered (M)

ThreadPublic and MessagePublic extend messaging models; methods save single fields with hand-written update_fields including 'updated_at' (set_public_subject_url, apply_public_post, apply_provider_visibility). Use BS-03 timestamps so update_fields need no manual updated_at, repoint TrashQuerySet and MergeableQuerySet imports, and check reply_to_comment against messaging compose (task 7 there). CommentAnswered moves onto BS-23.

#### PS-04 · Post landing: MessagePostsManager.land and land_relations over messaging ingest (M)

MessagePostsManager.land batches 200 posts but _overlay_engagement then calls apply_public_post (a save) and PostMetrics.upsert per message, and land_relations calls MessageEdge.relate per relation. Move the overlay to BS-07 bulk update/upsert and one bulk edge write. Follows messaging ingest (task 6 there); do it after that lands.

#### PS-05 · Following: FeedFollow, FeedFollowQuerySet, FeedFollowManager follow/unfollow (S)

FeedFollowManager.follow does get_or_create then a second save to reopen an ended follow; FeedFollow.merge_collapse uses the missing update_fields_with_auto_now. Replace with one BS-07 upsert and BS-03 timestamp handling; keep merge_collapse on BS-17. Small.

#### PS-06 · Metrics and quota: PostMetrics, Quota, PostMetricsManager upsert, QuotaManager consume (M)

PostMetricsManager.upsert uses update_or_create per message and QuotaManager.consume debits with F() under locked_get. consume is fine: verify locked_get is the BS-10 helper. Give PostMetrics a bulk upsert (BS-07) for task 4, and check PostMetrics' ThreadParentMixin base against the messaging thread-parent rework (task 5 there).

#### PS-07 · ReBAC permissions: feed, feed_follow, post_metrics, quota definitions and extends (S)

permissions.zed (52 lines) and permissions.extends.zed (14 lines). Verify the four definitions against the models and that post_metrics derives access from its message's thread parent the way BS-05 parent access expects. No change expected beyond renames from messaging.

#### PS-08 · GraphQL schema and MCP tool: Feed/FeedFollow types, public thread/message fields, comment tool (S)

schema.py (136 lines) imports missing graphql.subscriptions and hasura.public_pk_decoder; mcp_tools.py (41 lines) calls the schema. Repoint to the current angee.graphql API and BS-02 ids, then update the MCP comment tool document if field names change.

#### PS-09 · App wiring and migrations: apps, autoconfig, compose_migrations, stub test backend (S)

apps.py, autoconfig.py, compose_migrations (parent_link.py, r1_schema.py) and the stub test backend. Move the discovery_finished connect from signals.py import time into apps.ready (task 2), check whether the two compose migrations are still needed after the API break, and keep the stub backend under BS-25 conventions.

#### PS-10 · Web UI: FeedsPage, FeedForm, documents, i18n (S)

web/src is 322 lines: FeedsPage (181), FeedForm, documents.ts, i18n. Update documents for task 8 and check FeedsPage against the shared integrate/channel list components in packages/ and messaging ChannelsPage for duplicated list code.

### PJ — projects

Layer 10. 12 packages need it. 16 tasks.

#### PJ-01 · Project model: Project, ProjectQuerySet/Manager, lifecycle, setup, templates, write guards (L)

models.py (3260 lines) holds every model; split it per aggregate first. Project overrides save_base() for is_template validation, folder both-end authorization and due-rule re-resolution, and ProjectWriteQuerySet re-implements update/bulk_update/bulk_create refusals for the same fields. Move both onto the BS-06 save pipeline and BS-09 write restrictions so one declaration covers single and bulk writes; pause/resume/complete/drop go to BS-12 transitions.

#### PJ-02 · Task model: Task, TaskQuerySet/Manager, hierarchy, lifecycle, visibility, merge, trash (L)

Task.save() (models.py ~2670) carries the ordering lock, root-subrank default, project-write and assignee access checks, lifecycle normalisation, structure validation and the post-save repetition. Split these into BS-06 validation/default hooks, BS-05 access checks and a BS-12 transition for completion. TaskVisibilityQuerySet duplicates an update/bulk_update guard for `visibility`; replace it with a BS-09 declaration. Repoint missing imports (see task 3).

#### PJ-03 · Task ordering: TaskOrderingQuerySet bulk guards, rank allocation, TaskOrder, write backend (L)

TaskOrderingQuerySet overrides update/bulk_update/bulk_create to take the ordering lock and allocate ranks, and Task.save() repeats the same guard; the unscoped twin queryset exists only to carry it on _base_manager. Target: BS-15 manual ordering plus BS-10 advisory lock own this, with BS-07 applying it to bulk paths. Imports of angee.base.fields.ordering and base.querysets.row_lock_queryset no longer resolve (FractionalRankField is in base.fields).

#### PJ-04 · Due rules: RuleDatedMixin, due anchors, reset-to-rule actions (M)

RuleDatedMixin.save() decides whether a date was written by hand (extra SELECT of the stored row on full saves), normalises due_rule, validates and re-resolves the due date, and widens update_fields. Move it to BS-06 computed fields with BS-09 held values for the hold flag; bulk writes skip it today, so define that under BS-07. reset_due_to_rule saves under a private _due_rule_write flag plus system_context; check whether base has a system-write marker to use.

#### PJ-05 · Milestones: Milestone, MilestoneQuerySet, MilestoneTemplate, receipt retention signal (M)

Milestone receipt retention is a pre_delete receiver in signals.py wired through angee.base.signals.connect_for_models, which no longer exists; it only calls Milestone.validate_deletion(). Move it to the BS-16 deletion policy (or BS-18 observers). mark_reached takes expected_revision by hand; use BS-10. Project._copy_template and resolve_due_rules loop over milestones row by row; check whether BS-07 bulk writes can replace them.

#### PJ-06 · Activities: Activity, ActivityType, ActivityManager, GraphQL, ActivityKind timeline (M)

Activity implements validate_persistence(previous, fields, reason), a hook of the removed base PersistenceMixin; re-home it on the BS-06 validation step. assign/complete/drop are hand-written status writes under system_context; express them as BS-12 transitions. ActivityManager.schedule/log and ActivityQuerySet look fine; verify against BS-05 parent access. timeline.py (49 lines) only needs checking against the timeline kind contract.

#### PJ-07 · Relations and links: TaskRelation, Participant, Link, LinkManager upsert (M)

TaskRelation.save() canonicalises the symmetric endpoint pair and widens update_fields, and clean() does the same again; keep one implementation as a BS-06 default step so bulk_create gets it too. LinkManager overrides create() and has an upsert() that sets attributes in a loop; align with BS-07 upsert. Participant has no custom write logic; only repoint imports and verify.

#### PJ-08 · Container bindings: ProjectBinding, manager, access checks, *Projects composables (M)

ProjectBinding.save() validates the target and rewrites content_type/object_id to the canonical target, duplicating clean(); move to BS-06 and BS-16 record references. access.py imports angee.base.rebac_schema.effective_rebac_definition (now in base.models.refs) and models.py imports base.models.rules.lock_binding_targets, which is gone. The five *Projects composables are identical one-line subclasses of ProjectBindingsMixin; check whether one declaration can generate them.

#### PJ-09 · Field mappings: ProjectFieldMapping, TaskFieldMapping, mapping configs (S)

mappings.py (345 lines) depends on angee.integrate.mappings and base.json.canonical_json_sha256, both of which still resolve. No save overrides or bulk loops seen. Verify only: confirm it writes tasks through the model path fixed in tasks 2-4 (apply_lifecycle/apply_structure/apply_schedule) and not around it.

#### PJ-10 · GraphQL types: Project/Task/Milestone public and console projections, relation types (M)

schema.py is 1470 lines and imports angee.graphql.ids, .inputs, .relations, .subscriptions, .capabilities and angee.iam.audit/.identity, none of which exist in the new graphql/iam layout. Repoint to the current graphql node/hasura/related-count API, split types from resources and actions, and check whether the paired public and Console types (ProjectType/ConsoleProjectType, TaskType/ConsoleTaskType) can share one field declaration.

#### PJ-11 · GraphQL actions: ProjectTaskActionMutation, setup inputs, MCP task tools (M)

ProjectTaskActionMutation has about 25 resolvers that each resolve a public id, authorize and call one model verb, most threading expected_revision by hand. Reduce them to one helper on the graphql action-outcome pattern with BS-10 for revisions; action_guard and authorized_action_target are imported from graphql.actions but are not defined there now. mcp_tools.py (56 lines) only maps tools to these mutations; verify after renames.

#### PJ-12 · ReBAC and events: permissions.zed, permissions.extends.zed, lifecycle events (S)

permissions.zed and permissions.extends.zed need review against BS-05 once parent access and sharing are settled. events.py declares Django Signals for lifecycle events that models.py sends directly; decide whether they stay as signals or become BS-18 change notifications, and keep one mechanism. access.py is covered in task 8.

#### PJ-13 · Migrations and resources: r1 cutover, recurrence to due rule, demo/master data (S)

compose_migrations (r1_schema, r1_cutover, parent_link, task_recurrence_due_rule; 777 lines) import angee.base.fields.state and angee.base.models.audit by old module path; state no longer exists as a module. Since the API may break, check whether the cutovers can be squashed into one schema migration; otherwise repoint the paths. Demo and master resources only need reloading after model changes.

#### PJ-14 · Web projects and tasks: declarations, task-actions, project-phase, board, pages (M)

Web source is small and split by concern (project-declarations 310, task-actions 233, project-phase 171 lines); pages are thin wrappers. Verify declarations use shared @angee/ui resource views and metadata with no local copies of list/board logic, and regenerate documents.ts after the schema changes in tasks 10-11. Only file sizes and names were checked here, not component internals.

#### PJ-15 · Web activities: RecordActivitiesPane and stories (S)

RecordActivitiesPane.tsx (405 lines) is a record side pane with stories and tests (523 lines). Check whether it duplicates the timeline, files and history panes' layout and fetching in @angee/ui, and move shared pane chrome there. Not read in detail.

#### PJ-16 · Testing: concrete project models, fixtures, chatter permissions app (S)

testing/models.py declares concrete models and pulls in portfolio, proposals, sequence, work and spaces testing models, so this addon's suite depends on five other addons. Check whether those belong in the dependent addons' test apps. fixtures.py uses angee.iam.testing.create_user; repoint to the BS-25 toolkit and drop the chatter app if nothing else uses it.

### SP — spaces

Layer 10. 8 packages need it. 7 tasks.

#### SP-01 · Groups: Group, GroupQuerySet/Manager, hierarchy, visibility, thread audience, save() (S)

Group.save() opens a transaction and assigns a unique slug via _available_slug(), which probes the table in a while loop under a lock. Move slug assignment to a BS-06 default step (check whether base should own a shared unique-slug helper) so bulk_create is covered. GroupQuerySet is HierarchyQuerySet + AngeeQuerySet with no extra logic; verify against BS-14. models.py imports base.fields.state and identity.instance_actor, which no longer exist.

#### SP-02 · Roster: Membership, MembershipManager, confirm/dismiss/set_role, notifications (M)

Membership.delete() is overridden to end unreadable thread followers after removal; queryset deletes skip it. Move to BS-18 observers or BS-16 deletion policy. set_role and MembershipManager._confirm save under sudo plus system_context and compare fields in loops; express confirm/dismiss as BS-12 transitions. managers.py imports angee.base.preflight.candidate_relationships and base.fields.state.enum_member_for (now base.fields); use BS-05 preflight.

#### SP-03 · Composed bindings: ThreadSpace, ChannelSpace, VaultSpace, ThreadSpaceManager (S)

ThreadSpace, ChannelSpace and VaultSpace are composables onto other addons' models, with ThreadSpaceManager/QuerySet (bound_to_groups) in managers.py. No write logic seen. Verify they follow the BS-24 composition rules and that ThreadSpaceQuerySet still composes with messaging's ThreadQuerySet after that addon is refactored.

#### SP-04 · GraphQL: group/membership/thread types, SpacesMembershipMutation, MembershipWriteBackend (S)

schema.py (321 lines) imports angee.graphql.capabilities, .deletion, .ids, .relations and .subscriptions, which are not in the new graphql layout, and public_pk_decoder from data.hasura. MembershipWriteBackend overrides private hooks (_require_create, _create_decided, _update_row); rewrite against the public create/update/delete of AngeeHasuraWriteBackend, and move the role-create check into the model (BS-05/BS-06).

#### SP-05 · ReBAC: permissions.zed, permissions.extends.zed (S)

permissions.zed and permissions.extends.zed define group and membership access plus extensions onto composed models. Review against BS-05 after the roster moves to transitions: write__role is checked by hand in Membership.set_role; check whether field-level permission is a base mechanic.

#### SP-06 · Web: SpacesPage, group-record-tabs (S)

SpacesPage.tsx is 426 lines for a single page; check whether it re-implements list/detail layout that @angee/ui resource views provide and cut it to declarations. group-record-tabs.tsx (32 lines) is fine. Regenerate documents.ts after task 4. Sizes only; not read in detail.

#### SP-07 · Testing: concrete models, roster and console fixtures (S)

testing/models.py (30 lines) declares concrete Group and Membership; fixtures.py uses create_platform_admin/create_user from angee.iam.testing. Repoint to the BS-25 toolkit and verify the roster and console fixtures still build after tasks 1-2.

## Coverage check against the old packages

The task lists above were built from the current folders. For `base`, `graphql`, `iam` and `server` the current folder is the rewritten, smaller version, so features that existed only in the `.old` snapshot were missing from the first version of the lists. This section compares every module of the four snapshots with the new code and with what the other addons still import.

Method and limits: a name-level comparison of non-test Python. A name counts as kept when a class or function of the same name exists anywhere in the new package. A kept class can still have lost behaviour; the modules that shrank most are listed at the end and need a read. The number in brackets is how many addons still import the name.

| Package | Old lines | New lines | Tasks added from the snapshot |
|---|---|---|---|
| base | 15,090 | 11,047 | 4 |
| graphql | 12,380 | 900 | 10 |
| iam | 5,160 | 1,128 | 5 |
| server | 1,052 | 545 | 2 |

The rows below are now tasks in the lists above, under the ids shown. Each still needs a decision before work starts: restore, replace with a named new mechanic, or drop on purpose.

### BS — base

- **BS-27 · Queryset toolkit (M).** `base.old/querysets.py` had 21 names and one survives. Still imported: `require_rebac_queryset` (9), `row_lock_queryset` (9), `prefetched` (8), `reader_queryset` (7), `ReaderMemo` (6), `AngeeUnscopedQuerySet` (6), plus `ClosedUpdateQuerySet` and `OwnerQuerySet` (5). BS-05 and BS-07 name the scoped queryset and guarded writes but not these read, lock and unscoped helpers.
- **BS-28 · Actor and subject helpers (M).** `instance_actor` (10), `user_subject_ref` (4), `subject_reaches_user`, `record_display_label` (5) and the refusal `RecordAccessSubjectRefused` (4) are gone. They decide who is acting on a record and how a record is labelled; BS-03 and BS-05 touch the topic without naming them.
- **BS-29 · Runtime contract checks (M).** `base.old/checks.py` was 673 lines; 309 remain and only permission checks survive. Gone: `check_reference_permissions`, `check_stored_impl_keys`, `check_ownership`, `check_parent_record_refs`, `check_parent_permissions`, `check_parent_permission_drift`, `check_database_routers`, `check_rebac_caveats`. BS-26 says checks are to be added; these are the ones that existed and should be its starting list.
- **BS-30 · Names imported that exist in neither version.** 21 of the 75 missing base names are not declared in `base.old` either (for example from `grants`, `hooks`, `lineage`, `build`, `cache`). They come from a layout older than the snapshot. Each needs to be traced in git history before a decision.

### GQ — graphql

GQ-01 to GQ-09 cover the 900 lines that exist. These came from the snapshot:

- **GQ-10 · Test toolkit (L).** `graphql.old/testing` is the most-used part of the old package: `execute_schema` (39), `addon_schema` (34), `result_data` (34), `schema_addon` (20), `measure_graphql_document` (14), `graphql_request` (11). The new package has no testing module, so addon suites that test through GraphQL cannot run.
- **GQ-11 · Change subscriptions (L).** `subscriptions`, `events`, `publishing`, `consumers`, `asgi` and `middleware` delivered model-change events over WebSocket: `changes` (23), `connect_publishers` (4), `ChangePayload` (3). Nothing of it is in the new package. Pairs with BS-18.
- **GQ-12 · Action guards and targets (L).** `ActionResult` survives (GQ-03), but `action_guard` (20), `session_user` (17), `authorized_action_target` (13), `authorized_permission_target` (13) and `resolve_action_target` (7) do not.
- **GQ-13 · Guard-aware relation fields (L).** `relations.py` (539 lines): `actor_scoped_to_one` (18), `actor_scoped_to_many` (8), `RecordReferenceNode` (6). These keep a related record from leaking past the reader's permissions.
- **GQ-14 · Permission answers (M).** `capabilities.py`: `permissions_field` (15), `held_permissions` (8), `PermissionsExtension` (5). The web UI reads these to show or hide actions.
- **GQ-15 · Public-id helpers for resolvers (M).** `ids.py`: `require_instance_for_id` (15), `optional_public_id` (9), `instance_for_id` (5), and `public_pk_decoder` (20) from the Hasura bridge. GQ-02 covers `AngeeNode` only. Pairs with BS-02.
- **GQ-16 · Delete preview (M).** `deletion.py` (620 lines): `DeletePreview` (8), `delete_by_public_id` (3). The confirmation dialog that shows what a delete will take with it. Pairs with BS-16.
- **GQ-17 · Resource metadata projection (L).** `data/contracts`, `data/metadata`, `data/resource_fields`, `data/query`, `data/final_schema`, `data/pydantic_resource` and `data/lookups` were about 3,300 lines; GQ-07 covers what is left in one small item. Still imported: `declared_hasura_resource_fields` (10), `declared_hasura_write_relation_fields` (4), `resource_field_widget` (3). This is what generates list and form views from the backend.
- **GQ-18 · Read gating, sharing and merge verbs (M).** `access.py` (`ChangeReadGate` (4)), `sharing.py` (GraphQL for direct record sharing) and `merge.py` (the shared merge verb) are gone. The IAM admin pages already fail on missing `record_access` operations.
- **GQ-19 · Small pieces (S).** Error classification (`errors.py`), extensible action inputs (`InputReference` (4)), introspection helpers, GraphQL system checks and settings.

`view_as.py` moved to IAM and is covered by IA-08.

### IA — iam

- **IA-13 · Role and grant computations (L).** `iam.old/roles.py` is 1,234 lines with 44 names and none survive: `platform_admin_role`, `subject_has_role`, `subject_permitted`, `principal_record_grants`, the role, grant and group-member rows, guest-grant guards. IA-04 and IA-12 (admin pages for roles, grants and relationships) depend on it; those pages currently fail with 14 GraphQL document errors.
- **IA-14 · Subject identity and user labels (M).** `identity.py`: `user_public_id` (9), `user_label` (3), `user_display_label` (2), label expressions and querysets.
- **IA-15 · Audit user references in GraphQL (M).** `audit.py`: `AuthoredRefMixin` (6), `TrashedRefMixin` (4), `user_label_prefetch`. Shows "created by" and "trashed by" on any record.
- **IA-16 · Sign-in hardening and account signals (S).** `authenticate_once`, `mark_spent_credential`, `can_authenticate_user`, the sign-in and account-deletion receivers, the session middleware and the sealed account-permission checks.
- **IA-17 · Testing fixtures (S).** `testing/fixtures.py` and the roster test app, each still imported by one addon.

Dropped on purpose, no task: the `bootstrap_admin` command and the custom `makemigrations`, replaced by Django defaults in the IAM rewrite.

### SV — server

- **SV-05 · Anonymous ingress guard (S).** `ingress.py` (207 lines): `guard_anonymous_ingress`, `AnonymousIngressPolicy`, rate limit and token hook for unauthenticated JSON submissions. One addon still imports it (check whether it is webforms).
- **SV-06 · Small pieces (S).** Profiler access rule (`profiling.py`), two serving checks and three signal receivers that no longer exist.

### Kept by name but much smaller — read before closing the base task

These base modules kept their public names while losing most of their lines. A name-level scan cannot tell whether behaviour was moved, simplified or lost.

| Module | Old | New | Task |
|---|---|---|---|
| `models/base.py` | 862 | 76 | BS-01 |
| `models/parent_access.py` | 478 | 99 | BS-05 |
| `models/ownership.py` | 332 | 86 | BS-04 |
| `models/trash.py` | 325 | 80 | BS-11 |
| `models/locks.py` | 414 | 215 | BS-09 |
| `models/hierarchy.py` | 827 | 604 | BS-14 |
| `models/identity.py` | 411 | 160 | BS-02 |
| `models/timestamps.py` | 187 | 54 | BS-03 |
| `querysets.py` | 482 | 214 | BS-27 |
| `checks.py` | 673 | 309 | BS-29 |

### Effect on the totals

21 tasks were added: 4 for base, 10 for graphql, 5 for iam, 2 for server. graphql grows from 9 to 19 tasks and is, after base, the package the most addons are blocked on.
