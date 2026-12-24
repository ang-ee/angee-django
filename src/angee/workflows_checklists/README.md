# Workflow checklists

Runs a record's declared checklist items together in one workflow run per
content token. The record owns every rule and the workflow engine does the
running: its map runs each item, collects a failed one and reports every item's
outcome on the run. This addon ships two steps, a record-side base, a small
starter and the sweep that finds the records to start it for. It ships no
workflow: each record type declares its own.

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

A model that extends another model's table may opt in. Its runs, results and
questions name the typed parent row, as every generic reference to it does,
and the checklist owner asks that parent to compose `ChecklistMixin`. The
rules stay on the child: declare the child as the workflow's `subject_model`,
and name it as the `model` of a question's actions. The steps and the test of
a given answer then read the record as the child.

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
not be checked" for it. Unrouted, a failing item fails the whole run. To a
reader of the run the checks are its rows: the map is no row of its own, and
the collecting step's row reads what it did, "3 checks could not be completed".

An item that only ran out of attempts on a failure its step may retry, a
timeout or a lock it could not take, is no finding. The map marks it
(`MapItem.transient`) and `checklist_unchecked` records nothing for it, so
the item has no result and the next refresh of the record runs it again; the
scheduled sweep does within a minute. Its row reads "1 check will be tried
again". The limit of runs below still ends an item that never gets through.

## One principal

Every run of a record's checklist acts as its check workflow's own service
user. The workflows schema already lets that user start its workflow and cancel
its own runs. The record type grants it reach on its records: read, the
checklist's `target_write`, read on the evidence its findings cite (or explicit
[trusted reference admission](../workflows/README.md#reference-admission)), and write on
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

A record that user may not read, or may not record on, is outside its reach
and is not checked. Refresh first reads the checklist revision as that user.
It then starts through `WorkflowRun.objects.start`, allowing the subject's
`admit_run` hook to grant a temporary writer seat, and checks
`ChecklistResult.objects.can_record(record)` in the same transaction. A refused
write rolls back the run, grants, steps and dispatch callbacks. Every actual
result write still checks create permission. Nothing remains started or
recorded for a refused record, its items stay not checked, and a run still open
on it is ended. The refresh task says so in one warning line for its record. A
sweep keeps each such record with the token it found
(`ChecklistSweep.unreachable`) and says in one line how many it newly left out:
the minute's drain leaves them until their token moves, and the full pass, hourly
or requested, takes them again, so a grant given later reaches them within the
hour.

An answer is applied as the person who gave it, so that person needs write on
what the answer changes. An answer that changes a record or a gated field its
giver may not write, or names a related record they cannot read, is refused
when it is given.

An action that calls one of the record's declared methods is tested by write
on the record and by the method's guard, where it declares one in
`DecisionTargetMixin.decision_guards`. The guard is asked as the person
answering, with the call's own arguments, and its refusal is the answer's: the
person reads the guard's sentence, the question stays open and nothing is
spent. So a right that is not on the record itself, on the record an argument
names say, is refused when the answer is given. Asking tests nobody, so the
check workflow's user needs no such right to offer the alternative.

What only the method itself tests is not known when the answer is given, and a
right can be lost between a given answer and its application. Then the answer
is taken and applying it is refused: nothing is written, the item fails and is
recorded as not checkable, and the answer is spent, so the question is not
asked again until the record changes.

On a record that keeps statements, an applied answer is that person's statement
of every field it set, changed or not, and cites the decision; see
[provenance](../provenance/README.md). The citation shows only to those who can
read the decision. The framework's own schema lets its assignees, its requester
and administrators read a decision, so a product whose record's readers should
see where a value came from grants them read on the decisions that concern it.

## Refresh a record's checklist

Call `record.refresh_checklist()` when a record is created and whenever
something its content token or its [selection](../checklists/README.md#switch-items-off)
covers changes, including a change the record's own checklist run made. It
sends one task after the caller's commit and returns at once. Refreshes of one
record run one at a time; on SQLite that holds within one process only, and the
run's request key alone makes a repeated start a replay. A record with no run to
end, none to start and no selection to apply is found so in one statement,
before any lock is taken. That statement only decides whether to take the lock:
everything a refresh acts on is read again under it. It is the checklist owner's
refresh of the record's
[stored checklist state](../checklists/README.md#stored-state): it reads the
record's token and selection beside that state and its open runs, and brings
the state to them, so the record's lists, filters and counts show the change
before its run records anything.
Otherwise the task:

1. lets earlier runs [keep open questions for a run at the current token](#limits)
   and attempts to cancel the other runs still open at earlier tokens. Outside
   the principal's reach it attempts to cancel every open run and starts none;
2. on an offered record, applies its selection, whatever runs are open: it
   withdraws the open question of each item switched off, whose step then ends
   `stale`, and, once none is held by an answer being given, has the checklist
   owner mark each item switched off and, for each item switched on, restore
   its earlier result at the token or record its `switched_on` mark
   (`ChecklistResultManager.select`), neither run. The record is within the
   principal's reach, which may read its token: the marks derive from
   configuration and the checklist owner records them, so they need no write
   that a product lends only to an admitted run. It withdraws questions again
   once the marks are recorded, since they waited for the record's lock: a
   step that read its item on just before the switch-off committed asked
   meanwhile;
3. starts nothing while a run for the record's current token is open;
4. otherwise starts one run carrying the items switched on whose latest result
   is not at the current token, or is still their mark, as the workflow's
   principal;
5. asks the checklist owner to announce completion.

So switching an item off or on, which leaves the token alone, records that item
alone: its mark, its earlier result restored, or its `switched_on` mark and a run
carrying it alone.

Exhausted items are recorded as unresolved inside the same admitted transaction.
When there are no executable items, native cancellation immediately settles that
run and its subject hook. The empty run records the admission boundary without
restarting exhausted items or leaving a temporary writer seat open.

So a repeated call is harmless and an item recorded another way at the current
token is left out. A record that returns to earlier content is run again once
no run for that content is open.

When refresh attempts to cancel a run, or to withdraw a switched-off item's
question, it leaves the run open while one of its steps is at work, while its
question is being answered, or while it holds an answer its step has yet to
apply. The worker retries the task after 5, 15
and 45 seconds. The last retry falls after an item step's time limit.

A resolution must converge: called again on unchanged facts it writes nothing.
An item that `ANGEE_WORKFLOW_CHECKLIST_MAX_ATTEMPTS` runs (default 10) started
since its latest result have left without one is recorded as not checkable and
left out until its record changes. Two kinds of run count: one in which the
item ended `advanced`, and one that ended at the record's unchanged token, say
because it failed as a whole or a person cancelled it. Runs that were cancelled
count. A run cancelled because the record changed does not: its token is no
longer the record's.

## Sweep a model's records

A content token often reads rows other tables keep: a related party, a rate, a
policy row; so does a selection. Whoever changes one of those cannot say which
records it concerns, and the token and the selection already say it. Call the
class-level request instead:

```python
Inspection.refresh_checklists()   # something a token or a selection may cover changed
```

After the caller's commit, one sweep makes the *full pass*: it reads every
offered record's current token and selection in one statement and takes the
records a refresh would act on:
those with a run open at another token, those with an item switched off that has
no mark at the token, and those with no run open at their token and an item
without a result at it, or switched on again with its mark still its latest
result. Each answer is the stored checklist state's, brought to that token and
selection first where they moved, in batches that stop at the sweep's time
budget; a state another writer holds is taken when its selection moved, for its
refresh to read under the record's lock. It refreshes only those, one after another and the newest first, as
`refresh_checklist()` would. While `ANGEE_WORKFLOW_CHECKLIST_SWEEP_CONCURRENCY`
check runs of the model are running (default 10), counting the ones it started,
it starts no more and leaves the records waiting for a run to the next sweep. A
run waiting on a person is not running. A refresh that only applies a selection
starts no run and takes no place, so a record with an item to mark is still
refreshed then, without a start: a change of a selection is applied as fast as
the sweep's time allows. So a change of every record's
token, a new [check-logic version](../checklists/README.md#version-the-check-logic)
say, is checked a few records at a time, and a check switched off or on reaches
only the records and the items it changed. A
record its model no longer offers, a posted bill say, is closed: the sweep
assesses its stored state once more, as closed, and starts no run for it. A
closed record's results read as recorded, so its state no longer follows its
token or its selection.
An observer of a table the token reads is that one call; it keeps no map from
the table to the records.

Between full passes a sweep drains: it takes the records whose stored state
says they are due, as the last full pass left it, and reads no token of a record
that has a state, only of a record that has none. So the backlog a full pass
found is checked a few records at a time without reading every token again. A
change no request named is not seen by a drain: the hourly full pass below
finds it.

A record's stored state is what its lists, filters, counts and node show, so
they lag a change of its token until a refresh or a sweep reaches it: as long
as the task after the writer's commit takes, and up to an hour for a change
nobody asked a refresh for, where the scheduled sweep took a minute before full
passes waited for requests. Its own assessment (`checklist_assessment()`), its
gates and every recording read the current token.

A burst of requests is one sweep. The first request sets the model due
(`ChecklistSweep.due`, one internal row per model) and sends the task; the
others find it due. The sweep clears the flag before it reads, so everything
committed until then is covered by it, and the first request after that sends
one more task. Sweeps of one model run one at a time; a second waits its turn.
A sweep stops at the worker's time budget and asks for another: a full pass
again when its own did not finish, else a drain.

A refresh publishes each record whose shown state it changed, as an update that
names `checklists.ChecklistState` in `ModelChange.coalesced_from`. An observer
that asks for a refresh when a record changes skips those: the state is no input
of any token or selection, and every refresh it caused would ask for another, a
sweep following every sweep. A write of the record's own columns names nothing
there, and is refreshed.

Narrow the records whose checklist may run with `checklist_sweep_records()`,
by a condition on the record's own columns. A sweep selects from it, and a
refresh of one record starts no run for a record it leaves out, so a refresh
asked for while a record was in and run after it left (a draft since posted,
say) starts nothing; a run open at another token is still ended. The default
is every record that is not merged into another:

```python
@classmethod
def checklist_sweep_records(cls):
    return cls._base_manager.exclude(state="closed")
```

The same sweep runs for every subject model once a minute
(`workflows_checklists.sweep_all` on the beat schedule), whether or not one was
asked for. It drains: it takes up a record left behind by a busy run or by the
concurrency limit, and makes the full pass of a model left due by a task that
was lost or could not be sent; until then, requests send nothing more. Once an
hour (`workflows_checklists.full_pass`, the same task with `full_pass`) it sets
every model due, so its next sweep makes the full pass: the recovery of a change
no request named, a refresh task that was lost say.

## What an item does in its run

An item records and asks only at the content token its run was started for.

- It ends `stale` if the record has already moved on, or if its selection has
  switched the item off since the run started: the next refresh marks it.
- It calls `checklist_resolve`, then `checklist_finding`, and records the
  finding against its token. The checklist owner compares under the record's
  lock; a refused recording ends the item `advanced`, and a finding for an item
  switched off meanwhile is refused too and ends it `stale`. The refresh
  withdraws a switched-off item's open question; one answered meanwhile is not
  applied: the step tests that its item is still on, before the record's lock
  and again under it, and ends `stale`. The person answering is told at once
  (`checklist_question_stands`).
- If the item has a question, it reads again that the item is on, and asks
  nothing for an item switched off since it was resolved. Otherwise it asks once
  and waits. When the answer comes it tests that the question still stands (its
  kept basis, or the token when it has none), then locks the record, applies the
  answer and records again. It never asks twice.
- It waits up to twenty-five seconds for the record's lock, within the thirty a
  statement may run, and tries three times (`Step.lock_timeout`, the step's retry policy).
  A check that never got the lock is then no finding: it is run again by the
  next refresh. The step that records failed items waits and retries the same.
- It reads before it locks. The record's lock is its owner's and may be wider
  than the record (a ledger's, say), so the finding, the question's basis and
  the test of an answer are read first. Under the lock an answering item
  compares the record's content token with the one its test read: unchanged,
  no edit landed between the test and the write; changed, it tests again
  there. An edit that lands while an answer is being tested therefore wins,
  and the answer ends `stale`.
- The same test refuses an answer when it is given, so a person is told at
  once. So does a missing write on a record the answer changes.

Every alternative of a question carries the outcome `done`. Only an item that
ended `done` is finished; the run's output lists each item's outcome.

## Act when the checks are complete

The checklist owner sends `checklist_completed` when the last result commits.
In a check run that is inside a step: the run is still open then, and an
action its workflow's `blocks` names is still blocked. So when a record's
check run ends, however it ends, the bridge asks the owner to announce again,
after the run's last write has committed. The owner's test decides; a run
that ended with the checklist incomplete announces nothing. The bridge also
asks for the record's refresh then (`refresh_after_check_run`): an item switched
on while the run was open keeps its `switched_on` mark until a run checks it,
and that run starts at once instead of at the next drain.

A receiver therefore hears a token its run completed once while the run is
open and again after it has ended. One whose work waits for the run returns
the first time and acts the second:

```python
@receiver(checklist_completed, sender=Inspection)
def summarise(sender, *, object_id, revision, **facts):
    inspection = Inspection.system_queryset().get(pk=object_id)
    if WorkflowRun.objects.blocking(inspection, "publish").exists():
        return                                         # its check run is still open
    ...
```

As for every receiver of that signal, its effect is idempotent by content.
Nothing is read when a run ends while no subject model's completion has a
receiver.

Whether a record's checks are under way, for a sentence such as "Checks are
running.", is `record.checklist_in_flight()` (`checklist_in_flight_page`
for a list): `running` while a check run is open, `pending` while none is but
the stored state of an offered record says an item lacks a result at its token
or does not follow its selection yet, or the record has none yet and has a token,
else `None`. A record without a token is never pending: no sweep checks it. Like
the statuses beside it, a change of the token or the selection is pending once a
refresh or a sweep reaches it.

A list of records shows which of their items wait on a question through
`checklist_waiting_page(records, actor=...)`, which the base asks once per
page: the open check runs, their waiting rows, the questions the reader may
read with the people each is put to, and the ones the reader may answer are
each read once, however many records are listed. `checklist_waiting` on one
record is the same read for that record.

## Limits

- **At most `ANGEE_WORKFLOW_MAP_CONCURRENCY` items of one run are unfinished at
  a time** (default 10, shared by every map). An item waiting on a person holds
  its place, so with ten questions open on one record the next item starts when
  one is answered.
- **A failed item is recorded when the map collects,** which is once every
  other item of the run has finished. While another item waits on a person the
  failed item has no result, and the checklist is not complete.
- **A question its person has open outlives a change of the token when it is
  unchanged.** A run at an earlier token that waits on an open question is not
  cancelled while a run at the current token is open or being started. That
  run's item takes the question over when it would ask exactly the same one
  (`Decision.asks_the_same`: kind, records, context and proposal, to the same
  people): nothing is asked or mailed again, and the earlier run is then
  cancelled without withdrawing it. A question asked differently, or no longer
  asked, is withdrawn once and the new one asked. An answer is applied by the
  newest run waiting on the question.
- **An item that ended unfinished in a run still open for the current token
  waits for that run.** If one item waits on a person and another ended
  `advanced` or `stale` while the token is again the run's own, the second is
  checked again only after the run ends and the record is refreshed.
- **A run that stays busy through every attempt, about a minute, is left**
  until the next sweep takes its record again. Its question, if it has no
  basis, refuses answers meanwhile.
- **A sweep refreshes; it does not announce.** A record already complete at its
  token is not taken, so a `checklist_completed` announcement that was lost is
  not repeated by it. A receiver whose effect may be lost selects the records
  it should have acted on and calls
  `ChecklistResult.objects.announce_completion(record)` for each.
- **A sweep a request asked for costs one statement over the records its model
  offers,** each with its token and selection once, and one over the records it
  stopped offering since their state was last assessed, plus the assessment of
  the states that moved. A model with many closed records narrows
  `checklist_sweep_records()`. A drain costs one statement over the offered
  records' stored states and open runs, and one more for the tokens of the
  records that have no state; it computes no other token.
- **A sweep waits for a free worker process, like any task.** While long
  tasks hold every process, the records it would refresh wait as long. The
  scheduled drain lapses with its tick, so no backlog gathers; the task behind
  a model left due stays and runs when a process is free.
- **A sweep keeps at most `ANGEE_WORKFLOW_CHECKLIST_SWEEP_CONCURRENCY` check
  runs of its model running.** Each run has at most
  `ANGEE_WORKFLOW_MAP_CONCURRENCY` items unfinished, so with the defaults a
  sweep adds at most 100 items to the workflow queue, beside the runs a
  refresh of one record starts, which it never holds back. Marks and results
  restored start no run and are applied whatever runs are open. A sweep
  stopped by the limit asks for no other, so the records past it wait for the
  scheduled drain, or a sweep a caller asks for, after the running checks end.
  With a minute between drains, a change of every record's token is checked at
  about that many records a minute: a thousand records in under two hours.
  Raise it where the workflow worker has the processes to spare.
- **A record outside the principal's reach is taken by every sweep,** which
  asks one permission question for it and counts it in its warning line. A
  model with many such records keeps them out of
  `checklist_sweep_records()`. A run open at the record's own token when its
  user loses reach stays until the record changes.
- **A record whose check workflow cannot start for another reason is taken by
  every sweep.** The failure is logged each time and the other records go on.
- **A sweep reads a record's own runs.** A run left open on a record merged
  into another is ended when the survivor is next refreshed by
  `refresh_checklist()`, which the merge's writer calls; a sweep does not find
  it.
- **On SQLite two processes may sweep one model at once.** Each refresh is
  still one at a time per record within a process, and a repeated start is a
  replay.
- **Recording holds the record's own lock** until the recording's transaction
  ends, a step's included. For an Angee model that also holds back inserts of
  rows that refer to the record.

## Tests

`angee.workflows_checklists.testing` is the companion app of the addon's own
suite: an invented survey with one item that asks and one that does not.
