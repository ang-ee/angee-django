# Integration workflows

## Bridge sync cycles

[`SyncCycleBridge`](sync.py) composes workflow admission and settlement with
integrate's existing scheduling and dispatch lifecycle. A consumer composes this
mixin before `Bridge` and its Integration parent, declares `sync_workflow_key`,
and implements the database-only `lock_sync_scope()` and `sync_workflow_input()`
hooks. The workflow declares that concrete bridge as its subject model. Scope
locks protect the snapshot; do not acquire the bridge lock before the engine's
run lock. Input is retained once per queue occurrence and replay uses the retained
input without resnapshotting.

Connecting grants the Integration owner `starter` through the workflow's record
grant owner. Runs always use that active owner, and normal start authorization
still applies on replay. Admission refuses another active root cycle. The
engine's `RunSubject` hook settles successful, failed, timed-out and canceled
cycles through `Bridge.settle_dispatch`; retries reclaim the settled dispatch.
Success sums completed stream-stage outputs, including mapped partitions.

[`StreamStage`](steps.py) (`integrate_stream`) applies one bounded page per IO
attempt, checkpoints acknowledged counts through `next_page`, and resumes from
the cursor that integrate committed with the page. A stage run is one drain of
its partition: its first page opens the stream against the adapter's current
declaration and later pages resume it, so the adapter's `streams()` runs once per
mapped partition per cycle. An adapter synced through a cycle therefore declares
from local state, without transport; the live declaration cannot go stale inside a
run. The first adapter that must discover its partitions remotely needs the
enumerating step to hand each stage its definition instead. Fan out partitions with the
native workflow `map`. The shared `PageResult` continuation guard rejects stalled
pages and repeated baseline resets; checkpoints retain its digest and reset count,
never a second cursor. No bridge-reference input or separate dispatch setting is
needed: steps resolve `ctx.subject` through the engine's declared subject owner.

Before incremental extraction, the stage runs the driver's bounded due-identity
retry pass. It retains the first pass's time and the IDs the driver selected,
and checkpoints while either pages or unselected identity retries due at that
cutoff remain. Selected IDs stay excluded even when a retry leaves the failure
unchanged or its backoff expires before the stage finishes.
A held item whose dependency applied in an earlier stage recovers here even
if a later stage fails before final coverage. Without identity reads, one baseline
exhausts the stage's recovery, including a baseline it resumes midway. The driver
retains backoff, pin and conflict exclusion; the stage does not wait for future
retries. Identity retries preserve the cursor and do not contribute to the
acknowledged page counts.

All bounded adapter IO composes [`bridge_io`](steps.py), including consumer
preflight and inventory stages. For `BridgeImpl.sync_parallelism = 1`, it holds
the existing bridge sync/webhook advisory lock through the operation. Another
partition or run waits in the native time-wait state with its checkpoint and
retry count unchanged, before beginning an external effect. Native map fan-out
still owns admission; this seam guarantees serialization for the exact-one cap,
not arbitrary workflow concurrency limits above one. A bridge awaiting connection
discovery (a re-entered secret, an attach) waits the same way, before any IO or
lock, until discovery's next attempt is due, with the discovery message as a
note once per discovery attempt; while that attempt is already due it checks back
after a wait that doubles from one second. Once discovery has failed, the step
fails with that message. A step
already in its IO when discovery turns pending spends that one attempt, then
the next one waits.

Cycles pull only. No stage pushes local changes or retries a refused write, and
the rescan leaves refused writes to the push, so `StreamStage` and the coverage
steps refuse a partition that writes back instead of waiting on a refusal that
nothing would retry. A two-way stream syncs through integrate's own runner.

Coverage uses two steps with the same explicit partition set. `integrate_rescan`
performs bounded rescan/baseline recovery per partition. Already-due unselected
failures continue immediately. Future retries can keep it waiting until one fixed
horizon: the first pass plus `reconcile_seconds`. Selected failure IDs and that
first-pass time survive partition changes, baseline pages and waits; neither an
unchanged failure nor churning source hashes can extend recovery indefinitely.
Without identity reads, at most one baseline per partition runs, including a
baseline already underway. A failure left afterward, beyond the horizon, pinned,
or waiting on a conflict stays on its link for a later cycle: the step finishes
and reports it.
`integrate_conflicts` asks one decision per conflict; its continuation checks
current failure truth. Unresolved failures fail the step; after a direct domain
resolution, operator retry consumes
the retained answers without asking again. Resolving a conflict belongs to the
failure owner; a review answer only asks to recheck it.

Counts describe acknowledged page results. A page committed just before a worker
loses its lease is not replayed, but its unacknowledged count is absent from the
workflow total. Exact totals across that boundary need a durable counter at the
stream/page owner; event-feed totals cannot be reconstructed from replica links.
Run-wide budgets remain the named gap in the [workflows README](../workflows/README.md).

## Archive imports

`archive_import_file` and `archive_import_drive` share one graph. Registered
`ArchiveExtractor` implementations recognize a readable storage subject,
the gate asks one question with an alternative per actor-writable candidate
target plus skip, and the workflow `map` runs one IO attempt per confirmed
mapping. Extractors own parsing and idempotent target ingest. Each attempt reports progress
through `ArchiveExecutionReporter.heartbeat()`; the workflow retains source
and target step records. Incompatible target resource types take `unsupported`.
When no writable candidate is eligible, the gate fails with the extractors'
`target_instructions`; correcting the target state and retrying opens review.
The installed resource needs no target configuration patch or answer input form.

An extractor's `target_filters` narrow the writable candidates and are rechecked
before each import attempt. Paged extractors read `reporter.context.state` and
return `reporter.context.next_page(checkpoint)` to continue through the native
workflow runner. Their final JSON result is wrapped by `archive_execute` as usual;
extractors must make replay of the last unacknowledged page idempotent.

`ArchiveExtractor` owns the `ANGEE_WORKFLOW_ARCHIVE_EXTRACTOR_CLASSES` registry;
its addon registers a native Django check for every contributed extractor.
Implementations import `ArchiveExtractor` and `ArchiveExecutionReporter` from
`angee.workflows_integrate.archive_steps`. Safe ZIP helpers live in
`angee.storage.archives`. The framework's workflow and decision owners handle
review settlement, map fan-out, retries, and run results.

## HTTP request

[`HttpRequest`](http_steps.py) (`http_request`) sends one request through
integrate's pinned client and returns `{"body": <parsed answer>, "context": …}`:
JSON, XML (through `angee.integrate.xml`, which refuses any document type) or
text. With no connection its URL names an https host literally; placeholders go
in its path or query, and each value they insert is percent-encoded, so a value
cannot add a path segment, a query or a fragment, and `.`/`..` segments are
refused. With an HTTP API connection the URL is a path joined to the
connection's base URL, or a full URL to one of its exact allowed hosts, and auth
comes only from the connection's credential: request rows refuse auth and
well-known API-key headers.

Lending a connection to a workflow principal needs write on the connection and
on its credential (the connection's `delegate` permission); a trigger-started run
reads the connection through the viewer grant its trigger delegated when it was
enabled, so a connection shared after that needs the trigger enabled again. GET
and HEAD retry; another method that may have been sent waits for the duplicate
acknowledgement, and one that provably sent nothing retries. The request has a
total deadline within its claim, less a settlement reserve, and renews the claim
after it; it reads at most 2 MB.
