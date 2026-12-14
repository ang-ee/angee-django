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

## Turn execution and recovery

Each session runs one turn at a time. [Claim and settlement](models.py) check
the attempt number, private token and current service user's write access.
The [worker](sessions.py) freezes each update when the runtime emits it.
It can save deeply nested tool output in a progress flush or with the answer.
If a database acknowledgement is lost, the worker checks any saved overlap
before appending the remaining updates. It can retry saving the result
within the task's time reserve without repeating inference or tool calls.
On PostgreSQL, each settlement attempt uses
[`angee.base.transactions.database_timeout`](../base/transactions.py) to
limit statement duration and lock waits within the transaction.

If an update cannot be frozen, the worker keeps earlier pending updates and
fails the turn. A runtime cannot turn a rejected write into a successful
reply by catching the error. Returning while a flush is still in progress
also fails the turn, leaving the in-flight write to its original writer.

The last updates, answer, usage and session state commit together. A separate
status notification lets ACP clients read the result even if the channel
cannot encode a progress event. If the database rejects the content, the
worker records the failure with valid integer usage counters and releases
the session for the next turn.

### Stop and acknowledgement

Stop cancels a pending or parked turn immediately. A running turn becomes
`STOPPING` and keeps its slot. The session stays running unless Close also
closes it. Close cancels the waiting queue and never dispatches. Stop bounds
the current claim to the earlier of its existing deadline and 60 seconds from
the request. Repeating Stop for the same turn cannot extend that deadline.
A delayed session-only Stop can still select a successor.

The worker observes Stop at its next progress flush. A live acknowledgement
settles the turn as canceled with verified updates and confirmed usage, leaving
the answer and replay history alone. An already committed result stands.
Each claim starts with a database deadline set from the worker limits and the
settlement reserve (930 seconds with the defaults). Append and settlement
check database time again after locking. Late writes are refused.

The deadline limits claim validity. The slot is released when acknowledgement
or expiry commits. An unresponsive runner can continue until it reaches a
checkpoint or a worker limit. A tool may already have made changes. Expiry
and upgrade can leave open calls without a result. Check their effects before
retrying. Wait for active turns to end before deleting a turn, session or agent.

Deleting the creator clears their attribution and keeps the session and its
turns. If a claim holds the session lock, deletion waits for it to commit.
[Turn transitions](models.py) save the lease, Stop deadline or expiry
diagnostic with the new state. This keeps PostgreSQL from rechecking an
unchanged creator reference while deletion holds the user row.

### Delivery and control

Every public queue operation reserves at most the final pending head under
the session lock. `agents.run_session(session_id, turn_id)` runs on the general
worker and verifies the named head. A duplicated or delayed delivery cannot
claim a successor. A legacy delivery with just the session id can still claim
the head. A broker error leaves the committed post and its reservation intact.

Every 15 seconds [agents.sweep_turns](tasks.py) runs on control. It fails
expired running turns and cancels expired stopping turns without running
inference again. It also resends eligible ordinary heads that lack a
reservation or whose reservation is at least 60 seconds old. A workflow
turn retains `dispatch_expires` on every send. Only [its step](../workflows_agents/README.md#conversations)
renews that window. A lost workflow wake leaves the record watch latched for
the workflow tick. ACP reloads pending rows under the viewer's permissions
on resume, before advancing brackets and every 30 seconds. A deleted turn
ends its waiter or bracket. Loss of read access detaches the session.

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
attempted head keeps its stamp. Other ordinary heads remain due for repair,
which has an independent budget.

One statement or publish already in flight can outlast each budget. Allow
about 17 seconds for both phases **if** a single publish takes at most about
4.2 seconds and database setup and transaction completion are prompt. Socket
timeouts apply per operation. The guard cannot interrupt a slow connection,
a settings query before the limit takes effect, native commit or rollback,
or the task lock outside the phases. Measure actual durations. Overlapping
ticks skip a held task lock.

## Coordinated upgrade (4b)

Existing Agents hosts need a forward-only maintenance window. Old workers
cannot read the new state, satisfy the claim check or accept new deliveries.
Fresh installations use their initial history. Existing hosts must already
run the 4a turn fence (`attempt` and `claim_token`) and the [Jobs control
worker and standalone beat](../jobs/README.md#upgrading-a-stack), including
their beat-expiry and broker-timeout prerequisites. Complete that rollout
separately. A running process-compose supervisor cannot load newly rendered
services. **4b needs no stack template re-render.**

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
| [W1 watches](../workflows_agents/compose_migrations/workflows/turn_stopping_watches.py), bridge hosts only | `runtime/workflows/migrations/` | M3 and the previous workflows leaf |

Keep the transactions separate. M1 adds four nullable columns.
M2 classifies orphaned running turns in batches of 1,000
and sets stranded running sessions to error. M3 drops the old unique index
and holds `ACCESS EXCLUSIVE` through all four table scans for uniqueness,
the check and both partial indexes. W1 looks up settled turns per waiting
watch and restores pending workflow delivery windows. An unreadable deadline
expires immediately.

### Maintenance window

0. **Rehearse before scheduling.** On a production-sized copy, time all of
   steps 1–9, including the snapshot, full M3 transaction, analysis, hooks,
   verification and restarts. Rehearse both recovery procedures. Confirm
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
   # Verify or install the pinned M1–M3 and, on bridge hosts, W1 here.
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
   check and the expected M1 → M2 → M3 → W1 plan (omit W1 without the
   bridge). Stop for unexpected operations. Only the operator's `provision`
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

6. **Verify before activation.** Inspect every result. A successful command can still return a false
   `ok`. Require all ten checks true. Bridge hosts must have the turn content
   type and numeric watch and governance counts. On failure use pre-activation
   recovery.

   ```sh
   host_psql -f - < "$VERIFY_SQL"
   ```

7. **Activation barrier.** Record `SELECT now()` immediately before starting
   control. It can consume queued work before beat publishes. From here the
   broker and database must move forward together. Confirm each service
   starts successfully with `angee --root "$ANGEE_ROOT" service list` before
   proceeding. In steps 7–9 use `start` for process mode and unchanged Docker
   containers. **For each changed Docker image or configuration substitute
   `restart` for `start` in place**, for example
   `angee --root "$ANGEE_ROOT" restart celery-control`. This recreates just
   that service. Docker `start` would reuse the old container.

   ```sh
   host_psql -c 'SELECT now()'
   angee --root "$ANGEE_ROOT" start celery-control
   angee --root "$ANGEE_ROOT" start celery-beat
   ```

8. Start the general worker, then each additional worker present.

   ```sh
   angee --root "$ANGEE_ROOT" start celery-worker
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
   repeat the backlog query until ordinary unstamped and aged heads both
   reach zero. Governed heads have their own deadlines. The zero-claims check
   applies only before activation.

### Recovery before step 7

For an environmental failure such as a stray connection, remove the cause
and repeat from step 5 with services stopped. M2 and W1 are idempotent.

For a release defect requiring 4a, keep all services stopped. Check the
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

Fix forward. If disaster recovery requires the snapshot, treat it as an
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
4. Restore the step-4 snapshot and redeploy and verify 4a as above.
5. **Before any worker starts**, use 4a Stop, Close and workflow cancellation
   to exclude all executed or ambiguous work. Run the 4a disposition above
   and rebuild deliveries only for verified eligible heads.
6. Resume in the order of steps 7–9. Never restore the quarantined broker DB to the live index.
