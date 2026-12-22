# Decisions on records: design

Design, 2026-10-04. Implemented by decisions and the shared workflow timeline as described below. Companion: [workflows design](../../workflows/docs/design.md).

## Ontology

What exists and how it relates, independent of any code.

- **Record:** a row of any model. **Field:** a named property of a model.
- **Decision:** a question that must be answered, by a human or by an agent. It has a kind, a proposal, those
  who may answer, and a state: open or closed.
- **What a decision concerns:** records. A decision relates many-to-many to the records it applies to, so the
  decisions about a record are easy to find.
- **Proposal:** the alternatives a decision offers. Each alternative says what happens if it is chosen: the
  actions on the concerned records (set this field to this value, do this to the whole record) and how the asker
  continues. An alternative may leave a field's value to the answerer, and may offer a set of items (records, or
  typed items the asker names) for the answerer to select from.
- **Attention:** a record needs attention when at least one open decision concerns it, whoever may answer it. A field is unconfirmed when
  an open decision about its record proposes an action on that field. Attention is derived; it is never stored.
- **Verdict:** the answer. It chooses one or several of the proposal's alternatives, and the items it selects of
  those a chosen alternative offers, with who answered, and closes the decision. The asker then applies the chosen
  alternatives' actions and continues as they say.

Rules:

1. A decision closes in two ways: someone answers it, or its asker withdraws it (a person stopped the workflow to
   do the work by hand). People can change records directly at any time; that does not answer a decision about
   them.
2. A value that awaits confirmation is written on the record. The open decision on that field is what marks it
   unconfirmed.
3. A decision gates whoever asked it. An owner that must wait asks one question: does any open decision concern
   this record?
4. A decision does not change records and does not know about flags. Flags are tags: records that workflow steps
   or people create and delete. A step may set one because of an answer.
5. Who asks a decision (a workflow step, a person, another addon) is not part of the decision's meaning.

Examples: "confirm the sender" proposes a value for one field of an imported document; "are these the same document?" concerns
two records; "send this reply?" concerns a whole message.

## Implementation

How the ontology maps to this addon.

- **One model, `Decision`:** `kind`, `requester`, `assignees` (users or agents who may answer), `records`,
  `proposal`, `context` (evidence shown on the card), the asker's `due_at` and `remind_after`, and the verdict:
  `verdict` (the chosen alternative keys), `verdict_values` (supplied values by record public id and field),
  `verdict_items` (the selected offered item keys by alternative key),
  `answered_by`, `answered_at`, `answered_for` (the record an answer was given for), `answer_evidence` and
  `answer_note` (how the answer was obtained), `withdrawal_reason` and `superseded_by` (a withdrawn question's
  reason and replacement). `reminded_at` records the one reminder.
  A decision is open while it has no verdict. There is no group, no policy, no
  round, no separate list of answer options and no answer form: a value the answerer supplies is a `choose`
  action on a field, rendered by that field's own widget, and a subset the answerer selects is an alternative's
  offered `items`, rendered as the card's multi-select.
- **`Decision.records`** (new): a many-to-many to the records the decision applies to (a through row of
  decision, content type and id). It exists to find decisions by record; it carries nothing else.
- **`Decision.proposal`** (new, JSON): the alternatives, each with its actions per record and per field and the
  outcome the asker continues with; `multiple` says whether several may be chosen:

  ```json
  {"multiple": false, "alternatives": [
    {"key": "confirm", "label": "Confirm the sender", "outcome": "matched",
     "actions": {"<record id>": {"fields": {"sender": {"set": "<party id>"}}}}},
    {"key": "create", "label": "Create a new sender", "outcome": "create_sender"},
    {"key": "keep", "label": "Keep what is on the record", "outcome": "matched"}]}
  ```

  Fields are names inside the JSON. No field table, no per-field rows.
  An action may name `model` for a concrete child owning those fields or methods.
  It must share the concerned record's canonical identity, and the asker supplies
  that concrete record. Concern links remain canonical; application locks and
  writes through the named model's permission owner. Omission uses the canonical
  model. The card uses the action model's field metadata.
  A model inherits `decisions.mixins.DecisionTargetMixin` and declares callable
  proposal methods once in its `decision_methods` tuple. Ask-time validation requires a declared method with
  arguments supplied by the proposal, rejects `delete`, and checks declared keyword
  `arguments`. What a method requires of its caller is a guard beside it, named in
  `decision_guards` and asked before the act as whoever applies; asking tests nobody. Field values, readable foreign-key identities and editability are
  validated when asking; state and server-owned fields cannot be written, and
  declared per-field write permissions apply to the asking actor. A field action
  of `{}` confirms its current value without writing; `{"set": value}` proposes a value;
  `{"choose": {}}` leaves the value to the answerer, with an optional `filter` for the relation picker
  and an optional `initial` value the answerer starts from. An alternative's `creates` describes records
  the answer would create, keyed apart from the concerns, with their `model` and fields set or chosen;
  their values validate as a create would take them, and the asker creates them.
  Supplied values pass through the same field resolution as `set` under the answering actor, including
  related-record read access, validators and write permissions. Every chosen `choose` field needs a value,
  given or its `initial` (`DecisionProposal.answered`), and no other field may receive one. Multiple alternatives cannot overlap a field write.
  Updatable many-to-many fields replace their set with related public ids (an empty list clears it); one-to-many writes remain refused, and `choose` does not apply inside method arguments.
- **Attention query:** one queryset helper and one GraphQL filter over `Decision.records`, usable on any model
  with no per-model declaration: records with open decisions, and the open decisions of a record.
- **Readers:** the interim policy derives `read` from the stored root, owner and
  platform administrator. Concern references do not lend access. Answering uses
  `write`, with existing assignment validation in the decision model.

- **Answering:** `decision.decide(actor=actor, chosen=keys)` is the one entry, for humans and agents
  alike, with optional `values={record_id: {field: value}}`. It records those values once in `verdict_values`
  alongside the verdict; it applies nothing itself. The asker applies `choose` from the stored value exactly
  as `set`, through `RecordActions.resolve(..., values=decision.verdict_values[record_id])`, and applies the
  chosen alternatives' actions through the records' own owners and continues along their outcome.
  A chosen alternative that offers items is answered with `items={alternative_key: [item_key, ...]}`, kept in
  authored order in `verdict_items`; the answerer must read every record a selected item names. The asker reads
  the selection through `DecisionProposal.choose(..., items=decision.verdict_items)`, whose chosen alternatives
  offer only their selected items. A reader is shown an item they may not read as its key alone.
  Non-workflow askers apply inside the answer transaction and propagate refusal;
  workflow steps apply on resume and expose failure as an error hold.
  Someone may answer for a represented record (a party who answered elsewhere) with
  `on_behalf_of`, `evidence` and a `note`; the answerer still needs `act`, and every participant must read
  each record. Stored references are rebuilt from the records, never taken from the caller, and each reader
  sees only the referenced records it may read.
- **Gate:** `Decision.objects.open_for(record)` is the one call other owners use.
- **Withdrawing:** the asker closes its own open decision with an empty verdict, recorded with who stopped it.
  `verdict_values` is null while open and when withdrawn, enforced by the verdict consistency constraint.
  A named system owner may withdraw without a user; it still records `answered_at`.
  A withdrawal may keep a reason. Superseding asks the replacement and withdraws the old question with
  its reason and a `superseded_by` link in one transaction, by the asker only; a question a workflow step
  retains is replaced by that step. Escalation is a supersede with the escalation's assignees, asking the
  `replacement_request` the stored question derives with fresh instants.
  Every substantive answer requires `answered_by`.
  "Open" stays one rule: no verdict yet.
  The card's choice and accepted-answer lock belong to its observed revision. A new revision
  clears both; closing the card keeps focus on its outcome. Answers invalidate concerned records.
- **Due and reminded:** the asker supplies `due_at` and `remind_after`; overdue is derived when read. A
  reminder is stamped once by `remind()`, announced by `decision_reminder_due` (whose receivers carry no
  authority from decisions) and shown on the timeline; delivering it belongs to an addon above. The sweep is
  bounded and skips rows another sweep holds, one savepoint per reminder. Questions a workflow step retains keep the step's own timing.
- **No verdict decisions:** a decision is asked only when something needs judgement. The final action on a record
  (for example posting it) is the record's own action, not a decision.

UI, all in this addon's web fragment:

- **Decision card:** the question, the concerned records as links, the alternatives with what each would change. One component, used in
  the inbox, in the record timeline and next to a record set.
  Links in the pane follow the record route in the main window and carry the breadcrumb trail.
  The alternative's label describes a record-method action; the card does not display its internal method name.
  A chosen alternative's offered items are a multi-select; an item the reader may not read is shown as hidden and
  cannot be selected.
- **Field mark:** a form marks the fields named in the proposals of its record's open decisions; choosing the
  mark opens the card.
- **List:** any list can show an attention badge and filter by it.

Not built: default answers, automatic answers, questions answered jointly by several people.
