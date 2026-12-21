# Provenance

The addon owns write attribution, retained history, typed statements and their
serving surfaces. Addons opting into these capabilities declare `angee.provenance`
as a dependency and compose its model mixins. The model foundation has no
provenance dependency.

[`context.py`](context.py) owns logical boundaries and commit-aware persistence.
Its native transaction adapter tracks the identity of an `on_commit` callback
in Django's callback queue. Rolling back an `atomic()` savepoint removes that
callback, while release retains it. This lets the next captured write recreate a rolled-back
attribution row without querying it on every write. The public `on_commit`
notification alone cannot distinguish those states before the outer commit.
[`history.py`](history.py) and [`querysets.py`](querysets.py) extend Django and
simple-history's native model, manager and signal contracts. They do not import
Angee model or permission policy. The explicit
[`contrib/angee/`](contrib/angee/) adapters supply guarded writes, replay and
Angee document scopes. Angee models import `HistoryMixin` from
`angee.provenance.contrib.angee.history` and compose a captured manager when they
declare a custom queryset. [`models.py`](models.py) owns persisted attribution;
[`managers.py`](managers.py) owns claims and changeset queries. No captured write
grants an authorization bypass.

[`statements.py`](statements.py) owns Angee's retained assertion models, source
trust, admission and replay. Its defaults compose Angee identity, REBAC,
document ownership, merge and evidence contracts. These are addon integration
APIs; the independently usable native capture boundary is `context`, `history`
and `querysets`. IAM principal participation comes from the optional
[`UserSource` donor](contrib/iam/models.py), keeping IAM independent of provenance.

Statements no person and no integration makes are signed by provenance's own
principals, each a [`StatementPrincipal`](models.py) keyed by a unique `key`: a
`Rule` per registered rule or matcher, a `Seed` per seed load, and an `Extractor`
per automated reader and what it reads for, such as a model or parser that files
or fills records. An extractor's statements are extractions: unverified until a
person or a rule states them, read "Read automatically, not confirmed", and ranked
where each aspect's precedence places extraction, apart from rules. A source keeps
one stable key per thing it reads for and obtains its extractor with
`Extractor.objects.get_or_create(key=...)` inside its named system work; a rerun's
`withdraw_unsupported(extractor, supported, aspect=...)` then withdraws only that
key's earlier statements.

An extractor's row keeps its reader's run state, so an incremental reader resumes
where its last pass left off. `watermark` is the instant the reader has read up
to, `None` before any pass: the next pass reads what changed after it.
`basis_hash` is the digest of what that pass ran under, such as the prompt or the
list it chose from; a reader whose current basis differs knows the watermark was
read under another. A pass locks the row, states and withdraws, and writes both
fields in that transaction, so a pass that rolls back leaves the state as it was:

```python
with transaction.atomic(), system_context(reason="<reader>.run"):
    extractor, _ = Extractor.objects.select_for_update().get_or_create(key=key)
    resume = extractor.watermark if extractor.basis_hash == basis else None
    ...  # read what changed after `resume`, then set and withdraw statements
    extractor.watermark, extractor.basis_hash = read_up_to, basis
    extractor.save(update_fields=("watermark", "basis_hash", "updated_at"))
```

`updated_at` is the row's own save time and never progress. The state is the
latest pass's only; provenance keeps no history of passes, and the changesets
of a pass's writes already attribute what it stated.

`subject.withdraw_statements(actor=actor)` requires `manage` on the subject.
It withdraws each current source through the native
transition and survivorship owner, including sources whose write access was
revoked. Values, authorship, evidence and historical versions remain retained
and their references still protect deletion. MTI statement tables participate
once. A pair has no independent management permission and refuses a reset.

A record merge moves the merged record's statements to its survivor through
the statement tables' merge contract (`StatementManager.merge`). Where one source
holds a stance under the same key on both records, one stays current and
supersedes the other, which keeps its values and history. A stance the source
has not withdrawn stays current over one it withdrew, whichever record survives:
a person's deny on one record outlasts their withdrawn confirmation on the
other. Between two stances of one standing the trust ordering keeps the better.
Each subject the statements moved to is then resolved over every aspect.
The same contract re-keys a merged principal's stances: `asserted_by` is a
declared subject-reference column (`merge_subject_fields`), so merging one
person's second account into the account they keep makes its stances the kept
account's, and a stance both accounts held on one fact keeps one current.

Statements are retained: no delete removes a statement row, and a subject that
carries statements cannot be deleted. The one exception is a subject whose own
owner admits its hard deletion by overriding `statement_purge_blocker()`, which
refuses by default and is asked under the subject's lock in the caller's context.
`subject.purge_statements(actor=actor)` then deletes the subject's own rows in
every MTI table and its own withdrawn, unapplied claims on other records
(`asserted_claims()`), so nothing is left citing it. It records each deletion in
the statement history and leaves the caller to delete the subject in the same
transaction. An explicit actor needs `delete` on the subject. With no actor, the
caller's audited system scope must carry a reason the subject's model lists in
`system_write_reasons`: a record-reference edge's `teardown_for_target` purges
its statement-bearing rows that way, since a target's deletion carries no actor and
never waits on its edges. A claim the subject still
holds on another record (`holds_live_claims()`), or a statement of another source
that names the subject in a column, pairs it or cites it as evidence
(`cited_by_statements()`), refuses the purge, so the subject stays. An owner
whose rows are never anyone's evidence sets `statement_citable = False`: stating or
reciting evidence that names such a row is refused, so its purge skips the scan of
every statement table's evidence.

A person's statement citing such a subject may follow the record that replaces
it, the same thing recorded again. The subject's owner admits it by overriding
`statement_recite_blocker(to)`, which refuses by default and is asked under the
subject's lock in the caller's context. `subject.recite_citations(to, actor=actor,
reason=reason)` then points each person's evidence citation of the subject
(`recitable_citations()`) at `to`, with the same pointer, or drops it where the
statement already cites `to`. Only the evidence changes: values, source, status
and time stay, and each change is recorded in the statement history under its
own changeset with `reason`. The actor needs `delete` on the subject and `read`
on `to`. Statements of another kind of source keep citing the subject, so
`cited_by_statements()` stays true and its purge refuses;
`cited_by_statements(besides_recitable=True)` tells whether anything but people's
citations would.

A person's save of a statement subject asserts the aspects whose fields it
changed, as normal-rank rows. A caller applying a person's deliberate choice
passes two arguments to that save: `statement_evidence` is cited by each
statement the save asserts, and `state_unchanged` asserts the aspects of the
saved fields whether or not a value changed. An applied decision answer uses
both ([`apply_proposals`](../workflows/decision_steps.py)), so a person's
applied statement that cites a decision is an override by that decision and
one that cites nothing is an edit by hand. A statement shows to every reader of
its subject; each cited record keeps its own read gate, so a reader who cannot
read the decision sees the statement without its citation. A later answer by
the same person on the same aspect replaces the citation on their row, and
history keeps the earlier version.


The [permission schema](permissions.zed) owns direct access. Other actor types
contribute additive permission fragments from their own addons. Attribution never
grants access to touched records; history reads follow those records' permissions.

Storage follows Django's swappable-model convention, with the default owned by
[addon autoconfig](autoconfig.py). Consumer history-FK migrations
must depend on `migrations.swappable_dependency(settings.ANGEE_CHANGESET_MODEL)`.
Django's `makemigrations` owns the initial schema; see the
[runtime migration policy](../../../docs/composer.md#addon-owned-runtime-migrations).

## Reference admission

`readable_records` re-reads named rows under every participant's standing
permission. Ordinary `read` is the default. Trusted callers may pass
`reference=True, role="evidence"` (also `subject`, `input`, or `asking`). The
existing changeset origin supplies a `ReferenceSource`; a workflow run supplies
its version's principal-bound policy. Only its own service user may use that
policy, and the canonical referenced model must allow-list the permission.
No supplied record instance selects a permission. Explicit version policy at
start cannot inherit an enclosing run's policy.

This admits references only. Reader projections (`readable_evidence` and
`readable_evidence_records`), children and writes retain their own permissions.
See [trusted workflow declarations](../workflows/README.md#reference-admission).

## Boundaries

Strict mode refuses a captured write without an open boundary
(`ChangesetRequired`). Each entrypoint owns one boundary per unit of work:

| Entrypoint | Boundary | Owner |
|---|---|---|
| HTTP request | one per request, sync or async, failed on status ≥ 400 or a GraphQL `errors` result | [`ChangesetMiddleware`](middleware.py), the [native GraphQL operation extension](graphql.py) |
| WebSocket connection (GraphQL subscriptions, agent ACP) | one per ASGI connection scope | [`ChangesetScopeMiddleware`](middleware.py) via the [GraphQL Channels contribution](../graphql/asgi.py) |
| Celery task | one per task run, `task.<name>` | [`angee.provenance.tasks.Task`](tasks.py) |
| Management command | one per command, `manage.<command>`; `serve`, `runserver` and `test` hand it to their requests, connections, tasks and tests | the server launcher's `ANGEE_SERVER_COMMAND_CONTEXT`, contributed by [provenance](contrib/angee/context.py) |
| Bridge live session | one per session run, in the task or the spawned child | [`run_bridge_session_job`](../integrate/session_runner.py) |
| Separate logical writes | `fresh=True` for merge, revert and seed | their owners |
| MCP GraphQL operation | `separate_write` requests fresh attribution. Only mutations own the transaction, including nested creation claims. | [operation extension](graphql.py) and [changeset context](context.py) |
| Test | one per test, `pytest` | the `captured_changeset` fixture of the [`angee.provenance.testing.fixtures`](testing/fixtures.py) plugin provenance test hosts load explicitly |

`current_changeset()` is optional; `required=True` refuses unavailable storage.
The configured storage owner supplies actor, reason and strict-mode policy.

Outside MCP, a boundary stores one changeset row per writing thread and actor
under its shared facts. Django connections are per thread, so a worker started with
`copy_context().run` records its own row in its own transaction, and a loop that
changes the ambient actor records one row per actor. All rows close with the
boundary's outcome. An entrypoint that owns the whole process (a management
command, a test) opens its boundary with `process=True`, so a plain thread or
pool it starts without copying the context writes under it too, in its own row;
concurrent entrypoints (requests, connections, tasks) never publish one, and their
threads carry the context explicitly. Management command attribution is contributed through `ANGEE_SERVER_COMMAND_CONTEXT`.
The rendered `manage.py` calls `angee.server.management.execute`, which enters
those hooks after setup. Re-render an obsolete entrypoint from the project template.

`Changeset.revert()` restores the state before each row's first write, refusing
any later touch. It authorizes writes on the subjects, restores parents before
MTI children, replays statement rows through the statement tables' own history
owner (`StatementHistory`, a `ModelHistory`), and re-runs survivorship. First assertions withdraw; subjects with a trash owner use
retained removal. Without one, retained references block deletion by row. Reverting
the revert restores trash and assertions under another changeset. A completed
remote write remains remote; the next sync observes local differences and uses
its normal outbox/precondition policy.

## History surface

For source-retirement decisions, `Changeset.objects.history_written_only_by(record, predicate)`
in [the changeset queryset](managers.py) checks a created document against a Django
`Q` predicate on its changesets. It shares the history-row selection used by
`touching_filter`; missing attribution refuses. The caller supplies its source
policy and checks every [owned reference part](../base/models/merge_references.py).
That reference owner also supplies `has_live_references`, with Statement's
principal/current-state policy declared on [Statement](statements.py).

[`schema.py`](schema.py) owns the read surface in the `console` schema. The
`history(model, id, limit, offset)` query returns one record's closed changesets newest
first (`RecordHistoryType { total, entries: [HistoryEntryType!]! }`), resolved through the record's own
`read` gate: a hidden or unknown record reads as `null`, and a model without
native history or a REBAC resource type is refused. `HistoryAttribution` is the
attribution interface `HistoryEntryType` implements; the web
`HistoryEntrySummaryFields` fragment selects it. Each `HistoryEntryType` carries
the changeset's attribution (`actor` as
the public SubjectRef, `actor_model`/`actor_id` as the same public reference,
`source_kind`), `action`, `activity`, `change_reason`,
times, `outcome`, the field deltas simple-history's `diff_against` computes
between the record's versions in that changeset and the row before them (a first
version diffs against an empty snapshot; references carry public ids), the
record's statement versions the changeset wrote, the survivor and absorbed
records of a merge, and `can_revert`. Deltas and statement values leave out the
fields the actor cannot read on the record (`read__<field>`): statement tables
mirror history tables, so the subject's redaction is the only rule. MTI parents'
versions of the same row join the entry. A page holds at most 100 changesets.

`revert_changeset(model, id, changeset)` is the `ActionResult` verb behind an
Activity history entry's Revert: the record's `history_revert_permission` is the one
admission rule and `Changeset.revert()` restores. It first refuses a changeset whose
complete write boundary is not the record's, then answers with the verb's own refusals in
band. An entry's `can_revert` is false for a changeset `ModelHistory.revert_blockers`
refuses: a later change to a row it wrote (code `later_change`) or an earlier state no
longer recorded (code `earlier_state_unavailable`). Those refusals name no model or key;
the verb logs them. The list does not ask the verb's other
refusals (each row's revert permission, a statement's own write check, a missing retained
row or MTI parent, restoration order), which the verb still refuses in band. Resource
metadata marks a model that keeps history with `history: true`, the fact [`web/`](web/)
uses to read entries.

[`web/`](web/) contributes the `provenance.change` Timeline kind and the history drill-in, visible on every
saved record whose resource keeps history, and exports `RecordHistoryTimeline`
(the standalone timeline with its read, paging and Revert; `compact` renders one
line per changeset linking to Activity) and `useRecordHistory` for
pages that count or embed the same entries, such as integrate's link history
drill-down and the notes example's Activity shortcut.

`Changeset.document()` exports deterministic canonical JSON of a closed changeset
for a trusted archive caller under a system boundary. It includes native history
rows indexed by `touched` and excludes its own `hash`, which this export computes
through the shared hash owner and records on first export; closing a boundary
writes one bookkeeping row and never re-reads its history. This is the cold-store
seam; no sink, pruning, routing or sealing job ships here. User-facing history exports must authorize and redact through each
touched subject; direct changeset access does not grant those records' reads.

GraphQL attribution composes Strawberry's native operation extension through
`ANGEE_GRAPHQL_EXTENSION_FACTORIES`. Ordinary execution joins an existing
boundary or opens one when needed. A failed MCP query leaves its caller's
transaction and attribution intact. A fresh mutation boundary inherits
the caller's facts as defaults, including workflow origin and task correlation.
It owns its rows and failure state. Capture counts exclude rolled-back
writes. Use `transaction.atomic()` for savepoints. The mutation rolls back if
a joined changeset records a failure, a savepoint discards a refinement or
an explicit savepoint surrounds a capture or refinement. Catching the exception
doesn't clear the failure. On that connection the business change, closed changesets,
history and creation receipts commit or roll back together.

MCP queries and mutations bind attribution to the operation's Django connection.
A copied context carries that restriction into workers and nested fresh claims.
Provenance raises `ChangesetRequired` before a worker can refine the facts or
make a captured write. The mutation rolls back even if the resolver catches it.

The factory receives Strawberry's sync flag so asynchronous teardown uses the
changeset owner's thread-sensitive close path. In ordinary GraphQL, handled execution
errors mark the boundary failed while preserving successful statements.
