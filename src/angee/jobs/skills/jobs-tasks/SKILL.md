---
name: jobs-tasks
description: "Authors Celery work in an Angee addon: tasks.py with shared_task, enqueue_task on-commit dispatch, the DjangoTask base with provenance attribution, retries and task_time_budget, beat entries in autoconfig, queues, idempotency, tests. Use for 'add a task', 'background job', 'periodic', 'beat'."
---

# Jobs Tasks

Run `angee-design` first. A task is a thin entrypoint: it names a row and dispatches to a model or manager verb
that owns the state change. Reference examples are `src/angee/parties/tasks.py` (periodic, retrying, locked),
`src/angee/work/tasks.py` (periodic with `timestamp`) and `src/angee/messaging/delivery.py` (on-commit dispatch).

## Use when

- "Run `<verb>` in the background / after commit / on a worker."
- "Add a periodic / hourly / nightly job for `<addon>`."
- "Retry `<external call>` with backoff" or "give this task a time budget."
- "Add a dedicated queue for a long-lived session" (then also `integrate-bridges`).
- Not for workflow steps or agent sessions: `angee.workflows` and `angee.agents` own their own runners.

## Owners

| File or module | Owns | Reference |
|---|---|---|
| `<addon>/tasks.py` | `@shared_task(name="<label>.<verb>")` wrappers discovered by `autodiscover_tasks` | `refresh_handle_suggestions` in `src/angee/parties/tasks.py`, `wake_due_snoozes` in `src/angee/work/tasks.py` |
| `<addon>/autoconfig.py` | `CELERY_BEAT_SCHEDULE:append` entries for the addon's own task names | `SETTINGS` in `src/angee/parties/autoconfig.py` and `src/angee/work/autoconfig.py` |
| `angee.jobs.enqueue` | `enqueue_task`: on-commit send, `queue`, `expires`, `robust` | `src/angee/jobs/enqueue.py` |
| `angee.jobs.celery` | The one `Celery("angee")` app and autodiscovery; consumes provenance's optional `ANGEE_CELERY_TASK_CLASS`, otherwise Celery's native `DjangoTask` | `app` in `src/angee/jobs/celery.py` |
| `angee.jobs.signals` | The REBAC evaluator scope around every task body (Celery's `task_prerun`/`task_postrun`); a task that walks many records or readers opens a fresh `evaluator_scope()` per item | `open_evaluator_scope` in `src/angee/jobs/signals.py` |
| `angee.jobs.timeouts` | `task_time_budget`, `task_claim_lease`, the settlement reserve | `TASK_SETTLEMENT_RESERVE_SECONDS`, `task_time_budget`, `task_claim_lease` in `src/angee/jobs/timeouts.py` |
| `angee.base.locks` | `LockKey`, `task_lock` (try, or `blocking=True` to wait), `record_lock_key`, `task_locks_are_cross_process` | `task_lock` in `src/angee/base/locks.py` |
| `angee.jobs.scheduler` | `DatabaseScheduler`: code-declared schedule written to `PeriodicTask` rows, stale rows pruned | `src/angee/jobs/scheduler.py` |
| `angee.jobs.autoconfig` | Lane settings, Redis timeouts, publish retries, worker limits, prefetch, results and beat scheduler | `SETTINGS` and `settings` in `src/angee/jobs/autoconfig.py` |
| `angee.provenance.tasks.Task` | Attribution: a fresh `changeset(activity="system", change_reason="task.<name>")` per run | `src/angee/provenance/tasks.py`, `SETTINGS` in `src/angee/provenance/autoconfig.py` |
| `manage.py celery`, stack template | Django-loaded Celery CLI, standalone beat, general and control workers, optional queues | `Command` in `src/angee/jobs/management/commands/celery.py`, the `celery-{{ role }}` services in `templates/stacks/_shared/stack-body.yaml.jinja` |

## Reuse first

- Celery native: `shared_task(name=..., autoretry_for=, retry_backoff=, retry_kwargs=, expires=, time_limit=)`;
  the native fallback app base is `celery.contrib.django.task:DjangoTask` (`app` in `src/angee/jobs/celery.py`) — do not subclass it
  per addon.
- `enqueue_task` for every dispatch from Django code (`src/angee/jobs/enqueue.py`); `send_task` directly only
  inside the jobs addon.
- The verb the task calls: a manager or model method under `system_context(reason=...)` that owns the row lock,
  idempotency and state transition (`_refresh_handle_suggestions` in `src/angee/parties/tasks.py`, `wake_due_snoozes` in `src/angee/work/tasks.py`).
- `task_lock(LockKey(...))` for duplicate-work suppression around external IO (`task_lock` in `src/angee/base/locks.py`);
  `task_time_budget()` for any bounded executor (`src/angee/jobs/timeouts.py`).

## Steps

1. **Depend on jobs and name the task.** `pyproject.toml` `[project].dependencies` includes `"angee-jobs>=3,<4"` (transitively
   through `angee.integrate` for most capability addons). The task name is `"<label>.<verb>"`; keep it a
   constant when another module enqueues it (`src/angee/messaging/constants.py` → `DELIVER_MESSAGE_TASK`).
   **Owner rule:** the name is a wire contract; one constant, read by the task, the enqueue call and the beat
   entry ([Naming](../../../../../docs/backend/guidelines.md#naming)).

2. **Write `tasks.py`** (parties; the task is a wrapper over a manager verb):

   ```python
   from celery import shared_task
   from django.apps import apps
   from rebac import system_context
   from angee.base.locks import LockKey, task_lock

   @shared_task(name="parties.refresh_handle_suggestions",
                autoretry_for=(Exception,), retry_backoff=True, retry_kwargs={"max_retries": 3})
   def refresh_handle_suggestions(timestamp: int | None = None) -> int:
       del timestamp
       with task_lock(LockKey("parties", ("refresh_handle_suggestions",))) as acquired:
           if not acquired:
               return 0
           parties = apps.get_model("parties", "Party").objects
           with system_context(reason="parties.tasks.refresh_handle_suggestions"):
               return int(parties.reconcile_suggestions())
   ```

   Arguments are identifiers (`model_label`, `pk`, ids), never rows. `apps.get_model` keeps the module importable
   before app population. A periodic task accepts `timestamp: int | None = None`
   ([Task pitfalls](references/pitfalls.md) "Celery periodic tasks accept `timestamp`"). **Owner rule:** [Integration and worker contracts](../../../../../docs/backend/guidelines.md#integration-and-worker-contracts)
   "Task locks are advisory, row locks are authoritative":
   the verb owns persistence policy; the task owns only dispatch and the optional advisory lock.

3. **Dispatch with `enqueue_task`** (messaging; `queue_message_delivery` in `src/angee/messaging/delivery.py`):

   ```python
   with transaction.atomic():
       row = message.reserve_delivery()  # the row locks itself, decides eligibility and marks the lease
       if row is None:
           return False
       enqueue_task(DELIVER_MESSAGE_TASK,
                    kwargs={"model_label": row._meta.label_lower, "pk": row.pk, "external_id": row.external_id},
                    queue=celery_app.conf.task_default_queue, expires=DELIVERY_TASK_EXPIRES, robust=True)
   ```

   The send waits for the enclosing commit and is discarded with a rolled-back savepoint
   (`test_enqueue_task_waits_for_outer_commit`, `test_enqueue_task_discards_rolled_back_savepoint` in `src/angee/jobs/tests/test_jobs.py`). If the caller must observe a broker failure → leave `robust=False`
   (`test_enqueue_task_propagates_send_failure` in `src/angee/jobs/tests/test_jobs.py`). If a reconciler re-enqueues each tick → pass `expires=` of one tick
   (`enqueue_pending_discoveries` in `src/angee/integrate/scheduler.py`). **Owner rule:** `enqueue_task` is the one commit boundary
   ([stack](../../../../../docs/stack.md#backend), the Celery row); callers never call `send_task` or `.delay()`.

4. **Declare the schedule in `autoconfig.py`** (parties):

   ```python
   SETTINGS = {
       "CELERY_BEAT_SCHEDULE:append": {
           "parties.refresh_handle_suggestions": {"task": "parties.refresh_handle_suggestions", "schedule": 3600.0},
       },
   }
   ```

   `DatabaseScheduler` writes these into `PeriodicTask` rows at beat startup and deletes rows code no longer
   declares (`DatabaseScheduler.setup_schedule` in `src/angee/jobs/scheduler.py`). Rows retain run state and the enabled flag.
   Declare expiry with Celery's `options.expires`. The scheduler preserves relative and absolute expiry across reloads
   ([Celery in the stack](../../../../../docs/stack.md#backend)).
   **Owner rule:** code owns the schedule, the database owns run state; user-authored cadence is a workflow
   Trigger ([Autoconfig](../../../../../docs/composer.md#autoconfig), `DatabaseScheduler` in `src/angee/jobs/scheduler.py`).

5. **Budget time, choose the queue.** Worker limits are `CELERY_TASK_SOFT_TIME_LIMIT=840` / `CELERY_TASK_TIME_LIMIT=900`
   (`SETTINGS` in `src/angee/jobs/autoconfig.py`). Use [`task_time_budget()`](../../timeouts.py) to reserve settlement time
   as `sync_bridge` and [`CeleryScheduler.execution_limits`](../../../workflows_celery/delivery.py) do.
   For a persisted effect claim that must outlive both limits, use `task_claim_lease()` as
   [`claim_delivery`](../../../messaging/managers.py) does.
   Leave ordinary work unregistered for the default prefork queue. For a specialized
   [job kind](../../kinds.py), contribute exact names in `ANGEE_JOB_KINDS:append`
   from the owning addon. Let the [router](../../lanes.py) choose the lane at publication,
   including beat and retries. Keep explicit queues for delivery pins, live sessions and
   bulk overrides. Control tasks must bound work and waits because threads enforce no time
   limits. See [Jobs routing](../../README.md#workers-and-routing).
   Give live connections a dedicated `session_queue` on the owning implementation and use the
   [three-check wake loop](references/pitfalls.md) in `run_bridge_session` (`src/angee/integrate/tasks.py`).
   The stack runs those queues on the threads pool (`templates/stacks/_shared/stack-body.yaml.jinja`).
   **Owner rule:** the stack owns broker and worker topology. The addon owns per-task budgets
   ([stack](../../../../../docs/stack.md#backend), the Celery row).

6. **Make it idempotent.** A redelivered or duplicated task must converge: the verb locks the row
   (`lock_if_supported`), revalidates its state, and returns without writing when already done
   (`Message.reserve_delivery` in `src/angee/messaging/models.py`). Advisory `task_lock` is process-local on SQLite; derive liveness
   from it only when `task_locks_are_cross_process()` (`src/angee/base/locks.py`). **Owner rule:**
   [Put behavior on the owning object](../../../../../docs/guidelines.md#put-behavior-on-the-owning-object): the
   owning row or manager owns convergence, the task owns none.

7. **Attribution is inherited.** With provenance installed the app base is `angee.provenance.tasks:Task`
   (`SETTINGS` in `src/angee/provenance/autoconfig.py`), which opens a fresh `changeset(activity="system",
   change_reason="task.<name>", correlation_id=request.id)` around every run (`Task.__call__` in `src/angee/provenance/tasks.py`).
   A task body that runs as a logical pull opens its own nested `changeset(fresh=True, activity="pull", ...)`
   (`run_bridge_session_job` in `src/angee/integrate/session_runner.py`). **Owner rule:** the task class owns attribution; bodies
   never stamp `created_by`/`changed_by` themselves ([Changeset](../../../../../docs/glossary.md#backend)).

8. **Test the task.** Call the wrapper directly for its dispatch contract and the manager verb for behavior;
   prove dispatch with `monkeypatch.setattr("angee.jobs.enqueue.celery_app.send_task", ...)` inside
   `transaction.atomic()` (`test_enqueue_task_sends_named_task` in `src/angee/jobs/tests/test_jobs.py`). For attribution, run eagerly with
   `celery_app.task(name=..., lazy=False, shared=False)` and `.apply(task_id=..., throw=True)`
   (`test_celery_task_owns_attribution_and_correlation_on_success_and_failure` in `src/angee/provenance/tests/test_changesets.py`). The bare host sets `CELERY_BROKER_URL = "memory://"`
   (`tests/settings.py`). To verify routing use the `routed_tasks` fixture in `src/angee/jobs/testing.py`.
   It observes publication after routing. Capturing `send_task` stops before Celery chooses a queue.

## Do not

- `send_task`, `.delay()` or `.apply_async()` from addon code: `enqueue_task` owns the commit boundary (`src/angee/jobs/enqueue.py`; [stack](../../../../../docs/stack.md#backend), the Celery row).
- A per-addon `Celery()` app, task base class or `celery.py`: `angee.jobs.celery.app` owns the app and provenance owns its attribution task base (`src/angee/jobs/celery.py`; [composition owners](../../../../../docs/backend/guidelines.md#composition-owners)).
- Beat entries in `angee.jobs.autoconfig`, a schedule file or hand-made `PeriodicTask` rows: each addon appends its own names and `DatabaseScheduler` prunes the rest (`test_job_autoconfig_declares_celery_defaults_only`, `test_beat_database_schedule_is_owned_by_code` in `src/angee/jobs/tests/test_jobs.py`; [Autoconfig](../../../../../docs/composer.md#autoconfig)).
- Business rules, row locks held across network IO, or state transitions in the task body: the manager verb owns them ([Integration and worker contracts](../../../../../docs/backend/guidelines.md#integration-and-worker-contracts) "Task locks are advisory, row locks are authoritative"; [thin caller check](../../../../../AGENTS.md#architecture-gate)).
- Model instances or querysets as task arguments: identifiers only, resolved through `apps.get_model` (`wake_due_snoozes` in `src/angee/work/tasks.py`; [Django-native rule](../../../../../docs/backend/guidelines.md#django-native-rule)).
- A long-lived task on the default prefork queue: the global limit kills it and it starves the pool (`LiveBridgeImpl.start_live` in `src/angee/integrate/impl.py`; [Task pitfalls](references/pitfalls.md) "A long-lived Celery task needs the three-check wake loop").
- A DB trigger, cron or second scheduler to maintain rows: one supervised `celery-beat` service per stack ([stack](../../../../../docs/stack.md#backend), the Celery row; the `celery-{{ role }}` services in `templates/stacks/_shared/stack-body.yaml.jinja`; [Models, queries, and resources](../../../../../docs/backend/guidelines.md#models-queries-and-resources)).
- `settings.CELERY_*` reads at module import in `tasks.py` or `autoconfig.py`: settings merge runs before apps are ready ([Autoconfig](../../../../../docs/composer.md#autoconfig)).

## Verify

Done means: the task imports under the bare host, its name appears in `celery_app.tasks` after autodiscovery,
the dispatch test proves on-commit send with the expected `queue`/`expires`, the beat entry names the task
(`test_job_kinds_register_exact_tasks_without_pinning_periodic_queues` in `tests/test_settings.py`), and the manager verb's own tests cover convergence.

- In a lane (jj workspace: no host, database or JS install): focused pytest (`src/angee/jobs/tests/test_jobs.py`, the addon's
  task tests), ruff and mypy on touched files, `tests/test_layering.py` —
  [Python and composition contracts](../../../../../docs/checks.md#python-and-composition-contracts).
- Only on integrated `src`: the composed host boot, a whole-application restart after a dependency change, and
  the operator-started `celery-beat` log showing beat installing the entry (never start a
  worker by hand) — [composition and schema](../../../../../docs/checks.md#composition-and-schema),
  [Run from the root](../../../../../AGENTS.md#run-from-the-root).
- Loop: `.agents/skills/slice/SKILL.md`. An eager `.apply()` proves attribution. Verify publication through the router
  and check real worker subscriptions and limits ([what CI actually runs](../../../../../docs/checks.md#what-ci-actually-runs)).

## Pitfalls

- A renamed task leaves a `PeriodicTask` row firing a missing name until beat restarts and prunes it (`DatabaseScheduler.setup_schedule` in `src/angee/jobs/scheduler.py`).
- Postgres advisory locks are connection-scoped; a reconnect drops them under a running task, so a long loop re-checks the lock ([Task pitfalls](references/pitfalls.md) "A long-lived Celery task needs the three-check wake loop", `task_locks_are_cross_process` in `src/angee/base/locks.py`).
- `enqueue_task` copies `kwargs` at call time; a later mutation of the dict does not reach the task (`test_enqueue_task_waits_for_outer_commit` in `src/angee/jobs/tests/test_jobs.py`).
- A static beat tick calls without `timestamp`; a wrapper that requires it breaks under beat ([Task pitfalls](references/pitfalls.md) "Celery periodic tasks accept `timestamp`").
- Keep exactly one `celery-beat` because beat has no leader lock (the `celery-{{ role }}` services in `templates/stacks/_shared/stack-body.yaml.jinja`; [stack](../../../../../docs/stack.md#backend), the Celery row).

## Read next

- [Task pitfalls](references/pitfalls.md)
- [Stack: backend](../../../../../docs/stack.md#backend) Celery row, [Integration and worker contracts](../../../../../docs/backend/guidelines.md#integration-and-worker-contracts)
- [Autoconfig](../../../../../docs/composer.md#autoconfig), [Persistence primitives](../../../../../docs/backend/guidelines.md#persistence-primitives)
- Skills: `angee-models` (the verb), `integrate-bridges` (bridge schedulers and live sessions), `angee-runtime`, `angee-tests`, `slice`

## Sources

<!--
Docs: docs/stack.md #backend (Celery, channels, django-environ rows), #stack-serve-mode; docs/backend/guidelines.md sections Django-Native Rule, Composition owners, Integrations and workers, Persistence primitives, Naming (cited by anchor and bullet title); docs/composer.md #autoconfig; docs/checks.md #python-and-composition-contracts, #composition-and-schema, #browser-verification, #what-ci-actually-runs; docs/guidelines.md #put-behavior-on-the-owning-object; AGENTS.md (Run From The Root, Architecture Gate).
Code: src/angee/jobs/{__init__.py,apps.py,pyproject.toml,autoconfig.py,celery.py,enqueue.py,scheduler.py,timeouts.py,management/commands/celery.py}; src/angee/base/locks.py;
src/angee/provenance/{tasks.py,autoconfig.py}; src/angee/parties/{tasks.py,autoconfig.py}; src/angee/work/{tasks.py,autoconfig.py}; src/angee/messaging/{tasks.py,delivery.py,autoconfig.py};
src/angee/workflows_celery/tasks.py; src/angee/integrate/{tasks.py,scheduler.py,constants.py,impl.py,session_runner.py};
src/angee/jobs/tests/test_jobs.py; src/angee/provenance/tests/test_changesets.py; tests/settings.py; templates/stacks/_shared/stack-body.yaml.jinja.
-->
