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
| `celery-worker` | General prefork work on Celery's default `celery` queue, including jobs that require hard time limits. It excludes `control` and the optional dedicated workflow queue. |
| `celery-workflows` | Optional prefork capacity for [workflow executions and wakes](../workflows_celery/README.md). |
| `celery-queues` | Optional threads for extra queues such as long-lived bridge sessions. |

For a short transition on the prefork child's main thread,
[`defer_soft_time_limit()`](timeouts.py) records a Billiard soft limit and
delivers it when the outermost section exits. Keep network calls and waits
for other threads outside. Limit database work to the statements required
by the transition. Other signal handlers and threads keep their usual behavior.

Use [`enqueue_task`](enqueue.py) to send identifiers after commit. For short
recovery work, use `angee.jobs.autoconfig.control_queue(namespace)` for a
beat entry's `options.queue` during settings composition and `control_queue()`
for a runtime send. Keep the actual work on its execution queue. For example,
the checklist recovery task asks for per-model sweeps on the general worker.
The same split keeps message delivery and webform processing off control.

[Agent turn recovery](../agents/README.md#delivery-and-control) uses one
serialized `agents.sweep_turns` task for expiry and queue repair on control.
Inference stays on `celery-worker`. Keep control concurrency (two threads)
below the host's `CELERY_BROKER_POOL_LIMIT` (default ten) so acquisition has spare capacity.
Within `bounded_effects`, robust sends capture the phase deadline when registered,
make one attempt at commit and skip later sends after a failure. Use this only
where a durable record lets a later tick recover a missed send. Required sends
and ordinary callers keep the configured broker retry policy.

The stack sets `ANGEE_CONTROL_QUEUE=control` for all Python consumers when
it renders the control worker. With the setting empty, cancellation and
ordinary recovery use the default queue and the workflow tick follows
`ANGEE_WORKFLOW_QUEUE` if set. Keep the queue name in sync with the rendered
worker's `-Q` and the general worker's `-X`. Changing only the host setting
can leave messages without a consumer.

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

Follow the [graceful restart procedure](../../../docs/howto/getstarted.md#graceful-celery-restarts)
in both runtimes. Upgrade angee-operator to **v0.30.0 or later** before
re-rendering. Quiesce fully for the first switch because the old shutdown
rules still apply. Restart changed services through the operator. On
rollback apply the previous template, restart and verify the live definitions
before downgrading the operator. No database migration is required.
On Linux, [replacement children after a crash](../../../docs/stack.md#celery-worker-shutdown)
can die before the drain completes.

### Moving from embedded beat to standalone beat

Deploy only after #758 preserves beat's `expires` option and #759 supplies
Celery revision `0e500e09c40a`. Celery 5.6.3 can over-reserve after reconnect
with `--disable-prefetch` and run expired or revoked tasks waiting in the
threads pool (#10345, #11078). Budget memory and database connections for
two additional full-application processes per Celery stack.

Remove `control` from any extra queue list. Preview with
`angee --root "$ANGEE_ROOT" stack update --template --dry-run` and check the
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
