# Workflow checklists

Runs a record's declared checklist items together in one workflow run per
content token. The record owns every rule and the workflow engine does the
running: its map runs each item, collects a failed one and reports every item's
outcome on the run. This addon ships two steps, a record-side base and a small
starter. It ships no workflow: each record type declares its own.

## Opt a record in

Compose `ChecklistRunSubject` before `ChecklistMixin`, name the check workflow
and implement the rules:

```python
from angee.workflows_checklists.subjects import ChecklistRunSubject


class Inspection(ChecklistRunSubject, ChecklistMixin, AngeeDataModel, concrete=True):
    checklist_workflow_key = "inspection-checklist"

    def checklist_finding(self, key, *, actor):        # the rule of one item; reads only
        ...

    def checklist_resolve(self, key, *, actor):        # optional: settle it, or return a question
        ...

    def checklist_question_basis(self, key, *, actor): # optional: what the question was asked on
        ...
```

`angee.workflows_checklists.subjects` imports nothing from the workflow engine,
so a model may import it; an import contract in the root manifest keeps it so.
`workflows_checklists.E001` to `E003` reject a model that opts in without a
checklist, an item rule or a workflow key.

## Declare the check workflow

A map over the items the run was started with, and a step for the ones that
failed. The map is the entry node, so it takes the run's input without a
binding, and each item is its body's input:

```yaml
- xref: inspection_checklist
  fields:
    key: inspection-checklist
    name: Inspection checklist
    subject_model: inspections.inspection
    publish: true
    draft:
      nodes:
        items:
          step: map
          body: {step: checklist_item}
          next: {failed: unchecked}
        unchecked:
          step: checklist_unchecked
          input:
            items: {from: input, path: [items]}
            results: {from: items}
      results:
        - {from: items, when: [done, failed]}
```

Routing the map's `failed` outcome is what lets one failing item leave the
others running: the map collects it, and `checklist_unchecked` records "could
not be checked" for it. Unrouted, a failing item fails the whole run.

## One principal

Every run of a record's checklist acts as its check workflow's own service
user. The workflows schema already lets that user start its workflow and cancel
its own runs. The record type grants it reach on its records: read, the
checklist's `target_write`, read on the evidence its findings cite, and write on
what a resolution changes and on what its questions propose, gated fields
included: a question is validated as its asker. One way to declare it is a
relation whose subject is
the workflow, with arms through the workflow's `principal`:

```zed
definition inspections/inspection {
    relation checker: workflows/workflow
    permission read  = ... + checker->principal
    permission write = ... + checker->principal
}
```

An answer is applied as the person who gave it, so that person needs write on
what the answer changes. An answer that changes a record or a gated field its
giver may not write, or names a related record they cannot read, is refused
when it is given.

On a record that keeps statements, an applied answer is that person's statement
of every field it set, changed or not, and cites the decision; see
[provenance](../provenance/README.md). The citation shows only to those who can
read the decision. The framework's own schema lets its assignees, its requester
and administrators read a decision, so a product whose record's readers should
see where a value came from grants them read on the decisions that concern it.

## Refresh a record's checklist

Call `record.refresh_checklist()` when a record is created and whenever
something its content token covers changes, including a change the record's own
checklist run made. It sends one task after the caller's commit and returns at
once. Refreshes of one record run one at a time; on SQLite that holds within
one process only, and the run's request key alone makes a repeated start a
replay. The task:

1. cancels every run of the record still open at another token, whatever it is
   doing, which withdraws its questions;
2. starts nothing while a run for the record's current token is open;
3. otherwise starts one run carrying the items whose latest result is not at
   the current token, as the workflow's principal;
4. asks the checklist owner to announce completion.

So a repeated call is harmless and an item recorded another way at the current
token is left out. A record that returns to earlier content is run again once
no run for that content is open.

A run at another token is left alone while one of its steps is at work, while
its question is being answered, or while it holds an answer its step has not
applied yet. The task then fails and its worker tries it again after 5, 15 and
45 seconds; the last falls after an item step's time limit.

A resolution must converge: called again on unchanged facts it writes nothing.
An item that ended `advanced` in `ANGEE_WORKFLOW_CHECKLIST_MAX_ADVANCES` runs
(default 10) started since its latest result is recorded as not checkable and
left out until its record changes. Runs that were cancelled count.

## What an item does in its run

An item records and asks only at the content token its run was started for.

- It ends `stale` if the record has already moved on.
- It calls `checklist_resolve`, then `checklist_finding`, and records the
  finding against its token. The checklist owner compares under the record's
  lock; a refused recording ends the item `advanced`.
- If the item has a question, it asks once and waits. When the answer comes it
  locks the record, checks that the question still stands (its kept basis, or
  the token when it has none), applies the answer and records again. It never
  asks twice.
- The same test refuses an answer when it is given, so a person is told at
  once. So does a missing write on a record the answer changes.

Every alternative of a question carries the outcome `done`. Only an item that
ended `done` is finished; the run's output lists each item's outcome.

## Limits

- **At most `ANGEE_WORKFLOW_MAP_CONCURRENCY` items of one run are unfinished at
  a time** (default 10, shared by every map). An item waiting on a person holds
  its place, so with ten questions open on one record the next item starts when
  one is answered.
- **A failed item is recorded when the map collects,** which is once every
  other item of the run has finished. While another item waits on a person the
  failed item has no result, and the checklist is not complete.
- **A question does not outlive a change of the token** unless its answer was
  given first and its basis still matches: its run is cancelled and the question
  asked again by the next run. An answer given while its run is being cancelled
  is refused.
- **An item that ended unfinished in a run still open for the current token
  waits for that run.** If one item waits on a person and another ended
  `advanced` or `stale` while the token is again the run's own, the second is
  checked again only after the run ends and the record is refreshed.
- **A run that stays busy through every attempt, about a minute, is left**
  until the record's next refresh. Its question, if it has no basis, refuses
  answers meanwhile.
- **A lost task is not recovered here.** The record's owner calls
  `refresh_checklist()` again from its own recovery.
- **Recording holds the record's own lock** until the recording's transaction
  ends, a step's included. For an Angee model that also holds back inserts of
  rows that refer to the record.

## Tests

`angee.workflows_checklists.testing` is the companion app of the addon's own
suite: an invented survey with one item that asks and one that does not.
