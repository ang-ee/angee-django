# Templates

Copier templates the Angee operator renders. Each template's `copier.yml` carries
an `_angee` block — `schema`, `kind`, `name`, `description` — and that description
is the template's contract. This file is the map to the kinds; it is not a second
copy of each one.

## Kinds

| dir | kind | renders |
|-----|------|---------|
| `projects/` | `project` | a downstream host repo — `manage.py`, `settings.yaml`, the consumer-addon namespace, the web package; owns the project root |
| `addons/` | `addon` | `web`: one complete source addon into `src/<ns>/<label>/` — `pyproject.toml`, the abstract model and its ownership gate, `schema.py`, a demo resource row, a per-actor test under the addon's `tests/` (composed host, the default), and (optionally) the web fragment; `test_host=bare` instead renders the concrete bare-host test model and a `test_<label>.py` to move into the framework repository's `tests/`; `repository`: the root of a consumer addon repository — `AGENTS.md`, `CLAUDE.md`, the `src/<ns>/` namespace. The operator lists but does not render addon templates; render them with Copier |
| `stacks/` | `stack` | a runnable `angee.yaml` the operator brings up on docker-compose / process-compose |
| `workspaces/` | `workspace` | a set of sources + agentic config, materialized as files |
| `services/` | `service` | one long-running service added to a stack |

For what a template scaffolds and its inputs, read its `copier.yml` `_angee.description` —
that is the owner.

## Stacks: framework-dev vs local instance

Stack templates require Angee operator 0.29 or later. The operator records
`template.active` from the template selected at init and `template.answers_file`
from that template's Copier configuration. `angee stack update --template`
replays that template with its recorded answers.

One `angee.yaml` describes a stack in the layouts covered by
[Concepts](https://docs.angee.ai/guide/concepts) and the [glossary](../docs/glossary.md);
in all of them, the root folder *is* the stack **and** the project host (`ANGEE_ROOT=.`) —
the difference is the runtime and where framework code comes from. Every stack
template renders from ONE shared manifest body (`stacks/_shared/stack-body.yaml.jinja`): each
template's `angee.yaml.jinja` is a thin `{% set %}` header (mode + address variables)
that includes it, and `{% if runtime_mode == "process" | "docker" %}` branches cover
only where the two modes differ. As in Copier, an include names its file from the
template root (the directory holding `copier.yml`), so the stacks include
`../_shared/…`; `_angee.include_root: "../.."` lets includes read anywhere under
`templates/`. Write every include that way, nested ones
inside `_shared/` too (`../_shared/x.jinja`, never a bare `x.jinja`): a bare name
resolves against the including file only by accident of today's renderer. Both chain `projects/web` to scaffold the host.
Their manifests expose preparation as explicit jobs: framework dependency install, native runtime installation/build,
provision and operator schema refresh; Vite awaits shared generation before
serving or building. Local instances complete a static frontend build. Python jobs and services share one
runtime/environment include, while each container synchronizes its own virtualenv.

These manifests require operator support for readiness and chained jobs. A successful
addon settings edit can restart the declared entry job with `chained_restart`, which
replays its dependency graph before the running application restarts. Failed jobs stop
the chain instead of restarting against incomplete generated state.

Dev and staging accept explicit `angee_ref` and `angee_arp_ref` inputs for their
framework and optional Arpee workspace slots. An empty input uses the
[src workspace template's default](workspaces/src/copier.yml).

Dev, local and staging can isolate workflow executions in a dedicated prefork
worker. Keep the queue setting and the worker role behind the same template
condition so every execution producer has a matching consumer. The workflow
queue is exclusive to that role while enabled. The general worker runs beat
and handles workflow ticks, wakes and cancellation. Each prefork child loads
the whole application, so include the dedicated processes in the stack's
memory and database connection budgets.
[Configure workflow worker capacity](../docs/howto/getstarted.md#configure-workflow-worker-capacity).

- **`stacks/dev`** (`runtime_mode: process`) — the framework-dev stack, run on
  process-compose. It declares the consolidated framework plus optional external
  git `sources:` and the `src` workspace; `angee dev` materializes their clone
  caches, cuts the workspace, and runs Django/Celery/Vite/Storybook as local
  processes against those slots. The rendered pyproject resolves
  the `angee` meta-distribution editable from the consolidated `angee` slot, so
  `uv run manage.py` works bare from the root. For developing the framework —
  or a consumer project against live framework source. `--repository` adds a
  consumer product's own repositories; see
  [Develop a consumer product in one command](#develop-a-consumer-product-in-one-command).
- **`stacks/local`** (`runtime_mode: docker`) — a self-contained instance run on
  docker-compose. You own the root. By default (`framework=source`) the django/celery
  services run the deps-only base image and link the framework editable from a local
  `sources/angee` checkout at container start; `framework=baked` runs a
  code-baked runtime image instead. Provision and operator-schema are completed jobs;
  the frontend build is another real job. Caddy starts after that build, then Django
  starts once its named trusted proxy is ready. This avoids a proxy DNS startup
  cycle. This runs your own Angee app locally on a real (Postgres + pgvector) database.
- **`stacks/staging`** (`runtime_mode: docker`, production serving) — a remote,
  public host rendered in one command from repositories. It runs against the
  `src` workspace's slots as `stacks/dev` does in Docker mode, without the
  development tools; see [Deploy a staging host in one command](#deploy-a-staging-host-in-one-command).

Before initializing either layout, check for an existing current or ancestor
`angee.yaml`. If one exists, it owns the checkout; never initialize a stack
under a source checkout. Both templates render the same root `AGENTS.md`
contract so code agents retain that ownership rule while working below
`sources/` or `workspaces/`. That stack contract ends by including the project
host body (`projects/_shared/AGENTS.md.jinja`) that `projects/web` renders on
its own at a standalone project root: the stack overlay overwrites the project's
`AGENTS.md` at the shared root, so the stack file carries both sections.

### Develop a consumer product in one command

A product whose addons live in their own repositories gets its dev stack from
those repositories, with no rendered file edited afterwards. `stacks/dev` takes
the `--repository`, `--extra-source`, `roots` and `settings_file` of
[`stacks/staging`](#deploy-a-staging-host-in-one-command):

```sh
angee init shop-dev --yes \
  --input project_name=shop --input addon_namespace=shop \
  --input sources_home="$HOME/Work/sources" \
  --input roots=shop.storefront,shop.checkout \
  --repository acme/angee-shop
```

What it adds is declared in [`stacks/dev/copier.yml`](stacks/dev/copier.yml), the
owner of each input:

- Each repository is a git source with a slot at `workspaces/src/<name>` of the
  `src` workspace, cut in the stack's `slot_mode`. Its cache is
  `<sources_home>/<name>`, or `sources/<name>` without `sources_home`.
- The host requires the distribution named after the repository from that slot,
  so the repository's root `pyproject.toml` declares that name (`angee-shop`).
- The host's JS workspace reaches the repository's web fragments and its `e2e`
  package ([E2E](../docs/frontend/e2e.md)); a staging host leaves `e2e` out.
- `roots` appends the named apps to `INSTALLED_APPS` after the profile's roster.
- `settings_file` names a settings file in a repository. The host's `settings.py`
  declares it, so every entrypoint loads it after `settings.yaml`, a hand-run
  `manage.py` included, and refuses to start without it.
- A process-mode dev stack on localhost sets `ANGEE_PUBLIC_ORIGIN` to
  `http://localhost:<ui_port>`, which its host's `DEBUG` admits, for links built
  without a request; a settings file that turns `DEBUG` off needs a public
  `ingress_domain`, or `angee.E051` refuses the `http` origin. A Docker dev stack
  may be reached by another name, so it sets none: name it in the product's
  settings file, or set `ingress_domain`.
- A product built on arpee adds `--input include_arp=true`; one on a shared
  PostgreSQL server adds the
  [external inputs](#connect-framework-dev-stacks-to-shared-postgresql-and-redis-servers).
- Git fetches every repository with your own SSH identity: a dev stack asks for
  no deploy keys.

Bring it up with `angee dev` ([Set it up](../docs/howto/getstarted.md#set-it-up)).
The first provision creates an administrator, as staging's does: sign in as
`admin_username` (`admin` by default) with the password
`angee --root <root> secret reveal admin-password` prints. With demo data loaded
from the first provision (`ANGEE_RESOURCE_INCLUDE_DEMO`), the demo `admin` keeps
its demo password instead.
Before `provision`, every chain run's `makemigrations` job writes every migration
the composition needs: a fresh host's whole history, an addon installed later,
including the migration of a model it extends, and model changes. It first adopts a
database whose recorded history has no files, once its tables match
([project migration history](../docs/composer.md#project-migration-history));
review and commit what it wrote. A stack rendered from v0.3.0 stops at `py-sync`
once its framework moves past it (`uv sync --locked` reports that the lockfile needs
updating), and then at its `initial-history` job, whose command is gone. Keep the
operator running and, from the stack root:

```sh
# angee.yaml: template.active: ang-ee/angee-django//templates/stacks/dev@<ref with the makemigrations job>
angee --root "$ANGEE_ROOT" stack update --template
angee --root "$ANGEE_ROOT" stop django celery-worker   # the services py-sync holds; no-op if already stopped
uv lock                                                # never uv sync
angee --root "$ANGEE_ROOT" job run deps --chained-restart
```

For a full shutdown instead: `angee down`, then `uv lock`, then `angee dev`; `job run`
cannot follow `down` in process mode.

`angee stack update --template` replays the recorded lists and `roots`;
`--repository` or `--extra-source` on the update replaces a list.
The update keeps a source the new render omits, so remove a dropped repository's
source from `angee.yaml` by hand.

### View outbound mail in development

The dev stack sends outbound email to its local Mailpit inbox at
<http://localhost:8025>. The dashboard and SMTP ports bind to loopback. Set
`mailpit_ui_port` or `mailpit_smtp_port` at init when another stack uses the
default ports. A project settings layer can supply its own
[`MAILERS.transport`](../src/angee/messaging/README.md#mailers).

### Deploy a staging host in one command

`stacks/staging` renders a remote, public, container host from repositories alone:
no project repository is carried to the machine and no rendered file is edited.
It is `stacks/dev`'s Docker mode with the choices a deployment does not make
fixed in its wrapper: production serving, bundled Postgres and Redis, no
Storybook or Playwright, a first administrator, and a job that authors the
host's own migration history.

```sh
angee init /srv/shop -t staging --yes \
  --input project_name=shop --input ingress_domain=shop.example.com \
  --repository git@github.com:acme/angee-shop.git \
  --extra-source git@github.com:acme/angee-catalog.git \
  --input roots=shop.storefront,shop.checkout \
  --input settings_file=workspaces/src/angee-shop/deploy/settings.yaml
angee --root /srv/shop secret set deploy-key-angee-shop --stdin < ~/keys/shop
angee --root /srv/shop secret set deploy-key-angee-catalog --stdin < ~/keys/catalog
angee --root /srv/shop up
angee --root /srv/shop secret reveal admin-password
```

- **`--repository <repo>[@<ref>]`** adds an addon repository: a git source, a slot
  at `workspaces/src/<name>`, the pnpm glob of its web fragments, and a
  requirement on the distribution named after the repository, resolved from that
  slot. `<repo>` is `owner/name` (GitHub over https), an https URL or an SSH URL;
  `<name>` is the last path segment.
- **`--extra-source <repo>[@<ref>]`** adds a repository that is checked out the same
  way and that the host does not install. Use it for a repository the product's
  addons require: an addon repository resolves its requirements from its sibling
  slots (`../<name>/…` in its own `[tool.uv.sources]`).
- **`roots`** names the root apps appended to `INSTALLED_APPS`; what they require
  is enabled with them. Installing a repository enables nothing.
- **`settings_file`** names a settings file in one of the repositories, relative to
  the stack root. The host's `settings.py` declares it, so every service, job and
  hand-run command loads it after the host's `settings.yaml`, and a product keeps the
  settings it overrides (runtime brand, static site head, wording, currency) in
  its own repository. `ANGEE_UI.shell.site` selects the title, description and
  named public assets the product's addons ship; see the
  [shell contract](../docs/frontend/guidelines.md#rules). Keep
  `INSTALLED_APPS` out of it; the host's roster and `roots` own that.
- **Deploy keys.** Every repository given by SSH URL declares a required secret
  `deploy-key-<name>` and `sources.<name>.auth.ssh_key_secret`. The operator
  fetches that source with that key alone, so two private repositories on one git
  host need no `~/.ssh/config` aliases. `angee secret list` shows the keys a
  stack declares; `angee up` stops before cloning on an unset one and gives the
  command that sets it. `--input deploy_keys=false` falls back to the SSH identity under
  `operator_home`.
- **Migration history.** The `makemigrations` job, the same one dev runs, sits
  between `compose` and `provision` and writes `runtime/*/migrations` on the host,
  after adopting a database whose history it lacks. That history exists
  only there, so the host's data is disposable: an update whose model change
  needs a reviewed data step, or drops a populated table, stops the chain. A
  deployment that keeps its data carries reviewed history in a project
  repository and uses `stacks/dev` or `stacks/local`. On an empty database the
  first `provision` takes several minutes (about 8.5 for the Omelas composition,
  most of it in a few large initial migrations); it is working, not hung.
- **Public settings.** With a public `ingress_domain` the Python services run with
  `DEBUG` off and `ALLOWED_HOSTS` limited to the domain, its aliases and the
  compose-internal names. `stacks/dev` rendered for production on a public
  domain gets the same. The Python services and the frontend that writes the
  static head receive the ingress origin, `https://<ingress_domain>`, as
  `ANGEE_PUBLIC_ORIGIN`, so link previews use it on every alias; the web build
  reads only that variable, never an origin authored in a settings file.

Update a running host with `angee ws sync-base src`, then
`angee job run deps --chained-restart`.

### Connect framework-dev stacks to shared PostgreSQL and Redis servers

`stacks/dev` runs a pgvector container and a Redis container per stack by
default. With `postgres_mode: external` it connects to a PostgreSQL server it
does not run and renders no Postgres service, port lease, or `pgdata`
persistence. With `redis_mode: external` it does the same for Redis and renders
no Redis service or port lease. The inputs are declared in
[`stacks/dev/copier.yml`](stacks/dev/copier.yml).

To share one server across several stacks, give each stack its own login role
and a database owned by that role. Stacks on one server share its
`max_connections`; size it with the connection budget in
[the stack guide](../docs/stack.md#stack-serve-mode) summed over every stack.

For a new stack, render it with the external inputs, store the role's password
as the `db-password` secret once, then bring it up:

```sh
angee stack init <template> <root> --input postgres_mode=external \
  --input postgres_host=127.0.0.1 --input postgres_port=5433 \
  --input postgres_db=app_db --input postgres_user=app_role
angee --root <root> secret set db-password --stdin
angee --root <root> dev
```

`db-password: { required: true }` fails only when the secret is absent. The
password reaches the secrets backend through stdin and no environment. For
automation, pipe it from a secrets tool:
`<secrets tool> | angee --root <root> secret set db-password --stdin`.

For host-side `manage.py`, store the complete URL for a PostgreSQL endpoint
reachable from the host with `angee --root <root> secret set django-database --stdin`.
The operator writes `ANGEE_SECRET_DJANGO_DATABASE` to the stack's `.env`.
Angee settings use it when `DATABASE_URL` is absent. Containers use their
operator-provided `DATABASE_URL`, which can point to a different address.
The same `.env` supplies the stack's Django secret key so host commands and
services can read the same encrypted fields.

To convert an existing bundled stack:

1. Stop it with `angee down`.
2. Create the role with the stack's current `db-password`, or overwrite that
   secret with the role's password. The stack still holds the generated value,
   so nothing else catches a mismatch.
3. Run `angee stack update --template` with the external inputs. The update
   merges into the existing manifest and keeps keys the template no longer
   emits, so remove `services.postgres`, `ports.postgres`, and `persist.pgdata`
   from `angee.yaml` by hand.
4. Remove the stack's old Postgres container. Delete `data/pgdata` once its
   data has moved.

To share one Redis server, give each stack its own `redis_db` (cache and the
Channels layer) and `redis_broker_db` (Celery broker). Celery's queue keys are
plain queue names, so two stacks on one broker database consume each other's
tasks. The rendered URLs carry no password. A converted stack has the same merge
caveat: after `angee stack update --template`, remove `services.redis` and
`ports.redis` from `angee.yaml` by hand. Stop the stack's workers before the
switch; its queued broker messages stay in the old server.

`postgres_host` and `redis_host` are the servers as the stack's runtime reaches
them:

- **Process runtime:** the host as the stack's processes see it.
- **Docker runtime:** an address containers can reach, such as
  `host.docker.internal` on Docker Desktop or OrbStack. On a Linux engine, the
  operator does not add the host-gateway mapping to container jobs, so use a
  routable address there.
- **IPv6:** write literals in brackets.

### Report errors to Sentry

Both stack templates take `sentry_dsn` (Django, Celery, and management commands)
and `sentry_web_dsn` (the React SPA). Both are empty by default, and an empty
input renders nothing. With a DSN:

- Every Python service and job gets `SENTRY_DSN` and `SENTRY_ENVIRONMENT`.
- The frontend dev server and the production build get `VITE_SENTRY_DSN` and
  `VITE_SENTRY_ENVIRONMENT`. A production SPA bakes them in at build time, so
  changing the web DSN needs a rebuild.
- The environment follows the serve mode (`development` or `production`).
- A host renders `main.tsx` from the project template, which passes the web DSN
  to `bootApp`. A host rendered before that change must re-render `main.tsx`,
  or add the `errorReporting` option to its `bootApp` call by hand. Until then
  `sentry_web_dsn` has no effect there.
- With the web DSN, the console's right edge shows a Feedback tab. It opens
  Sentry's feedback form, which can include a screenshot and is sent under the
  signed-in person's id, username, and email. Error events carry no person.

To turn reporting on for an existing stack, run `angee stack update --template`
with the input.

To turn it off, run the same update with an empty value. The update merges, so
it keeps the variables it no longer renders: then remove `SENTRY_DSN`,
`SENTRY_ENVIRONMENT`, `VITE_SENTRY_DSN`, and `VITE_SENTRY_ENVIRONMENT` from
`angee.yaml` by hand.

### Cut workspace slots as jj workspaces

`stacks/dev` takes two inputs that make the operator cut workspace slots as
Jujutsu (jj) workspaces of the shared source caches instead of git checkouts.
Both default to git (`slot_mode: worktree`, `vcs: git`) and then render nothing,
so a stack that sets neither renders as before.

- `slot_mode: jj` renders `slot_mode: jj` into `workspace_defaults` for
  `workspaces/src`. Every `src` workspace cut afterwards, the declared `src`
  included, cuts its code slots (the framework, the optional bridges and arpee,
  and one per repository) as jj workspaces instead of git worktrees. A workspace
  keeps the mode it was cut with.
- `vcs: jj` renders `vcs: jj`, which makes every slot that names no mode a jj
  workspace of its source's store. In a `src` workspace that is the work-state
  slot (`.work`): `slot_mode` never names it, and `ws sync-base` and `ws push`
  skip it whatever its mode, leaving it to its own publish recipe.

jj slots need angee 0.25.0 or later: 0.24.0 creates, reads and destroys them,
but refuses to sync or push a workspace that has one, `.work` under `vcs: jj`
included. They also need jj with `workspace add --colocate` and git 2.48 or
later, which `angee doctor` checks. The
[`src` workspace's `AGENTS.md`](workspaces/src/template/AGENTS.md) carries the
contract agents follow in a jj slot.

For a new stack, pass the inputs at render:

```sh
angee stack init <template> <root> --input slot_mode=jj --input vcs=jj
```

For an existing stack, answer the template's inputs on update:

```sh
angee stack update --template --input slot_mode=jj --input vcs=jj
```

That refreshes `workspace_defaults` and, with angee 0.26.0 or later, the
stack's `vcs` too. New workspaces take the mode; existing ones keep the slots
they were cut with. angee 0.26.0 records, on each slot that names no mode, the
`vcs` it was cut with, and the update pins that record on existing slots before
it changes `vcs`, so an existing `.work` clone stays a clone. Prefer the update
to editing `vcs` in `angee.yaml` by hand: a hand edit pins nothing, so a slot
cut before 0.26.0 would follow the new `vcs`. Once a 0.26.0 CLI has written
those records, an operator of 0.25.0 or older cannot load the manifest, so
upgrade the operator with the CLI. To move an existing slot between a git
worktree and a jj workspace, use `angee workspace source migrate <ws> <slot>
--to jj` (or `--to worktree`).

With angee 0.25.0 the update does not apply `vcs`, which stays as the manifest
has it. Set `vcs: jj` in `angee.yaml` by hand only while no workspace has a
`.work` slot: 0.25.0 reads every slot that names no mode by the current `vcs`,
existing ones included, so it would read an existing `.work` clone as a jj
workspace. To change it anyway, destroy those workspaces first and cut them
again after the change. That includes the declared `src` workspace, whose slots
the running stack runs from, so stop the stack first.

### The `local` root is a git-controlled project

Commit what you author; ignore what a tool regenerates:

```
<root>/                    # project == stack (ANGEE_ROOT=.)
  ── committed ──
  angee.yaml               # stack: operator · postgres · django · frontend ingress
  manage.py                # native django-compose management launcher
  settings.py              # authored base.configure entrypoint
  settings.yaml            # INSTALLED_APPS (base) · DATABASE_URL → postgres
  AGENTS.md · CLAUDE.md    # stack-root ownership rules for coding agents
  src/<ns>/                # your addons
  web/                     # your frontend
  runtime/<label>/migrations/ # reviewed native Django history beside models
  .copier-answers.yml · .gitignore
  ── gitignored ──
  other runtime output · dist/ · data/ · .env · run/ · sources/ · docker-compose.yaml · process-compose.yaml
```

`runtime/<label>/migrations/` is **committed**; other runtime output is ignored.
`uv sync --locked` installs distributions on a stopped/new host. The explicit
`compose` job emits artifacts, then `provision` applies database state. The operator
keeps the `py-sync` holds stopped until the full chained run succeeds; a plain
held job leaves them stopped. `uv build` builds distribution archives only.
After rebuilding changed models, author native migrations with `makemigrations`,
then review and commit history before provisioning.
Generated runtime, resolved secrets, compiled compose files and materialized
sources stay out of git. The database is a stack service and the app
reads `DATABASE_URL`, so no SQLite file lives in the tree. To add a framework
example, declare its distribution and local source in the host's `pyproject.toml`,
install it through the stack's dependency workflow, and enable its app in
`INSTALLED_APPS`. A source directory alone does not install a distribution.

> **Status.** The `local` template now *is* this shape: a thin `kind: stack` that
> chains `projects/web` and includes the shared manifest body in `docker` mode. By
> default (`framework=source`) its django/celery services run the deps-only
> `ghcr.io/ang-ee/django-angee-base` image and link the framework editable from a
> `sources/angee` checkout at container start (clone it at the stack root first);
> `framework=baked` runs the code-baked `ghcr.io/ang-ee/django-angee` runtime image
> instead. It runs on `pgvector/pgvector:pg17`, drives first start through a
> provision job running
> `manage.py angee provision --after-if-installed bootstrap_admin` (which creates
> the generated `admin` user when IAM is installed), and serves the built SPA through
> Caddy. The operator's template-chain resolver renders the project host and stack
> overlay in one command.

## Run a local stack

One command renders host + stack. The default `framework=source` links the
framework editable from a local checkout at container start. Initialization
renders the configuration; clone the framework before provisioning or starting
the stack:

```sh
mkdir -p ~/.angee/sources
git clone https://github.com/ang-ee/angee-django ~/.angee/sources/angee
angee stack init https://github.com/ang-ee/angee-django/tree/main/templates/stacks/local ~/.angee
angee dev --root ~/.angee
export ANGEE_OPERATOR_URL=http://127.0.0.1:9000
# `angee secret reveal` reads the stack's secrets backend — never hand-parse .env
# (its values are quoted, so an awk/cut one-liner captures the quotes).
export ANGEE_OPERATOR_TOKEN="$(angee secret reveal operator-token --root ~/.angee)"
```

### Update an existing local stack

`angee stack update --template` re-renders the selected stack template, then
regenerates the derived runtime files. If the stack was initialized from an
unpinned template ref such as `.../tree/main/templates/stacks/local`, run:

```sh
angee stack update --root ~/.angee --template
```

If the stack was initialized from a pinned tag, first re-render from the newer
template tag with `angee stack init ... --force`, or update the recorded template
ref intentionally before running `stack update --template`.

For the framework-dev (`stacks/dev`) data-layout change — everything lives
under `./data` now — stop the stack, move the cluster, and re-render (or edit
`persist.pgdata.subpath` and the postgres bind to `./data/pgdata` by hand):

```sh
angee down
mv pgdata data/pgdata
angee stack update --template
angee dev
```

For the `0.1.5` local-stack layout change, stop the stack before moving the
database directory:

```sh
angee down --root ~/.angee
mkdir -p ~/.angee/data
mv ~/.angee/pgdata ~/.angee/data/pgdata
angee stack update --root ~/.angee --template
angee dev --root ~/.angee
```
