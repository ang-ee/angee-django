# Workflows on records: design

Design, 2026-10-04. Implemented as described below. Companion: [decisions design](../../decisions/docs/design.md).

## Ontology

What exists and how it relates, independent of any code.

- **Workflow:** a plan of steps. **Run:** one execution of a workflow. **Step:** one unit of work in a run, with
  an outcome.
- **Trigger:** the event that started a run (a file uploaded, a message received, a request).
- **Steps create, read, update and delete records, and call methods on records.** That is all a step does to
  data. A tag is a record, and a tag on a record is a link record: setting or removing a flag is creating or
  deleting that link, like any other change.
- **A run remembers the records each step worked with.** A record can have several runs; a run can touch several
  records.
- **A run is held by its current step.** A step can hold the run in three ways: it asked a
  [decision](../../decisions/docs/design.md) and waits for a human or another agent to answer; it waits for
  another run to finish; or it stopped on an error. Holding is always the state of a step, never of the run
  apart from its steps. The next steps act on the result (for example, set a flag after an answer).
- **Timeline of a record:** the runs that worked on the record, in order: the trigger, the steps done with their
  outcomes, the current step with its open decisions, and the steps still planned. Every entry links to the
  records that step worked with. Links in the pane follow the record route in the main window and carry the breadcrumb trail.

Rules:

1. Business rules live with the record's owner. A step calls owners; it does not hold rules.
2. People can change records directly at any time. Runs do not own the records they work on.
3. A run moves unless its current step holds it. It ends when its plan is done or a person stops it.
4. A person can stop a run at any point and do the work by hand. Stopping withdraws the run's open decisions, so
   nothing keeps asking for attention; the record stays as it is.
5. A run does not ask for a final verdict. When its plan is done the record is ready, and what happens next (for
   example posting it) is the record's own action.
6. The timeline is a view. It stores nothing of its own.

Example: a file arrives (trigger); a step decodes it, falling back to text recognition; a step creates a draft
record from it; a step matches the sender and asks to confirm the match; a step asks to confirm two uncertain
fields; a review step finds the amount unusual, sets a flag on the draft and asks whether to clear it. The run
ends with the draft ready. At any point the person could have stopped the run and finished the draft by hand.
The timeline of the draft shows all of this, past and planned.

## Implementation

How the ontology maps to this addon.

- **Records of a step:** `StepRecord` replaces `StepArtifact` and `WorkflowRunEvidence`.
  `ctx.record(record, operation="read", label="")` records a read, created, changed,
  deleted or called record; `ctx.load` authorizes and loads without recording. Admission
  uses the published definition's `reference_permissions` per exact model, with
  ordinary `read` as the default. The pinned declaration serves input relations,
  subject loading, recording, execution, resume and request-key replay. Only the
  definition owner chooses it; request payloads cannot. Reader projections retain
  ordinary read and record writes retain their own gates. Admission
  links the subject and each declared input relation through the same relation without a
  step. `WorkflowRun.objects.about(record_or_records)` walks up to ancestors and its
  inverse `runs.concerns(Model)` walks down to every descendant, both through one
  recursive common table expression over the run's parent step; `step.records` lists
  one step's links. Identities obey the target's current read scope.
- **Asking:** the existing ask-and-wait step outcome creates a decision with its concern links and resumes on the
  answer. `ctx.ask(request, state=...)` retains the current decision in
  `StepRun.decision`. A continuation may ask again after that question is answered;
  replacing an open question is refused. The prior question, verdict and concern
  links remain immutable, and a native `StepRecord` retains the asking step's
  `created` operation and requesting run. Ordinary read references to another
  run's question do not confer that association.
  `ctx.decision(id)` reads current or retained questions only within its own run.
  `DecisionStep` owns shared application and continuation;
  askers supply alternatives. `StepRun.hold` exposes decision, run and error holds.
- **Stopping:** one action on a run, offered in the timeline: cancel the run and withdraw its open decisions
  through the decisions owner.
  Every terminal transition also withdraws open decisions, including failure.
  `stopped_at` ends error holds and their future plan without rewriting a
  previously recorded terminal failure. Retry is unavailable after stopping.
- **Flags:** nothing in this addon. A step creates or deletes a tag assignment through the
  [tags addon](../../tags/) as it would any record.
- **Timeline read:** `record_timeline(records: [{model, id}])` accepts one record or a set: its runs and their ancestors, each as the run graph that
  already exists (`schema.py`, the run graph types), extended with the step's records and decisions.
  A selection is bounded to 100 input records and the 20 latest runs per record.
  Each record's runs are one model list read by the native optimizer. A run's `graph` is its
  topology, whose nodes name their step rows by `step_run_id`; the rows themselves are the run's
  `graph_step_runs`. The topologies (`WorkflowRun.graphs_prefetch`), the step rows with what the
  selection needs, and the cancel facts (`WorkflowRun.cancel_prefetch`) are read once per list,
  never once per run or step.
  The eager probe excludes the native create route. With `include_runs: false`, the attention read supplies only run existence,
  counts and the requested open-question fields; it never loads a graph.
- **Linear order from a branching plan:** steps that ran, then the current steps, then planned steps; a planned
  step every path goes through is shown as certain, the others as one "may also" line.
  The existing definition planner intersects mandatory descendants across normal
  alternatives and unions parallel targets. Error recovery does not create a
  promised normal future step. Terminal runs show no future plan.
  `ctx.note(message, tone="info")` retains a note on the step outcome.
- **Long-lived runs:** pruning keeps a run tree's audit while any linked decision
  is open. Deleting a run's subject or a record it created or changed stops that
  active run through the selected scheduler after deletion commits and withdraws
  open questions. Read-only links and ancestors do not cause cancellation. No decision timer
  or retention service is added.

UI, in this addon's web fragment:

Any saved record offers a **Run workflow** submenu listing published workflows
for its model or canonical MTI ancestor that the actor may start. Choosing one
starts it immediately, or opens the shared schema-driven input dialog when its
definition requires fields; relation inputs use the standard record pickers.
The manual-start mutation reads the subject in the actor's scope and delegates
validation and request-key replay to run admission. Success refreshes the run
models; the timeline's existing attention owner opens it when a question appears.

- **Record timeline:** the shared timeline read owns record-aside chronology and attention.
  Workflows contributes `timeline#kinds/workflows.run`; opening a run enters the
  `record#aside/workflows.run` drill-in. That pane renders the vertical stepper
  described above, with decision cards inline. Stop uses the runs page's confirmed
  action descriptor. A collection can compose `RecordTimeline` over a record set
  to show open decisions and active runs grouped by record, each linking to its record.
- It replaces the separate runs tab and decisions tab on a record.

Not built in the first version: timers on decisions, automatic answers, any consumer-specific timeline.

`RecordTimeline` receives `record`, a `{model, id}` or array of those, and an
optional `runId` that limits the drill-in to one run. Its host owns placement;
the Python timeline kind reads native run lifecycle and waiting state into the shared union.

Each step body opens a fresh run changeset whose origin is the WorkflowRun. Actor
attribution follows the step actor; a handled failure marks that boundary failed.
Database bodies retain their savepoint rollback, while IO bodies preserve their
existing transaction boundary. StepWatch pointer moves are historized for merge
reversal.


## Execution and delivery

[`WorkflowGraph`](../graph.py) computes readiness and reprocessing from the
definition and retained step facts. [`WorkflowExecutor`](../execution.py) claims
and runs bodies with an immutable budget. Django run and step owners persist
transitions under the run lock and attempt fence.

The [scheduler](../scheduling.py) delivers committed identifiers.
The [optional Celery addon](../../workflows_celery/README.md) contributes a
periodic task and recovers overdue READY rows by delivery age. New or rearmed
rows retain their READY stamp when the lock's commit callback offers them to
the scheduler. Delivery stays separate from attempt history.
