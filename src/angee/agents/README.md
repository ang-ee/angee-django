# Agents and Angee home

The Agents addon installs **Angee**, a configurable chief-of-staff assistant,
and declares the `agents.home` dashboard at `/dashboards/addon/agents.home`.
**Agents → Angee** opens it, and it is the default landing destination when
the person and their selected app have no higher-priority home. The dashboard
catalogue remains available in navigation.

The dashboard greets the signed-in person by name and uses the existing ACP
chat and conversation history. Home resolves the assistant by its stable
`agents.angee` install resource, which preserves its identity across renames
and updates to other agents. Home conversations carry no current view.

Installation leaves the model and runtime unconfigured and adds no tool or
business grants. An administrator opens **Set up Angee**, selects a runtime
and model, configures the intended tools, and provisions the agent in the
native agent form. Install reloads preserve those edits, including tool
selections, and the assistant's customized name and instructions.

In the general `pydantic` runtime, granted built-in shortcuts appear immediately.
The model uses tool search for other available tools, independently of the
generated resource reader bundle. The `pydantic_restricted` runtime exposes
selected, approval-free native read tools directly only when their
`openWorldHint` is explicitly `false`. Every native tool declares that hint;
the GraphQL tool compiler supplies the closed-world default. Both
runtimes execute native tools as the agent's service user. Remote tools in the
general runtime can use the configured credential for their MCP server.
[Toolset implementation](../agents_runtime_pydantic/toolsets.py)

Home offers setup to people with write access. An active person needs Chat
access to a running Angee to open a conversation. Angee's owner or a platform
administrator can share Chat access. Call opens a new session. A reader or
contributor can open a shared session from the same Django login. A session's
Inspect access reveals emitted reasoning and named tool activity, including
inputs and outputs, in live and replayed native chat. Other readers see tool
progress and the settled reply. Source links require read access to the
underlying records in either projection. Container chat requires platform-admin
membership.
[Agent permissions](permissions.zed)

The session's access panel uses the agent's service user. The current-view
check uses fresh record Read permissions and the session's inference deployment
policy. An attachment carries view identity. It does not grant access. On
lists the check covers selected records, when available. Agent managers can
browse the direct and group grants whose records and source groups they can
read. Other access can come from permission policy or grants the viewer cannot
see. Sharing a record uses the viewer's native Share permissions and applies
to all sessions of the agent.

A conversation's view stays in effect until a later prompt attaches another:
the web chat attaches a view only when it changed, so later prompts inherit it
(`AgentTurn.view_in_effect`). When that view is one record the person asking
and the agent both read now, the same evidence as the access panel
(`readable_viewed_record`), in-process runtimes fill a tool's view-bound argument
the model omits (`view_default_arguments`) as the arguments validate, before the
call is admitted to the journal. An explicit `null` stays; an unreadable record
binds nothing. Knowledge searches default to the open vault this way.
[Toolset implementation](../agents_runtime_pydantic/toolsets.py)

Session settings apply to one native conversation. The creator or an agent
operator can turn eligible tools off and back on between turns. Turning a tool
on restores its existing eligibility, including approval requirements. An
administrator with session edit access can select a text inference model or
resume inheriting the agent default. The runtime checks the selected deployment
and uses that model's provider and settings. When the provider differs from
the agent default's provider, it uses the selected provider's own credential.
A provider backend declares in-process chat support through
`InferenceBackend.supports_native_chat`. The SDK-backed providers enable it.

See the [agent composition guide](skills/agent-composition/SKILL.md) for runtimes,
models, tool selection, permissions and resource declarations.

## Recorded sessions

A session holds a conversation with an agent, or one another tool recorded. A
recorded session has a `recorder` instead of an `agent`. It is always closed: nothing
can be posted, configured, shared or claimed, and it never appears in ACP lists.
Its owner and administrators can read and delete it.

A `SessionRecorder` is an integration that reads one storage drive with the
`RecorderBackend` its `backend_class` selects. Storage owns how files arrive:

- An upload from **Recorded sessions**. `ensure_session_upload_target` gives each
  person one recorder and one private drive for each tool. The page uploads with
  storage's own flow, then calls `import_recorded_sessions`.
- A storage `Mount`. An administrator creates a recorder on the mount's drive, and
  names an owner who can read that drive. Files are read with the owner's access.

A drive may hold transcripts, folders and zip files. Each file, and each transcript in
a zip, is one record of the integrate stream. A file whose content was read is not
read again. One that cannot be read is an open failure of that record, and the
others continue.

`AgentSession.objects.ingest` stores what a backend yields:

- Turns keep the ACP `session/update` journal that live turns use, within the same
  bounds. A tool result keeps its first and last 8 KiB and names what was cut.
- Well-known credential formats are replaced before a row is written. The files in
  storage are not changed.
- A longer transcript extends its last turn and adds the following ones. A shorter or
  rewritten one removes and rewrites nothing.
- `SessionRecorder.reimport`, or a backend's raised `mapping_version`, starts a new pass that
  reads every file again and rebuilds its turns. Turns from before or after what the files
  still hold stay.
- A session known only from a prompt history holds `prompt` turns until its
  transcript arrives.
- A deleted recorded session is remembered on its recorder and not imported again.

To read another tool, register a `RecorderBackend` under
`ANGEE_SESSION_RECORDER_BACKEND_CLASSES`, declare the paths it `admits` and `parse`
one file into `RecordedSession` values. `angee.agents_integrate_claude_code` and
`angee.agents_integrate_codex` are the examples; [transcript_json.py](transcript_json.py)
reads JSON-lines formats.

## Turn execution and recovery

Each session runs one turn at a time. [Claim and settlement](models.py) check
the attempt number, private token and current service user's write access.
The [worker](sessions.py) freezes each update when the runtime emits it.
After saving it reads the new suffix back under the turn lock. Dispatch
requires both the stored opening and confirmation that it committed.
Before changing status, settlement also verifies the saved answer text,
structured output, error and usage under that lock, even when the journal
is unchanged. A mismatch rolls back the settlement for retry.
If a database acknowledgement is lost, the worker checks any saved overlap
before appending the remaining updates. It compares [JSON values](../base/serialization.py)
so a number still matches when PostgreSQL expands its exponent. Booleans
remain distinct from numbers. The worker can retry saving the result
within the task's time reserve without repeating inference or tool calls.
On PostgreSQL, each settlement attempt uses
[`angee.base.transactions.database_timeout`](../base/transactions.py) to
limit statement duration and lock waits within the transaction.

The worker counts [PostgreSQL JSON text bytes](../base/serialization.py)
against a 4 MiB journal limit. Text and thought progress can fill the
first 2 MiB. The worker drops individual progress events over 64 KiB
or deeper than 256 levels. It can also drop progress during a busy flush.
The keeper, model checkpoints and dispatch checks still observe Stop and
Close when progress is dropped.

Each proposal reserves space for a result or closing. The tool payload budget
ends when keeping a payload would take total use, including reservations,
past 3 MiB. From then on the worker replaces inputs and outputs with
[`TOOL_PAYLOAD_OMITTED`](protocol.py) and drops sources. This leaves the
last MiB for exact call identities, statuses and outcomes. A tool record
over 64 KiB also uses the marker and keeps sources only if they fit.
A record deeper than 256 levels keeps only the essential evidence.
If even that cannot fit, the call fails as `unsaved` before dispatch.
Each ID and title must fit in 1 KiB of JSON text including quotes and
escapes. Longer identities fail as `invalid`.

The [journal writer](sessions.py) saves completed and failed tool results
immediately. If another write is in flight, its writer drains batches of
at most 512 KiB through the last queued result, including results waiting
for space. A tool opening ends its own admission batch. Text and thought
trigger a timed save on the first emission at least one second after the
last flush. They can ride along with an earlier tool or capacity flush.
Count `Agent turn journal flush` events on `angee.agents.journal` at INFO
to measure the write rate.

After a transient write failure, ordinary updates and tool results stay
queued until the first emission at least one second later. An opening
still requires an immediate verified write. A failed admission flush,
including one needed to make room for the opening, blocks dispatch.
Even after the opening commits, a failed save of results queued behind
it leaves the journal unverified. Dispatch then refuses the call before
it runs. Settlement preserves confirmed results and records the refused
call as having had no effect.

Each [change broadcast](../graphql/publishing.py) from a runner flush
waits at most one second. A timeout skips later broadcasts from that
flush. Database time does not consume this allowance. Settlement and
dispatch of the next turn keep their own budgets.

The prefork worker [defers Celery's soft limit](../jobs/timeouts.py)
while recording a result and consuming its reservation, while a writer
owns a flush through acknowledgement, and while freezing settlement.
It delivers a pending limit as soon as the outer section ends. Runner
exit waits and channel delivery take place outside these sections.

If an update cannot be frozen, the worker keeps earlier pending updates and
fails the turn. A runtime cannot turn a rejected write into a successful
reply by catching the error. Returning while a flush is still in progress
also fails the turn, leaving the in-flight write to its original writer.

The last updates, answer, usage and session state commit together. A separate
status notification lets ACP clients read the result even if the channel
cannot encode a progress event. If the database rejects content, the
worker retries the failure with valid integer usage counters. Within
the settlement reserve it verifies committed overlap, then uses rolled-back
savepoints to isolate rejected payloads in the remaining tool evidence.
It replaces each rejected payload in place, preserving the identity,
status, outcome and valid siblings. It releases the session for the next turn.

### Tool effects

A proposal announces a tool. Before sending it, the runtime commits a new
opening against the live claim and consumes that invocation's admission
once, after checking access. The worker checks the governor and claim again
at dispatch and before each model request. The [Pydantic AI runner's extension hooks](../agents_runtime_pydantic/README.md#trust-boundary)
accept trusted capabilities and output tools. Callable output tools run outside
function tool admission.
A skipped application function cannot count as a completed call.
Native MCP mutations resolve deferred references before
locking the claimed turn without waiting and checking its deadline.
A busy turn, including a turn locked for renewal, refuses the commit with
`TOOL_BUSY`. This is a proven rollback. [Provenance](../provenance/README.md#boundaries)
refuses captured writes and attribution refinements on other connections.
A committed change survives a later Stop or a failure to read its result.

Check the records before repeating a call marked **Result unknown**.
An error from a remote tool can follow a successful write, even with a
read-only hint. Configure the final MCP endpoint directly. The runner never
follows redirects and reports a redirected call as unknown after dispatch.
Remote tools remain available. An unconfirmed result carries
`angee/outcome: unknown` and never invites an automatic retry. A proven
refusal can be retried.

Stop asks a remote server to cancel a plain call in flight. The call still
reads **Result unknown**. The server may have acted already or may ignore
the request. The runner uses plain calls when tasks are optional. Tools
that require tasks remain available and receive no cancellation notification.
For MCP through `2025-11-25`, all plain calls to the same server in one
turn share up to one second to send cancellation before session teardown.

Use [AgentTurn.effective_updates()](models.py) for outcomes. The stored
`updates` journal is forensic. An interrupted call with a last status of
`in_progress` reads as unknown on any ended turn, including older calls
that began without a proposal. A remaining `pending`
proposal reads as unapplied on completion and unknown on failure or
cancellation, since older workers could send it before persisting an
opening. These derived results follow the journal in first-seen order.
The final answer follows them. Clients should refetch GraphQL `updates`
on progress and status changes. The change feed omits journal values.

ACP and specialist results carry advice separately from a completed or
canceled answer. Failure messages include it. Workflow notes show the
warning first, including on retry. Historical openings without a title
still appear in progress. Only completed calls with a tool name can ground
an answer.

### ACP prompts

On ACP v1 and v2, a client can retry `session/prompt` with the same
`_meta.angee.idempotencyKey`. Use a nonblank string of at most 128 characters.
Keep it unchanged, including whitespace. Send an attached view as the
`context` object beside the key and omit `context` when detached.

[AgentSession.post](models.py) records the turn and its [creation receipt](../provenance/managers.py)
in one transaction per posting user, session and key. A rollback releases
the key. An identical retry returns the original turn without queuing work.
The author must still have read access. A change to the text, context or
output schema returns `CREATION_KEY_CONFLICT`. A deleted turn stays unavailable.

On v1, concurrent retries share the prompt result. The server delivers any
remaining updates and notice before answering, including on failure
(`AGENT_TURN_FAILED`). If history already showed the failure, the error
points back to the transcript. A direct retry on a fresh connection gets
the outstanding answer even when the client skipped history.

On v2 the response carries the original `messageId`. Before echoing a later
prompt, the server checks for missed turns in session order, even when
deleting a completed turn freed its index. Queued prompts can appear while
one turn is running. Only that turn can send output until it settles.
A turn parked for approval reports idle without a stop reason.
Only an ending delivered on this connection adds
`_meta.angee.settled` (`end_turn`, `cancelled` or `_angee/failed`). Otherwise
the last outstanding response for that turn releases its remaining output,
failure or notice, then idle. This holds across loss and restoration of
session access on the same socket and for a direct retry without loading
history. Resuming without replay leaves skipped turns alone unless the
client retries them individually.

The server closes the socket with 1011 if session validation raises, a
send fails, or an internal error interrupts delivery during replay, prompt
acceptance or response release. V2 also closes with 1011 if a turn this
socket echoed disappears before the client receives its ending. Reconnect
and rebuild the transcript with load (v1) or resume with `replayFrom` set to
`{"type": "start"}` (v2). Reuse the original key for an uncertain prompt.
An unkeyed prompt whose response was lost may already be committed;
resume with replay and look for it before resending.
An invalid session closes with 4401 and requires authentication.

The [web client](web/src/useAcpRuntime.ts) keeps an uncertain v2 draft key
in memory under `agents/chat/<draftSurface>/<sessionId>`. Each surface can
retry independently across reconnects and remounts in the same app. An
embedded widget uses its dashboard target and persistent widget ID. The
draft remembers whether Current view was attached, even if that view loads
late or the person leaves and returns. A failed retry while the view is
absent preserves that choice. Changing the attachment explicitly
or editing the text can cause a conflict. The client keeps the edit
in the composer, removes failed copies and explains which message arrived.
Sending again uses a fresh key. Other errors keep the key, so retrying a deleted
message repeats the unavailable error. A page reload loses the key.
Resending without the original key can duplicate a turn. Web v1 sends
remain unkeyed.

### Stop and acknowledgement

Stop cancels a pending or parked turn immediately. A running turn becomes
`STOPPING` and keeps its slot. The session stays running unless Close also
closes it. Close cancels the waiting queue and never dispatches. Stop bounds
the current claim to the earlier of its existing deadline and 60 seconds from
the request. Repeating Stop for the same turn cannot extend that deadline.

On ACP v2, a running `state_update` opens a turn's stream and gives its
public ID in `_meta.angee.turnId`, including during resume and replay.
Send that ID in the same field on `session/cancel`. The web enables Stop
only for the displayed foreground turn. If the stream moves on before
the next render, the stale click does nothing. A queued echo cannot change
the target. Stop can cancel a pending turn before a worker claims it.
An ended, unknown, inaccessible or other session's turn leaves the current
turn alone.

When the server sees the foreground turn enter `STOPPING`, it repeats
`running` once with the same ID and `_meta.angee.stopping: true`. Keep
the same assistant message and its parts until the terminal updates and
`idle` arrive. A resume or replay that opens on a stopping turn carries
the flag on the opening update.

Chat disables Stop and shows **Stopping…** when it sees the flag or
finishes sending Stop for the displayed turn. A successful send records
local intent only. Switching turns or reconnecting clears that intent.
An older server can show this feedback only in the tab that sent Stop.

An unnamed v2 Stop works only while the first live turn opened on that
connection for the session is still open. Resuming preserves its identity,
even if the session was detached while access was revoked.
A live turn that finishes before its response arrives still counts.
Replayed history of ended turns does not count. Name later turns or reconnect.
The server fixes the target before any database wait, so a delayed Stop
cannot select a successor.
On v1, Stop keeps its existing scope. Chat shows **Stopping…** after
sending Stop until the prompt resolves.

A healthy worker checks for Stop every second, even during silent inference.
The [keeper](keeper.py) reads the exact attempts in one query. PostgreSQL
applies a 500 ms statement timeout in the poll transaction. SQLite reads
in autocommit without reserving the writer. The keeper logs the first
poll failure with a traceback, then at most one summary per renewal
period until a poll succeeds. Due renewals take priority and also
check for Stop. If the next renewal is too close, the keeper
skips the poll. A slow database can delay detection until the next
[renewal round](#turn-leases). A progress flush, admission,
dispatch, model checkpoint or native commit guard can detect it earlier.
A live acknowledgement settles the turn as canceled with verified updates
and confirmed usage, leaving the answer and replay history alone. An already
committed result stands.

During a [worker drain](../jobs/README.md#graceful-stop), a turn already
in `STOPPING` still ends `CANCELED`. A live attempt that settles a shutdown
interruption ends `FAILED` with a restart message. Access denial takes
precedence, followed by journal failure, even if shutdown interrupted
an append. Expiry or a lost lease horizon reports that the agent stopped
responding. Check the conversation for actions already taken before
resending your own message. For a workflow prompt, check the workflow
step first. A step retry can post the prompt again. The turn executor
never replays a failed turn automatically.

### Turn leases

A [claim](models.py) gets 60 seconds from its database start, capped by
the task limits and reserve (930 seconds in total by default). Each busy
Celery process has one [keeper](keeper.py) thread and one extra unpooled
connection. Prefork children renew independently. A threads pool shares
one keeper. It starts with the first turn, continues during warm shutdown
and closes its connection when idle. Shell, eager and web executions get
no renewal and reach their local horizon after about 59 seconds.

After the drain delay the keeper interrupts running turns and keeps
renewing their leases through settlement. A claim checks for drain after
the last lock wait. Unclaimed work stays `PENDING` without spending an
attempt, available for queue repair. A turn claimed just before the drain
is interrupted when it registers with the keeper.

The keeper renews exact running attempts every 5 seconds in batches of
up to 100. A locked live row makes the next round due in 1 second. Repeated
contention can still cause expiry. Once the keeper, a checkpoint or a
locked liveness check observes database expiry, that attempt stays expired
in the worker even if the database clock moves back. Renewal stops and
every settlement retry refuses the answer after locking. A purely local
loss keeps renewal through settlement. Renewal never extends Stop or moves
the absolute cap. Append and settlement recheck database time after
locking. Equality is expired. SQLite compares milliseconds and
can expire a claim up to 0.5 ms early. Watch `angee.agents.lease` for local
stops, slow or failed rounds and minute summaries. PostgreSQL closes a
connection left idle in a renewal transaction for 2 seconds, releasing
its locks. The next round uses a fresh connection and can observe a
pending Stop. Django may already have reopened the connection while
restoring autocommit after the failed rollback.

The [execution](sessions.py) keeps a monotonic horizon one second inside
the confirmed lease. An earlier database deadline shortens the horizon
and rearms the watchdog before commit. Only a confirmed commit can extend
it. An impossible remaining duration fails the batch. Late renewals cannot
reopen work. Stop, loss and the runtime
deadline share a cooperative cancellation scope that includes catalogue
queries, credential refresh and model binding. Stop during a credential
re-read prevents the OAuth exchange. Every terminal cause starts the
5-second cleanup budget immediately, including while setup unwinds.
Toolset exits, model exit and subsequent cleanup share one cutoff. Leaving
work can shorten this budget. A second Stop cannot restart it. An
interrupted synchronous caller closes admission immediately and waits up to
15 seconds for runner exit. If it cannot confirm exit it leaves settlement
to expiry. Otherwise renewal continues while the worker retries settlement.

Blocking synchronous tools and shielded work can outlast cancellation.
Only acknowledgement or expiry releases the slot. A dead worker's last
lease expires within 60 seconds. Allow another 15 seconds for the control
sweep and up to 4 seconds for its expiry phase on a healthy stack. Downtime,
contention and database outages add delay. An outage beyond the horizon
can end work even while a worker is alive. Check [tool effects](#tool-effects)
before retrying. Wait for active turns to end before deleting a turn, session or agent.

Deleting the creator clears their attribution and keeps the session and its
turns. If a claim holds the session lock, deletion waits for it to commit.
[Turn transitions](models.py) save the lease, refusal cause, Stop deadline
or expiry diagnostic with the new state. This keeps PostgreSQL from rechecking an
unchanged creator reference while deletion holds the user row.

In [lease tests](tests/test_turn_lease.py), advance database time and the
execution's monotonic clock together for elapsed work. Drive each renewal
with [`lease_round`](testing/drivers.py). For worker lifecycle tests, keep
the normal lease and wait for the committed deadline to advance. The
[PostgreSQL tests](tests/test_turn_lease_concurrency.py) also exercise
row locks and connection loss.

### Turn admission

An [AdmissionBinding](models.py) passed to `AgentSession.post(admission=...)`
records a saved governor's concrete content type, id, generation and aware
deadline on the turn's insert. The four fields are immutable. The binding
can only restrict a start. Ordinary turns have no binding and ask no governor.

A claim reads the pending head's identity, asks its governor under lock,
then locks the session and rechecks that exact turn. A changed head gets
its own delivery. After all lock waits, a governed claim uses the same
database instant to check admission, record the start and set the lease.
The stored deadline is floored to a whole second. Equality is too late.
The [synchronous signal](signals.py) requires at least one answer and every
answer must be literal `True`. Connect through `govern_turns`. `None` abstains.
A five-second governor lock timeout leaves the reservation for repair.
Unexpected failures abort the claim. A deadlock indicates a lock-order error.

A refused turn is canceled before any attempt. `admission_refusal` records
`deadline` for a late start, `revoked` for a missing or refusing governor
(including a run that ended, even if reopened), or `unverified` for
incomplete evidence. Other cancellations leave it blank. Refusal reconciles
the queue without claiming a successor. A turn already running when its
governor ends still needs Stop, settlement or expiry.

**Lock order.** Lock workflow runs before sessions, then turns. Never lock a
run after an agents session or turn or start another outermost run-lock
scope in the same transaction after release. [Workflow cleanup](../workflows_agents/README.md#conversations)
collects the whole tree. `AgentSession.objects.release(close=..., stop=...)`
locks the union of open sessions in one query, in primary-key order, before
the first change. Close and Stop reuse that read for session transitions.
Stop locks each session's turn batch in primary-key order and processes it
in queue order. After all closes and stops, each survivor reconciles once.

### Delivery and control

Every public queue operation reserves at most the final pending head under
the session lock. `agents.run_session(session_id, turn_id)` verifies the named head.
The [Jobs router](../jobs/README.md#workers-and-routing) sends turns to
`celery-agents` (eight threads by default) or the general prefork worker
when the lane is off. Both workers can drain earlier deliveries. A duplicated or delayed delivery cannot
claim a successor. A legacy delivery with just the session id can still claim
the head. A broker error leaves the committed post and its reservation intact.

Every 15 seconds [agents.sweep_turns](tasks.py) runs on control. It fails
expired running turns and cancels expired stopping turns without running
inference again. It also resends every eligible head that lacks a reservation
or whose reservation is at least 60 seconds old, including governed work.
Deliveries have no broker expiry. Resending never extends admission.
A lost workflow wake leaves the record watch latched for
the workflow tick. ACP reloads pending rows under the viewer's permissions
on resume, before advancing brackets and every 30 seconds. Each tick also
checks the newest visible turn on every attached session. An idle v2 viewer
recovers missed prompts on the next turn event or tick, whichever comes first.
V1 only picks up the newest visible turn on a tick. It does not backfill
earlier missed prompts. Use `session/load` to recover the full transcript.
A deleted turn ends its v1 waiter. See [ACP prompts](#acp-prompts) for v2
replay after deletion. Loss of read access detaches the session.

Each phase freezes its highest eligible id and walks pages of 100 across
ticks. A busy row gets another chance next cycle despite new arrivals. This
guarantee holds while one control process lives through a cycle. Restarts
begin at zero. Estimate cycle time as initial candidates divided by visits
per tick, times 15 seconds. Watch `angee.agents.sweep` for phase, visits,
completions, busy rows, failures, deadline hits, skipped effects, cursor,
upper bound, cycle completion and duration.

Each phase has four seconds to start work.
[`angee.base.transactions.statement_deadline`](../base/transactions.py)
checks each Django cursor statement, including timeout setup, savepoints
and restoration. PostgreSQL limits candidate lock waits to 250 ms and
individual queries to two seconds. A shared broadcast waits up to one second
or the remaining time. The first timeout suppresses later broadcasts in that
phase. Each robust broker send gets one attempt. After a failure the phase
continues expiring claims but skips further sends and reservations. The
attempted head keeps its stamp. Other heads remain due for repair,
which has an independent budget.

One statement or publish already in flight can outlast each budget. Allow
about 17 seconds for both phases **if** a single publish takes at most about
4.2 seconds and database setup and transaction completion are prompt. Socket
timeouts apply per operation. The guard cannot interrupt a slow connection,
a settings query before the limit takes effect, native commit or rollback,
or the task lock outside the phases. Measure actual durations. Overlapping
ticks skip a held task lock.

## Deploying or rolling back ACP prompts

No migration, settings change, data conversion or stack re-render
(`angee stack update`) is required. In **both directions**, follow the
[turn-lease hold and chained restart](#deploying-or-rolling-back-turn-leases).
Pause submissions and resumptions before the hold. Drain pending deliveries
or fence claims. Worker behavior is unchanged, but the restart can interrupt
claims, so allow for expiry recovery as described below.

Keep consumers held through compose and provision. Restart **every Django
and ASGI process before serving the matching web bundle**. Never do a
partial restart. Verify `/health/ready`, all held services, beat and the
control sweep before reopening submissions.

A prompt received by an old server has no receipt. If the response was
lost as ingress closed, check history before resending across the switch.
Even a keyed retry can create a second turn. Existing receipts can stay
in the changeset table on rollback.

- **Upgrade.** A cached old tab sends no keys and ignores `settled` and
  `turnId`. Its unnamed v2 Stop works only on the first live turn per
  connection. Reload for keyed prompts and named Stop. External clients
  without these extensions have the same limits.
- **Rollback.** Restore the server and bundle together and **reload tabs**.
  The old server ignores keys and Stop metadata and targets the active
  turn. It sends no `turnId`, so cached new tabs disable v2 Stop until
  reloaded.

## Deploying or rolling back turn leases

Complete and verify the [coordinated 4d upgrade](#coordinated-upgrade-4d)
first so every reader understands interrupted effects. Keep those readers
on rollback. The lease change needs **no migration or immediate stack
re-render**. The next `angee stack update` adds
`connect_timeout=5&tcp_user_timeout=10000` to the stack database URL.
These limit connection setup to 5 seconds and unacknowledged TCP sends to
10 seconds where supported. They cannot prevent expiry during an outage.

**Before each hold**, in either direction, pause all sources of submissions
and approval resumptions. Let in-flight writes commit and keep ingress
closed. Drain pending deliveries with consumers and control running until
no `TurnStatus.PENDING` row remains. A queued or reserved delivery can still
claim a pending turn even when there are no running turns.

**Fully quiesce for the first [graceful restart](../../../docs/howto/getstarted.md#graceful-celery-restarts).**
Upgrade angee-operator to v0.30.0 or later before re-rendering. The first
stop still uses the old 10-second grace and, in process mode, group TERM.
Pause new workflow dispatch as well. Keep these pauses and ingress closure
in place through the hold. Using [host_manage](../../../docs/howto/getstarted.md#stage-celery-lane-changes)
in the current provision environment, repeat the command for your runtime.

```sh
# Process mode
host_manage jobs status --report quiesced --layout-from "$ANGEE_ROOT/angee.yaml"
# Docker with the read-only mount from host_manage
host_manage jobs status --report quiesced --layout-from /angee.yaml
```

Wait for **no blocker observed in this sample** and verify the printed
[manual fences](../jobs/README.md#maintenance-reports) yourself. Exit 1
means work remains. Exit 2 means incomplete evidence. Ready depths and ETA
deliveries are listed for follow-up. A waiting approval still requires the
pause on resumptions. If another scheduler owns steps, check it separately.

Live bridge sessions can keep running. The reconciler restarts them.
On exit 2, including mixed workers or a render without `ANGEE_JOB_LAYOUT`,
keep the manual checks as the gate. In the host shell, run each installed
addon's query and wait for `False`. The first checks PENDING, RUNNING and
STOPPING turns.

```python
from django.apps import apps
from angee.agents.models import CLAIMED_TURN_STATUSES, TurnStatus

AgentTurn = apps.get_model("agents", "AgentTurn")
print(AgentTurn._base_manager.filter(status__in=(TurnStatus.PENDING, *CLAIMED_TURN_STATUSES)).exists())
```

```python
from django.apps import apps
from angee.workflows.states import StepRunStatus

StepRun = apps.get_model("workflows", "StepRun")
print(StepRun._base_manager.filter(status=StepRunStatus.RUNNING).exists())
```

The [workflow executor](../workflows/execution.py) commits a RUNNING claim
before IO, whereas database steps settle in the claim transaction.

For later lease holds that allow interruption, if draining is impossible,
fence new claims on every consumer and wait for in-flight claim transactions
to finish. Allow for expiry recovery after a forced stop, including a
[Linux replacement child lost after a crash](../../../docs/stack.md#celery-worker-shutdown).
When reverting the shutdown template, restart with the previous definitions
and verify them live before downgrading the operator.

From the controlling stack root, with the target release in place,
run the same [chained restart](../../../docs/howto/getstarted.md#restart-the-running-stack)
in either direction.

```sh
angee --root "$ANGEE_ROOT" job run compose --chained-restart
```

If dependencies changed, start the chain at the rendered `deps` or
`py-sync` job. Keep consumers held through compose and provision. Check
`/health/ready`, confirm every held service and beat are running, and look
for `angee.agents.sweep` on control every 15 seconds.

| Interrupted claim | Expected recovery |
|---|---|
| 4d worker, running | Original deadline, up to 930 seconds, then failed |
| Renewing worker, running | Up to 60 seconds from last renewal, then failed |
| Stopping on either release | Existing shortened deadline, then canceled |
| Short lease surviving rollback | The 4d sweep honors the short deadline |
| Fresh claim after rollback | The restored worker grants the original long lease |

**Verify forward.** Once old workers cannot claim, capture **all claimed
attempts**, including short ones. A 4d lease can have only 40 seconds left.
Record database time, `pk`, `attempt`, `started_at` and `deadline_at`. Keep
tracking each original identity across polls. A replacement cannot prove
renewal of its predecessor.

For each attempt require a terminal state, a missing row, or proof of live
renewal. Only a running attempt with `deadline_at > captured_deadline_at`
and `Now() < deadline_at` and `deadline_at <= Now() + TURN_LEASE` in the
same observation proves renewal. Stopping claims must end or disappear.
Allow 75 seconds from capture for short attempts and through the captured
deadline plus 15 seconds for longer ones. Fail verification on any unresolved
attempt at its limit. At the final check, require every current claim to
be live and within the 60-second lease. An expired row fails even when it
satisfies the upper bound.

**Verify rollback.** After restoring 4d, capture claimed rows with
`deadline_at <= Now() + 60 seconds`, recording the same fields. Verify each
is terminal or missing within 75 seconds of capture. Long leases are
expected again and are outside this rollback check. In both directions,
deletion is impossible while claimed. Restore paused sources and release
any claim fence only on the target workers after the readiness checks.
The timing assumes a healthy sweep. Account for control holds, restart
downtime and contention when investigating a late row.

## Coordinated upgrade (4d)

Upgrade all 4c processes together in a brief maintenance window. This
release needs **no migration or stack re-render**. For earlier versions
complete the [4c upgrade](#turn-admission-upgrade-4c) first. Use the operator
at the controlling `ANGEE_ROOT`. Keep the operator, database, broker and
supervisor running. Use the rendered service and job names on each host.

1. Block submissions and approval resumptions, let in-flight writes commit
   and drain pending deliveries, active turns and workflow IO. Stop beat,
   web/ASGI, any frontend server and **every** consumer on every replica,
   including control and custom queues. Use the [maintenance window](#maintenance-window)
   inventory and stop commands. Leave unrelated queued messages in the broker.
2. Verify in `angee --root "$ANGEE_ROOT" service list` that no old process
   remains. Keep ingress closed. A worker interrupted during shutdown may
   leave a claim for the sweep. Do not replay its tools.
3. Deploy the same release and client assets everywhere. Use individual
   operator jobs without a chained restart. Run
   `angee --root "$ANGEE_ROOT" job run compose` to regenerate
   `schemas/*.graphql` and `schemas/publishers.json`, then
   `angee --root "$ANGEE_ROOT" job run provision`. Refresh the operator
   schema and run the frontend build where rendered.
4. While still stopped, verify the provision receipt with the host's
   `manage.py provision --check`, the completed jobs and the new bundle.
   Confirm `agents.agentturn` publishes no concrete `updates` value.
   Keep services stopped if any check fails.
5. Start control, beat, every worker, web and the frontend on 4d. Check
   `/health/ready`, service health and the control sweep. Reconnect ACP
   sockets and reload clients. Verify a known interrupted call through
   replay, GraphQL and the UI before reopening ingress.

A cached 4c browser tab shows an unknown result as a plain failure without
advice until reload. Older false completions, ordinary failures and duplicate
effects cannot be reconstructed. For rollback repeat the full stop, restore
the previous release and assets as a unit, compose, provision and verify
again before resuming. Old readers lose the warnings. Committed effects
remain. Never run old readers beside new writers.

## Turn admission upgrade (4c)

Existing hosts need a brief full stop. **No stack template re-render is
required.** Fresh installations use their initial history. Existing Agents
hosts need the 4a turn fence (`attempt` and `claim_token`) and the
[Jobs control worker and standalone beat](../jobs/README.md#upgrading-a-stack),
including beat expiry and broker timeouts, deployed separately. A running
process-compose supervisor cannot load newly rendered services.

- **From 4b**, activate 4b and drain its backlog before this window.
  Bridge hosts add A1 and G1, then W2 and A2. Agents-only hosts add A1 and A2.
- **Direct from 4a**, include the coordinated stopping upgrade in this
  same window. Apply M1 → M2 → M3, then W1 on bridge hosts, followed by the
  applicable 4c chain. Old workers cannot consume the new states or messages.
- **Workflows without Agents** require G1 alone. Omit agent-specific checks.
  A host with both addons but no conversation bridge also needs G1.

**PostgreSQL bridge hosts require `deadlock_timeout` strictly greater than
250 ms**, the [recovery lock timeout](../base/transactions.py). Before
rehearsal and deployment, check each application and worker database role
with its usual connection settings.

```sql
SHOW deadlock_timeout;
```

Stop if the result is 250 ms or less. Correct the setting and verify it
again before proceeding. The lock wait must time out first so a busy
cancellation can retry (`55P03`). If PostgreSQL detects a deadlock first,
the cancel task fails with `40P01` and does not retry.

**Do not use `--chained-restart` or Settings > Operator > Restart application
until step 9 is complete.** The [normal restart](../../../docs/howto/getstarted.md#restart-the-running-stack)
can author migrations, provision and resume all consumers together, bypassing
the snapshot, verification and activation order. Use individual operator
commands below. Keep the operator, supervisor, PostgreSQL and Redis running.
Do not use `angee down`, relaunch the stack or kill processes by hand.
Stop on any error.

### Prepare project history

Prepare the release in an isolated host. Leave the live checkout, its
environment and composed output untouched through step 4. After composition
and **before any `makemigrations --adopt` job**, install the following
[project migrations](../../../docs/composer.md#project-migration-history)
under consecutive host names. Discard an autogenerated combined migration
only if it has never been applied. Pin each placeholder to the named local
migration and commit the host history.

| Order | Copy into | Dependency |
|---|---|---|
| [M1 fields](compose_migrations/agents/turn_stopping_fields.py) | `runtime/agents/migrations/` | Applied 4a agents leaf |
| [M2 interrupted turns](compose_migrations/agents/turn_stopping_interrupted.py) | `runtime/agents/migrations/` | M1 |
| [M3 constraints and indexes](compose_migrations/agents/turn_stopping_constraints.py) | `runtime/agents/migrations/` | M2 |
| [W1 watches](../workflows_agents/compose_migrations/workflows/turn_stopping_watches.py), direct bridge only | `runtime/workflows/migrations/` | M3 and the previous workflows leaf |
| [A1 admission fields](compose_migrations/agents/turn_admission_fields.py) | `runtime/agents/migrations/` | Agents leaf after M3 and `contenttypes.0002_remove_content_type_name` |
| [G1 generation](../workflows/compose_migrations/workflows/run_generation.py) | `runtime/workflows/migrations/` | Workflows leaf including W1 where installed |
| [W2 disposition](../workflows_agents/compose_migrations/workflows/turn_admission_disposition.py), bridge only | `runtime/workflows/migrations/` | A1 and G1. Set `STOPPING_FIELDS` to the host's M1 name |
| [A2 delivery window removal](compose_migrations/agents/turn_admission_delivery_window.py) | `runtime/agents/migrations/` | A1. Pin `DISPOSITION` to W2 on bridge hosts and to `""` elsewhere |

Keep the transactions separate. Leave applied copies intact. A1 and G1
are independent. Only direct upgrades need the M1–M3 and W1 prefix.
M1 adds four nullable columns.
M2 classifies orphaned running turns in batches of 1,000
and sets stranded running sessions to error. M3 drops the old unique index
and holds `ACCESS EXCLUSIVE` through all four table scans for uniqueness,
the check and both partial indexes. W1 looks up settled turns per waiting
watch and restores pending workflow delivery windows. An unreadable deadline
expires immediately.

A1 holds `ACCESS EXCLUSIVE` on the turns table and `SHARE ROW EXCLUSIVE`
on content types. Its nullable fields and constant default need no scan or
rewrite. G1 scans the entire run table under `ACCESS EXCLUSIVE` to validate
the nonnegative generation check. It does not rewrite the table.
W2 walks **all pending turns** under row locks in one transaction. Each
batch of 1,000 bounds memory. Per-turn evidence reads, writes, watch latches
and four validation counts determine duration. A2 checks pending rows again
before a catalog-only drop under `ACCESS EXCLUSIVE`. In the provision job
environment `PGOPTIONS='-c lock_timeout=5s'` bounds each lock wait. Scans
and total outage time must be measured separately.

W2 reads the application time of M1 from Django's migration recorder.
Unmarked turns without creation records posted since that boundary remain
ordinary. Only a single recorded workflow post with matching session,
exact record wait, original deadline and uninterrupted run history can be
bound at generation zero. W2 cancels all other pending work as `unverified`
and latches its waiting watches. This includes unprovable **ordinary**
queued turns on a direct upgrade and runs with even a routed past failure.
Started turns are untouched. The tick wakes quarantined waits, which fail
with a retry message. Operator Retry posts a fresh bound turn. Repair
delivers the next head and ACP refreshes within 30 seconds.

### Maintenance window

0. **Rehearse before scheduling.** On a production-sized copy, time all of
   steps 1–9. Record shutdown, quiescence, snapshot, preparation, each
   migration, `ANALYZE`, hooks, receipt, verification and each service start.
   Record W2 bound and quarantined counts and the broker inventory.
   Rehearse recovery. For direct upgrades include the full M3 transaction. Confirm
   `EXPLAIN (ANALYZE, BUFFERS)` uses `agents_turn_claimed` and
   `agents_turn_pending` for the two candidate reads. Measure backlog
   drain rate and check Redis memory for the queued work. Set `ANGEE_ROOT`
   to the directory containing the controlling `angee.yaml`. Set `VERIFY_SQL`
   to the absolute path of the [shipped verification file](compose_migrations/agents/turn_stopping_verify.sql).
   In both modes, inventory the rendered services and jobs. Run optional
   commands below only for names present on this host.

   ```sh
   cd "$ANGEE_ROOT"
   angee --root "$ANGEE_ROOT" service list
   angee --root "$ANGEE_ROOT" job list
   ```

1. Put the site in maintenance and block external submissions. Stop beat
   and web/ASGI on every replica. Also stop the development frontend if
   present. Keep static ingress behind the maintenance page.

   ```sh
   angee --root "$ANGEE_ROOT" stop celery-beat django
   angee --root "$ANGEE_ROOT" stop frontend  # development server only
   ```

2. Stop every consumer. Let the operator enforce the configured shutdown
   grace. Confirm all are stopped and keep queued messages in Redis.

   ```sh
   angee --root "$ANGEE_ROOT" stop celery-worker celery-control
   angee --root "$ANGEE_ROOT" stop celery-agents     # when present
   angee --root "$ANGEE_ROOT" stop celery-bulk       # optional
   angee --root "$ANGEE_ROOT" stop celery-workflows  # optional
   angee --root "$ANGEE_ROOT" stop celery-queues     # optional
   angee --root "$ANGEE_ROOT" service list
   ```

3. Verify quiescence. In this database `pg_stat_activity` must show no other
   client backend and `pg_prepared_xacts` must be empty. Run database commands
   against the same database and schema as the provision job. Set
   `POSTGRES_MODE` to the stack's `bundled` or `external` choice. For
   external PostgreSQL configure libpq for that target.

   ```sh
   host_psql() {
     case "$POSTGRES_MODE" in
       external) psql -X -v ON_ERROR_STOP=1 "$@" ;;
       bundled) docker compose -f "$ANGEE_ROOT/docker-compose.yaml" exec -T postgres \
         sh -c 'exec psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -X -v ON_ERROR_STOP=1 "$@"' sh "$@" ;;
       *) return 1 ;;
     esac
   }
   host_psql -c 'SELECT current_database(), current_schema()'
   host_psql -c "SELECT pid FROM pg_stat_activity WHERE datname = current_database() AND backend_type = 'client backend' AND pid <> pg_backend_pid()"
   host_psql -c 'SELECT gid FROM pg_prepared_xacts WHERE database = current_database()'
   ```

4. **Take the recovery snapshot now**, before any history adoption or migration, with
   `pg_dump --format=custom` or a volume snapshot. Record its id,
   the result of `host_psql -c 'SELECT pg_current_wal_lsn()'`, broker DB key
   count and queue depths.

5. **Prepare and provision while stopped.** Deploy the reviewed host source,
   locks and pinned migration history now. Each plain `job run` runs just
   that job and leaves held services stopped. Follow the appropriate mode,
   then the common checks below.

   Keep the database and the broker running throughout; only application
   services are held.

   A job whose declared prerequisite is a held service is refused with
   "declared prerequisite is not ready in the current runtime". Don't start
   the held service to get past this. Instead, run that job's own definition
   without dependencies:
   - **Docker mode:** `docker compose -f "$ANGEE_ROOT/docker-compose.yaml" run --rm --no-deps -T <job>`;
   - **process mode:** the job's command from the provision environment, as in
     `host_manage` below.

   Then continue with the next `job run`.

   **Process mode.** Update the shared checkout and the host's source
   slots together. The operator updates the host `.venv` and composes the
   runtime. For one-shot checks, run from the provision job's `source://app`
   directory with its environment, including the same `DATABASE_URL`, settings
   and secrets. Set `APP_ROOT` to the absolute path of `sources.app.path`.

   ```sh
   angee --root "$ANGEE_ROOT" job run deps
   angee --root "$ANGEE_ROOT" job run declaration-check
   angee --root "$ANGEE_ROOT" job run py-sync
   angee --root "$ANGEE_ROOT" job run compose
   # Install or verify the pinned host chain here, through A2 and G1 where applicable.
   angee --root "$ANGEE_ROOT" job run makemigrations
   host_manage() (cd "$APP_ROOT" && uv run --no-sync python manage.py "$@")
   ```

   **Docker mode.** Update the mounted project and any mounted framework
   sources. Set `DJANGO_IMAGE` to the release's pinned image tag. Use the
   same image for all Python jobs and services in `angee.yaml` and the
   matching web image for a baked instance. Bare `stack update` refreshes
   derived runtime files from the manifest when a pin changes. Never edit
   `docker-compose.yaml`. Framework stacks (dev and staging) author history.
   Instances (local) start at `py-sync` and must ship the complete pinned
   history. Run one-shot checks in the provision job's container environment
   with dependencies disabled.

   ```sh
   docker pull "$DJANGO_IMAGE"
   angee --root "$ANGEE_ROOT" stack update  # changed manifest only, no --template
   angee --root "$ANGEE_ROOT" job run deps               # framework only
   angee --root "$ANGEE_ROOT" job run declaration-check  # framework only
   angee --root "$ANGEE_ROOT" job run py-sync
   angee --root "$ANGEE_ROOT" job run compose
   # Verify the pinned chain in the mounted project before authoring.
   angee --root "$ANGEE_ROOT" job run makemigrations     # framework only
   host_manage() {
     docker compose -f "$ANGEE_ROOT/docker-compose.yaml" run --rm --no-deps -T \
       provision uv run --no-sync python manage.py "$@"
   }
   ```

   **Both modes.** Review any authored history. Require a clean migration
   check and the [host plan](#prepare-project-history). Verify M3 precedes
   A1, W1 precedes G1, both A1 and G1 precede W2, and W2 precedes A2 where
   applicable. Stop for unexpected operations. Only the operator's `provision`
   job applies the chain, analyzes, runs hooks and writes the receipt
   required for worker boot. Messages from hooks must wait.

   ```sh
   host_manage makemigrations --check
   host_manage migrate --plan
   ```

   Continue only after reviewing the plan.

   ```sh
   angee --root "$ANGEE_ROOT" job run provision
   host_manage provision --check
   angee --root "$ANGEE_ROOT" job run operator-schema
   angee --root "$ANGEE_ROOT" job run frontend-build  # where rendered
   angee --root "$ANGEE_ROOT" job list
   angee --root "$ANGEE_ROOT" service list
   ```

   Confirm the current `provision` run shows `completed (exit 0)` and all
   consumers are still stopped. If inputs change, repeat preparation and
   verification before activation.

6. **Verify before activation.** W2 and A2 refuse unresolved rows.
   On Agents hosts record the counts below and compare them with rehearsal.
   Check broker keys and queue depths against step 4, accounting for hook
   publications. Use pre-activation recovery for discrepancies.

   ```sh
   host_psql -c "SELECT status, admission_refusal, admission_object_id IS NOT NULL, count(*) FROM agents_agentturn WHERE status = 'pending' OR admission_refusal = 'unverified' GROUP BY 1, 2, 3"
   ```

   **Direct 4a upgrades only** also run the verification file. Check
   every result even when the command succeeds. Require all ten `ok`
   values true. Bridge hosts require a turn content type and zero for
   `watches` and `unbound_workflow_turns`.

   ```sh
   host_psql -f - < "$VERIFY_SQL"
   ```

7. **Activation barrier.** Record `SELECT now()` immediately before starting
   control. It can consume queued work before beat publishes. From here the
   broker and database must move forward together. Confirm each service
   starts successfully with `angee --root "$ANGEE_ROOT" service list` before
   proceeding. In steps 7–9 use `start` only for a service whose definition
   is unchanged. **After a re-render use `restart` for each changed service**,
   including changes to shutdown settings, for example
   `angee --root "$ANGEE_ROOT" restart celery-control`. See the
   [operator's start and restart behavior](../../../docs/howto/getstarted.md#restart-the-running-stack).

   After each restart, confirm that the running process sees the new values,
   for example that its `DATABASE_URL` carries `connect_timeout=5` after the
   turn-lease upgrade.

   ```sh
   host_psql -c 'SELECT now()'
   angee --root "$ANGEE_ROOT" start celery-control
   angee --root "$ANGEE_ROOT" start celery-beat
   ```

8. Start the general worker, then each additional worker present.

   ```sh
   angee --root "$ANGEE_ROOT" start celery-worker
   angee --root "$ANGEE_ROOT" start celery-agents     # when present
   angee --root "$ANGEE_ROOT" start celery-bulk       # optional
   angee --root "$ANGEE_ROOT" start celery-workflows  # optional
   angee --root "$ANGEE_ROOT" start celery-queues     # optional
   ```

9. Confirm static ingress is ready where configured. Start web/ASGI and
   the development frontend where present.

   ```sh
   angee --root "$ANGEE_ROOT" start django
   angee --root "$ANGEE_ROOT" start frontend  # development server only
   angee --root "$ANGEE_ROOT" service list
   ```

   Check readiness and lift maintenance. Monitor `angee.agents.sweep` and
   admission refusal logs. Check the backlog until unstamped and aged heads
   both reach zero. The direct upgrade's zero-claims check applies only
   before activation. On 4b upgrades the sweep expires orphaned claims.

### Recovery before step 7

For an environmental failure such as a stray connection, remove the cause
and repeat from step 5 with services stopped. Each applied migration stays
applied. M2, W1 and W2 are idempotent before the delivery column drops.

**Returning to 4b after a release defect.** Keep all services stopped.
Compare the broker with the step-4 inventory. Isolate any provision-hook
messages or use the incident procedure. Restore the snapshot including
the 4b receipt. Restore 4b sources, locks, pinned history and image pins.
Repeat step 5 for 4b. Check the restored receipt with
`host_manage provision --check` before the operator provision job.
Expect no pending migrations. Resume 4b in the order of steps 7–9.
Queued messages retain their 4b shape and its sweep expires orphaned
claims. No manual disposition is needed.

**Returning to 4a after a direct upgrade defect.** Keep all services stopped. Check the
broker against the step-4 inventory. If a provision hook published new
work, isolate it before returning to 4a. If you cannot separate those
messages safely, use the incident procedure below. Restore the step-4
snapshot including its provision receipt. Restore the 4a sources, locks,
history and image pins. Repeat step 5 for 4a, checking the restored receipt
with `host_manage provision --check` before the operator provision job.
Expect no pending migrations. Recheck hook publications. Before restarting,
run the rehearsed 4a `host_manage shell` disposition under
`system_context(reason="agents.session.deprovision")`.

1. Use the 4a models and `owner_update` for the two M2 writes. Every worker
   was stopped in step 2. Fail every running turn with “The agent turn was
   interrupted.” Set running sessions with no running or awaiting-approval
   turn to error and set `last_error` to the same message.
2. In primary-key order, lock each non-closed session with
   `system_queryset(lock=("self",))` in a transaction. Recheck that it has
   pending work and no active turn. Call 4a's `_enqueue_pending_turn()` for
   each eligible head. Its session-only deliveries converge with any queued
   legacy copies at claim.
3. Check the publish logs and broker depths. A robust send can fail after
   commit. Reissue any missing deliveries while the services are stopped.
   Resume 4a in the order of steps 7–9 only after disposition and dispatch.

### Recovery from step 7 onward

Fix forward. The column drop and quarantine cancellations are irreversible.
If disaster recovery requires the snapshot, treat it as an
incident and reconcile external effects before allowing execution.

1. Stop every service as in steps 1–2.
2. Preserve a post-activation `pg_dump`. Verify that the broker has its own
   Redis DB and the spare index is empty and unused. Use
   `SWAPDB <broker_db> <spare_db>` to quarantine the entire broker DB,
   including all queues, priority lists, bindings, `unacked` and
   `unacked_index`. Preserve every moved key as evidence.
3. From the dump list turns with `started_at >=` the recorded activation
   instant, their journaled tool calls and every workflow attempt started
   since activation. Reconcile with the external systems they touched.
4. Restore the step-4 snapshot. Redeploy and verify the pre-upgrade
   release as above, keeping all services stopped.
5. **Before any worker starts**, use that release's Stop, Close and workflow
   cancellation to exclude executed or ambiguous work. On 4a perform the
   disposition above. Rebuild deliveries only for verified eligible heads.
6. Resume in the order of steps 7–9. Never restore the quarantined broker DB to the live index.
