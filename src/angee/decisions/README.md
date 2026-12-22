# Decisions

A decision asks one question about one or more records. Its proposal offers fixed
alternatives: their labels, record actions and continuation outcomes. Human and
service users answer through the same entry point. A nullable verdict records the
chosen keys with `answered_by` and `answered_at`. Withdrawal records an empty
verdict with who stopped it; no verdict is the sole open-state rule.

`Decision.objects.ask(DecisionRequest(...), actor=actor)` admits one question.
Requests declare `kind`, saved `records`, `proposal`, and optional `assignees`,
`requester`, `context`, `due_at` and `remind_after`. Assignees default to `()` and requester to `None`. Ordinary admission preserves native ownership. Workflow admission passes
`ownerless=True`: a run actor receives no implicit owner or answer authority.
Replacing an ownerless question preserves that choice. An account merge hands the
merged account's questions to the account kept (`Decision.merge_contract`), which then
answers those still open; the requester, the answerer and the audit stamps stay as
receipts on the merged account.
When supplied, assignees must be active and at least one must be permitted to
answer. Answers use the closed `write` permission. The interim policy derives
question access from its owner, assignees, requester, explicit grants and platform
administrator; concern links are references and do not lend authority. Existing admission and assignment
validation remains in the decision owner. Area packages must adapt producers
that relied on the retired concern-based access scheme.

Admission re-reads concerns before proposal validation and `prepare_request`.
Ask-phase related IDs are read in batches. The asker, when it is the current
workflow run's own service user, may cite references through the version's
[trusted admission map](../workflows/README.md#reference-admission). Requesters,
assignees and actorless evidence readers still need ordinary `read`, even when
one also occupies the asking role. Applying an answer keeps ordinary related-row
read and target write checks. Requests and evidence cannot choose permissions.
Related-record admission refusals propagate as `ReferenceAdmissionDenied`
(a `PermissionDenied`) through proposal validation and answering. Preserving
that exception lets workflow execution discard staged disclosures on refusal.

A consumer may contribute assignment fields through `Decision.assignee_fields()`
and admission values through `Decision.prepare_request()`; their contracts and
declaration check live on [Decision](models.py). Preparation runs in the ask's
transaction before its system scope, so contributor scope is retained before
assignee eligibility is checked. `assigned_people` selects the retained relation
by immutable kind; queries, evidence, replacement requests, timeline and the public
GraphQL `assignees` projection use that same owner. Unclaimed kinds keep the
framework's ordinary requester and assignee grants. The generic composed consumer
in `tests/decisioncontrib` exercises these seams without a product dependency.

An admitted question sends `decision_asked` inside the ask's transaction, after
decisions' own system work: receivers hold only the caller's authority, a receiver
error rolls the admission back, and a refused ask sends nothing. A supersede asks its
replacement inside its own `decisions.supersede` system context, so that replacement's
receivers run elevated; a receiver reads under an authority it names, never the
ambient one. A receiver with an external effect schedules it after commit.
`Decision.objects.deciders()` maps each question to the active people it can be put
to, in primary-key order: those who may both answer (`write`) and read it, service
users and inactive accounts left out. `Decision.objects.put_to(person)` is the same
rule read from the person's side: the open questions that can be put to them. A
person is among an open question's deciders exactly when the question is put to
them. By default an administrator can be a decider of a question assigned to
others. `waiting_on` narrows the default to questions assigned to the person or
unassigned.
A requester can create a question with `DecisionRequest(assigned_only=True, …)`
to restrict answers to its named assignees who still have current owner
eligibility, read access and an active person account. Administrative access
alone gives no answer authority on these questions. An empty addressed question
stays open without an answer or mail audience. Requesting owners can reuse the
same question when the assignment and content match, or replace it through
their native lifecycle when the assignment changes. `deciders` checks the
permissions of retained assignees on addressed questions and uses reverse
permission lookup on default questions. `put_to` uses a few statements across
open questions. `Decision.objects.administrators()` and `for_administrator(person)` are
one more rule read from both sides: the platform administrators among a question's
deciders, so an administrator is never put a question they cannot answer.
`decision.concern_labels(reader)` is the labels of the concerned records `reader`
reads, and `decision.requester_name(reader)` the requester's name as `reader` reads
that user; the console's `concerns_label` and a message sent to a person both read
them for that person. `decision.context_for(reader)` is the question's context as
`reader` is shown it, never the stored one whole: a reference whose record `reader`
may not read is left out, its stored label with it, and so is a fact whose evidence
names one, and a reference or evidence naming a model the deployment no longer has.
Nothing else is left out: a fact with an empty value stays, since a widget reads its
`row`. The reason and the facts with no evidence are the question's own statements,
so the caller reads the row in `reader`'s scope, as GraphQL and the mails do.
GraphQL's `context` field is `context_for` of the request's user; a list reads every
row's context in one batch (`Decision.contexts_prefetch`), as `concerns_label` reads
every row's labels (`Decision.concern_records_prefetch`). A list a caller reads
itself, as the record timeline and the mails do, takes both through
`Decision.reader_prefetches(reader)`; a mail adds the requester's name
(`Decision.requester_names_prefetch`). `decision.facts_for(reader)`
is its facts that have a value, in stored order, as the card shows them; the
caller slices, as with `concern_labels`. A fact's `row` is its widget's context and
names no record. `decision.readable_answered_for(reader)` and
`readable_answer_evidence(reader)` likewise leave out a reference to a dropped model.
`fact.as_text()` is the one text form of a
fact's value: a plain value as the card writes it without a widget (object keys by
`title_case`, the card's `titleCase`; an absent value as `EMPTY_VALUE`, "—", the
card's placeholder), a widget fact's bare value, and a table, which the card draws as
a table, as its own line: its rows joined by `;`, their cells by ` · `.
`fact.text_rows()` is a table's rows with each cell in that form; only a table has
rows. `fact.authority_note` is what to say of a value that is not the source's: "Set
by a person" for one a person stated, whether they changed it or kept it, and "Not
confirmed" for one read or derived that nobody confirmed. There is one phrase per
`FactAuthority` member, and the card says the same words. A value stays a value: the
phrase goes beside it, never inside it. It is a gettext string and no catalog ships,
so it reads in English until a deployment provides one.
`decision.get_absolute_url()` is the question's console path,
`/decisions/<public id>`: the [web fragment's](web/README.md) record route, which a
link sent outside the app joins to the public origin.

`DecisionProposal` is the Pydantic contract for the stored JSON:

```json
{"multiple": false, "alternatives": [
  {"key": "confirm", "label": "Use proposed name", "outcome": "confirmed",
   "actions": {"<record id>": {"fields": {"name": {"set": "Proposed name"}}}}},
  {"key": "keep", "label": "Keep what is on the record", "outcome": "confirmed"}
]}
```

At least one alternative and unique keys are required. Action identities must be
among the concerns. Field names must be editable scalar fields on their canonical
models or updatable many-to-many fields; to-one sets use readable public identities or null, and many-to-many `set`/`choose` values are lists of readable public ids (empty clears); one-to-many stays refused. Values and field
editability are validated when asking. Multiple alternatives cannot write the
same field of the same record. A record action may call only a method named by
the model's [`DecisionTargetMixin`](mixins.py) `decision_methods` tuple; the proposal's keyword
`arguments` are bound to the method's signature when the request is validated, so
a method with required parameters (a strict `cancel(reason)`) is a valid call
when the proposal names them and refused when it does not. `delete` is
never permitted. JSON null values are retained.

A `choose` field may name the `initial` value its answerer starts from
(`{"choose": {"initial": "Proposed name"}}`); the card offers it, an answer that
leaves the field out takes it, and `verdict_values` keeps the value as answered. An alternative may also describe records it would
create, in `creates`, each under a key of the asker's choosing, keyed apart from
the concerned records, with the `model` it creates and its fields set or left to
the answerer:

```json
{"key": "create", "label": "Create the area", "outcome": "accepted",
 "creates": {"concept": {"model": "nexus.concept", "fields": {
   "label": {"choose": {"initial": "Proposed name"}},
   "parent": {"choose": {"initial": null, "filter": {"facet_type": {"_eq": "area"}}}}}}}}
```

Its fields are those the model's resource lets a create write, and a field whose
write is gated per record is refused. The answer's values for it are keyed by its
key (`decide(..., values={"concept": {...}})`) and validated as the answerer would
write them. Decisions creates nothing: the asker reads them through
`RecordActions.resolve(actions.new_record(), context={"actor": ...},
values=verdict_values[key])` and creates the record through its own owner.
Each is a `RecordCreate`: a concrete `model`, its fields, and no method call.
Workflows' generic `apply_proposals` refuses an alternative that creates records,
and a configured `ask_decision` step refuses one when its definition loads.

An alternative may offer `items` and ask its answerer which of them to select, any
subset, none or all included. Each is an [`OfferedItem`](contracts.py): a record
(`record`, a `DecisionRecordReference`), or a typed item the asker names (`type`, in
the asker's own vocabulary, which decisions never reads, and `label`), with `evidence`
naming the records a typed item is drawn from or relates:

```json
{"key": "apply", "label": "Apply the selected parts", "outcome": "applied", "items": [
  {"key": "part", "record": {"model": "knowledge.Vault", "id": "<public id>"}},
  {"key": "new", "type": "tag", "label": "A new tag: Quarterly review",
   "evidence": [{"model": "messaging.Thread", "id": "<public id>"}]}
]}
```

A record item without a `label` reads as its record. Item keys are unique within
their alternative, and a key is an identity, never a description: every reader of the
question may see it. Asking admits every record an item names as it admits the
context's references, so the asker and every participant must read it. A reader is
shown an item only when they read every record it names: `decision.proposal_for(reader)`,
which the GraphQL `proposal` field returns, shows any other item as `{"key": <key>}`
alone, and one naming a model the deployment no longer has so to every reader. A list
reads every row's proposal in one batch (`Decision.proposals_prefetch`). An
alternative without items stores no `items` key, so a proposal asked before items
existed compares unchanged.

A declared method says what its caller needs through a guard beside it:

```python
class Inspection(DecisionTargetMixin, AngeeDataModel, concrete=True):
    decision_methods = ("hand_over",)
    decision_guards = {"hand_over": "check_hand_over"}

    def check_hand_over(self, station):       # reads only; runs as the caller
        if not ...:
            raise PermissionDenied("You may not hand inspections over to that station.")

    def hand_over(self, station):
        self.check_hand_over(station)         # the same rule guards the act
        ...
```

A guard takes its method's own arguments, only reads, and refuses by raising
`PermissionDenied` or `ValidationError` with a sentence written for the person,
so it can test a right on the record an argument names. `RecordActions.guard(record, actor=actor)`
asks it as `actor` without doing the act. Asking a question tests nobody;
whoever applies an action asks first, and an asker that applies as the person
who answered asks when the answer is given. `decisions.E001` to `E003` reject a
guard of an undeclared method, a guard that is no method, and one whose
parameters differ from its method's.

`decision.decide(actor=actor, chosen=keys, revision=revision)`
validates distinct offered keys and the single/multiple choice rule, stores the
verdict in authored order, increments the optimistic revision and emits
`decision_answered` under the answerer's actor inside the answer transaction.
Non-workflow askers apply there, so refusal rolls the verdict back. Workflow
subscribers schedule their wake after commit and apply when the step resumes. The Python revision is optional; the card's
GraphQL mutation requires its observed revision. Invalid choices write nothing.
`decide(..., items={"<alternative key>": ["<item key>", ...]})` answers each chosen
alternative that offers items with the keys selected from it, none included, and no
other alternative; a malformed selection is refused under `chosen`. The answerer must
read every record a selected item names, or the answer is refused with
`ReferenceAdmissionDenied`: an item they may not read cannot be selected. The verdict
keeps the selection in authored order as `verdict_items`, null when no chosen
alternative offers items, while the question is open and once it is withdrawn.
`DecisionProposal.choose(verdict, values=verdict_values, items=verdict_items)` returns
each chosen alternative offering only the items selected from it, so whoever applies
the answer reads the selected records as their items' `record` references.
An answer may be given for a represented record of any model, such as a party who
answered by phone: `decide(..., on_behalf_of=EvidenceReference.of(record),
evidence=(EvidenceReference.of(file),), note="...")`. The references name a model, a
public id and an optional pointer, nothing more. Every participant (the answerer,
requester and active assignees) must read each record, as asking requires of the
question's context, or the answer is refused; `answered_for` and `answer_evidence` are
then rebuilt from the resolved records, so no caller-written label is stored.
`answer_note` keeps the note. `answered_by` stays the actor and `act` still decides; the
represented record grants nothing. Each malformed argument is refused under its own key.
GraphQL shows `answered_for` and each `answer_evidence` reference only to a reader who
may read that record (`provenance.evidence.readable_evidence`), so a later reader of the
question learns nothing about records it cannot read.
`decision.withdraw(actor=actor, reason="...")` closes a question with an empty verdict
in the asking owner's system context and keeps the reason as `withdrawal_reason`.
Decisions cannot tell askers apart: any named system context counts as the asking
owner's, for `withdraw` and `supersede` alike.

`Decision.objects.discard_exact(ids, actor=actor)` requires explicit manage
authority over the whole locked set, withdraws open questions, and deletes through
the native collector. Partial supersession chains and outside protected references
refuse the transaction. Addons with protected assignment or notice rows extend
`Decision.discard_dependents(actor=...)`, call their own teardown owner for that
question, then `super()`. Concern links cascade from the authorized question.
The mail integration releases its notices while keeping delivered messages.
`Decision.objects.supersede(decision, request, actor=actor, reason="...")` replaces an
open question in one transaction, again only in the asking owner's system context: it
asks `request`, withdraws the old question with the reason and links the replacement as
`superseded_by`, so one question stays open and a stale answer to the old one meets the
revision refusal. A question a requesting record retains (`requester_querysets`, a
workflow step's) belongs to that asker: supersede replaces it only when `held_by=`
names that asker as its one requesting record, and refuses it otherwise. Escalation is a
supersede naming the escalation's assignees; no question changes in place.
`decision.replacement_request(due_at=, remind_after=, assignees=None)` derives that
request from the stored question (kind, concerned records, proposal, context,
requester) in the asking owner's system context. The instants are required and never
copied, so a past reminder is not replayed; escalators never rebuild a request from the
stored JSON. Decisions runs no due-time sweep: an escalating addon receives
`decision_reminder_due` and supersedes there.

A request may carry `due_at` and `remind_after`, aware instants the asker supplies;
decisions does no date arithmetic on them and they stay fixed once asked. Overdue (open,
with a `due_at` that has passed; an undated question never is) has one owner, derived
when read: `Decision.objects.overdue()`, the `is_overdue` property, and the resource's
`is_overdue` output field and filter. Consumers read it rather than compare `due_at`.
`decision.remind()` stamps `reminded_at` once as decisions' own system work, then sends
`decision_reminder_due` inside the transaction but outside that elevation, and returns
whether it did; the revision does not move. Receivers hold no authority from decisions:
one that delivers the reminder opens its own named system context for the reads it
needs, and its error rolls back only that question's reminder.
`Decision.objects.remind_due(now=..., limit=200)` skips rows another sweep holds and
reminds each due open question in its own savepoint, so a failing receiver never
starves the rest. Enable [Celery reminders](../decisions_celery/README.md) to run
this sweep every minute. A question a requesting record
retains keeps its asker's own timing and is skipped. Delivering a reminder belongs to an
addon above decisions, after commit. The record timeline shows the
reminder as a `decisions.reminder` line beside its question's line.

Decisions execute no proposal actions. The asker consumes the answer through the
records' owners. Free correction means editing the record and then choosing the
alternative that keeps its current values.

`DecisionContext` supplies a short reason, typed facts and evidence references for the card.
The question and answer controls precede compact supporting facts. Facts may
declare a registered read widget and its sibling row context, so formatting
stays with the app's widgets rather than the decision renderer.
A fact may instead be a **table** (`DecisionFact.is_table`): `DecisionFact.columns`
names its column headings, and its value is a list of rows, each one string, finite
number, boolean or null per heading; a table names no widget and no widget `row`, and
the model refuses any other shape, saying why. A plain fact stores no `columns`, so
contexts stored before tables read unchanged. A table is one fact with one evidence
list, so a reader is shown it whole or not at all. A table with no rows reads
`EMPTY_VALUE` under its headings wherever it is shown: the card, the decision mails
and `as_text`. Its author caps its rows, writes its headings and formats its cells in
the reader's language: a number reads as given.
`fact_runs(facts)` is the one rule facts are drawn by, in order: each run of
consecutive plain facts together, each table alone. The card draws a run as one grid
and a table under its label, scrolling sideways inside the card; its run grouping is
the web twin of `fact_runs`.
Facts describe evidence; proposed fields live only in alternatives' actions.
The models are `Decision` and `DecisionRecord`.

`Decision.objects.open_for(*records)` is a normal REBAC-scoped open queryset through
concern links. The attention expression uses `Exists` over all open questions
concerning the readable records. Attention counts questions for anyone; the question's
own read scope still governs cards and answers.

Installed decisions contributes `has_open_decisions` to every Hasura model
resource through `ANGEE_GRAPHQL_RESOURCE_FILTERS`. Strawberry adds the annotation
only when selected, and the resource owner prepares its filter only when requested
(including nested Boolean predicates). Lists that use neither pay no Decision
permission compilation. There is no custom expression or separate scoping path.

The [web fragment](web/README.md) exports `DecisionCard`,
`decisionFieldMarks`, `attentionColumn` and `openDecisionFilter`. Cards show each alternative and its per-record
changes, select radio buttons or checkboxes, and display the chosen verdict and
answer attribution after closure. The `decisions#origin` seam is supplied by
askers.

## Kinds

A question's `kind` is its asker's key for what it asks. How a kind reads on the
card, in the inbox and on the timeline (`Decision.kind_label` and
`kind_description`) is declared by the addon that asks it, in its autoconfig:

```python
SETTINGS = {
    "ANGEE_DECISIONS_KINDS:append": {
        "<kind>": {"label": "Short title", "description": "What the question asks, in one sentence."},
    },
}
```

A key is the kind exactly as the asker asks it. The value is a
[`DecisionKind`](contracts.py), checked at start-up (`decisions.E005`). A kind
nobody declares, such as one a workflow definition configures, reads as its key in
words and has no description. Use `:append`, as for
`ANGEE_DECISIONS_MESSAGING_AUDIENCES`: a second addon's plain mapping is ignored once
one is set.
