# Data health on a running stack

Procedures and pitfalls for operating a populated stack: shell work against its
database, planner statistics, large data upgrades, slow reads and a refused
provision. Schema-change statistics and migration authoring stay in the skill's
migrations reference; commands and their execution root are in
[Composition and schema](../../../../docs/checks.md#composition-and-schema). Every
note written about a stack holds counts and timings only: no names, addresses,
record ids, message text or host names.

## A shell on a running stack

- **Run from the stack root with the stack's interpreter**,
  `uv run --no-sync python -u manage.py shell < <script>`; `-u` prints as the
  script runs instead of at exit. Never `uv sync` the stack's environment while it
  runs.
- **A shell does not inherit the service environment.** The operator injects each
  service's `env` from `angee.yaml` (the template's `python-runtime` block sets
  `CELERY_BROKER_URL`, `REDIS_URL` and the operator endpoints there). Code that
  enqueues a task from the shell falls back to Celery's default broker and fails
  to connect; export the value the services get from the stack's `angee.yaml`
  for that shell.
- **Read as the person, inside an evaluator scope.** Wrap a measurement in
  `rebac.actor_context(<user>)` and `rebac.evaluator_scope()`: GraphQL opens one
  scope per operation (`RebacExtension`) and the jobs addon one per task
  (`open_evaluator_scope` in `src/angee/jobs/signals.py`). Outside a scope the
  engine keeps every permission arm by contract, so a bare `count()` overstates
  what a page pays. A superuser pays the full scope too: Angee runs with
  `REBAC_SUPERUSER_BYPASS=False` ([REBAC](../../../../docs/backend/guidelines.md#rebac)).
- **Unmerged code does not run against the stack by `PYTHONPATH`.** The composition
  receipt digests every addon's source location, so a swapped path makes serving
  verification refuse with `Generated composition is absent, interrupted or stale;
  run compose`. Run unmerged code in a workspace test host
  ([Isolated addon test hosts](../../../../docs/checks.md#isolated-addon-test-hosts));
  on the stack, measure once the code reaches its slot and the operator restarted.

## Planner statistics

- **Check statistics before blaming SQL shape.** A bulk import, a restore or a
  backfill leaves PostgreSQL's estimates behind: an estimate orders of magnitude
  under the real row count turns hash joins into nested loops and millisecond reads
  into minutes. Read `pg_stat_user_tables` (`n_live_tup`, `n_mod_since_analyze`,
  `last_analyze`, `last_autoanalyze`) and `pg_stats` for the columns a slow
  statement filters on.
- **Autovacuum does not always notice.** It analyzes a table once the rows changed
  since its last analysis pass a fraction of the table; a statistics reset
  (`pg_stat_reset`, or counters that start over after a restore) forgets the
  changes already made, and a column filled by an update keeps its old null
  fraction until the next analysis. Analyze the large tables explicitly after
  every restore, bulk import and backfill:
  `uv run --no-sync python manage.py dbshell -- -c 'VACUUM (ANALYZE) <table>, <table>;'`.
  `VACUUM` also sets the visibility map that index-only scans need.

## Large data upgrades

What a data-upgrade template is, how it is pinned and when a data step comes as a
pair with a schema step are in
[Project migration history](../../../../docs/composer.md#project-migration-history);
the addon's CHANGELOG entry names each template to copy, in order. On a populated
host:

1. **Measure first, read-only.** Count the rows the upgrade writes (for example the
   rows whose new column is still empty) and what a reader sees before it, as that
   reader (above).
2. **Check disk headroom.** Every written row is a new tuple in every index of its
   table, and the write-ahead log grows with it until a checkpoint recycles it. Free
   space of a few times the touched tables' size, including their indexes, before
   starting; a full disk stops PostgreSQL mid-batch. Guard the run with the
   free-space check in the skill's backups reference.
3. **Back up** and verify the dump, as the skill's backups reference describes.
4. **Copy and pin every template the entry names.** Read the label's current leaf
   with `uv run --no-sync python manage.py showmigrations <label>`, then run
   `uv run --no-sync python manage.py makemigrations --check --dry-run`.
5. **Migrate in a quiet period**, the label to the copied migration:
   `uv run --no-sync python manage.py migrate <label> <next>_<name>`. A batched,
   non-atomic template resumes when rerun after an interruption.
6. **Analyze the touched tables** (`VACUUM (ANALYZE)`, above), then rerun the
   measurement: the counts it targets reach zero and the reader sees what the
   upgrade promised.
7. **Keep the copied migration** where the host keeps its history: committed in the
   stack's repository where `runtime/<label>/migrations/` is tracked, otherwise on
   the host itself.

## A slow page

1. **Find the statement.** Web processes cancel a statement after
   `ANGEE_WEB_STATEMENT_TIMEOUT` ([stack](../../../../docs/stack.md)); the
   PostgreSQL log records `canceling statement due to statement timeout` with the
   statement beside it. The stack's own server writes it to its `postgres` service
   log (`angee --root "$ANGEE_ROOT" logs postgres`); an external server keeps its own.
2. **Reproduce it as the user**, inside an evaluator scope (above): run the page's
   GraphQL document through the composed schema, or the queryset its resolver builds,
   and capture the SQL with Django's `connection.execute_wrapper`.
3. **Explain it** with `EXPLAIN (ANALYZE, BUFFERS)` under a session
   `statement_timeout`, rank nodes by inclusive time, and compare estimated with
   actual rows. A statement with many common table expressions: explain each prefix
   and find the first one whose actual rows explode (a join fanning one row per
   message out to every message of its thread, a correlated `OR` probing no index).
4. **Measure fairly.** Alternate before and after runs, with no test suite loading
   the same machine; a shared machine swings timings several times over.
5. **Fix at the owner.** A query shape belongs to the read's owner, a scope
   compilation to django-zed-rebac, a missing index to the model's `Meta`: report it
   there ([architecture gate](../../../../AGENTS.md#architecture-gate)). An
   in-process patch is a measurement only, never a fix, and must mirror the
   candidate code exactly: a failing patched path can read as a speedup.

## A refused provision

- **`native migration history does not match composed models: <label>: <operation>`**
  stops `compose` or `provision` when a model changed and the host's history has no
  migration for it. A stack whose chain has a `makemigrations` job authors it itself;
  any other host runs `uv run --no-sync python manage.py makemigrations <label>...`
  at the stack root, reviews and commits the files, then restarts through the
  operator (`angee --root "$ANGEE_ROOT" job run deps --chained-restart`).
