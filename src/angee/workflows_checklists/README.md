# Workflow checklists

Runs each declared checklist item of a record as its own short workflow run and
keeps those runs current as the record changes. The record owns every rule; this
addon owns only the running. It ships a step, a record-side base and one worker
pass. It ships no workflow: each record type declares its own.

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

`angee.workflows_checklists.subjects` imports the engine's record-side contract
module, `angee.workflows.subjects`, and nothing else from the engine, so a
model may import it. `workflows_checklists.E001` to `E003` reject a model that
opts in without a checklist, an item rule or a workflow key.

The check workflow is one node whose step is `checklist_item`; the entry node
takes the run's input:

```yaml
- xref: inspection_checklist
  fields:
    key: inspection-checklist
    name: Inspection checklist
    subject_model: inspections.inspection
    publish: true
    draft:
      nodes:
        evaluate: {step: checklist_item}
```

## One principal

Every run of a record's checklist is started as its check workflow's own
service user. The workflows schema already lets that user start its workflow
and cancel its own runs. The record type grants it reach on its records: read,
the checklist's `target_write`, read on the evidence its findings cite, and
write on what its answers apply. One way to declare it is a relation whose
subject is the workflow, with arms through the workflow's `principal`:

```zed
definition inspections/inspection {
    relation checker: workflows/workflow
    permission read  = ... + checker->principal
    permission write = ... + checker->principal
}
```

## Keep a record current

Call `record.refresh_checklist()` when a record is created and whenever
something its content token covers changes. It sends one pass to a worker after
the caller's commit and returns at once. A pass, for each declared item at the
record's current token:

1. The latest run failed or is held on an error: start nothing; record
   "could not be checked" if the item has no current result.
2. A run is open: nothing.
3. The item has a current result that no run at this token produced: nothing.
4. The latest run ended `done` and the item's latest result is current: nothing.
5. Otherwise start a run.

Before starting, it cancels runs left waiting at another token, which withdraws
their questions. It ends by asking the checklist owner to announce completion.
A run that ends in any way except `done` asks for the next pass itself, through
the record's `settle_run`; a model with its own `admit_run` or `settle_run`
calls `super()` in both.

A resolution must converge: called again on unchanged facts it writes nothing.
An item whose runs ended `advanced` `ANGEE_WORKFLOW_CHECKLIST_MAX_ADVANCES`
times (default 10) since its latest result is recorded as not checkable and left
alone until its record changes.

## What a run does

A run records and asks only at the content token it was started for.

- It ends `stale` if the record has already moved on.
- It calls `checklist_resolve`, then `checklist_finding`, and records the
  finding against its token. The checklist owner's comparison is the fence: a
  refused recording ends the run `advanced`.
- If the item has a question, it asks once and waits. When the answer comes it
  checks that the question still stands (its kept basis, or the token when it
  has none), applies the answer and records again. It never asks twice.
- The same test refuses an answer when it is given, so a person is told at once.

Every alternative of a question carries the outcome `done`. Only a run that
ended `done` finished its item; read that from the step's outcome.

## Tests

`angee.workflows_checklists.testing` is the companion app of the addon's own
suite: an invented survey with one item that asks and one that does not.
