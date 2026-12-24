# Checklists

A model declares a checklist, and results are recorded against each of its
items. A result has a status, a detail, the record's content token at recording,
and links to the records that produced it. The checklist is recorded, never
derived: readiness a model can compute stays a verb-eligibility condition
([Verb eligibility projections](../../../docs/backend/guidelines.md#verb-eligibility-projections)).

## Declare a checklist type

The owning addon depends on `angee-checklists` and composes `ChecklistMixin` on
the model's topmost REBAC-typed MTI ancestor. It declares the checklist and the
content token through classmethods, which composed donors extend through
`super()`:

```python
from angee.checklists.contracts import Checklist, ChecklistCategory, ChecklistItem
from angee.checklists.models import ChecklistMixin


class Inspection(ChecklistMixin, AngeeDataModel, concrete=True):
    @classmethod
    def checklist(cls) -> Checklist:
        return (
            super()
            .checklist()
            .extend(
                categories=(ChecklistCategory("identity", "Identity"),),
                items=(ChecklistItem("owner", "Owner known", category="identity", blocking=True),),
            )
        )

    @classmethod
    def checklist_revision_expression(cls) -> models.Expression:
        return TextSHA256(Cast(JSONObject(name=F("name"), notes=F("notes")), models.TextField()))
```

The token is an opaque string compared by equality. It covers the content the
checks read and excludes lifecycle and audit stamps. A child model may declare
the checklist of the rows its ancestor carries; the hooks are read on the
queried model.

The owning addon declares the type's relation in its `permissions.extends.zed`:

```zed
definition checklists/result {
    relation parent__inspections_inspection: inspections/inspection // rebac:field=parent
    permission read = parent__inspections_inspection->read
    permission comment = parent__inspections_inspection->comment
    permission write = parent__inspections_inspection->write
    permission manage = parent__inspections_inspection->manage
    permission create = parent__inspections_inspection->manage
    permission delete = parent__inspections_inspection->manage
}
```

`ChecklistResult.check` refuses the following:
- a misplaced mixin (`checklists.E001`);
- a type without a relation, or a relation without a type (`E002`, `E003`);
- duplicate keys, unknown or reserved categories, misdeclared codes, or a
  logic version that is no positive integer under an app label (`E004`);
- items without a content token (`E005`);
- a selection whose checklist lost the marks' codes, by not extending
  `ChecklistMixin.checklist()` through `super()` (`E006`).

## Version the check logic

A result is current while the record's token is unchanged, so a fix to a
check's rule leaves the results it already recorded in place. Each addon that
contributes check logic to a checklist declares the version of its logic under
its own app label, and the token covers the declared versions:

```python
CHECK_LOGIC_VERSION = 1
"""Bump it when a rule of these checks changes."""


class Inspection(ChecklistMixin, AngeeDataModel, concrete=True):
    @classmethod
    def checklist(cls) -> Checklist:
        return super().checklist().extend(..., logic_versions={"inspections": CHECK_LOGIC_VERSION})

    @classmethod
    def checklist_revision_expression(cls) -> models.Expression:
        return TextSHA256(Cast(JSONObject(
            name=F("name"), notes=F("notes"), logic=Value(cls.checklist().logic_digest),
        ), models.TextField()))
```

**Bump the version when you change check logic**: what a finding concludes
from the same facts, an item's rule, its codes' meaning. Every record's token
then changes, its results read stale, and the refresh that reaches the change
records them again; the earlier results stay as history. A closed record reads
its results as recorded, so it is not checked again. Each donor bumps only its
own number, and `extend` refuses a second declaration under one name. The model
that owns the token covers `Checklist.logic_digest`, the digest of every
donor's version, so a donor that bumps its version touches no other addon, and
no checklist type whose token does not cover it is checked again.
`Checklist.digest`, which the stored state follows, leaves the versions out. For a model whose checklist runs as
workflow steps, its sweep checks the open records again a few at a time
([Sweep a model's records](../workflows_checklists/README.md#sweep-a-models-records)).
Never delete results to make a record check again: deleting is for a deleted
record, and it drops the record's check history.

## Switch items off

Which of a record's items run is configuration, kept out of the content token:
the checks a company runs, a supplier's own settings. A model declares its
selection in two parts: the SQL value of what decides it, and the rule that
turns that value into the items it switches off, each with the codes that say
why. The codes are the checklist's own:

```python
class Inspection(ChecklistMixin, AngeeDataModel, concrete=True):
    @classmethod
    def checklist(cls) -> Checklist:
        return super().checklist().extend(..., codes={None: {"site_policy": "The site does not run this check."}})

    @classmethod
    def checklist_selection_expression(cls) -> models.Expression:
        # A JSON column as it is: SQLite would nest it in a JSONObject as text.
        skipped = Site.objects.filter(pk=OuterRef("site_id")).values("skipped_checks")[:1]
        return Subquery(skipped, output_field=models.JSONField())

    @classmethod
    def checklist_switched_off(cls, selection) -> Mapping[str, Iterable[str]]:
        return {key: ("site_policy",) for key in selection or ()}
```

The rule reads nothing but that value, so the selections of a page, a sweep or
a batch of stored states are read in one statement.
`ChecklistMixin.checklist_marks(value)` is the rule's answer as everything
reads it: each switched-off item's mark codes, `switched_off` first and the
rule's after it in the order the checklist declares them, so one selection
always calls for the same codes. An item or a code the checklist does not
declare raises `ValueError` from a single record's read
(`record.checklist_switched_off_items()`, recording, `select`); a page, a
refresh or a sweep logs that record with its identity, keeps its stored state
and goes on with the others.

The selection's inputs are an authorization surface: whoever may write them
decides which checks run, and the checklist owner applies them without asking
who wrote them. The product gates those writes as it gates the checks
themselves, ARP's company policy and supplier set-up to their AP
administrators, say.

The checklist owner applies the selection, `ChecklistResultManager.select(record,
revision=token)`, recording the selection's *marks*: results whose first code is
a mark code (`MARK_CODES`, read by `ChecklistResult.is_mark`). They are
configuration, not checks, so it records them itself, audited as the named
system context `checklists.select`, and evaluates nothing. Under the record's
lock it reads the token, the closed state and the selection in one statement: a
record that moved from `revision`, or whose checklist is closed, gets nothing,
and its next refresh applies the selection.

- an item switched off gets its mark: `not_applicable`, `switched_off` and the
  rule's codes, and the first of their meanings as its detail;
- an item switched on again whose latest result is a mark gets its latest
  other result at the unchanged token restored, when that result is settled: a
  copy, with copies of its evidence links, that names its original, the
  check's own result, in `restored_from`;
- without one, it gets the mark `switched_on`, "Switched on: its check will run
  shortly": still `not_applicable`, and it waits for its check. An unresolved
  result is not restored, since what settles it ended when the item was
  switched off: the item is checked again.

`ChecklistMixin.checklist()` declares both mark codes for every item of every
model; a donor that declares one again is an `E004` problem, a selecting model
whose checklist does not extend that declaration is `E006`, and a finding
carrying one is refused. A finding for an item switched off raises
`SwitchedOffChecklistItem`, read with the token under the record's lock.
`record_batch` takes a finding for every item switched on and marks the others;
a batch of other items raises `StaleChecklistSelection`, a
`StaleChecklistRevision`.

Marks are results like any other, append-only and compared with the token they
were recorded at. Content that moves leaves a mark stale, and the next `select`
marks the item again at the new token without checking it; a new
[logic version](#version-the-check-logic) does the same. Switching an item off
or on records that item alone: the token, and every other item's result, stay
as they are. A model that stops declaring a selection at all keeps its marks as
the latest results of their items, and nothing reads them as switched on again:
bump its check-logic version with that change, so its open records are checked
again.

Statuses and the gates that read them see what is recorded: an item switched
off counts once its mark records, and one switched on counts as not applicable
while its `switched_on` mark waits for its check. `checklist_completion`,
`ChecklistAssessment.complete` and the status rule do not wait for that check,
so a gate reading them passes meanwhile: a check switched on does not hold
what it gates. `checklist_completed` does wait: the announcement, like the
[stored state](#stored-state)'s `complete`, needs every item to follow the
selection, and `ChecklistResultManager.completed(record)` is its test for a gate
that should wait too. The wait lasts until the item's check runs: a bridge that
limits how many check runs are running (`ANGEE_WORKFLOW_CHECKLIST_SWEEP_CONCURRENCY`)
starts it when a place frees, and gates that do not wait pass all that time.

## Record results

```python
inspection.checklist_record("owner", ChecklistStatus.PASSED, "Owner confirmed.", evidence=(step,))
```

`ChecklistResultManager.record` refuses an undeclared key or code, an unknown
status and `not_checked`, which is the absence of a result rather than one. It stores
the record's current token and links each evidence record. Hold the record's
row lock from the check's reads until recording, so a concurrent edit cannot
be stamped as checked content. The result's `create` follows the owning type's
declared gate. Evidence must have a canonical identity and be readable by the
recording actor. Its retained link binds the checked record as `parent`; the
source evidence remains its separate `record` reference. Declare the checked
type's parent-backed permissions:

```zed
definition checklists/evidence {
    relation parent__inspections_inspection: inspections/inspection // rebac:field=parent
    permission read = parent__inspections_inspection->read
    permission comment = parent__inspections_inspection->comment
    permission write = parent__inspections_inspection->write
    permission manage = parent__inspections_inspection->manage
    permission create = parent__inspections_inspection->manage
    permission delete = parent__inspections_inspection->manage
}
```

The recorder writes admitted results and evidence through its own audited
system reasons. Both parents are binding keys: ordinary saves, raw saves and
collection writes cannot rebind them. A result stores its canonical checked
record in `parent_content_type` and `parent_object_id`.

A finding names why it has its status in `codes`, for a program to count and
branch on; `detail` says it to a person. The checklist declares, by item key,
the codes each item's findings may carry. A donor appends codes to any item,
its own or one another donor declared, and the codes under `None` may be
carried by every item's findings, for a rule that answers every item the same
way:

```python
super().checklist().extend(codes={None: ("not_set_up",), "owner": ("not_on_file", "left")})

ChecklistFinding("owner", ChecklistStatus.CONFLICT, "The owner on file has left.", (step,), codes=("left",))
inspection.checklist_record("owner", ChecklistStatus.CONFLICT, "The owner on file has left.", codes=("left",))
```

A code is a lowercase identifier, declared once for an item (`E004`). Both
recorders refuse a code the checklist does not declare for the item and store
each code once, in the finding's order. No status reads codes, and the
checklist's digest leaves them out, so a new code assesses no stored state
again; a result keeps the codes it was recorded with.
`ChecklistItemAssessment.codes`, and `codes` on the GraphQL item, are the latest
readable result's codes as recorded: on a `stale` item they describe the
content before the change, as its detail does.

Words for a person sit with the declaration they explain. An item's
`description` says what it checks and how; a donor declaring codes as a mapping
says what each means, and `Checklist.code_meaning(key, code)` reads the item's
own meaning before the one every item shares. A blank meaning is a declaration
problem (`E004`); neither words nor labels enter the digest:

```python
super().checklist().extend(
    items=(ChecklistItem("owner", "Owner known", category="identity", description="Compares the owner on file."),),
    codes={"owner": {"not_on_file": "No owner is on file.", "left": "The owner on file has left."}},
)
```

`ChecklistDeclaredItemType` (`ChecklistDeclaredItem` in the console schema)
projects a declaration before any record is checked: each item's label,
category, description and codes with their meanings. An owner exposes it
through its own read, `ChecklistDeclaredItemType.declared(Model.checklist())`,
and a subclass adds the owner's own facts about each item.

For a complete evaluation, capture `checklist_revision()` in the same snapshot
as the inputs. Publish one `ChecklistFinding` per declared item with
`checklist_record_batch(revision=..., results=...)`. The recorder takes the
record lock, compares the canonical token and appends every result and evidence
link together. A changed or unavailable token raises `StaleChecklistRevision`.
Represent an evaluator failure as an explicit unresolved finding so successful
siblings are preserved. Compose source and reference inputs, including query
membership or absence, into the record's revision. Readers can identify a
readable current evaluation with `assessment.complete and not assessment.stale`.

To evaluate items one at a time, implement `checklist_finding(key, actor=)` on
the model: the rule of one item, reading stored facts only. Record its finding
against the token it was evaluated at:

```python
token = inspection.checklist_revision()
finding = inspection.checklist_finding("owner", actor=actor)
inspection.checklist_record(
    finding.key, finding.status, finding.detail, evidence=finding.evidence, revision=token, codes=finding.codes,
)
```

With `revision`, the recorder takes the record lock, compares the canonical
token and appends, so the rule itself needs no lock; a changed token raises
`StaleChecklistRevision` and records nothing. What only reads comes before the
lock, which may be wider than the record: that the finding is declared and
that the recording actor may read each evidence record. The same fresh-row
admission serves single and batch recording. Within its own workflow run, the
service user may use that version's [trusted reference admission map](../workflows/README.md#reference-admission)
for evidence. Other actors require ordinary `read`. Rechecking at recording
means revocation after evaluation refuses the result; an answer applied in that
transaction rolls back with it. No checklist or supplied record chooses a permission.

`ChecklistResult.objects.can_record(record)` says whether the ambient actor
may read the record's token and record on it, without doing either. A caller
that evaluates many items asks it first instead of being refused once per
item.

Reading a finding requires result access through its checked parent. Citation
identities additionally require read access to each source. Assessment batches
that source gate across the page and retains result, status, detail, revision and
time when a citation is hidden. `ChecklistEvidence` also opts into
`RecordRefMixin.record_identity_read`: native field gates redact both source
pointer columns on ordinary and reverse-relation reads, including older results.
Raw identity projections and filters follow native gated-field refusal; use
`readable(field)` for a nullable SQL projection. Revocation applies on the next read.

## Completion

A checklist is complete when every declared item's latest result is stamped
with the record's current token. Each recording tests that once it holds the
record's row lock and, when it holds, sends `checklist_completed`
(`angee.checklists.signals`) after commit with `model_label`, `object_id` and
`revision`. It is a fact of the record, not of a reader. The signal is sent at
least once and may repeat, so a receiver is idempotent by content and reads
current state under its own authority. `ChecklistResult.objects.announce_completion(record)`
makes the same test under the same lock on request, for a caller recovering an
announcement that may have been lost. Nothing is read when no receiver listens
for the record's model.

Deleting an evidence record deletes every result it supports, even one with
other links: a result must not outlive its supporting evidence. Its item reads
`not_checked` again. Deleting the
checked record deletes its results. Both run through the owner's delete verbs
(`delete_supported_by` and `delete_for_record`) through their audited querysets,
so whoever may delete the record needs no authority on its results. They delete
through Django's collector: the links follow through their foreign key, and
every delete receiver runs (REBAC cleanup, record-edge policy, the change event
and the checked record's timeline refresh).

## Read

A result shows when its declared `checklists/result#read` admits the reader.
Evidence links follow their checked parent; displaying a cited source still
requires that source's own read permission. The latest result per item wins.
An unreadable latest result shows nothing, never an older readable one.

`ChecklistStatuses` is the one status rule, in SQL:
- An item with no shown result is `not_checked`.
- A passed or not-applicable result recorded against another token, or against a NULL token, is `unresolved`; risks and conflicts stay.
- A category takes its strongest attention status. Otherwise it is `not_checked` when any item is, `not_applicable` when every item is, and `passed`.
- The record takes the strongest attention status, including results of keys that left the checklist while they need attention. It is `not_checked` when nothing is recorded, `passed` when every item has a fresh passing result, and otherwise `unresolved`.
- An explicit `Checklist.extend(supersessions={old_key: (new_key, ...)})` names the
  equivalent replacement findings. Retired attention remains visible until each
  replacement has a readable result against the current token. Historical result
  rows and evidence links remain available under their read permissions.

A record can be closed, by `checklist_closed_expression()` over its own
columns (default: none is): its results are then history, read as they were
recorded rather than against its token, and its assessment says `closed`. A
record decided on its checks keeps them after its token moves. The checklist
bridge closes the records its model no longer offers for checking.

`passed` means exactly that: every current item has a readable result recorded
against the current content. It does not wait for whichever process records the
results to finish. A consumer that needs "the process is done" gates on that
process (a run, a verb), not on the checklist.

The record's token is computed once per row; each item reads its latest row and
checks that the reader holds `checklists/result#read` on it. A materialized page
binds results to its canonical parent type and record ids through
`ParentAccessMixin` and `for_parents(model, record_ids)`. Those ids are a bound, not
authorization: one native actor-scoped parent read admits them before the status
and latest-result projections share the admitted result scope. The scope lives
only for that assessment fetch. Native audit writes remain enabled.

The page captures its content tokens in one separate actor-scoped read and
supplies those values to the assessment SQL. Its other read-only projections
reuse the same tokens through `ChecklistAssessment.revision`; they do not embed
the token expression again. These are page input snapshots, not mutation
guards. Single-record assessments, filters and mutation checks keep the token
expression in their own statement, and recording retains its lock and fresh
revision check. A model that keeps its checklist state reads the page, its
filters and its counts from that state instead ([Stored state](#stored-state)).

Checklist results use bounded parent admission only; ordinary result queries and
mutations retain native REBAC checks. The parent owner verifies the declared read
decomposition using native schema introspection and evaluation. Stricter authored
rules and effective policy overrides fall back to native full result admission.
The complete permission therefore remains authoritative.

The reader's result scope is built once as the statement compiles, inside the
policy snapshot REBAC pins for the fetch of a scoped queryset, so it reads no
revision of its own. Each status-bearing statement shares one revision guard,
however many records and checklist expressions it holds. Compiled outside such a
fetch, the scope reads its own.

These readers share the rule:
- The `checklist_status`, `checklist_<category>` and `checklist_next_blocking`
  filters, which reach every checklist type's resource through
  `ANGEE_GRAPHQL_RESOURCE_FILTERS`.
- `ChecklistResultManager.counts` probes the same actor-scoped queryset for rows.
  Empty scopes skip the status expression. Populated scopes read both sets of
  counts in one grouped statement. Every scope returns each declared category
  with its label, in declared order.
- `ChecklistResultManager.assess`, for one record, always at its current token.
- `checklist_completion(rows)`, for a caller that selects the records still to
  check: each record's token and whether every declared item has a result at
  it, as one JSON object, without categories or retired keys. It is the
  completion test as one statement over many records. A system caller reads it
  under a named system context, whoever could read the results.
- `ChecklistNode`, a donor for the type's node, whether the node is listed or
  read alone. It reads status and latest
  evidence in one statement after bounded parent admission for the materialized page. An empty page issues
  no assessment statement and its root query carries no assessment expression.
  Citation identities pass one source-read batch per cited model; labels reuse
  those admitted records without another query. For selected `items.waiting`, the
  page calls `ChecklistMixin.checklist_waiting_page(records, actor=...)`. A
  model that can read the waits of many records together overrides that
  classmethod; the default asks each record's `checklist_waiting`. A list that
  selects statuses alone costs one token read (none where the state is kept),
  one assessment statement and the citation source batches, with no
  structural-read audit writes. Other page consumers call
  `_remember_checklist_page` on the same listed instances. A second call for
  those rows and reader reuses the assessment within the current native
  evaluator scope; a new GraphQL operation assesses again. Without an active
  evaluator, a remembered assessment is never reused.

A consumer's gate reads `ChecklistAssessment.blocking_unmet`, for example a
decision's `validate_verdict`.

A recorded result publishes `checklistResultChanged` to readers holding its
`read`. The event names only the record, never the result. A deletion has no
result left to authorize, so the readable record references it names decide
delivery. It carries nothing but the record reference.

Merging a checked record keeps its results on the merged record. The survivor's
statuses read only its own results, since its content token differs and a
carried-over pass would read stale anyway; the timeline still shows the merged
record's results through the survivor's redirect group.

## Stored state

A model whose every change of its content token reaches a refresh sets
`ChecklistMixin.checklist_state_kept`; `ChecklistRunSubject` does. Each of its
records with results then keeps a `ChecklistState`: the status rule's answer for a
reader who may read every result, at the token it was assessed at. It holds the
summary, each category, the first blocking item not yet passed, whether every
declared item has a result at that token, and each item's status and staleness.
A multi-table child that declares further items keeps its own state beside its
parent's, on the same row.

`ChecklistStatuses.for_rows` is the one dispatch every list read goes through:
`checklist_status`, `checklist_<category>`, `checklist_next_blocking`,
`ChecklistResultManager.counts` and the `ChecklistNode` page. For a kept model it
reads that state, one indexed probe per row in the rule's own vocabulary, and
builds no token, as long as the rows are read-scoped and their reader may read
every result of a record they may read: under a named system context, with
`REBAC_ENABLED` off, or when the result's `read` is provably its record's (the
bounded parent proof above). Unscoped rows read under a reader, a stricter
authored or overridden result policy and no reader at all read the rule itself.
A record with no state reads as nothing recorded. `checklist_next_blocking` is
then advisory: a gate reads `ChecklistAssessment.blocking_unmet`. The state is
internal: no sqid, no GraphQL type, no REBAC resource type. It is only read beside
a record the reader's queryset already admits.

The state is derived from results, kept by the result writers and the refresh,
and rebuilt by `checklist_states`. The recorder is a result's one insert path: a
save, bulk insert or fixture load of a result is refused, so no result goes
around it. Recording a result and deleting results assess the state again in
their own transaction, under the state's own row lock: of two recordings that
commit together, the later sees the earlier's result. A record whose results are
all gone loses its state; a deleted record's state goes with its results.

A model that declares a [selection](#switch-items-off) keeps the marks it
called for when the state was assessed in `marks`
(`ChecklistMixin.checklist_marks`), as it keeps the token in `revision`, and names
in `unapplied` the items whose latest result does not follow them yet: `"off"`
for an item switched off that lacks its mark at the token, `"on"` for one
switched on whose latest result is still its `switched_off` mark, and `"check"`
for one whose `switched_on` mark stands until its check records. No status reads
either, and `complete` needs nothing unapplied, so the record is taken by its
refresh owner: `select` records `"off"` and `"on"` whatever runs are open, and a
`"check"` item's check runs once no run is open at the token.

A change of the token or the selection reaches the state through
`ChecklistStateManager.refresh(rows, until=..., **annotations)`, which
`ChecklistRunSubject`'s refresh and its sweep call. One statement reads each
record's token and selection beside its stored state, with the caller's own
annotations, and the selection is compared as its marks, so a change of the
rule moves the states as a change of its value does. The moved states are
assessed in batches of `REBUILD_BATCH`, each in a transaction of its own, and
with `until` the batches stop once it has passed, after the first. A state some
writer holds is left to it; when its selection moved, its answer says so
(`ChecklistRefresh.reselected`), since what it needs is read only under the
record's lock. The records whose shown state changed are published as updates
of the record (`ChecklistState.change_batch_targets`), each naming
`checklists.ChecklistState` in `ModelChange.coalesced_from`: an observer that
refreshes a record's checklist when the record changes skips those, or every
refresh it causes asks for another.
Between a change and that refresh a list, a filter, a count and the node show
what was assessed before. `ChecklistStateManager.stored(rows, **annotations)`
answers the same as the refresh last left each record, reading no token of a
record that has a state; `incomplete(rows)` takes from it the records due a
refresh. `ChecklistResultManager.assess` (`checklist_assessment()`), the
completion test (`checklist_completion` and `announce_completion`) and recording
never read it: a gate decides on the current token.

A new declaration of the checklist, or a new version of the status rule
(`CHECKLIST_RULE_VERSION`), changes the digest; the state under the old one is
assessed again by the next refresh and on every provision.
`manage.py checklist_states` assesses the states that are behind (a record with
results and no state, another digest, a state with no results); `--all`
assesses every state from the recorded results again, and `--check` writes
nothing and ends non-zero when a stored state differs from what the results say
now, a state its refresh has not reached yet included. A closed record's results
read as recorded, so its state no longer follows its token: neither a refresh nor
`--check` compares the token of a state assessed as closed. A test that inserts
results outside a run brings the states to them through the recording verbs or
`ChecklistState.objects.rebuild(everything=True)`.

## Timeline

A record's checks are one line on its timeline, kind `checklists.result`. A round
is the results recorded at one content token; twenty checks run together would
otherwise be twenty lines and bury what else happened. The line is the newest
result its reader may read. It counts the round's statuses in words ("11 passed,
2 worth a look, 7 not settled") and names the checks that need attention, by
status, strongest first. A round of one result reads as that result, with its
detail. Every earlier result, of this round and of earlier ones, folds under the
line as a count.

Each result is still authorized on its own. A result outside the reader's scope is
left out of the reader's count, while an older readable result of the same item
counts in its place, unlike the status rule, which shows only the latest. The
status words are `ChecklistStatus`'s labels, the same a reader meets on the
checklist itself.

## Web

`@angee/checklists` registers the `checklist-<status>` tones and exports the
`ChecklistFields` fragment, the record section, the status, categories and
items columns and the legend. Each column selects and reads only the part of
the row's `checklist` it renders and checks, so a list asks for no item's
waits and for no evidence label; the items column still reads each item
whole and counts nothing for a row with a malformed one. The record section
selects the whole checklist (`CHECKLIST_FIELDS`). The
categories column shows the server's groups in order, with their
labels. A list refreshes when its results change by naming
`checklists.ChecklistResult` among its `relatedModels`.
