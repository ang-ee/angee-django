# Jobs

`angee.jobs` supplies the Django-loaded Celery app, the `manage.py celery`
command and the [database scheduler](scheduler.py). The host provides
`CELERY_BROKER_URL`. Addons declare periodic tasks in their own
`CELERY_BEAT_SCHEDULE:append` contributions. Beat installs those entries at
startup and prunes names that have disappeared. The database keeps run state
and the enabled flag. A failed database read leaves the last schedule in use.

## Workers and routing

| Service | Responsibility |
| --- | --- |
| `celery-beat` | One supervised scheduler per stack. `CELERY_BEAT_SCHEDULER` selects `angee.jobs.scheduler:DatabaseScheduler`. Two beat instances could publish the same occurrence because there is no leader lock. |
| `celery-control` | Two threads consume only `control` with prefetch disabled. A cancellation can run alongside the serialized workflow tick. Threads do not enforce Celery time limits, so recovery tasks must bound their own work and waits. |
| `celery-worker` | Prefork on `celery` plus each of `workflows`, `agents` and `bulk` without routed dedicated capacity. |
| `celery-agents` | Eight threads by default for agent turns, with prefetch disabled. |
| `celery-bulk` | Optional prefork worker for syncs and bulk workflow steps, with prefetch disabled. |
| `celery-workflows` | Optional prefork capacity for [workflow executions and wakes](../workflows_celery/README.md). |
| `celery-queues` | Optional threads for extra queues such as long-lived bridge sessions. |

For a short transition on the prefork child's main thread,
[`defer_soft_time_limit()`](timeouts.py) records a Billiard soft limit and
delivers it when the outermost section exits. Keep network calls and waits
for other threads outside. Limit database work to the statements required
by the transition. Other signal handlers and threads keep their usual behavior.

### Kinds and publication

Use [`enqueue_task`](enqueue.py) to send identifiers after commit. In the owning
addon's autoconfig, append exact task names to `ANGEE_JOB_KINDS`, for example
`"ANGEE_JOB_KINDS:append": {"workflows.tick": "control"}`. Unknown names use
`default`. The [Celery router](lanes.py) reads settings only. It handles beat,
ordinary sends and retries. Omit queue options from schedules so a reload clears
any previous queue on the beat row. Celery honors explicit queues first, including
the original destination on retry, messaging's prefork pin, a bridge's
`session_queue` and an execution's bulk override. The
[`control_queue(namespace)`](autoconfig.py) helper remains available to settings authors.

All prefork work shares the global **840/900 s** soft and hard limits. The
[contracts](kinds.py) describe the following default budgets. Threads enforce
neither limit.

| Kind | Setting and permanent queue | Allowed pools | Runtime bound | Minimum stop grace |
| --- | --- | --- | --- | --- |
| control | `ANGEE_CONTROL_QUEUE` → `control` | threads, prefork | Tick recovery 10 s, turn sweep phases 4 s, publication limits below | 30 s |
| default | `celery` | prefork | Global limits | 60 s |
| workflow | `ANGEE_WORKFLOW_QUEUE` → `workflows` | prefork | Global limits, IO below the 810 s work budget at claim | 60 s |
| agent | `ANGEE_AGENT_QUEUE` → `agents` | threads, prefork | 810 s work, 930 s absolute cap, 60 s renewable lease | Drain delay + 30 s |
| bulk | `ANGEE_BULK_QUEUE` → `bulk` | prefork | Global limits, sync budget at most 810 s | 60 s |
| live | Explicit session queue only | threads | Cooperative wake loop, process isolation where needed | 70 s |

An empty lane setting uses Celery's configured default (`celery` on the stack). This includes the workflow tick
and cancellation when control is unset, even with a dedicated workflow worker.
The stack always sets control when Celery is enabled. It sets each other
lane only when its worker is present, `celery_lane_routing=true` and
`celery_staged_lane` does not name that lane.
A host-defined `CELERY_TASK_ROUTES` replaces kind routing unless it
includes `angee.jobs.lanes.route`. Leave consumers in place for old retries.

### Worker checks

[LaneCheck](bootsteps.py) checks the actual subscriptions at startup. Only
prefork (also `processes`) and threads are supported. The pool must satisfy every
kind on every consumed queue. The configured default queue can receive every kind
except live, even while dedicated lanes are enabled. Permanent names retain their
contracts when routing is off. Current custom lane names also carry their kind.
Live queues come from `ANGEE_JOB_EXPLICIT_QUEUES` providers. Other custom queues
can use either supported pool. Lane names must be distinct and cannot take
the configured default, another kind's permanent name or a live queue.

Use `celery_queues` for extra threads queues. The template trims entries and
rejects empty entries, duplicates and all five reserved queue names. A blank
list disables this worker. The stack declares all subscriptions in
`ANGEE_JOB_QUEUES`. A missing enabled lane (`jobs.E003`) or declared live
queue (`integrate.E005`) blocks provision and dependent services. A blank
`session_queue` warns with the backend name (`integrate.W001`) and
`start_live` refuses it. External hosts omitting the list skip these
provision checks. Verify the running workers with [coverage](#worker-coverage).
When `ANGEE_JOBS_STOP_GRACE` is supplied in seconds, a worker that can run turns
refuses a grace below the effective drain delay plus 30 s. Hosts without that
setting must verify the supervisor grace themselves.

### Worker coverage

Run `python manage.py jobs status` in the current provision environment
with shell access. It takes a fresh sample of worker roles, pools, concurrency,
subscriptions, active, reserved and scheduled counts, and up to 50 active task
names and start times per worker. The queue list includes configured and
observed subscriptions, ready depths across priorities and consumers. It cannot
discover unnamed queues. An idle worker with a backlog is a one-sample hint.
Use `--json` for the same fields or `--timeout` to change the 10-second budget.
Plain status exits 0 for a partial sample and 2 if nothing could be observed
or the deadline elapsed.

For every [staged lane change](../../../docs/howto/getstarted.md#stage-celery-lane-changes),
run `python manage.py jobs status --check coverage --layout-from /path/to/angee.yaml`
against the newly applied file. The checker reads `services.django.env` and
compares its lane settings and any local layout with the render. An unreadable
or invalid render or a stale checker gives exit 2. Without the file, a stale
shell and unrestarted workers could agree on the previous layout. Each stage
changes the shared Python environment. Restart every worker, including
`celery-agents`, before checking.

| Exit | Meaning |
| --- | --- |
| 0 | Every expected worker replied with the exact pool, queues, layout fingerprint and routing. Fixed and live queues are covered. |
| 1 | Complete evidence shows drift, an uncovered required queue, an incompatible pool or ready work without a consumer. |
| 2 | Evidence is unknown. Check the layout, deadline, broker, custom lane names and any missing, extra, duplicate, older, malformed or error replies. Unknown takes precedence over drift. |

The template renders `ANGEE_JOB_LAYOUT` from the same pool and queue declarations
as the commands and assigns each worker its `ANGEE_JOB_ROLE`. Beat has neither.
External hosts set both on workers and supply the same layout on the checker,
or override the checker with
`--layout 'worker=prefork:celery,workflows,agents,bulk;control=threads:control'`.
Roles and queue lists are sorted before fingerprinting. A repeated role or a
repeated queue within a role makes the layout unknown. Overlap across roles is
valid during staging. Names containing layout delimiters cannot be certified.

The [collector](status.py) needs remote control and one unprefixed Redis
broker (`redis://` or `rediss://`) with ack emulation and exactly Kombu 5.7.0.
Other releases, Sentinel and other transports give unknown. The isolated
reply consumer cannot track or restore deliveries, even on close. It reads the
unacknowledged total and reports the split by routing key only after a complete
bounded scan. An incomplete scan gives exit 2 on the check. The 32 MiB value
budget applies after Redis returns each HSCAN batch. COUNT is a hint, so a
single reply can exceed that memory budget. Counts can change
during collection. The check cannot establish a drain or observe Django or beat.

Deploy the code, re-render with `angee stack update --template` and restart
all workers. No migration or routing change is required. Until every worker
is upgraded and the layout is present, keep the manual gate in the staged
runbook. Older workers' accepted work is unobservable. A missing worker may
be starting, stopping or slow to reply.

#### Verifying a Kombu upgrade

Before bumping Kombu, run the remote-control test below from the framework
root. CI skips it without `ANGEE_TEST_CHANNEL_REDIS_URL`. It seeds expired
deliveries and watches for writes. Use only a fresh disposable Redis.

```sh
(
  set -eu
  id=$(docker run --rm -d -p 127.0.0.1::6379 redis:7-alpine)
  trap 'docker rm -f "$id" >/dev/null' EXIT
  addr=$(docker port "$id" 6379/tcp)
  ANGEE_TEST_CHANNEL_REDIS_URL="redis://$addr/0" \
    uv run --locked python -m angee.base.testing.host angee.jobs \
    ./tests/test_status.py::test_redis_snapshot_never_restores
)
```

Review the candidate's Redis priority reads, QoS, polling and close paths.
Update the exact version in [status.py](status.py) alongside the lock in
the candidate change, then repeat the probe and run the full status module.
Keep the new gate only if both pass. Update the supported version here.

### Maintenance reports

Use [host_manage](../../../docs/howto/getstarted.md#stage-celery-lane-changes)
from the current provision environment. Pass the current render to both
reports with `--layout-from "$ANGEE_ROOT/angee.yaml"` in process mode or
`--layout-from /angee.yaml` with the read-only Docker mount.
Plain status and the two reports include database time and
[in-flight evidence](inflight.py). Addons append
named providers to `ANGEE_JOB_INFLIGHT`. Each runs in its own transaction
with a two-second PostgreSQL statement limit. If less than 2.5 seconds remain
it is skipped as unknown. CLI samples show up to five pairs of public IDs.

`recovery_behind` flags overdue claims or unclaimed queued or syncing bridges
whose last update was at least 300 seconds ago. The scheduler also checks
discovery, lifecycle and desired state before recovery.
Three or more interruptions of one step in 24 hours warrant investigation.
Beat is a heuristic. Its last recorded scheduling attempt can lag and does
not prove a send or successful recovery. `beat_stale` means the interval plus
240 seconds has elapsed. Beat history never decides either report.

| Exit | Both reports |
| --- | --- |
| 0 | No blocker observed in this sample. Verify every printed fence yourself. |
| 1 | At least one blocker observed. Keep consumers running and repeat. |
| 2 | Incomplete evidence takes precedence over blockers. Keep the manual checks. |

Neither report certifies a hold or queue retirement. Both need the
[coverage](#worker-coverage) inventory and complete provider evidence.
Older workers can acknowledge accepted tasks before completion. Those tasks
are unobservable on the broker and the reports exit 2.

The [hold procedure](../agents/README.md#deploying-or-rolling-back-turn-leases)
checks pending and claimed turns, all RUNNING steps, dispatched READY steps
in active runs, and queued and active syncs. Named active tasks block the
hold except for `control` and `live`. Live bridge sessions keep running and
the reconciler restarts them. The worker gives only queue counts for
reservations and active work beyond the first 50. These block the hold
outside dedicated control and live queues. Ready counts and scheduled work
remain visible. A drain still counts every delivery on the selected queue.

### Recovery after early acknowledgement

Pool acceptance acknowledges the message. A worker loss after acceptance leaves
recovery to the following owners.

| Kind | Tasks and recovery |
| --- | --- |
| control | The next beat occurrence repeats tick, sweeps, message release and webform redelivery. The checklist `sweep_all` drains every 60 s and makes the full pass every hour; a model it left due is taken by the next drain. Deferred cancellation is best effort and can be lost. |
| workflow | Redispatch READY steps after 60 s and reap RUNNING claims at their deadlines. The tick recovers missed run, decision and record wakes. The same step rules apply to bulk overrides. |
| agent | The [turn sweep](../agents/README.md#delivery-and-control) resends the PENDING head after 60 s. Expired RUNNING turns fail without replay. |
| bulk | The [integration scheduler](../integrate/README.md) resends queued occurrences and recovers abandoned sync attempts after 300 s. A long adapter call can exceed stop grace. |
| live | `ensure_bridge_sessions` reconciles desired sessions every 60 s. |
| default | Delivery lease and release, webform redelivery every 300 s, embedding reconciliation over `index_retry_at`, pending discoveries, hourly calendar purge and the next periodic occurrence. Lost asked or reminder decision mail is accepted loss. The daily digest covers open questions. |

| Celery retry owner | Policy |
| --- | --- |
| Workflow cancellation | Unlimited backoff retries with a 15 s cap. Workflow execution uses persisted retry policy. Turns and live sessions have no Celery retries. |
| Decision notices and digests | Autoretry transient failures. Channel refusals wait 5, 15 and 40 minutes. |
| Source and page embeddings | Three retries at the row's retry time, doubling up to one day. |
| Checklist sweep and refresh | Sweep retries every 5 s without limit while busy. Refresh waits up to 180 s. |
| Integration (including sync), calendar and parties | Up to three autoretries with backoff capped at 600 s. |

Redis visibility is 3,600 s. ETA work stays unacknowledged until pool acceptance.
Several 900 s jobs can delay even a 40-minute retry past visibility. One-day
embedding ETAs can be redelivered. The durable rows and reconciliation cover a
lost retry. Visibility alone provides no worst-case guarantee.

The tick's recovery deadline ends before redispatch. Checklist fan-out, message
release and webform redelivery have no overall wall-clock bound. Two slow
publishes can occupy both control threads and delay turn expiry. A thread stuck
in a tool can remain busy until restart even after the lease fails the turn.
Keep control concurrency below `CELERY_BROKER_POOL_LIMIT` (default ten).
Within `bounded_effects`, robust sends capture the phase deadline when registered,
make one attempt at commit and skip later sends after a failure. Use this only
where a durable record lets a later tick recover a missed send. Required sends
and ordinary callers keep the configured broker retry policy.

## Graceful stop

Send warm SIGTERM to the Celery **parent only**. It stops intake and lets
running tasks continue until the drain delay expires. Leave `REMAP_SIGTERM`
unset. Workers reject it at startup because it can turn a warm stop into
a cold one. Set `ANGEE_JOBS_DRAIN_DELAY` to a finite, nonnegative number
of seconds within Python's threading timeout limit. Workers validate it at startup.

The [drain thread](drain.py) checks for shutdown every 0.2 seconds. It
immediately wakes live bridge sessions. After `ANGEE_JOBS_DRAIN_DELAY`
(10 seconds by [default](autoconfig.py)), it creates a marker at the
worker's unique temporary path in `ANGEE_JOBS_DRAIN_FILE` and logs the
worker, delay and pool under `angee.jobs.drain`. In a threads pool it
also notifies holders directly. If marker creation fails, the parent retries
with bounded backoff until it succeeds or the pool joins. Prefork children
check the marker on startup and every 0.5 seconds. A child that cannot
start its watcher or complete the first check refuses to start.
On Linux, the drain does not cover replacement children created after a child crash.
The parent removes the marker after the pool joins. A killed worker's
marker is never reused.

Register a short callback with `on_shutdown_requested` for an immediate
parent wake or `on_drain` for a task holder. Supply a stable `dispatch_uid`.
Register holders at both `worker_init` and `worker_process_init` to cover
threads, fork and spawn. Registrations are idempotent per process.
`draining()` lets a holder recheck admission after waiting for locks.
[Bridge syncs](../integrate/README.md) check it between pages and partitions so running pages can commit before the worker exits. A wait inside one adapter call still runs to its own deadline; Slack's rate-limit sleep, for example, can take up to 60 s. Such a sync can outlast the grace and be killed. It then resumes from its saved cursor.

Allow **at least the delay plus 30 seconds** of supervisor grace on workers
that run [agent turns](../agents/README.md#turn-leases). Celery task limits
still apply. Blocked calls can outlast the grace. Group TERM can kill
prefork children immediately, and a 10-second grace leaves no time for
settlement at the default delay. Quiesce work before restarting under
either policy. Forced exits still rely on expiry and recovery.

## Broker timeouts

[Jobs defaults](autoconfig.py) apply to all hosts on code upgrade. Redis gets
1 second to connect and a 2-second socket timeout. Kombu's initial connection
and Celery's publish each allow one immediate retry. The retry interval starts
at zero and its step and maximum are 0.2 seconds. Worker startup has its own
reconnect policy. A send can span several socket operations, and a fan-out
can make many sends. These limits give no overall delivery guarantee.

For a slower external or TLS endpoint, tune individual host settings such as
`CELERY_BROKER_TRANSPORT_OPTIONS.socket_connect_timeout` and
`CELERY_BROKER_TRANSPORT_OPTIONS.socket_timeout`. Assigning the entire
`CELERY_BROKER_TRANSPORT_OPTIONS` mapping replaces the remaining defaults.

## Upgrading a stack

Use [staged lane changes](../../../docs/howto/getstarted.md#stage-celery-lane-changes)
for every existing stack. The first `angee stack update --template` from
Step 4 leaves optional routing off until you verify subscriptions and enable it.
Deploy drain-aware bridge sync (#807) on all eligible consumers before
enabling bulk. Review existing extra queues
and worker pools before upgrading. Restart beat to replace persisted routes.

Follow the [graceful restart procedure](../../../docs/howto/getstarted.md#graceful-celery-restarts)
in both runtimes. Upgrade angee-operator to **v0.30.0 or later** before
re-rendering. Quiesce fully for the first switch because the old shutdown
rules still apply. Restart changed services through the operator. On
rollback apply the previous template, restart and verify the live definitions
before downgrading the operator. No database migration is required.
On Linux, [replacement children after a crash](../../../docs/stack.md#celery-worker-shutdown)
can die before the drain completes.

### Mixed versions

Task names and arguments stay compatible. Coverage depends on the running workers.

| Producers | Consumers | Outcome |
| --- | --- | --- |
| Older code | Either generation | Turns and syncs use `celery`. Keep existing workflow and control subscriptions. |
| New code with optional lanes unset | Either generation | Optional work uses the default queue. Old retries can still target a lane. |
| New code with lanes enabled | Verified dedicated subscribers | Each routed lane has capacity. |
| New code with lanes enabled | Only older workers using `-X control` without the new workers | `agents` and `bulk` can have no consumer. A waiting workflow turn may miss its admission deadline (default 930 seconds). |
| New code with lanes enabled | A worker crashed or refused startup | Work waits on the affected lane until coverage returns. |

For one missing consumer, set `celery_staged_lane` to the affected lane.
For a full fallback, set `celery_lane_routing=false`. Restart changed consumers
and verify the general worker drains the affected queues. Correct the worker
failure and verify subscriptions before restoring routing.

### Moving from embedded beat to standalone beat

Deploy only after #758 preserves beat's `expires` option and #759 supplies
Celery revision `0e500e09c40a`. Celery 5.6.3 can over-reserve after reconnect
with `--disable-prefetch` and run expired or revoked tasks waiting in the
threads pool (#10345, #11078). Budget memory and database connections for
two additional full-application processes per Celery stack.

Remove `control` from any extra queue list. Preview with
`angee --root "$ANGEE_ROOT" stack update --template --dry-run --input celery_lane_routing=false` and check the
diff for inputs and environment the stack set itself (for example worker
concurrency): a re-render applies the template's answers, so pass `--input`
for stack-specific values and restore environment the template does not own.
After quiescing, apply the update to render both services.
Use the operator to stop the old worker running beat
before starting the new scheduler. Restart all Python consumers together so
producers and workers agree on queue names.

**Process-mode stacks.** Restart the process-compose supervisor to load
newly added services such as `celery-control` and `celery-beat`. Keep the
gap short because workflow ticks and recovery pause while beat is down.

**Rollback.** An older render removes the only consumer of `control` and
strands cancellation retries there. Stop new control publications and drain
`control` before reverting, or keep a compatible `celery-control` worker
until it drains. Check scheduled countdown retries, reserved messages and
active tasks as well as broker depth. Stop standalone beat before restarting
the older worker that runs beat.

### Rolling back to a template without lane coverage

Prefer keeping the current template and expanding general prefork coverage
before retiring a dedicated worker. If reverting to an older template that
loses subscriptions, follow the [agent quiescence procedure](../agents/README.md#deploying-or-rolling-back-turn-leases)
and complete these steps. Immediately before changing routing, run
`host_manage jobs status` and save its database time, including the UTC
offset, as `SWITCH_TIME`. Keep the manual checks below until the render
includes `ANGEE_JOB_LAYOUT` and all workers have been upgraded.

1. Re-render the newer template with `celery_lane_routing=false`.
   Restart every producer, including Django, beat and workers. Retries can
   still target their original queues.
2. Keep the expanded general worker and dedicated workers running. Verify
   subscriptions for `agents`, `bulk` and `workflows`. The old general worker
   consumes only `celery`, so `workflows` also loses coverage if the old
   template has no workflows worker.
3. For each lane losing coverage, run the [report](#maintenance-reports)
   in the refreshed environment. Replace `bulk` with the lane being retired
   (`agents`, `bulk` or `workflows`). Use the command for your runtime.

   ```sh
   # Process mode
   host_manage jobs status --report drained=bulk --since "$SWITCH_TIME" --layout-from "$ANGEE_ROOT/angee.yaml"
   # Docker
   host_manage jobs status --report drained=bulk --since "$SWITCH_TIME" --layout-from /angee.yaml
   ```

   Check for remaining producer routes, ready or unacknowledged work and
   active, reserved or scheduled deliveries. Wait for PENDING turns and
   dispatched READY steps in active runs stamped at or before the switch
   to be claimed or reserved again under the new routing. Steps count against both
   workflow and bulk lanes. A QUEUED bridge keeps its original occurrence
   on resend, so wait for a claim even if its update time advanced.
   Missing, malformed or offset-free occurrences make the sample incomplete.

   For mixed versions (exit 2) or missing evidence, manually check all
   priority lists with `LLEN`, Redis's `unacked` hash, `inspect reserved`,
   `inspect scheduled` and `inspect active` on every worker as well as
   the rows and producer settings above. Resolve gaps before retirement.
4. Keep fallback consumers while broker restoration and domain sweeps finish,
   then repeat the checks. Elapsed visibility time alone cannot prove a drain.
5. Revert the template first, then the code.
