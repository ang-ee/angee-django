# Workflow runs

This fragment provides the workflow catalogue, retained execution evidence, and
operator actions. The Workflows rail opens runs; the catalogue lists definitions, published versions,
and their recent runs. The studio edits and publishes workflow drafts.

Full-bleed tabs, including Workflows Studio, intentionally keep the full record header so it stays steady across tabs.

The routed run opens on Progress. The Graph tab draws the pinned version and complete map progress through
the shared read-only canvas. Selecting a node stores `node` in the URL and opens the
shell inspector with node-scoped step evidence, checkpoint, attempts and decisions.
Run changes refresh the graph and inspector summary, including IO claims. StepRun
lists still lack live refresh. The required fix is `changes(StepRun, field="stepRunChanged")`,
whose events also count as changes to the parent run. The architect deferred it in Q3
over event volume; that decision currently blocks this subscription seam.

Runs retain the backend's origin, outcomes, attempt evidence, wait reasons, and
record references. The backend supplies execution rank and mapped-step identity;
the shared resource list pages the ordered steps and opens one selected step in
the framework drawer. Attempts and step records are child collections. Metadata owns
record names, labels and navigation; the JSON widget displays inputs and outputs.

Declared `Action`s send cancel, reprocess, retry, and explicitly acknowledged
duplicate-risk retry requests through generated mutations. The backend's capability
facts decide which actions appear. The shared action owner handles confirmation,
typed acknowledgement, errors and pending state. Reprocess navigates to the
replacement through the resource route owner. Retained errors are evidence, and readable attempts display only
the stack traces returned by the backend's field policy.
Trigger enablement uses the same action confirmation surface to show prospective
principal grants and workflow run readers from the server's authorized preview.
The **Run workflow** record verb contributes a `form#actions-menu` submenu of
published, startable definitions and sends `start_workflow_run`. Required inputs
compose the shared schema action dialog; success refreshes the record's timeline.

Workflows contributes the waiting run as a `decisions#origin` child, run lines
through `timeline#kinds/workflows.run`, and the one-run drill-in at `record#aside/workflows.run`.
`RecordTimeline`
accepts `record: {model, id} | readonly {model, id}[]`. It shows the trigger, done
steps, inline decisions, error/run holds and the certain future steps, with other
future branches in one may-also line. Long routine history folds while waiting.
References use the native record peek. Open field marks reveal and highlight the
same card in the run drill-in. The set view groups open questions and held runs
by record or question. The shared timeline owns record-aside chronology and
attention; collection hosts choose placement when composing `RecordTimeline`
over several records.
The graph, timeline (including mapped items) and step drawer share the retry
action. The graph reads a selected map item's status, reason and retry action
from the same step result. A node offers retry only when its summary and result
show the same attempt. Opening duplicate-effect confirmation captures the step ID
and attempt number. A refresh leaves that choice intact. If the attempt changed,
review the current step and open a new confirmation.
Routed `ResourceList` declarations own collection state, filters, grouping, paging
and the `Form` record frame. Catalogue versions and the shared runs list render in
record tabs; contextual run collections reuse that same runs declaration.

Documents use the console schema. Generate the composed host's documents before
typechecking or running the native provider tests. Stories and provider tests exercise recovery,
redacted evidence, failures, catalogue navigation, and record/decision context.
