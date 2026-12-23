# Workflows

Workflows retain a graph document and execute its nodes as actor-scoped database
or IO steps. A `Workflow` owns its editable draft and revision; `WorkflowVersion` owns
the normalized immutable document selected when a run starts.

[`Definition`](definition.py) validates graph structure, bindings and results.
It also plans ready and skipped nodes from retained step rows without querying
the database. Named outcomes route control, lists of targets fan out, and joins
wait until all incoming sources have settled.
Publication freezes node labels and declared outcome labels with the graph.
Run and step reads expose those labels beside the stable keys; result aliases
have their own reader labels.
Draft save and publication resolve each `await_run` child under the author's
workflow read scope. A published parent stores the child's outcome-to-output-schema
contract in the node config; execution uses that frozen contract. A child outcome
outside it fails the await step. Publishing returns the version and the readable
published parent workflow keys that should be republished to adopt a changed child
contract.
`Workflow.objects.unpublish(workflow, actor=...)` withdraws the published version, so
the workflow cannot start, disables its enabled triggers with their reason and grants
released, and names the readable published parents that await it. The draft, versions,
runs and history stay; runs already started finish on their own version, and publishing
again composes the extensions the withdrawn version carried
(`Workflow.retained_extensions`). It retires a workflow that a removed addon installed: when its published
version names step keys no addon registers any more (`workflows.W003`), a trusted
operator runs `manage.py unpublish_workflow <key>` instead of keeping the steps
registered.
A person's draft save and publication also validate each node's config with
`{"actor": actor}` as Pydantic validation context, so a typed config field can
admit its value for that person (`inference_model_field` admits a configured
model through the agents chooser); a refusal is a `config_reference` issue. Runs
and system installs validate config without that context. Code outside a run that
follows a step's configuration asks `Workflow.objects.published_step_config(key,
step)` rather than walking the published graph.
Native run fallbacks include `done`, `error`, `canceled` and `interrupted`, each
allowing an empty output. Parents must route every frozen child outcome. Older
publications missing a native outcome retain that contract; author the missing
route and republish before reprocessing an affected parent run.
Schema declaration checks, format validation and structural schema operations
come from [`angee.base.validators`](../../../src/angee/base/validators.py).

[`Step`](steps.py) owns `ANGEE_WORKFLOW_STEP_CLASSES` through the shared
implementation registry and supplies its input, output and config types.
[`StepContext`](context.py) carries those parsed
values, the execution actor, record access, identity and checkpoint state. Domain
code executes under the actor's permissions. It must keep external effects out
of database steps. Consumer settlements validate their own values; the runner
records retry, timeout and diagnostic facts on attempts.

[`DecisionStep`](decision_steps.py) retains the current question in
`StepRun.decision`. `ctx.ask(request, state=...)` holds for its verdict and keeps
continuation facts in the step's state. Override `ask(ctx)` to declare the
question and `continue_with(ctx, decision, outcome)` only when typed output needs
adapting. A continuation may ask a replacement after an answer; the old question
remains a native execution record of the asking step's `created` operation,
accessible through `ctx.decision(id)` in that run. Reading another run's question
as evidence does not make it this run's question. A step still waiting on its open
question asks again when its asker calls `executor.reask_decision(id)`, as when
the question's assignees went stale: an unchanged question is kept, a changed one
supersedes it through the run that holds it, and a step that finishes without
asking withdraws it. The built-in `ask_decision` resolves the symbolic `subject` key in
configured actions to the run's subject public identity. When a scheduler is
selected, it delivers the decision wake after the answer commits. The executor
makes waiting steps ready and recovers failed or skipped wakes during its sweep.

[`apply_proposals`](decision_steps.py) is the shared application path: as the run actor
it sets fields through normal validated model saves, resolves relation sets through
public identities, and invokes methods the model declares through `DecisionTargetMixin.decision_methods`.
Before it writes anything it asks a called method's declared guard (`decision_guards`) as that actor.
On a record that keeps [statements](../provenance/README.md), the fields a chosen
action sets are the applying person's statement, whether or not a value changed,
and cite the decision; an applying actor who is no person states nothing.
It returns the sole selected outcome, or `done` for several distinct outcomes.
Application and continuation share the worker's body transaction;
failure rolls back record actions and retains final answers for operator retry.
Application failure does not automatically ask a replacement. Repeated delivery still requires
idempotent declared methods. Selected alternatives apply in authored order;
multiple alternatives cannot overlap the same record's field write.

The shared [party identity review](../workflows_parties/steps.py) defaults to
the run actor's identity-write authority. Its `apply_as: answerer` configuration
uses the answering person's current standing permissions for identity changes;
the Party owner rechecks permissions and the frozen identity facts under its
locks. This option leaves workflow execution and evidence reads under the run
actor and creates no grants. An unavailable answerer fails application.

The default continuation emits the decision public identity and chosen keys.
`ctx.decision(id)` loads a retained decision from this run with normal read scope.
A step link grants only the run's actor read of the questions its steps asked
([`permissions.extends.zed`](permissions.extends.zed)), never an answer; participants
and explicit decision grants own every other read and every answer.
Pruning releases the step link and retains the question and verdict.

`ctx.record(record, operation="read", label="")` stages one `StepRecord` for a
read, created, changed, deleted or called record. `ctx.load` authorizes and loads;
call `ctx.record` explicitly to retain evidence.
Admission links the subject and each declared input relation the same way, with no
step, so a run is about those records from admission, whatever step it waits on.
`WorkflowRun.objects.about(record_or_records)` reads the runs about records, including
readable ancestors. Its inverse, `runs.concerns(Model)`, reads the `Model` records those
runs and all their readable descendants (child runs, their children and so on) are about
(`descendants=False` keeps to the runs themselves), as the runs' reader may read them.
Both walks are one recursive common table expression inside the read's one statement,
however deep or wide the runs reach; `UNION` ends even a cycle. `concerns` reads the
child runs that exist when it is evaluated. A system caller builds and evaluates it inside
`system_context(...)`; a `system_queryset()` run set read outside it raises
`MissingActorError`. A merged record answers as itself; `about(record.canonical())` reads
back from its survivor. `step.records` lists one step's links.
`ctx.note(message, tone="info", kind="", data=None)` adds a small note to the current attempt, kept when it fails.
The three reader-facing `StepRun.hold` states are `decision`, `run` and `error`;
timer, record-change and map scheduling remain internal wait mechanics.
A run's `hold` is its most urgent step hold: `error`, then `run`, then `decision`.
A run with a replacement holds nothing; the replacement carries the hold. The run
console's **Incidents** view lists the runs held on `error` or `run`
(`WorkflowRun.incident_expression`, filter `is_incident`).

A [`Schedule`](triggers.py) trigger (`source: schedule`) names a recurrence instead of a
model and condition: `recurrence` (an RRULE that `angee.scheduling` expands),
`recurrence_start` (its DTSTART, which supplies the parts the rule omits, so write
`BYMINUTE=0;BYSECOND=0` for a round hour) and `recurrence_zone`, the wall clock the
rule unrolls in, blank for the project `TIME_ZONE`. Its workflow declares no subject
model. Enabling refuses a schedule with no occurrence after now (a past one-off start,
an ended or never-matching rule) and one whose workflow rejects the input it would
start with. An enabled schedule keeps its next occurrence in `next_occurrence_at`;
the workflow tick takes up to ten unlocked due schedules, least recently
updated first. It records up to 100 occurrences per schedule and moves the
cursor in the same transaction before draining. A successful page and a
failed capture both advance `updated_at`, so neither can keep taking the
first slot. Failure preserves `next_occurrence_at` for retry. The visible
`updated_at` audit field therefore reflects scheduler attempts as well as
user edits, and an edit can move a due schedule back in the rotation.
When ten schedules are attempted, the tick logs how many remain due,
including failures and schedules with more pages. The latest due occurrence becomes a `TriggerEvent` keyed by
`(trigger, occurs_at)` and starts one run with no subject and the request key
`trigger:<trigger>:<occurrence>`; earlier ones, missed while workers were down, are
recorded with `skipped_at` and never run. Disabling skips the schedule's pending
occurrences and clears its cursor, and admission refuses an occurrence older than the
current enablement. Trigger hooks of a schedule receive `record=None` and the keyword
`occurrence`. A schedule contributes no source grant: its runs act as the workflow
principal with the reach it already has. An hourly or finer rule follows the wall
clock through a DST change: the missing hour in spring lands on the next instant,
which runs once, and the repeated hour in autumn runs once.

`TriggerSource.watch_only` declares an observation that wakes `StepWatch` rows
without contributing trigger scope or permissions. Its `model_label` and
optional `fields` select saves through the same
`ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES` registry as admission sources. A step
locks and tests its actor-readable predicate, calls `ctx.watch(record)`, then
returns `ctx.wait(until=deadline, state=...)`.

A reader meets a run in words, and the engine owns them. A step row's name is
`StepRun.label`: what its step calls it from its input (`Step.row_label`, which a
step run once per map item implements, so each item reads as what it is), else its
node's label, and never its key. A step whose row should say what it did, a count
of what it was handed say, implements `row_label` too. On the run's Progress a
mapping step whose items are listed is no row of its own: its items stand in its
place, and it keeps a row only while it has none yet or holds something itself
(an error, a note, a record). A run's one line is `run_summary` in
[`timeline.py`](timeline.py), served as `summary`: its outcome, why it failed, or
how far a mapped step is and what it waits on, naming the people asked when the
reader may see the question. On a record's timeline a finished run folds under
the newest run of its workflow on the same subject about that record, so a
workflow that runs again per revision shows its current run and a count of
earlier ones, and one that reads two sources of the record (a mail's text and its
attachment) shows a line for each; a run still open keeps its own line. The run type's `permissions` carries `write`, the gate for
raw input, output, attempts and traces on a client.

`record_timeline(records: [{model, id}])` is the single authorized GraphQL read.
It returns per-record graphs, open readable decisions and all-open attention
counts, plus a deduplicated selection count. Run graph plans classify done,
current, certain, optional and not-run nodes. Guaranteed normal paths determine
certain steps; other reachable future steps fold into one may-also entry.
Stop cancels the run tree and withdraws its open decisions with `[]`, the stopper
and time, leaving domain records alone. Open questions retain their run tree's
audit regardless of age; deleting a run's subject or a record it created or changed
(`working_on`) stops the run and withdraws its questions after deletion commits. A
record a run only read, including one its input names, stops nothing.
`stopped_at` closes an error hold and its future plan while preserving the
run's terminal failure audit; its steps cannot be retried after stopping.

The [`permission schema`](permissions.zed) admits starts at workflow `comment`.
Versions inherit their workflow's read and write permissions. A run, and its
execution rows, is read by the user it runs as (its starter) and by the
workflow's own viewers, commenters, editors and managers (`read_runs`). A run's
starter or anyone with workflow `write` may cancel it through the run's `cancel`
permission. This includes a service user that started the run with only workflow
`comment`. The console offers cancellation through `can_cancel` while the run has
open work. Deferred cancellation retains the requesting actor and rechecks
`cancel` at delivery. Retry, operator resumption and reprocess still require
workflow `write`; answering a question requires the decision's own `write`.
Unpublished drafts, draft revisions and layout also
require `write`; publishing and unpublishing require `publish`, the workflow's own editors and
managers. Execution rows and record links remain system written even when their
workflow grants an actor `write`; the console dispatches operations through the
engine's authorized action owners.

Two workflow-wide roles (`workflows/role`, granted with `rebac.roles.grant`)
cover every workflow at once. `workflows/role:editor` writes any workflow's
draft and creates workflows, but never publishes. `workflows/role:runner` reads
and starts any workflow. Neither reads another user's runs: a run's output, page
bodies, HTTP answers and attempt errors stay with its starter and the workflow's
own members. Never grant a workflow-wide role to a shared assistant's service
user: every user of that assistant would then edit or start every workflow.
Members of the universal admin role (`angee/role:admin`) hold both roles: the
install grants link each role to `angee/role:admin#member`. They already manage
every workflow through its `admin` relation, so the link grants them nothing new.

Operator reset uses `WorkflowRun.objects.discard_exact(run_ids, actor=actor)`.
The actor must manage every selected run; the exact locked set includes every
descendant and replacement. Outside waiters, shared questions, live claims and
retained references refuse the transaction. Eligible waiting work is canceled
through the native owner, including subject settlement. Root deletion shares
retention's dependency order and keeps Collector, protected CASCADE admission,
signals and history intact. Current questions and questions retained by created
step records are collected before deletion and discarded through the decision
owner; events use their owner. Unrelated records and workflow definitions survive.
`TriggerEvent.objects.discard_exact(event_ids, actor=actor)` also admits exact
pending/recent event teardown and refuses any event a surviving run retains.

Domain reset commands keep their own selection policy and one outer transaction.
Compose these owners with `Decision.objects.discard_exact`, complete extraction
lineage discard, `RecordLink.objects.release_targets` for selected locked targets,
`ChecklistResult.objects.delete_for_record` / `delete_supported_by`, and storage's
`File.purge`. Statement subjects withdraw through `withdraw_statements`; their
history continues protecting references. Never delete protected children or use
Collector directly to bypass an owner.

Record verbs include **Run workflow**, which offers published, startable workflows
for the record's model or canonical MTI ancestor, collects required definition
inputs, and calls `start_workflow_run` with a client-generated UUID request key.
The workflow resource's `subject_model`, `can_start` and `is_published` filters
own discovery; run admission owns authorization, validation and replay.

[`WorkflowGraph`](graph.py) owns deterministic graph policy. [`Definition`](definition.py)
adds registered step contracts, publication validation and reader projections.
[`WorkflowExecutor`](execution.py) invokes bodies under the declared transaction
mode, classifies failures and coordinates lifecycle recovery. The run row owns
its state: [`WorkflowRun`](models.py) settles, plans and writes its status
in `advance`, and its verbs `admit_subject`, `reopen` and
`cancel_owned_work` admit, retry and cancel a locked run. The
run and step managers and querysets in [`managers.py`](managers.py) own the run lock
(`lock_run`, `lock_owned_runs`), admission, row-set transitions and retention, and act on a locked run only
through those verbs. A database step holds its run lock for its
whole transaction. The domain writes, fenced result and successor planning
commit together. The outermost run lock publishes only new or changed READY stamps
after commit. A worker delivery that encounters a busy run hands its copy back
under a bounded step-row lock and rechecks once. A workflow lock scope can send
the returned stamp at commit. When the holder is a transport-only sweep, a
later age sweep can recover that stamp.
Run admission stores its origin and exactly one protected cause in the same
insert: a parent step, a prior run, or a trigger event. Manual runs have no cause.
A run's generic `subject` reference names the canonical row, which for a model
that extends another model's table is the parent. `run.declared_subject()`
returns the record as the workflow's declared `subject_model`, read as the
system, for a caller that acts on it from outside a step; a step reads it as
its own actor through `ctx.subject`.
A subject model may implement [`RunSubject`](subjects.py) to own admission and
settlement of root runs about its records. The engine locks the run, then the
declared subject through its existing `PersistenceMixin.lock_subject()` owner.
Plain Django subjects use a row lock. The engine calls `admit_run(run)` after
insertion and before retry replanning. A refusal raises `ValidationError` and rolls back admission or retry.
The single terminal writer calls `settle_run(run, status)` in the same transaction
as the first terminal transition; the callback sees the persisted terminal output.
Children and repeated terminal operations do not invoke these hooks.
Consumers can observe admission and status changes through
[`run_state_changed`](signals.py). It wakes consumers after commit with the run ID
and transition facts. Use current queries to decide readiness. Terminal cleanup
remains in the writer's transaction through `run_stopping`.

`WorkflowRun.generation` starts at zero. The first transition from open to
terminal increments it in the terminal update, before cleanup. Retry keeps
that generation. [`WorkflowRunQuerySet.admits`](managers.py) checks that the
run still exists at the bound generation. Claims call
`WorkflowRun.objects.admits(run_id, generation, lock=True)` to hold the
no-key update lock until commit. Use `lock=False` for a committed read.
All existing Workflows hosts require [G1](../agents/README.md#prepare-project-history).

The outermost `lock_run` sends [`run_lock_scope`](signals.py) once with its
`ExitStack`. Enter a context there to collect resource ids across nested locks,
trees and settlement. Release them in one order before commit, skipping work
on failure. Cancellation and step settlement defer watch removal until
after resource release so a concurrent writer can still latch the watch.
A step waiting on records again at scope exit keeps its watches, including
after a savepoint rollback. Always acquire run locks before agent sessions
and turns. Never acquire another run lock after either, or open a second
outermost scope after release in the same transaction.


`WorkflowRunQuerySet.with_ancestors()` and `with_descendants()` follow both owned
and continuation relationships. An admission that must freeze contributing work locks the run forest with
`lock_run_tree` as named system work, then locks its subject and rereads root membership and inputs.
Register contributing roots and obligations in the owning write transaction, before
relying on committed wakes or dispatch.
Hooks must
perform database work only, with settlement kept to a small compare-and-set.
Deleting a subject does not prevent terminal settlement of its retained run;
there is no subject row to notify. Admission and reopening require it to exist.
Django's `workflows.E002` check rejects incomplete opt-ins.
Each `TriggerSource` declares grant targets through
`ANGEE_WORKFLOW_TRIGGER_SOURCE_CLASSES`; a `record_changed` model opts in with
`RecordChangedOptIn` and declares its own grant scope.
When the actor is a workflow principal, admission also checks the pinned
version's human publisher against every delegation permission held through that
principal's enabled triggers. The source-owned `DelegationTarget` stores the
permission and its resource beside each granted tuple. System-installed versions
have no human publisher and remain trusted. Publication with an actor requires a
user-backed actor; only an installation without an actor records no publisher.
A refusal disables a trigger with a readable reason; a child start fails its
step with the same reason. Executing as a principal requires current delegation
authority. Enabled triggers stored before this provenance was
recorded must be enabled again before human-published versions can run.
It also checks the actor's standing read access to the subject and each
record-reference field in the frozen admitted input schema, except explicit
trusted [reference admission](#reference-admission). The run retains
one canonical `StepRecord` edge per source with no step; ordinary input fields do
not create edges. Readers can inspect these references through the run resource,
with identities and relation-marked input values redacted when their current
record access is gone. Failed steps retain a reader-facing message in their
output; attempt errors and stacktraces keep diagnostic detail behind run-operator access. Evidence
edges are pruned with their run and do not protect source records from deletion.
The trigger's `enable_preview` discloses the source grants and the people and
groups who read the workflow's runs (`read_runs`) to an eligible enabler;
workflow-wide role holders do not read them and do not appear. The console shows this disclosure before it confirms enablement.
Grant listings identify each target by its model noun and disclose its record
label only while the reader retains access to that target.
Retention prunes a cited run only after its continuations and reprocesses are
pruned. An admitted record event survives pruning of its run, and retained events
protect their trigger; the purge preview blocks deleting that trigger.
A step that fails for good keeps its reader-facing error on its row. When
the failure was one the step may retry (a `Retryable`, a timeout, a lock it
could not take, a deadlock) and its attempts ran out, the row also says so
(`StepRun.failed_transiently`), and a map hands that on to its consumer as
`MapItem.transient`: the same work run again later may succeed, where any
other failure says something about the work.

IO bodies run outside a transaction after their claim commits. The attempt
number and deadline fence the result, and heartbeats honor the absolute IO
budget selected for that attempt. Publication and claims check the step's
declared IO timeout against the scheduler's budget.
The executor locks the run and step before checking the numbered claim in a
fresh database statement. A monotonic budget derived from database time bounds
calls and retries. Settlement always gets one database check. A heartbeat
publishes its new budget on commit.

An IO step may yield to a stopping worker at `ctx.begin_effect()` before
recording the marker, or at `ctx.checkpoint()` when no call is in flight and
no answer still needs settlement. Use `heartbeat()`, `renew()` and
`raise_if_canceled()` during a call or after an answer. They preserve the
opportunity to settle it. DATABASE steps roll back with their claims.
The [Celery adapter](../workflows_celery/tasks.py) sets the executor's stop
flag in each task process when the [worker drains](../jobs/README.md#graceful-stop).
A blocked call can outlast the grace and leave its attempt for deadline recovery.

An INTERRUPTED attempt keeps its notes and discards staged record links.
The next claim increments the attempt number and retains the retry count,
page, state and idempotency key. A marker-free interruption returns the step
to READY with any existing acknowledgement, even after an earlier effect on
the same page. A marked idempotent effect also returns to READY but clears
consent. Any other marked effect waits for a fresh operator confirmation.
Pass `expected_attempt` to `StepRun.objects.retry_step` when accepting a
possible duplicate. The locked step must still match that number.

`Step.workload` defaults to `Workload.STANDARD`. Set `workload = Workload.BULK` to flag expensive steps for separate scheduling without changing mode, timeout or retry policy.

`ANGEE_WORKFLOW_SCHEDULER` selects a [scheduler](scheduling.py) for the
deployment. Workflow core can be installed and composed on its own. To execute
work, either author a dotted scheduler class in host settings or enable the
[optional Celery addon](../workflows_celery/README.md) to supply the default.
The executor reaps expired claims, wakes due waits, admits and drains trigger
occurrences, and prunes retained runs and occurrences before redispatching
overdue deliveries. A monotonic ten-second recovery budget stops new phases
and candidates. Work already in progress finishes or rolls back before
redispatch. Recovery and deferred cancellation limit each PostgreSQL lock
wait to 250 ms, including locks taken by admission and terminal cleanup.
A busy candidate stays pending for a later tick. A cleanup lock timeout
rolls back the terminal transition so a retry can release every resource.

The first valid claim of a READY row wins. Duplicate deliveries create no
attempt and consume no body retries. A canceled transaction discards pending
deliveries. Cancellation requested for delivery after commit is best effort.
An uncertain external
effect requires operator acknowledgement unless the step declares
`effect_idempotent`. A recorded effect takes precedence over `Retryable`;
retries and time waits retain every attempt's effect marker for the current page.
Context operations stage readable record links until a successful
settlement; failed and superseded attempts retain no staged record links.
The first claim stores a random idempotency token. Each page uses
`token:page_index`, retaining its key across retries and time waits;
`ctx.next_page` starts the next page with a new suffix and retry allowance.
A failed run preserves unfinished siblings. A live IO sibling can settle
without planning. If interrupted back to READY, it stays dormant while the run
is terminal. After an authorized retry reopens the run, overdue delivery picks
it up once its delivery stamp reaches `DELIVERY_AGE`. A sibling that expires
while the run is terminal loses its fence and stays RUNNING because the reaper
skips terminal runs. Reopening allows the reaper to close it as TIMED_OUT.
Cancellation closes an outstanding claim as SUPERSEDED.
Retry refuses while other unrouted failures remain and names those nodes.
Cancel also cancels open rows of a terminal run while preserving that run's
terminal status, outcome, output and error.
Delivery may repeat. Step implementations must tolerate repeated body attempts under the declared retry and effect policies.

`WorkflowRun.objects.reprocess(run, from_node=key)` starts the replacement at a node
instead of the entry, on the retained run's version, as
[`Definition.reprocess_plan`](definition.py) splits the retained rows. The node and
every node it reaches run again. Outside that reach a row is reused when it settled
with a routed result (succeeded, skipped, or failed through a declared error route),
and a map item only with its reused map; every other row outside the reach (one that
never settled, an unrouted failure, an item of a map planned afresh) runs again too.
The node must be a declared step of the run that ran. Copies keep their status,
outcome, input and output, link the row that ran (`reused_from`, whose attempts and
notes they show), and carry no attempts of their own, decision link, awaited run,
checkpoint or evidence, so a reused decision step grants the new run's actor nothing;
the replacement's `reprocess_of` names the retained run, which never changes. A run
with an open replacement refuses another reprocess, whole or from a step, so a repeated
request cannot start two. The step console's **Reprocess from this step**
(`reprocess_workflow_run_from_step`) lists the steps that run again
(`StepRun.reprocess_reruns`), under the same authority as reprocessing. When a step
outside the node's reach runs again after its attempt may already have made an
external effect, the operator must accept a possible duplicate
(`reprocess_workflow_run_from_step_accepting_duplicate`).

**Named gap: run budgets.** The rebuilt engine bounds individual attempts,
dispatch recovery, but has no owner for an overall run budget
or deadline. Workflows that need an aggregate time, page or resource budget still
need that engine contract; step bounds do not establish a run-wide limit.

Occurrence events past `ANGEE_WORKFLOW_RETENTION_DAYS` are pruned by the tick in
bounded batches once they were skipped, or evaluated and their run is pruned. Record
events stay, and a schedule's window lives on its cursor, so pruning never reopens it.

Resource rows supply `key`, `name`, `subject_model`, `draft` and `publish`.
`subject_model` accepts a Django model label and stores the model's canonical
`_meta.label` spelling; exact model-label filters normalize that spelling too.
[`WorkflowDefinitionResource`](resources.py) delegates to `install_definition`,
which uses the same draft and publication owners as direct calls. Tests compose
the abstract sources through [`workflows.testing`](testing/__init__.py) and can
execute those same manager verbs synchronously through its drivers. An entry never lists
`draft` or `publish` under `create_only` (`WorkflowDefinitionResource.never_create_only`):
the load refuses it. Trigger rows install disabled; a row re-applied without a change to
the trigger's rule (`Trigger.rule_fields`) keeps its state: enabled or disabled, its
reason, its grant, its schedule cursor and its pending occurrences. A rule change
disables it, with its reason.

**An operator's step configuration survives a re-applied declaration.** A declaration
leaves a deployment's own choices out of a step's `config`: which model reads, which
agent answers. An operator sets them in the editor, and they are that deployment's
state, as a trigger's activation is. `install_definition` remembers the draft a
declaration installed last (`Workflow.declared_draft`) and merges three ways when a
changed row is installed
([`keep_operator_config`](definition.py)):

- A configuration key whose stored value differs from what the declaration last set,
  or that the operator removed, is the operator's. It is kept on a step the new
  declaration still has under the same key with the same step, map bodies included.
- The declaration wins a key only where it now gives it another value than it gave
  before. A key the declaration stops setting goes.
- A step that is gone, or is now another, loses what the operator set on it. So does
  a kept value the document no longer validates with: the declaration is then
  installed as written.
- Whatever was replaced is logged and kept as `Workflow.declaration_notice`, by step
  label, key and reason, until a draft is next saved.
- A workflow installed before the declaration was remembered has none to compare
  with. Its stored keys the declaration does not set are kept once, and from then on
  the declaration is remembered.

**Named gap: staff's changes to the graph across a release.** Only configuration is
kept. A changed workflow row installs its declared nodes, routes, labels and bindings
over any staff saved, whatever `publish` says: `publish: false` only leaves the served
version as it was. A node staff added to a declared workflow goes with the next
changed row, and nothing reports it.

## Reference admission

The referenced model declares `reference_permissions: ClassVar[frozenset[str]]`,
empty by default. A composed donor can add the declaration to the canonical
owner. Concrete children use that owner's allow-list. Each name must exist in
the effective REBAC policy; `read`, `write`, `manage`, `delete`, `create` and
write-shaped field permissions are refused. The declaration grants nothing.

Only trusted install code or a workflow resource may set
`Workflow.reference_admission`. For example, a resource's `fields` may include:

```yaml
reference_admission:
  suppliers.Supplier:
    permission: reference_read
    inputs: [supplier]
```

Use one entry per canonical model. A concrete model and its canonical
generic-pointer model share one entry; listing both is rejected by `angee.E059`.
For example, a concrete `suppliers.DomesticSupplier` whose canonical model is
`suppliers.Supplier` uses only the entry above.

The supplier model must allow-list `reference_read`, and the workflow's input
schema must declare `supplier` as a relation to it. `inputs` names top-level
input fields (including relations nested beneath them); omitted fields retain
ordinary read. `subject: true` opts in a declared subject of that canonical model.
`install_definition(reference_admission=...)` accepts the same map inside a
trusted installation with no actor. Omitting the argument preserves the installed
map; `{}` clears it for future publications.

The map lives outside the graph document. GraphQL, Studio and MCP draft edits
cannot set it, and round trips preserve it. Publication validates it again and
pins it and `subject_model` beside the immutable graph. A changed map produces a
new version even when the graph is unchanged. Existing runs, resumes and request
replays keep their pinned version. Attempts and replay recheck reference admission
only when a map applies to the run's own service user (`Workflow.user`).
The initialized user binding is immutable through instance and queryset writes,
including system writes, and must name an IAM service account. A retained map
applies only while that account has `kind=service`. Humans and other service
users always require ordinary read.

Steps opt in with `ctx.load(Model, public_id, reference=True)`,
`ctx.subject_for_update(reference=True)` or `ctx.record(row, reference=True)`.
The default `ctx.subject`, loads and records retain ordinary read. A reference
load cannot also select `permission=`. Each verb re-reads rows under the selected
permission on the canonical owner and record identity before admitting a concrete
view, which retains its own access and field restrictions. It does not grant
write, child access or reader access. Any refused reference admission, including
a related value in a decision proposal, discards staged notes and evidence;
database body writes roll back.
Decision asking and checklist recording use the same map through the existing
changeset run origin. They accept no permission selector from requests or evidence.
`Ask` also records its concerns through the pinned run's map when an entry applies,
otherwise through ordinary read. Decision participants still need ordinary read
on every concern, and retained decision projections continue to check that read.

Agent and prompt-building steps do not opt in. `ReadKnowledgePage` retains its
existing publisher/delegation checks and actor-readable loading. The map neither
grants trigger targets nor replaces `Step.grant_targets` or publisher authority.
Reader projections continue to redact through ordinary read.

`angee.E058` checks model allow-lists against composed source policy without
database access; `angee.E059` checks resource declarations
and, with `check --database default`, installed and retained maps against current
policy. E059's database checks and runtime admission include synced overrides.
These checks validate names and policy presence; the allow-list's narrowness is
[owner-vouched](../../../docs/backend/guidelines.md#rebac), not proved by the checks.

**Upgrade:** before automatic migration authoring, copy
[`reference_admission.py`](compose_migrations/workflows/reference_admission.py)
into the host's `runtime/workflows/migrations/` and replace its placeholder with
the explicit workflows leaf. It adds the fields and pins existing versions'
subject model from their workflow; maps default to empty. Graph hashes, runs and
evidence stay intact, and an unchanged graph and policy still reuse the version.
Keep the template for hosts predating this release; fresh installations need only
their initial schema. Host-owned migration history owns this upgrade.

## Scoped publication holds

A trusted operator can use `Workflow.objects.acquire_publication_hold` with a map
of workflow primary keys to their exact published version primary keys, a UUID
token and an explicit workflow writer. The owner locks the selected rows in
primary-key order and rejects stale publications and competing tokens before it
writes anything. Reacquiring the same selection and token is safe after an
operator interruption. Use `verify_publication_hold` before admitting held
work, and `release_publication_hold` with the same selection and token once all
work is reconciled. Holds have no expiry and do not themselves halt workflows.

Draft edits, an unchanged publish and publication of unrelated workflows can
continue. A changed publication, held workflow identity edit or history restore
to another version is refused atomically. Keep the token in the operator's
private checkpoint. It is absent from authored resources and history snapshots.
A hold preserves the live publication. Reconcile previously retained runs and
model/deployment inputs separately.
