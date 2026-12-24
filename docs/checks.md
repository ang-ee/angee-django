# Development Checks

This guide owns verification selection, evidence reuse, commands and execution
context. The [backend](backend/guidelines.md) and [frontend](frontend/guidelines.md) guides own
what behavior needs coverage; manifests and CI own the executable scripts.
Do not weaken a failing check or claim a check ran when its environment was absent.

## Verification Policy

Read the owning code, the diff and existing evidence first. Use reasoning to
identify which behavior can change and which check can expose a defect there.
The command inventories in this guide and the artifact skills are available
checks, not a checklist to execute for every task.

- **Before and during implementation:** no automatic baseline suite. Run a
  focused check only to answer a concrete unresolved question or reproduce a
  failure that inspection cannot settle. Finish the owner changes and caller
  migrations before consolidated verification.
- **Final verification:** one owner runs the affected checks once, carrying
  forward valid results. Select by changed behavior and dependency reach using
  the native affected-check tooling below. Changes affecting every composed area
  require the full relevant Python suite; use the full relevant suite when
  shared impact cannot be bounded. An addon-local change does not by itself
  require retesting the foundation or unrelated addons.
- **Reuse:** a result remains valid when the code and dependency closure it
  exercised, check configuration and relevant environment are unchanged. A new
  commit hash, rebase, merge, handoff or reviewer is not itself an invalidation.
  Inspect intervening changes and rerun only the checks whose evidence they
  invalidate. After a failure, diagnose its cause before selecting the next run.
- **Coordination and review:** assign each required check one execution owner
  and share its result in the existing task note or report. Builders,
  coordinators and reviewers consume that evidence. Reviewers independently
  inspect code and results; additional execution must resolve a concrete finding
  or evidence gap. Integration needs checks for newly introduced interactions,
  not automatic repetition of every lane's checks.
- **Isolation:** changes to collection, test-model registration or shared
  fixtures require affected modules to pass alone and with relevant peers.
  A broad pass can hide a registry leak; an assertion-only edit does not require
  this extra isolation run without evidence of that risk.

Before a run or rerun, state briefly what question it answers and why existing
evidence does not answer it; use the current task update, not a separate audit.
Keep results attributable to their tested inputs, command and environment.
Required CI and applicable migration, authorization and browser checks remain
delivery gates. Local success does not establish hosted CI success. Report
missing evidence and its limitation; do not launch duplicate local runs merely
because CI, publication or a handoff is pending.

## Choose The Working Directory

A **framework source root** contains this repository's `pyproject.toml`,
`packages/`, and `tests/`. A **stack root** contains the controlling `angee.yaml`
and the rendered host's `manage.py`. They are different directories in a
materialized workspace. Resolve `angee_root` with the
[workspace skill](../.agents/skills/angee-workspace/SKILL.md#resolve-the-controlling-stack-root).
Never initialize a stack under a source checkout.

Use the environment's `uv` and the repository's locked Python dependencies.
Use the owning stack's existing JS install for materialized source slots;
never `pnpm install` inside a slot or a nested package. A standalone CI checkout
installs its own repository workspace instead. Ordinary JS installation uses
`pnpm install --frozen-lockfile`. Author dependency changes with native
`pnpm install --lockfile-only --no-frozen-lockfile` at that same owner before
installing. Fresh stacks author an absent lock once; existing lock drift fails.
Instance frontend jobs keep their lock on the mounted project through pnpm
`--lockfile-dir /opt/angee-project`; pnpm owns the resulting modules/store layout
and package-local links. When intentionally changing instance workspace
membership, run native lock authoring in its declared image/workspace environment
with that same flag, then retain the project lock. Verification must not silently
change manifests or lockfiles.

A change that adds or edits a web fragment's or a package's `package.json` carries
this repository's own `pnpm-lock.yaml` change with it. A stack's lock is a
different file and does not prove it: author the repository's lock in a clean
clone of the repository, never in a stack slot, and confirm
`pnpm install --frozen-lockfile --lockfile-only` accepts it there before
handing the change over.

To lock a newer release that a requirement already admits, run
`uv lock --refresh --upgrade-package <pkg>`; `--refresh-package <pkg>` refreshes
uv's cache but keeps a locked version the requirement still accepts. Right after
an upload, uv may not see the new release for a few minutes; retry, or add
`--no-cache`.

Commands below using `python -m` invoke the selected environment's modules; this
is a portable convention, not a claim that ordinary tool entrypoints are broken.
The pnpm examples disable automatic dependency installation during scripts.
Missing dependencies should be installed explicitly at their owning root.

## Python And Composition Contracts

Run from the **framework source root**, using the supported Python version and
locked dependencies from `pyproject.toml`/`uv.lock`:

| Scope | Command |
|---|---|
| Focused shared Python test | `uv run --locked python -m pytest -q tests/<test_file>.py` |
| Addon host: an addon's own tests on the host the composer generates from its dependency closure; pytest arguments follow | `uv run --locked python -m angee.base.testing.host angee.<addon> [./tests/<test_file>.py]` |
| Parent access point/scope/full-policy equivalence for every declared verb and the SQLite production SQL width budget | `python -m angee.base.testing.host angee.extraction ./tests/test_parent_reads.py` |
| Populated parent-link upgrade across all eight templates, migration drift, lineage and deterministic policy output in an isolated composed host | `python -m pytest -q tests/test_parent_link_migrations.py` |
| Populated chatter-kind upgrade and reversal, preserving source links and thread identity in native project history | `python -m pytest -q tests/test_chatter_kind_migrations.py` |
| Populated message-family access-parent backfill, its refusal and resumption in native project history | `python -m pytest -q tests/test_parent_backfill_migrations.py` |
| Declaration pre-flight in a lane: the addon host's system checks only, with no database and no tests, including the `resources` check of every declared row (workflows among them) as its load would refuse it; an addon without tests may run it, and `--app` adds roots | `uv run --locked python -m angee.base.testing.host <addon> [--app <root>] --checks-only` |
| Framework test plan for an exact checkout comparison | `uv run --locked python scripts/changed_path_selection.py framework --base <base-sha> --head <checkout-sha>` |
| Full framework test plan, including every declared addon host | `uv run --locked python scripts/changed_path_selection.py framework` |
| Consumer selection, from its source slot and installed test environment | `python <framework-slot>/scripts/changed_path_selection.py pytest --base <base-sha> --head <checkout-sha> -- -q` |
| PostgreSQL timing map refresh: merge measurements from a green full execution on main with timing artifacts (needs `gh` signed in) | `uv run --locked python scripts/postgres_durations.py <run-id>` |
| Full shared SQLite suite: shared foundation/composition changes with suite-wide or unbounded impact | `env -u DATABASE_URL uv run --locked python -m pytest -q -n auto --dist loadfile --durations=25` |
| Randomized parallel isolation proof | `uv run --locked python -m pytest -q -n auto --dist loadfile -p randomly --randomly-seed=137 --durations=25` |
| Message template CPU-time bounds, skipped otherwise since they depend on the machine and its load: run whenever `src/angee/messaging_templates/` changes and at integration, serially, and report the times with the load | `ANGEE_TIMED_TESTS=1 env -u DATABASE_URL uv run --locked python -m angee.base.testing.host angee.messaging_templates -q -s -n 0 ./tests/test_messaging_templates_render.py ./tests/test_messaging_templates_console.py` |
| Message template mutations: drop or widen each rule that keeps a value text, and see that the value properties fail on generated examples alone where the mutation is a real break; run when those rules or their generator change, in a slot whose addon holds no uncommitted change (it restores the files) | `env -u DATABASE_URL uv run --locked python scripts/messaging_templates_mutations.py` |
| Message templates console story fixture (`src/angee/messaging_templates/web/src/fixtures.recorded.json`), recorded from the test host: the test fails when the server's rows, words or schema drift from it; re-record it with the variable whenever they change, and review its diff. The recording and its check are SQLite's: a PostgreSQL host offers the `similar` and `notSimilar` filters on string fields, so the test skips there | `ANGEE_RECORD_FIXTURES=1 env -u DATABASE_URL uv run --locked python -m angee.base.testing.host angee.messaging_templates -q ./tests/test_messaging_templates_console_fixture.py` |
| Messaging composer story fixture (`src/angee/messaging/web/src/compose.fixtures.recorded.json`), recorded from the test host through the page's own documents: the test fails when the server's answers, words or schema drift from it; re-record it with the variable whenever they or a document of the page change, and review its diff; the recording and its check are SQLite's, and the module skips on PostgreSQL | `ANGEE_RECORD_FIXTURES=1 env -u DATABASE_URL uv run --locked python -m angee.base.testing.host angee.messaging -q ./tests/test_messaging_compose_console_fixture.py` |
| ACP socket fixtures for [web replay](../src/angee/agents/web/src/acp-wire.test.ts). Omit the flag to check byte identity. Review the recorded changes before accepting a protocol change. | `ANGEE_ACP_WIRE_UPDATE=1 env -u DATABASE_URL uv run --locked python -m angee.base.testing.host angee.agents_runtime_pydantic -q ./tests/test_agents_acp.py ./tests/test_acp_wire.py` |
| Python lint | `uv run --locked python -m ruff check . --no-cache` |
| Python import boundaries | `uv run --locked lint-imports` |
| Python types | `PYTHONPATH=src uv run --locked python -m mypy src` |
| Dead-code review | `uv run --locked python -m vulture` |

The selector plans from the installed addon graph, so run it through the
environment of the checkout it compares: a different checkout's environment
installs its own editable code and gives false verdicts.

The [parent-read check](../src/angee/extraction/tests/test_parent_reads.py) keeps the native full policy as its oracle for
ordinary queries and bounded parent proofs. Its fixture uses two record types and six actor seats;
add installed roots with the host's `--app` option to measure a wider composition.
`test_production_read_width_budget` checks unbounded production reads and
explicitly bounded parent reads against 120,000 SQL characters. Unbounded parent
reads also retain native-policy equivalence. It writes the parent access types' native/production lengths
to `.test-hosts/parent/widths.json`. Use the selected interpreter directly when a
workspace deliberately pins an engine build outside the lockfile; do not resync
that environment while checking it.

Mypy loads native compiler and addon-owned plugins through the declared Python
installation and its configured source roots. `mypy_path` controls static
resolution, not runtime imports. Use the owning CI invocation and typing settings;
do not introduce a source-model append, generated stub directory or parallel
model registry to make a missing native type visible. The composed typing host
is isolated from the running stack and pytest's bare source-model settings.

Projects author data upgrades as ordinary Django migrations with explicit
dependencies, historical models and the schema editor's database alias, copying an
addon's migration template from `compose_migrations/<app_label>/` and pinning their
own dependencies ([project migration history](composer.md#project-migration-history)).
Compose preserves those files. Ruff and mypy check templates like any source. A
template's test adds the legacy schema to a `ProjectState` derived from the
installed models and to the table, then applies and unapplies the template's
`Migration` through Django's `MigrationExecutor`, so its callables run on
historical models; fixtures and assertions may use live models (the
[address-book template test](../src/angee/parties/tests/test_parties_addressbook_upgrade.py)). A
rename test freezes its legacy fields and options from the pre-rename source
revision, including generated history models; never derive that baseline by
reversing the templates under test. The [parent-link test](../tests/native_parent_link_migrations.py)
checks every renamed column with non-null data and preserves PostgreSQL table
and index identities across the upgrade. A
template that removes storage is also copied into a project's own history
([`src/angee/base/testing/migrations.py`](../src/angee/base/testing/migrations.py)) and migrated on rows that
hold data, so the drop guard judges it as `migrate` does; a copy without its
declarations is refused there.
The [native-history tests](../tests/test_native_initial_history.py)
cover initial authoring, project data operations and preservation across rebuilds;
the [migration-policy tests](../tests/test_runtime_migrations.py) cover Resources'
retirement policy and the native drop guard. Retire a template after its
upgrade cutoff and preserve Python imports still required by retained migration
history.

Framework import boundaries are `[tool.importlinter]` contracts in
[`pyproject.toml`](../pyproject.toml), checked by `lint-imports`.
[`tests/test_layering.py`](../tests/test_layering.py) guards the runtime import
closures a static graph cannot see and optional state-field declarations.
[`tests/test_rebac_boundary.py`](../tests/test_rebac_boundary.py) scans framework
and example production sources for new or stale [REBAC sites](../tests/rebac_boundary/)
and enforces the single grant writer. Both guards run in the source quality job
with the pytest-django plugin and conftest loading disabled. The
[Database routing rule](backend/guidelines.md#rules) is a system check: base's
`angee.E050` refuses any `DATABASE_ROUTERS`
([`tests/test_base_checks.py`](../tests/test_base_checks.py)).

The [parent access permission checks](backend/guidelines.md#rebac) enforce closed verb
names on parent access models (`angee.E055`) and prove the effective composed policy agrees
with its parent, direct and conditional decomposition (`angee.E056`). Run
`python -m pytest tests/test_permission_policy.py -q -p no:randomly` for their
database-free declarations and composition coverage.

`angee.E057` refuses generic access parents without a matching explicit
`RecordRefMixin.record_ref_name` or a named `parent_copy_source()`. Thread-bound,
tag and extraction copies name the owner that binds their authority; their
distinct target/evidence references keep their own lifecycle policy.

`angee.E058` validates canonical model reference allow-lists against composed
source policy, including when Django supplies a database during migration checks.
It never reads stored policy; runtime admission validates synced overrides.
`angee.E059` validates trusted workflow reference maps in resource declarations
and stored workflow/version rows (the latter with `--database default`). See
[reference admission](../src/angee/workflows/README.md#reference-admission).

The [workflow package proof](../tests/test_packaging.py) runs in the Python
quality job. It installs the locked workflow wheel closure without dev groups,
checks which distributions and modules are present, and composes a
workflow-only host that executes, retries, wakes, and cancels with a recording
scheduler. It uses a temporary environment and needs native uv access to the
locked dependencies.

Core workflow tests exercise committed scheduler identifiers. The
[workflow Celery suite](../src/angee/workflows_celery/pytest.ini) verifies
native discovery, routing, broker failure, and delivery recovery on an
explicitly activated host. Run it from the framework source root with
`uv run --locked python -m angee.base.testing.host angee.workflows_celery`.
The [worker publication test](../src/angee/workflows_celery/tests/test_workflows_celery_worker_publication.py)
uses `ANGEE_TEST_CHANNEL_REDIS_URL` for its cross-process channel check.

The PostgreSQL lane in [reusable checks](../.github/workflows/reusable-checks.yml)
covers workflow definition, publication, execution,
[settlement recovery](../src/angee/workflows/tests/test_workflows_fix_round.py), authorization, concurrency,
test-harness and composed-consumer contracts, plus decision
[lifecycle](../src/angee/decisions/tests/test_decisions_lifecycle.py) and
[concurrency](../src/angee/decisions/tests/test_decisions_concurrency.py), and the
[checklist status rule](../src/angee/checklists/tests/test_checklists.py), whose derived input has a
PostgreSQL branch. This named file selection
also covers [review waiters](../src/angee/workflows/tests/test_workflows_review.py), their
[locking races](../src/angee/workflows/tests/test_workflows_review_concurrency.py),
[execution links](../src/angee/workflows/tests/test_workflows_review_graphql.py), and
[inbox predicates](../src/angee/decisions/tests/test_decisions_inbox.py),
[committed timeline waits and inherited timeline subscriptions](../src/angee/timeline/tests/test_timeline_workflows.py),
[timeline stream authorization](../src/angee/timeline/tests/test_timeline_subscriptions.py),
[schedule trigger capture races](../src/angee/workflows/tests/test_workflows_schedule_concurrency.py), plus the
[agent session loop](../src/angee/agents/tests/test_agent_sessions.py) and its
[locking races](../src/angee/agents/tests/test_agent_sessions_concurrency.py), plus
[connection discovery races](../src/angee/integrate/tests/test_integrate_discovery_concurrency.py),
[cross-addon reply and inbound joins](../tests/test_framework_integration.py),
[delivery contracts with their sweep, claim-fence and held-action
races](../tests/test_composed_messaging.py), and the
[comment reply workflow and scheduling races](../tests/test_composed_workflows.py). The selection
also runs every remaining PostgreSQL-only contract: row locks, hierarchy, IAM,
[OIDC disconnect admission under the user lock](../src/angee/iam_integrate_oidc/tests/test_oidc.py),
knowledge, [pgvector and autovacuum test-database readiness](../tests/test_postgresql_extensions.py),
the test settings' [JIT-off sessions](../tests/test_postgresql_jit.py),
[prepared statements](../src/angee/server/tests/test_prepared_statements.py) through the deployment settings
(nothing prepared while off; while on, a repeated read prepared with a generic plan, the
per-connection cap, permission checks and a foreign-key column added by the schema editor),
messaging with its [channel owner](../src/angee/messaging/tests/test_messaging_channel_concurrency.py) races,
parties' [same-person pair](../src/angee/parties/tests/test_parties_same_as_concurrency.py) locks and
[handle-key repair](../src/angee/parties/tests/test_parties_handle_keys_concurrency.py) and
[organization domain-key repair](../src/angee/parties/tests/test_parties_organization_domains_concurrency.py) races,
[portfolio report](../src/angee/portfolio/tests/test_portfolio_concurrency.py) locks, proposals,
sequences, spaces, storage with its
[window-aligned download URLs and expiry](../src/angee/storage/tests/test_storage_access_campaign.py),
the system queryset, the [tag category maximum's](../src/angee/tags/tests/test_tags_categories_concurrency.py)
filing locks, work and [task ordering](../src/angee/projects/tests/test_task_project_ordering.py) locks,
integrate streams, [scheduler row locks](../src/angee/integrate/tests/test_integrate_scheduler.py) and workflow
integrate steps, the
[grouped rows](../src/angee/graphql/tests/test_group_rows.py) partitions, the
messaging inbox's [explorer](../src/angee/messaging/tests/test_inbox_explorer.py),
[thread and message reads](../src/angee/messaging/tests/test_thread_inbox_queries.py) and
[part reads](../src/angee/messaging/tests/test_inbox_part_reads.py), the composed member
[person/projects planner budgets](../tests/test_composed_examples.py), and the composed
[intake access decision](../tests/test_composed_intake.py). It also runs
[task ordering](../tests/test_task_rank_allocation.py), whose rank allocation reads
its tail through the saving connection. Authorization that rebac compiles per
backend is proven on the backend that decides it in production, so the lane also
runs, whole, the authorization contracts that hold on every backend; the files it
covers are those [the selection](../.github/postgres-selection.txt) lists.
`test_connections.py`, `test_system_queryset.py`, `test_integrate_scheduler.py` and
`test_transitions.py` contribute only their PostgreSQL test nodes because each also has
SQLite-only tests, `test_parties_directory_backend.py` its lock nodes because its strict
expected failure would read as a skip, and `test_queries.py`,
`test_thread_inbox_queries.py` and `test_messaging_attachments.py` their executed-plan
contracts;
the PostgreSQL branches in `test_extraction_models.py`, the
[resource ledger's](../src/angee/resources/tests/test_resource_ledger.py)
concurrent upsert, a form's submission, delivery and publication
[races](../src/angee/webforms/tests/test_webforms_concurrency.py), and the composed profiles that carry PostgreSQL contracts also run by
node. The selection also runs the [race of two forms](../src/angee/webforms_messaging/tests/test_webforms_messaging_concurrency.py)
saved on one channel and slug. Every other listed file runs whole, which keeps the SQLite
floor tests out of the PostgreSQL zero-skip gate. Pytest-split assigns shared
tests to up to six groups using `least_duration` and the
[PostgreSQL timing map](../.test_durations_postgres). Each shared group uses
four xdist workers grouped by file. The matrix also assigns native addon
suites to groups. Each suite runs serially on its own host with its exact
manifest entries. Both paths use `--nomigrations` and require a JUnit report
with executed tests and zero skips. Pytest-django creates a separate
PostgreSQL test database for each xdist worker. Composed-host tests compose and boot one host per profile, run all
of the profile's labels in it with Django's test runner on worker-named secondary
test databases, and report each test as a pytest subtest named by its Django test id;
[`run_composed_tests`](../tests/composed_host.py) owns that run and its one hang limit.
A profile lists its SQLite and PostgreSQL labels separately, so the PostgreSQL lane runs
only the composed PostgreSQL contracts and a skipped one fails its zero-skip gate. The shared
suite runs on SQLite with migrations enabled and `DATABASE_URL` unset; do not
apply the PostgreSQL lane's settings to the shared SQLite suite. PostgreSQL-only modules
skip explicitly on SQLite. Report those skips separately from the PostgreSQL
lane's executed coverage.

### SQLite Version

SQLite runs need SQLite 3.53, and the test hosts'
[SQLite policy](../src/angee/base/testing/host.py), which the shared host's
[test settings](../tests/settings.py) and every addon host use, refuses any other
release. Earlier releases (3.51.2 and older were checked) reject a subquery whose
`ORDER BY` names an outer query's column and report `no such column`; messaging's
redirect-aware follower reads depend on that. SQLite 3.54.0 and 3.54.1 count each common
table expression against the nesting limit, and django-zed-rebac's permission reads, one
`WITH RECURSIVE` of many id-set expressions, exceed it and report `VIEWs and/or subqueries
nested too deep`. Python reports its library as
`uv run --locked python -c "import sqlite3; print(sqlite3.sqlite_version)"`. uv's managed
CPython 3.14.9 bundles SQLite 3.53.1 and 3.14.10 bundles 3.54.1, so the repository's
[`.python-version`](../.python-version) names 3.14.9 until those reads fit the limit or a
SQLite release lifts it. uv reads it for every `uv run` and `uv sync` in the checkout,
locally and in CI, and recreates a virtual environment built on another patch release; the
[reusable checks](../.github/workflows/reusable-checks.yml) pass it to the composed-stack
lane, which runs uv from the stack root above the checkout. The framework images' `uv sync`
reads it too and never downloads an interpreter, so the [Dockerfile](../Dockerfile)'s
`PYTHON_VERSION` default names the same release, and a pin change edits both; the
[runtime image tests](../tests/test_runtime_image.py) refuse a default that differs. A
distribution's system Python links the distribution's library (Ubuntu 26.04 and Debian
trixie ship 3.46.1); CI sets `UV_PYTHON_PREFERENCE: only-managed` for that reason, and
locally `--managed-python` does the same.

### Local PostgreSQL Prerequisites

PostgreSQL runs require the pgvector extension on the server. CI uses
`pgvector/pgvector:pg17`, retaining PostgreSQL 17. For a local Homebrew server,
install [pgvector](https://formulae.brew.sh/formula/pgvector), then connect to
that server as a PostgreSQL **superuser** and enable it in `template1` before
running tests:

```sh
brew install pgvector
psql -h localhost -U postgres -d template1 -v ON_ERROR_STOP=1 -c 'CREATE EXTENSION IF NOT EXISTS vector; CREATE EXTENSION IF NOT EXISTS pg_trgm;'
```

Replace `postgres` with the local superuser role and use the host and port of
the server selected by `DATABASE_URL`. The server's
extension files must match its PostgreSQL major; installing the Python `pgvector`
package alone does not install the server extension. Django and pytest-django
create test databases from [PostgreSQL's default `template1`](https://www.postgresql.org/docs/17/manage-ag-templatedbs.html),
including the composed host's secondary databases. They inherit `vector` and `pg_trgm` even
under `--nomigrations`, which bypasses the addon’s native `pre_migrate`
extension receiver. That receiver is the single application extension owner;
`makemigrations` does not generate extension creation operations. A role
with `CREATEDB` can then run the tests without superuser privileges.

Existing databases do not inherit later changes to `template1`: recreate a
reused test database with pytest's `--create-db`, or have a superuser enable
`vector` in that database too. Enable it separately in an existing application
database before migrating the pgvector addon with a non-superuser role.

The [base test plugin](../src/angee/base/testing/fixtures.py) switches autovacuum off on
every table of each PostgreSQL test database a run migrates, a composed host's included,
because a vacuum landing while a test holds uncommitted rows records the table as empty
and turns every later plan over it into nested loops.

Local pytest remains serial and keeps its normal ordering: `addopts` disables
pytest-randomly and does not select workers. An explicit `-p randomly` re-enables
the plugin; change `--randomly-seed` to reproduce or vary test order. Use `-n 0`
or `-p no:xdist` for serial debugging. `--dist loadfile` keeps each test module on
one worker. Pytest-django isolates worker databases, suffixing the source host's
stable `.test-db/` SQLite name per worker, so `--reuse-db` keeps them between runs
and `--create-db` rebuilds them after a model change; concurrent runs need separate
checkouts. Custom database and composed host fixtures must use process-local
connections or pytest's worker-local
`tmp_path`/`tmp_path_factory`, and restore registry changes after each test; the
installed app registry is restored for every host loading the base fixtures (see
[Source-addon Test Models](#source-addon-test-models)).

### Isolated Addon Test Hosts

For a new framework addon, use the addon template's composed test host.
It writes tests under the addon and a native `pytest.ini` in the addon
directory. That file declares the suite to CI and tells pytest where to collect.
The smallest configuration is `[pytest]` with `testpaths = tests` on the next
line. Keep suite-local fixtures in `tests/conftest.py`. Tests obtain emitted
models through Django's app registry and request the usual `db` fixture.

Run `uv run --locked python -m angee.base.testing.host angee.<addon>` from the
framework slot. The compiler resolves the addon's native requirements, emits
concrete models, and hands the host to pytest. Declare companion test roots as
a whitespace-separated `angee_test_apps` value in the addon's `pytest.ini`.
Those apps and their native prerequisites participate in the test host. Changes
reaching a companion also select the declaring suite. An explicit repeatable
`--app` adds roots for a local run. The host loads pytest-django and the base
fixture plugin in that order. Register optional fixture plugins with
`pytest_plugins` in the addon's `tests/conftest.py`, such as
`angee.provenance.testing.fixtures` when the suite needs attribution. The
conftest loads after the runner's plugins so fixture overrides compose in order.
It passes `django_find_project=false` so pytest-django uses this host's import
path even when the addon checkout sits below an unrelated stack's `manage.py`.
The runner starts pytest from the addon directory. Pass focused paths relative
to that directory, such as `./tests/test_models.py`. The addon's pytest
configuration and conftests own collection. The runner
keeps pytest's generated cache with the host artifacts.
Selective test-only reach assumes the standard packaged `tests/` layout.
Custom native test roots still run, with a full fallback across isolated
hosts when their shared imports cannot be accounted for.
Disposable PostgreSQL test database names include the resolved host directory
and source database, with space for pytest-django's worker suffixes.

A new addon goes through native package installation and the lockfile update
before CI selects it. Selection proves that the previous installed records and
their consumers are unchanged before limiting an additive change to its addon
host and reached contracts. Linking the addon into a project's
`INSTALLED_APPS` is a separate change to that host. CI discovers declared
standalone suites from installed addons and excludes them from shared pytest
collection before it runs them on their own hosts.

### Source-addon Test Models

Isolated addon hosts use the composer-emitted models from Django's app
registry. The shared source suite retains test compositions for foundation
and cross-addon contracts. Tests roll back by
default over a session baseline: the base plugin binds the installed addons' merged
permission inputs (a composed host binds its generated ones), and its
`django_db_setup` synchronizes REBAC once per worker; a host extends that fixture
to load its own baseline rows, and the plugin records every row once the outermost
extension returns. A database test requests pytest-django's native `db` fixture or
carries a `django_db` mark. Declare `django_db(transaction=True)` only when the
contract needs real commits: other threads or connections, row locks, or
`on_commit` work a real worker runs; its flush restores the recorded baseline
rows, keys included, instead of recomputing them. Assert `on_commit` callbacks with pytest-django's
`django_capture_on_commit_callbacks`. A test synchronizes REBAC itself only after
binding its own schema; `composed_permissions` binds a test-owned copy of the merged
inputs for a test that edits one on disk. Register
`angee.base.testing.fixtures` through the root conftest's `pytest_plugins`; a runner
that loads it explicitly must pass `-p django -p angee.base.testing.fixtures` in that
order so pytest-django cannot shadow the shared `django_db_setup` override.
Hosts installing provenance also register
[`angee.provenance.testing.fixtures`](../src/angee/provenance/testing/fixtures.py),
after the base plugin: it adds test attribution and loads every installed addon's
install-tier statement principals (`provenance.Rule`, `Seed` and `Extractor` rows
and their grants) into the session baseline.

A test that runs under both REBAC relationship storages switches with
[`relationship_storage(mode)`](../src/angee/base/testing/fixtures.py), never by
setting `REBAC_LOCAL_BACKEND_STORAGE` alone. The setting only names the table REBAC
reads, and the session baseline's relationships (every install tier's grants, such
as a rule source's write on the parties it states) stay in the storage the host
configured, so a bare switch reads a table without them and refuses what the
baseline grants. The helper copies them with `rebac migrate-storage`, selects the
storage, and on exit restores the setting and removes what it added to that table.

Declare a test-local model under Django's `isolate_apps` when the code under test
accepts a registry. When its owner reads the installed registry (content types, the
deletion collector, system checks), create the model inside the test on an
installed app label: the autouse `installed_app_registry` fixture in
[`angee.base.testing.fixtures`](../src/angee/base/testing/fixtures.py) returns the installed registry to its
state before each test, so a model the test creates is unregistered, with its
through models, when the test ends, while a model module the test imports first
keeps its models registered. Installed app configs a test changes are put back too.
The plugin's `monkeypatch` fixture composes native `pytest.MonkeyPatch` inside the
registry guard, so temporary modules disappear before restoration; their models
are removed too.

Workflow tests reach execution states through the shared `load_workflow`,
`start_run`, `run_until`, `decide` and `run_factory(...).at(...)` drivers. These compose
production admission and transition verbs; do not fabricate step runs or attempts
to stand in for execution. Use the `capture_tasks` fixture or
`angee.jobs.testing.capture_task_sends` to capture task sends and
`angee.base.testing.signals.observe(model)` to capture publications. Declared trigger sources bind
through their native app lifecycle. Decisions-only suites use
`angee.decisions.testing` drivers with models from the addon host. Name Python
test modules `test_<concern>.py` and tests
`test_<behavior>` so native discovery and focused file selection agree.

### Query Budgets And Plans

Classify captured SQL with [`angee.base.testing.queries`](../src/angee/base/testing/queries.py).
Its `statement_startswith` and `is_rebac_revision_read` helpers inspect the outer
statement after CTEs and PostgreSQL cursor declarations; `statement_body` exposes
that body for projection assertions. Each captured entry still counts once.

[`angee.graphql.testing.documents`](../src/angee/graphql/testing/documents.py) executes
one document as one actor, as served requests do, and records the SQL Django captured
on every configured database. The same helpers run an addon schema in the addon
host under pytest and the composed console schema under Django's test runner:

```python
read = measure_graphql_document(schema, document, variables, actor=member)
assert read.data["projects_aggregate"]["aggregate"]["count"] == 3
read.assert_ceiling(statements=10)
```

A ceiling is the measured statement count; generated SQL text has no size budget,
and its shape is asserted with the classifiers above. `read.repeated` counts the
statements beyond the first of each statement text, bound values apart, and
`assert_ceiling(statements=..., repeated=...)` pins it: a lookup issued once per row
and a read asked twice both repeat a text, which a statement count cannot tell from
a new read. A change that lowers a cost
lowers its ceiling in the same change; a rise is a regression to fix, never a reason
to raise the ceiling. Assert the rows a read returns beside its ceiling, so a read
that loses rows cannot pass. The
[console document ceilings](../tests/native_graphql_document_budgets.py) pin the
console app's inbox, transcript, person, projects and current-user reads for a
platform admin and a member, each after one warm execution, in the
[composed examples host](../tests/test_composed_examples.py) on SQLite.

PostgreSQL 17 planner gates use the same shared query-support owner's
`capture_planner_memory`, preserving SQL parameters for `EXPLAIN (MEMORY)` without
`ANALYZE`. Timeline and inbox parts each budget a single planned statement. The
member person/projects documents budget the sum of every SELECT's allocation,
not peak resident memory; their total statement ceilings also count audit writes.
The examples profile runs the member planner gate on PostgreSQL and the console
document statement budgets on SQLite.

Executed-plan contracts on PostgreSQL use the same owner's
`capture_executed_plans`, which replays each matched read a verb issued under
`EXPLAIN (ANALYZE, FORMAT JSON)` with its parameters, and `plan_nodes`, which
walks a plan's nodes with their subplans and CTEs. A queryset in hand uses
Django's `QuerySet.explain(analyze=True, format="json")`. The replay runs on exit,
in a read-only savepoint it rolls back: it sees the rows as they stand then, so
capture a read-only verb or match its last read, and keep session advisory locks
out of the match. Assert loops and rows the plan must stay within, such as a
per-row subplan bounded by the page; the
[file-bounded attachment selection](../src/angee/messaging/tests/test_messaging_attachments.py),
[inbox exclusion](../src/angee/messaging/tests/test_thread_inbox_queries.py) and
[checklist page](../src/angee/checklists/tests/test_checklists.py) checks are
the references.

### Owner Search

Before adding a backend abstraction, search for the native owner first. Run the
scans from the **framework source root**; narrow with paths or `-g` globs when
the hit list is long:

- `rg "AppConfig|schemas|permissions|resources|autoconfig"` finds the addon
  declaration and composition owners: app configs, schema buckets, permission
  and resource manifests, autoconfig.
- `rg "QuerySet|Manager.from_queryset"` finds the manager or queryset that
  already owns a row rule or read policy.
- `rg "apps.get_model|get_app_configs"` finds existing registry lookups, so a
  new one composes the same app-registry seam instead of a private registry.

The [design skill](../.agents/skills/angee-design/SKILL.md) owns the owner-map
procedure these scans feed.

### Outbound TLS Trust

Checks that make real outbound HTTPS calls (real-socket transport tests, OAuth
round trips, bridge probes) need a CA store in the environment that runs them;
the [TLS contract](backend/guidelines.md#integration-and-worker-contracts) keeps
trust there, never in call sites. A dev mac trusts through Homebrew
`ca-certificates`. Repair a minimal container or a bare CI/agent sandbox once,
at bootstrap of the shell that runs the checks, by installing the OS
`ca-certificates` package or pointing OpenSSL at the selected environment's
bundled store:

```sh
export SSL_CERT_FILE="$(python -m certifi)"
```

## Agent Methodology And Documentation

For changes limited to instructions, tool adapters, or their tests, select the
affected modules below under the [verification policy](#verification-policy)
and run from the **framework source root**:

```sh
uv run --locked python .agents/tools/sync-adapters.py --check
uv run --locked python -m pytest -p no:django --noconftest -c /dev/null --rootdir=. -q tests/test_agent_stack_root_policy.py tests/test_agent_work_state_policy.py tests/test_agent_methodology.py tests/test_documentation_contracts.py tests/test_owner_index.py tests/test_agent_owner_map_guard.py
git diff --check
```

These tests exercise documentation links/commands, template input agreement,
adapter parity, and mocked helper behavior without starting the application.
`tests/test_owner_index.py` validates the owner index citations: every
`` `Symbol` path `` in `.agents/skills/angee-design/references/owners.md` names a
file that declares the symbol, and every public class a foundation models or fields
module declares, and every source distribution (including libraries), has a row. It
also refuses any `path:line` or `path:line-line` in the skills, capability guides
and their references, a guide line in shorthand (`guidelines:120`) and a line
cited in prose (`line 120`); only `docs/` references keep a line.
Disabling pytest-django, application configuration, and conftest intentionally
isolates these tests; use normal pytest for application or template behavior.
Template behavior changes also need their affected contract tests; template prose
uses these documentation checks. A prose-only change does not require starting a
browser. Review rewritten rules semantically:
passing link and policy tests does not prove the prose agrees with architecture.

## Composition And Schema

`angee --root "$angee_root" dev` starts the complete local stack. Do not start
Django, Vite, ASGI servers, workers, or watchers separately. The following
one-shot commands run from the **stack root**, through its host environment.
They are distinct lifecycle operations, not a mandatory sequence for every task:

Install the environment only on a new or stopped host. For a running stack, use
its declared restart job through the operator; see
[Restart the running stack](howto/getstarted.md#restart-the-running-stack).
Management checks use `--no-sync` so invoking one cannot install or rebuild first.

| Purpose | Command | Prerequisite / effect |
|---|---|---|
| Install for development | `uv sync --locked` | Installs native editable distributions on a stopped/new host; does not compose |
| Compose models and artifacts | `uv run --no-sync python manage.py compose` | Fresh build-mode process through the native launcher; no database provisioning |
| Compose only when stale | `uv run --no-sync python manage.py compose --if-stale` | The stack's compose job; skips when the receipt matches the snapshot digest and owned-file bytes, without re-rendering, so it sees only [declared integration inputs](composer.md#runtime-build-and-import) |
| Install for production | `uv sync --locked --no-editable` | New/stopped host; installs distributions, does not compose |
| Build distribution wheels | `uv build --wheel --all-packages` | Native workspace builds; composition is a separate job |
| Provision database state | `uv run --no-sync python manage.py provision` | Compiler-owned native history checks, migrations, hooks and readiness record |
| Read readiness | `uv run --no-sync python manage.py provision --check` | Read-only proof for the selected database |
| Check composition drift | `uv run --no-sync python manage.py compose --check` | Native read-only artifact/receipt comparison |
| Check migration drift/imports | `uv run --no-sync python manage.py check_migrations --imports` | Native retained-history integrity and Python import audit |
| Author schema migrations | `uv run --no-sync python manage.py makemigrations <app-labels>` | After compose; review and commit `runtime/<label>/migrations/` before packaging |
| Apply migrations | `uv run --no-sync python manage.py migrate` | Operates on the selected stack database |
| Sync permissions | `uv run --no-sync python manage.py rebac sync` | After migrations when permissions change; `rebac sync --prune-stale` also retires removed definitions, the shape provision runs ([REBAC](backend/guidelines.md#rebac)) |
| Load declared resource data | `uv run --no-sync python manage.py resources load` | After migrations when resource data changes |
| Validate runtime contracts | `uv run --no-sync python manage.py check` | Includes construction of every named GraphQL schema; run against deployment code and settings before starting writer tiers |
| Check GraphQL SDL | `uv run --no-sync python manage.py schema --check` | Separate from the composer drift check |

Run only lifecycle steps needed for the change and within the user's authorized
scope.
For containerized stacks, use the declared service/job environment; a host shell
without the runtime dependencies cannot run these commands directly.

The optional Redis channel-layer cross-process test uses
`ANGEE_TEST_CHANNEL_REDIS_URL` to select a disposable Redis database. It skips
when the variable is unset or Redis is unreachable. Use a database separate
from the running stack's channel layer and Celery broker.

After a model change, run native compose and author
required native history before provision. Compose emits GraphQL SDL through its
capability integration. Vite dev and build await shared `@angee/app` generation
automatically; preview serves the built output. Standalone addon fragment checks
do not start Vite, so invoke the framework CLI **before** checking them. From the stack
root, for the default `web_path=web`:

```sh
pnpm --config.verify-deps-before-run=false --dir web exec angee-web-codegen --runtime ../runtime --web-root .
```

Use the rendered `web_path` if customized and adjust `--runtime` relative to it.
Root test/typecheck scripts do not implicitly perform codegen. After a
manifest/dependency change, synchronize at the stack's dependency owner before codegen; never install in the source slot.

## Frontend Packages And Addon Fragments

FormSpec source generation is a repository operation, separate from package builds.
From the framework source root, run `pnpm generate:form-spec` after editing the
canonical `src/angee/base/schemas/form_spec.schema.json`, and verify committed
outputs with `pnpm check:form-spec`. Generator tool versions are exact in
`packages/ui/package.json`; ordinary UI builds consume the committed outputs.

The stack's JS dependencies must already be installed. Framework packages are
schema-independent; addon fragments need the composed host's generated documents.

Name frontend test files `<owner>[.<concern>].test.ts` (or `.tsx` for JSX), beside
the owner, and name each test for observable behavior. Use `.native.test.tsx`
when a separate suite exercises real provider integration; compose the existing
[`createUiTestProviders`](../packages/ui/src/testing.tsx) or
[`createRefineTestProviders`](../packages/refine/src/testing.tsx) harness instead
of copying provider setup. These names share the same Vitest discovery and
focused-file selection convention.

Use `.zones.test.ts` (or `.tsx`) for a suite whose days or instants depend on the
browser's zone. The [shared Vitest defaults](../packages/app/config/vitest.ts)
run it in the runner's zone and again under `TZ=Asia/Tokyo` and
`TZ=America/Los_Angeles`. Each pinned zone runs in forked processes, because a
worker thread keeps its parent's zone. The package's ordinary `test` script
runs all three, in CI as well; a focused file filter selects the suite in each.
A suite that reads only explicit zones needs no pinning.

Waiting queries (`findBy*`, `waitFor`) share one limit, set in the published
[Vitest setup](../packages/app/config/vitest-setup.ts) to cover a runner's cold
first render. Do not pass a per-test timeout for a slow render: split a wait that
covers several reads into one wait per read, or raise the shared value with
measurements.

| Scope | Working directory | Command |
|---|---|---|
| Focused package test/typecheck/build | Framework source root | `pnpm --config.verify-deps-before-run=false --fail-if-no-match --filter <package-name> run <script>` |
| Framework package types | Framework source root | `pnpm --config.verify-deps-before-run=false --fail-if-no-match -r --filter './packages/**' run typecheck` |
| Framework package tests | Framework source root | `pnpm --config.verify-deps-before-run=false --fail-if-no-match -r --filter './packages/**' run test` |
| Published package builds | Framework source root | `pnpm --config.verify-deps-before-run=false --fail-if-no-match -r --filter './packages/**' --filter '!@angee/storybook' run build` |
| Distribution import checks | Framework source root, after builds | `node packages/scripts/check-dist-imports.mjs` |
| UI export checks | Framework source root, after builds | `node packages/ui/scripts/check-views-exports.mjs` |
| Package/exports architecture and the UX component ontology guard (addons compose `@angee/ui` owners: no raw elements, lucide renders, deleted classes or owners, locale bypasses, local recipes or tone maps; covers `../angee-arp` and `../angee-phrogg` when materialized) | Framework source root | `pnpm --config.verify-deps-before-run=false --fail-if-no-match --filter @angee/app exec vitest run src/architecture-guardrails.test.ts` |
| Design-system catalog and token-name drift | Stack root | `pnpm --config.verify-deps-before-run=false --filter @angee/storybook --fail-if-no-match run catalog:check` |
| All composed fragment types | Stack root, after SDL/codegen | `pnpm --config.verify-deps-before-run=false --dir web run typecheck` |
| All composed fragment tests, one package at a time since each Vitest run sizes its workers to the machine | Stack root, after SDL/codegen | `pnpm --config.verify-deps-before-run=false --fail-if-no-match -r --workspace-concurrency=1 --filter '!./workspaces/src/angee/packages/**' run test` |

CI's stack job also runs each composed fragment's own `typecheck` script, which covers its test files; `pnpm -r` skips a package without the script, so the architecture guardrail requires every addon web fragment to declare one.

After changing export annotations, story owners or token CSS, regenerate with
`pnpm --config.verify-deps-before-run=false --filter @angee/storybook --fail-if-no-match run catalog:generate`
from the stack root.
Storybook's `catalog:check` verifies catalog and token-name drift, specimen
reachability, guideline story links and the token deletion findings.

For page or addon changes, run a primitive-drift scan and explain every hit
outside `@angee/ui`. A hit is not automatically wrong, but it must either compose
the shared primitive or identify the owning framework gap to fix first. From the
framework source root; include `../angee-messaging-bridges/src` in the scan
when that optional slot is present and affected:

```sh
rg -n '<table\b|<thead\b|<tbody\b|<tr\b|<td\b|<th\b|role="grid"|useReactTable|manualPagination' packages src examples -g '*.tsx'
rg -n 'useAuthored(Query|Mutation)<|interface .*Data|interface .*Variables|fetch\([^)]*graphql|gql`' packages src examples -g '*.ts' -g '*.tsx'
```

Run the architecture guardrail above when changing package layering, public
shared owners, or addon manifests.

The framework root has no generic `build` script. Package-filtered builds and the
distribution checks above are the handoff path for published surfaces. A package
script can be invoked only if its own `package.json` defines it.

## Browser Verification

Meaningful UI changes require exercising the affected behavior in the live app,
including relevant loading, failure, permissions, and interaction states. Use
existing authorized browser tooling and the selected stack URL. Typecheck,
Vitest, and a successful HTTP response do not establish that a page works.

The notes reference suite requires a live, seeded stack with `example.notes`
composed (the framework-dev `full` profile). From the **stack root**:

```sh
pnpm --config.verify-deps-before-run=false --fail-if-no-match --filter @angee-example/notes-e2e exec playwright install chromium
ANGEE_UI_PORT=<ui-port> pnpm --config.verify-deps-before-run=false --fail-if-no-match --filter @angee-example/notes-e2e run test:e2e
pnpm --config.verify-deps-before-run=false --fail-if-no-match --filter @angee-example/notes-e2e exec playwright show-report
```

The install step is needed only if the browser binary is absent. Set
`E2E_BASE_URL` for a non-default origin. See the [e2e guide](frontend/e2e.md) for
fixtures, remote browsers, and authoring. Use a test stack with suitable data:
creating a source workspace alone does not allocate a separate running host or
database, and these commands do not create one.

## What CI Actually Runs

The [CI workflow](../.github/workflows/ci.yml) compares each pull request's
exact base with its checked merge commit and each push to `main` with that
event's `before` commit. A stacked pull request includes any runner, lockfile
or other broad input below it until the lower change reaches the comparison
base. A pull request can supersede its previous run. Every
push keeps its own run because its change range can differ from the next push's.
A merge can reuse successful checks from a same-repository pull request on the
default GitHub-hosted runner when its comparison base and checked head trees
match. The framework's history guards still run. Use **Run workflow** for a
fresh full check in the same workflow. The framework's
`guards` job scans history with gitleaks, including the changes a merge commit
makes itself, and rejects tracked `.work/` paths at any depth.

The [selector](../scripts/changed_path_selection.py) provides the shared pytest,
addon host, package, stack and static selections. Each reports `full`, `selected` or
`empty` with a reason. Native installed app dependencies and pytest collection
own Python reachability, including reverse consumers, explicit global readers
and imported test helpers. Prerequisites are available to the affected tests
through composition. Their own suites run when reached. Unknown coverage,
unavailable comparison, removed executable inputs and changed common
declarations keep the relevant checks broad. An addon AppConfig change stays
broad when the comparison cannot rule out changes to registration,
dependencies, ready hooks or signal setup. A proven provision-only edit
follows the addon and its reverse dependents. Framework addon files under
`web/` reach pnpm and composition through the normal web plan. Python checks
reach tests that reference those files, including the SQLite recorder
comparisons. Changes and removals of prose and
known agent adapters reach the documentation and methodology contracts. A native additive lock proof can keep a new addon
local even when adding its workspace membership changes the manifests.
Any other package manifest (`pyproject.toml`) or `uv.lock` change is a graph or
runner input, so a dependency floor or relock makes the shared, addon host and
stack plans `full` even when no resolved package moves; the selector compares
declarations and lock text, not the resolved environment. Land such a change as
its own pull request, so feature changes keep a narrow plan.

The reusable workflow's `runs-on` input accepts the `CI_RUNS_ON` JSON value.
The framework defaults to `ubuntu-latest`, and forks use GitHub-hosted runners.
SQLite and PostgreSQL each use up to six worker jobs on the framework, with
shared and isolated tests assigned within those jobs. Shard dispatch waits for
selection. The two aggregate checks wait for their workers.

- The **static** job runs Ruff for Python edits, with mypy and import contracts
  for production and test-support changes. Substantive changes also run
  source-only contracts. Metadata edits run documentation and methodology
  contracts. Consumer lint, typing and declared source-only tests follow
  their own input scope. Shared pytest excludes the source-only tests.
- **SQLite:** reached shared tests and standalone suites start workers. The native pytest-split
  timings determine the number of shards, up to six on a full run. Shared pytest uses
  `-n auto --dist loadfile` with migrations enabled and `DATABASE_URL` unset.
  A reached composed profile boots once and reports its tests as subtests.
  The [composed examples](../tests/test_composed_examples.py) profile selects
  its native Notes, Spaces and Posts roots and their prerequisites. Global emitted
  registry contracts run without provisioning a database.
- **PostgreSQL:** [declared contracts](../.github/postgres-selection.txt) are
  intersected with reached shared paths and isolated addon hosts. The shared
  invocation uses pytest-split's `least_duration` timings and runs with
  `-n 4 --dist loadfile --nomigrations`. A group also runs assigned isolated
  addon hosts with their exact manifest entries. Every invocation writes JUnit
  and requires executed tests with no skips. The
  PostgreSQL 17 service enables pgvector on test databases and raises
  `max_locks_per_transaction` to 256 for one-transaction schema creation.
  The framework `uv` verdict requires selection, quality and every reached
  SQLite, PostgreSQL and isolated addon job to succeed.
- **Addon hosts:** bounded workers divide the selected
  [standalone suites](#isolated-addon-test-hosts) across their shards.
  Framework addon hosts use `-n 2 --dist loadfile`; each consumer addon host
  runs serially within its assigned shard. Native addon hosts use `--nomigrations`.
  Consumers with a declared `consumer-path` use PostgreSQL 17 with `vector` and
  `pg_trgm` in `template1`; framework and bridge hosts use SQLite. Shared consumer
  checks retain up to five pytest-split shards. Preflight can cap that count when
  pytest has explicit file targets and omit the shared job when every target
  belongs to a standalone suite. Recursive or unknown targets keep all five.
  Each suite
  runs once, including a new consumer addon outside the legacy project's
  activation roots. Framework hosts reuse generated artifacts when the
  compiler's native `compose --if-stale` verification accepts them.
- **Packages:** CI skips the framework package workspace when the plan finds no
  affected package. Reached packages and their pnpm dependents run typecheck and
  tests. The owning distribution checks use the required built package cohort.
- **Composition:** a selected stack job composes the reached addon roots or the
  authored profile needed for changed package consumers, verifies native
  migrations and the installed SDL command, and uses the generated web manifest and pnpm's reverse
  filters for affected fragment checks. Changes limited to the web codegen
  entry point, implementation and its own tests run package contracts,
  rendered codegen and generated-document type checks. Fragment UI tests run for changes to runtime
  inputs. A selected addon closure migrates its
  disposable database, syncs permissions, runs system checks, loads installed
  resource tiers including demo data, and exercises deferred reads and saves
  of composed models.
  A mixed resource and framework package change uses the full profile and
  includes the reached resource roots before loading demo data.
  The full profile provisions its database before running the same smoke check.
  A selected bridge source run can use its native
  SQLite settings without stack composition, provisioning or Node setup. The
  stack verdict also requires successful framework package checks when reached.

A test missing from the durations still runs: pytest-split gives it the average
duration and places it in exactly one shard. Ties in the assignment fall back
to collection order, so an opt-in `-p randomly` run must give every shard one
shared `--randomly-seed`. Refresh both maps after a change that moves test cost,
after changing the PostgreSQL selection, or when a shard nears its limit or its
balance drifts (the shards' printed estimates against their wall times). Both
maps are pytest-split's store, which sums setup, call and teardown per test.

Record the shared SQLite map with its CI invocation; `--clean-durations` drops the
entries of tests the run no longer collects, which pytest-split would otherwise
keep when it merges into the existing map:

```bash
env -u DATABASE_URL uv run --locked python -m pytest -q -n auto --dist loadfile --store-durations --clean-durations
```

Refresh the PostgreSQL map from a green full execution on `main` with timing
artifacts. A push that reuses successful pull request checks generates no new
timing artifacts. Dispatch the workflow on `main` for a fresh full execution
when the artifacts are unavailable. The
[refresh](../scripts/postgres_durations.py) fetches the run's six
`postgres-durations-<group>` artifacts with `gh run download`, or reads a
directory of them, and merges their measured entries into the map: a measured
entry replaces the map's, and an entry no group ran is kept. Standalone suites
have their own JUnit reports. Review and commit the timing map after refreshing it.

```bash
uv run --locked python scripts/postgres_durations.py <run-id>
```

Use the same plan to run PostgreSQL contracts on a server prepared as in
[Local PostgreSQL Prerequisites](#local-postgresql-prerequisites).
Pass the shared entries to root pytest. Standalone entries are relative to
their addon and go to its test host.

```bash
export DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/angee
plan=$(uv run --locked python scripts/changed_path_selection.py framework)
tests=()
while IFS= read -r test; do tests+=("$test"); done < <(jq -r '.postgres.tests[]' <<< "$plan")
uv run --locked python -m pytest -q -n 4 --dist loadfile --nomigrations "${tests[@]}"
jq '.postgres.matrix[].addons | select(length > 0)' <<< "$plan"
# Pass the entry or entries for the addon you want to run.
uv run --locked python -m angee.base.testing.host <addon> <addon-relative-test-entry>
```

The SQLite map came from a local macOS arm64 run of its command (with `-n 6`) on
a loaded host. The PostgreSQL map holds local measurements, against
`pgvector/pgvector:pg17` (PostgreSQL 17.10) with `max_locks_per_transaction = 256`
and on a local PostgreSQL 18 server, until a refresh from a main run replaces
them. Use them for relative balance and check actual CI wall times against the
60-minute limit.

The [staging smoke](../.github/workflows/staging-smoke.yml) deploys a staging host on
the runner's Docker the way a host does: `angee init -t staging` and `angee up` with
the latest released CLI, with this commit's templates and framework slot and the
messaging bridges as a public repository. It then waits for Django behind the SPA
and signs the administrator in. Pull requests trigger it when they change
executable stack, project or workspace template inputs, the Django base image
or the root JS manifests. Template prose and rendered agent instructions run
through their static contracts. Staging smoke also supports on-demand runs.

Separate workflows enforce private-path exclusion and other repository policies.
The [release workflow](../.github/workflows/release.yml) runs on pushes to `main`: it
opens the Version Packages pull request from pending changesets once the
repository lets GitHub Actions create pull requests, and it publishes only with
an `NPM_TOKEN` secret ([Changesets](../.changeset/README.md)).
Executable jobs in the reusable workflow own timeouts; GitHub's reusable-workflow
caller syntax does not accept `timeout-minutes`.

Consumer repositories use the same reusable checks. The caller supplies its
source slots, any authored composition roots, its optional native uv
`consumer-extra`, and source-only tests for the quality job. Native pytest
configuration and conftests own collection and plugin setup. The caller commit
replaces its declared source ref for the run.

The [preparation action](../.github/actions/prepare-checks/action.yml) installs
the caller's exact PEP 751 export from its native uv lock. A consumer keeps
its locked records and gets the framework runtime requested by the rendered
project plus the framework's locked `checks` group for missing packages.
The mixed framework profile likewise uses the pinned bridge lock for
bridge-only packages. Native `uv pip check` verifies the complete environment
before composition. The consumer selector uses that same donor export to check
whether an addition preserves all existing effective records.

ARP's PostgreSQL tests keep the authored composition roots and a native
pytest-django test database. One selected test group or up to five full groups
use four xdist workers. They compose their test host before pytest. An affected
integration job separately verifies migrations and SDL. Bridge source tests use
the bridge repository's pytest settings, including when the full framework
profile composes the external bridge addons. The `stack` aggregate checks the
plan and every required integration, shared-test, isolated-host and consumer
quality verdict.

Private source access requires an `ADDON_SOURCES_TOKEN` with read permission
for each declared source. `BRIDGES_TOKEN` supplies bridge access where needed.
Browser E2E and Vulture remain local checks. Report local and remote evidence
separately.

### Refresh The Rendered CI Workspace Lock

Each caller's `.github/ci/pnpm-lock.yaml` belongs to its rendered CI workspace.
CI copies it to the stack root and uses a frozen install. Update it when the
rendered project or its workspace package requirements change. The framework
and the bridges also retain the locks for their standalone workspaces.

In a disposable directory, recreate the caller's declared source slots,
framework ref and addons profile. From its stack root, render the same
`ci-stack` project and run the preparation action's script with the caller's
source inputs. ARP uses `--extra testing` and its declared source slots and
activation roots. Framework and bridge CI use the full profile:

```sh
framework="$PWD/workspaces/src/angee"
angee stack init "$framework/templates/stacks/dev" "$PWD" --force --yes --input celery_lane_routing=true \
  --input project_name=ci-stack --input "addons_profile=$profile"
UV_PYTHON_PREFERENCE=only-managed UV_PYTHON="$(cat "$framework/.python-version")" \
  python3 "$framework/.github/actions/prepare-checks/prepare.py" "$slot" --profile "$profile" \
  --extra "${extra:-}" --roots "$roots" --sources "$sources"
cp "workspaces/src/$slot/.github/ci/pnpm-lock.yaml" pnpm-lock.yaml
CI=1 pnpm install --lockfile-only --no-frozen-lockfile
CI=1 pnpm install --lockfile-only --frozen-lockfile
cp pnpm-lock.yaml "workspaces/src/$slot/.github/ci/pnpm-lock.yaml"
```

Use the caller's exact reusable workflow inputs for `slot`, `profile`,
`extra`, `roots` and `sources`. `roots` and `sources` default to JSON `[]`.
Commit the native output with the owning source change. A new web addon can
stay narrow when its native lock changes add only the importers it owns and
preserve every previous package resolution.

### Consumer CI Publication

During a coordinated draft cutover, publish the reviewed framework commit first.
Consumer callers temporarily pin that public immutable SHA in both the reusable
workflow `uses` reference and `framework-ref`. Pin source dependencies to published,
reviewed cohort commits as well; an unpublished local hash is not a CI dependency.
Run full consumer verification through published CI after the draft cohort
converges; do not recreate its profiles or shards in a private local harness.

After the reviewed framework and source dependencies land, durable consumer
callers use `main` for the reusable workflow, framework checkout, and source
dependencies. In either phase, the caller's own source uses its exact
`github.sha`; its declared source ref is replaced by that revision. Workspace branches do not
define the durable CI dependency contract.

For durable `main` wiring, land in dependency order:

1. Publish required upstream fixes and record their versions or immutable Git
   revisions in the framework dependency declarations and lockfile.
2. Land the framework's reusable workflow and required composition changes on
   `main` before publishing consumer callers that use the new inputs.
3. Land source dependency changes on their `main` branches before publishing
   dependent consumer callers. A caller tests its own review revision against
   those already-landed dependencies.

Local source checks do not establish that this publication chain or a remote CI
run has completed. Billing rejections and private-source checkout failures are
external blockers, not evidence that the consumer checks executed or passed.

Framework requirements pin the native compiler to its public PyPI release,
and `uv.lock` records the distribution artifacts. Clean checkouts and Docker
builds resolve that release without a sibling compiler checkout or named context.

Compiler co-development may use an explicit editable sibling checkout in a
separate disposable check environment. Keep that local override out of committed
requirements/locks and never apply it to a live stack environment. Normal native
installation continues to consume the committed public release pin.
