# Get Started with Angee

> **In a hurry?** Jump straight to the
> [VPS quickstart](#quickstart-a-dev-vps-end-to-end) — a clean Ubuntu box to a
> full HTTPS dev stack with a Claude Code agent, in four commands.

This is the front door. Read it once, end to end, and you will know what Angee
is, what you can build with it, how much exists today, and exactly what to run
on a fresh machine. Everything here links out to the doc that
owns the detail — this page stays the map, not the territory.

## What is Angee?

Angee is a platform for building **agent-native applications**: products that
humans and agents operate together. It binds boring, proven libraries into one
deterministic product surface so that the hard, repetitive problems — auth,
permissions, data, deployment, gitops, UI layouts — are solved once and inherited
everywhere, instead of re-solved per project.

Angee comes in two halves. Knowing which half owns what is the whole mental
model:

### The operator

The **operator** is the self-managed stack manager — Angee's control plane. It
is a Go CLI (`angee`) and an HTTP daemon (`angee-operator`) that pulls your
source repositories and composes them into two things: **Workspaces** — a set
of Sources and/or agentic configuration, materialized as files — and
**Stacks** — the runnable unit, in a **dev** or **prod** flavor — which it
brings up on docker-compose or process-compose. One `angee.yaml` describes a
Stack in either flavor, so what you build against a Workspace's Sources promotes
to a production Stack by pointing it at those same Sources.

One operator runs against one Stack root and owns everything reachable from it:
Stacks, Services, Jobs, Sources, Workspaces, secrets, and ports — exposed over
CLI, REST, **and** GraphQL so a human, a script, or an agent drives the exact
same lifecycle. The operator is deliberately framework-agnostic: it knows
nothing about Django or React, it just runs whatever Services you declare.

> The operator lives in its own repository, `ang-ee/angee-operator`, and its full docs are
> published at **[docs.angee.ai](https://docs.angee.ai)** — start with
> [Concepts](https://docs.angee.ai/guide/concepts).

### Django / React Runtime

The **Django / React Runtime** — `ang-ee/angee-django` — is the **framework** and
the **framework addons** that ship with it, and it is the first and default **Host**:
the application runtime that runs *inside* an operator-managed Service.

The framework is a thin composition layer. You write **source models**
(abstract Django models), GraphQL contributions, REBAC permissions, and React
views inside **addons**; the **composer** assembles those addon contracts into a
concrete, runnable Django + GraphQL + React application under a generated
`runtime/` tree. The upstream `django-compose` library owns composition; Angee addons
contribute project defaults, reusable models and product capabilities, including
GraphQL. The first question for any change is always *which level owns it.*

Concretely, you build in **addons**, and each addon bundles two halves that ship
together: a **Django app** — models, permissions, and operations — and the
**React components** that render it. You never wire them together by hand. From
your declarations the composer emits a **production-ready, typed API** — a GraphQL
schema and the matching TypeScript contract — so the frontend talks to the
backend through a generated, type-safe client that is always in sync. Write a
field or an operation in Python, and the React side sees it, fully typed, with no
hand-written API layer in between. You write Django and React; the seam between
them is generated, not maintained.

And every app the runtime composes is reachable three ways at once: a **React UI**
for people, a **typed API** for systems, and an **MCP** tool surface for agents.
Your data, your knowledge, your files — any domain you model — becomes available
to **users, systems, and agents** alike, all through the same permissions. At its
heart, that is what `angee-django` does: it **connects your domain data to agents,
safely**, and serves it to whoever — or whatever — is allowed to ask.

> The vocabulary (addon, composer, host, project, source model, seams…) is
> defined once in the [Glossary](../glossary.md). The root rules and how the
> framework composes live in [`AGENTS.md`](../../AGENTS.md).

So: **the operator runs things; the Django / React Runtime decides what those things are.**

## What can you build with Angee?

Anything you would build with Django and React — but with a large share of the
problems pre-solved out of the box. For example:

- A **personal assistant**.
- A **company CRM** or internal "company OS".
- A **marketing website and blog**.
- A **customer-service** desk.
- Effectively any **SaaS-like product**.

You bring the product logic; Angee brings the composed foundation under it.

## What's included?

A quick tour of what Angee composes for every project on top of plain Django +
React — see **[Features](../features.md)** for the complete list and how each one
works:

- **Workspaces and services** — isolated environments composed from Sources
  and/or agentic configuration, plus the long-running workloads (Services)
  behind them, managed by the operator.
- **Agent runtimes** — persistent agents that run as Services and drive the
  product through the same control plane.
- **Storage management** — files and blobs with upload, MIME detection, and
  presigned flows.
- **Knowledge management** — structured and searchable product knowledge.
- **Workflows** — orchestration of multi-step, long-running work.
- **Integrations** — connectors to outside systems and OAuth providers.
- **Communications** — messaging and notification channels.
- **Personal relationship management (PRM)** — the current base for parties,
  relationships, communication, shared spaces, and stay-in-touch intent. CRM
  composes over that base; partner relationship management is a possible future
  addon, not a capability built today.
- **UX with different layouts** — public, app, and operator UI layouts built from
  one component system and themeable by tokens.

## How much of this is built today?

The [feature list](../features.md) distinguishes shipped capabilities from planned
work. Angee remains an early alpha preview; addon availability and production
readiness are separate questions.

Concretely, today:

- **Already landed here.** The operator (Stacks, Services, Jobs, Sources,
  Workspaces, secrets, ports, and gitops topology over CLI, REST, and GraphQL),
  composition from source models to `runtime/` through `django-compose`,
  and the framework addons: GraphQL via strawberry-django, relationship-based
  authorization (REBAC), aggregates, tiered resources, changeset history in
  Activity with revert, and the React frontend (layouts, list/board/form views).
- **Also landed.** Agents, integrations, knowledge, storage, communications,
  and MCP are available as addons. Knowledge's optional
  [`knowledge_graph_pgvector`](../../src/angee/knowledge_graph_pgvector/README.md)
  addon adds hybrid full-text and vector search over readable passages.
  Knowledge's search pane accepts questions across readable vaults or the
  selected vault. It requires PostgreSQL with pgvector; vaults select an
  embedding model to enable vector search. See the
  [PostgreSQL prerequisites](../checks.md#local-postgresql-prerequisites).

The shared owners let addons compose existing behavior and permission rules.
See [Checks](../checks.md) for automated coverage and the browser checks that
still require manual verification.

For exactly which libraries are wired versus still proposed, the
[opinionated stack](../stack.md) is the source of truth; for the full breakdown
of every capability see **[Features](../features.md)**.

## When will it be ready for production?

Production readiness is assessed capability by capability as the operator,
framework core, and addons harden. Angee remains an **early alpha preview** for
prototyping and shaping the framework; there is no current production release
date.

## How do I get it?

Angee is open source under the **LGPL-3.0** license. The operator installs as a
binary; its default template knows the framework source repositories, so you do
not clone them by hand. `angee dev` materializes the sources declared by the
rendered stack.

## Set it up

The default `dev` Stack template renders the project host, then `angee dev`
materializes its framework sources and boots the complete stack.

1. **Install the `angee` CLI (0.30 or later).**

   ```sh
   brew install ang-ee/tap/angee
   ```

   Or use the release installer:

   ```sh
   curl -fsSL https://raw.githubusercontent.com/ang-ee/angee-operator/main/scripts/install.sh | sh
   ```

   You also need **Docker** (for container Services), **process-compose** (for
   local Services), and **git** (for git Sources). See the operator's
   [Getting started](https://docs.angee.ai/cli/getting-started) for details.

2. **Render and bring up a stack.**

   Before `angee init`, check for an existing current or ancestor
   `angee.yaml`. If one exists, it already owns this checkout: use that
   `ANGEE_ROOT` — never initialize a stack under a source checkout.
   On macOS, do not choose a path under `/tmp`: its symlinked path currently
   trips the operator's persistence check.

   ```sh
   angee init myproject --input celery_lane_routing=true   # dev is the default template; add -y for non-interactive use
   cd myproject
   angee dev              # install, compose, author the history, provision, boot
   # Review and commit runtime/*/migrations.
   angee secret reveal admin-password   # sign in as admin with this password
   ```

   The first `angee dev` runs the whole chain: `deps` and `py-sync` install,
   `compose` generates the runtime, `makemigrations` writes every migration the
   composition needs (on a new host, the whole history), and `provision` applies
   it. Review and commit `runtime/*/migrations`; container deployments consume
   that history. Every later chain run does the same for an addon you install,
   including the migration of a model it extends, and for your model changes, so
   restarting is enough. A change that would drop stored data stops the chain
   with the drop guard's remedy. A database that already records history the
   files lack is adopted when its tables match, and refused with each difference
   otherwise ([project migration history](../composer.md#project-migration-history)).
   The first provision also creates the administrator you sign in as:
   `admin_username` (`admin` by default) with the generated `admin-password`
   secret.

   There is no `--dev` flag: `dev` is the default value of `-t/--template`.
   `angee dev` is the supported bring-up command for the whole local stack;
   `angee up` starts container Services only. Don't start Django, Vite, Daphne,
   or workers by hand, and restart them through the operator, which keeps
   running while it restarts them
   ([Restart the running stack](#restart-the-running-stack)). The rendered manifest declares the consolidated framework
   source plus optional external sources; `angee dev` materializes them, cuts the
   `src` workspace, and runs the composed host at the stack root against its
   slots.

With Celery enabled the stack reserves `control` for recovery and supervises
one `celery-beat`. Use `celery_queues` only for extra threads queues. See
[Jobs](../../src/angee/jobs/README.md#upgrading-a-stack) for the cutover
from an older stack. For hosts without `angee.jobs` or with separately managed
workers and beat, `enable_celery=false` omits all Celery services, their
dependency holds and the queue settings. `INSTALLED_APPS` controls app activation.

### Stage Celery lane changes

For a **new stack**, pass `--input celery_lane_routing=true` at creation as
in the examples. The template defaults to false so a plain
`angee stack update --template` on a Step 4 stack adds the agents worker
without publishing to it. Subsequent updates reuse the recorded answer.

On an **existing stack**, deploy the job router and workflow workload
classification first. Keep new routes off until the workers subscribe. **Before enabling bulk
anywhere, deploy drain-aware bridge sync (#807) on every worker that can run
syncs, including the general fallback.** A single adapter call may still
outlast the grace. Check [capacity](../stack.md#celery-worker-shutdown) first.

| Input | Default | Dedicated worker |
| --- | --- | --- |
| `celery_agents_concurrency` | 8 | `celery-agents` runs turns on up to eight threads |
| `celery_bulk_concurrency` | 0 | Start with one prefork child on `celery-bulk` for syncs and bulk steps |
| `celery_workflow_concurrency` | 0 | `celery-workflows` runs executions and wakes on prefork |

Zero omits that worker. Never rename queues. With routing off, all three
optional lane settings are absent and the general worker subscribes to
`celery,workflows,agents,bulk`. Each configured dedicated worker also
subscribes to its queue. Control and explicit live queues stay separate.

**Gate each stage against the render you just applied.** Set `ANGEE_ROOT` to
the absolute stack root. Define the functions for your runtime once. Each
`check_coverage` reads that stack's current `angee.yaml` again.

In process mode, set `APP_ROOT` to the absolute path of `sources.app.path`
and run in the current provision environment. You can leave
`ANGEE_JOB_LAYOUT` unset on the checker.

```sh
host_manage() (cd "$APP_ROOT" && uv run --no-sync python manage.py "$@")
check_coverage() {
  host_manage jobs status --check coverage --layout-from "$ANGEE_ROOT/angee.yaml"
}
```

In Docker mode mount the current render read-only in the provision container.

```sh
host_manage() {
  docker compose -f "$ANGEE_ROOT/docker-compose.yaml" run --rm --no-deps -T \
    -v "$ANGEE_ROOT/angee.yaml:/angee.yaml:ro" \
    provision uv run --no-sync python manage.py "$@"
}
check_coverage() {
  host_manage jobs status --check coverage --layout-from /angee.yaml
}
```

Require `check_coverage` to exit 0 before advancing. A stale shell and
unrestarted workers can agree on the previous stage. If the checker's
layout or routing differs from the file, [coverage](../../src/angee/jobs/README.md#worker-coverage)
exits 2. Refresh the provision environment and check again.

Each lane change updates the shared environment of every Python service
and job. **Restart all workers at every stage**, including `celery-agents`
even for a bulk change. Allow time for running turns to drain. Django and
one-shot jobs do not need a restart for the layout alone. Beat has no layout.
Restart Django and beat when their routing changes. Use the operator's
[`restart`](#restart-the-running-stack) for changed definitions.

**During upgrade**, until every worker supports the check and the stack
has been re-rendered with `ANGEE_JOB_LAYOUT`, keep the manual gate at
each step. Run `host_manage celery inspect active_queues`, match every
expected worker and exact subscription against its rendered command and
verify pools separately. Missing replies block the change. The old inspect
client can restore expired Redis deliveries.

**First upgrade** uses two renders. Preview the agents change with

```sh
angee --root "$ANGEE_ROOT" stack update --template --dry-run --input celery_agents_concurrency=8 --input celery_lane_routing=false
```

1. Review the diff, preserve the stack's other inputs and apply without
   `--dry-run`. Restart all workers through the operator.
   In process mode restart the process-compose supervisor to load added
   services. In Docker start the new service. Keep routing off.
2. Run `check_coverage`. The new worker consumes
   its own queue and the general worker consumes all four queues above.
3. Re-render with `--input celery_lane_routing=true` and the same capacities.
   Restart Django, beat and all workers. Repeat `check_coverage`. The general worker should
   now consume `celery` plus only lanes without dedicated capacity.
   Check that the reported ready depth across priorities returns to zero at rest
   for each queue. Watch workflow `dispatches` on narrow lanes.

**Add one lane after routing is on.** Keep `celery_lane_routing=true`.
Set `celery_staged_lane` to `agents`, `workflows` or `bulk` in the same render
that adds capacity. For example, after deploying #807, preview with

```sh
angee --root "$ANGEE_ROOT" stack update --template --dry-run --input celery_bulk_concurrency=1 --input celery_staged_lane=bulk
```

Apply and restart as above. Run `check_coverage`
with both the general worker and the new worker consuming `bulk`. Existing
agents and workflow routes remain in place. Then
re-render with `--input celery_staged_lane=none`, restart Django, beat and
all workers and repeat `check_coverage`. Only the dedicated
worker should now consume `bulk`. Stage one change at a time.
Setting `celery_lane_routing=false` returns all three lanes to
general prefork capacity, including turns normally handled by eight threads.

**Remove one lane** in the opposite order.

1. Set `celery_staged_lane` to the lane being removed **with its worker still
   rendered**. Apply, restart Django, beat and all workers and run `check_coverage`.
   A general worker that has yet to widen its subscriptions fails the gate.
2. Only then set that concurrency to zero and re-render. Stop the dedicated
   worker through the operator so reserved deliveries can return to the queue.
   If the update retained its service entry, remove it after stopping it,
   for example with `angee --root "$ANGEE_ROOT" service destroy celery-workflows`.
   Restart all remaining workers with the new layout. Require
   `check_coverage` to pass. A retired worker
   still answering counts as extra and gives exit 2.
3. Reset `celery_staged_lane=none`, apply, restart all remaining workers
   and repeat `check_coverage`.
   Keep fallback subscriptions for old messages and retries.
   A [rollback to an older template](../../src/angee/jobs/README.md#rolling-back-to-a-template-without-lane-coverage)
   needs a full drain.

### A consumer product's dev stack in one command

When a product's addons live in their own repositories, give those
repositories to `angee init` and name the apps to enable:

```sh
angee init shop-dev --yes --input celery_lane_routing=true \
  --input project_name=shop --input addon_namespace=shop \
  --input sources_home="$HOME/Work/sources" \
  --input roots=shop.storefront,shop.checkout \
  --repository acme/angee-shop
cd shop-dev && angee dev
```

The first `angee dev` brings it up as in step 2.
[Templates](../../templates/README.md#develop-a-consumer-product-in-one-command)
says what each repository becomes, and how `settings_file` adds the product's
own settings.

For a database on a PostgreSQL server the stack does not run, pass its database
and role, then store the role's password once before the first start:

```sh
angee init shop-dev --yes … --input postgres_mode=external --input celery_lane_routing=true \
  --input postgres_db=<db> --input postgres_user=<role>
cd shop-dev
angee secret set db-password --stdin
angee dev
```

[Connect to shared servers](../../templates/README.md#connect-framework-dev-stacks-to-shared-postgresql-and-redis-servers)
covers the host, the port and Redis. For automation, pipe the password from a
secrets tool into the same command:
`<secrets tool> | angee --root <root> secret set db-password --stdin`.

### Containerized mode and remote hosts

Commit the project's migration history from its development host before
deploying it to a container stack such as `stacks/local`, which consumes that
tracked history and never creates it. A dev stack writes the first migration of
each new history label on every chain run, in either runtime, Docker mode
included. The exception is a [staging host](#a-staging-host-in-one-command),
which authors its own history on every chain run and treats its data as
disposable.

`runtime_mode` is a template input (a recorded answer, so one stack can switch
later): the default `process` runs Django, Celery, Vite, and Storybook as local
processes, while `docker` runs every application service in containers — the
host then needs only the `angee` binary, Docker, and git (no uv, node, or
pnpm). Docker mode also runs a headless Playwright browser server and a
Playwright MCP service behind the stack's edge, both reachable only with an
operator-minted route token.

```sh
angee init myproject -t dev --input runtime_mode=docker --input celery_lane_routing=true
```

On a remote host, add a public DNS name and the edge serves the whole UX over
automatic Let's Encrypt TLS (ports 443/80; the Vite UX at the domain root,
agent chat at `wss://<domain>/<service>/`, Playwright MCP at
`https://<domain>/playwright-mcp/mcp`):

```sh
angee init myproject -t dev --input runtime_mode=docker --input ingress_domain=dev.example.com --input celery_lane_routing=true
```

The stack root must live on the machine whose Docker daemon runs it (bind
mounts resolve on that filesystem) — ssh in and run `angee` there rather than
pointing a remote `DOCKER_HOST` at it. With the default `localhost` domain the
edge stays plain HTTP on `edge_port` and the UX is published directly.

To serve further host names from the same stack (for example one per app that
`ANGEE_UI.shell.hosts` selects), point their DNS at the host and list them in
`ingress_aliases`, comma-separated: `--input ingress_aliases=ap.example.com,crm.example.com`.
The edge serves them as the same site with a certificate each; `ingress_domain`
stays the canonical origin. This needs an operator with `ingress.aliases` (v0.20.0).

### A staging host in one command

To put a product on a remote host without carrying a project repository there,
render `stacks/staging`. It needs Docker with the compose and buildx plugins,
git, the `angee` CLI (0.30 or later) and a DNS A record for the name:

```sh
angee init /srv/shop -t staging --yes --input celery_lane_routing=true \
  --input project_name=shop --input ingress_domain=shop.example.com \
  --repository git@github.com:acme/angee-shop.git \
  --extra-source git@github.com:acme/angee-catalog.git \
  --input roots=shop.storefront,shop.checkout \
  --input settings_file=workspaces/src/angee-shop/deploy/settings.yaml
# one deploy key per private repository, read from a file you already hold
angee --root /srv/shop secret set deploy-key-angee-shop --stdin < ~/keys/shop
angee --root /srv/shop secret set deploy-key-angee-catalog --stdin < ~/keys/catalog
angee --root /srv/shop up
angee --root /srv/shop secret reveal admin-password
```

`angee secret list` names the deploy keys the stack requires; `angee up`
stops before cloning and gives the command for any key still unset. It clones the
repositories, cuts the `workspaces/src` slots, installs, composes, authors the
host's migration history, provisions with a first administrator and builds the
SPA. On an empty database the first `provision` alone takes several minutes (about
8.5 for the Omelas composition, most of it in a few large initial migrations); it
is working, not hung. The flags, the deploy keys and the disposable-data contract are described in
[Templates](../../templates/README.md#deploy-a-staging-host-in-one-command).

### Quickstart: a dev VPS end to end

The complete recipe, validated on a clean Ubuntu 24.04 VPS — from empty box to
the web console over HTTPS with a Claude Code agent modifying the framework.

**You need**: a VPS with 6+ CPUs / 8 GB+ RAM / 40 GB+ disk and a public IP; a
DNS A record for your hostname (say `dev.example.com`) pointing at it; and
Docker with the compose and buildx plugins, plus git:

```sh
sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2 docker-buildx git
sudo usermod -aG docker "$USER" && newgrp docker
```

Install the CLI (**v0.10.6+** — older CLIs did not start the HTTPS edge from a
bare `angee up`; the installer always ships the latest release, and
`releases/latest/download/angee-linux-<arch>.tar.gz` is the manual
alternative), then render and boot:

```sh
curl -fsSL https://angee.ai/install.sh | sh

mkdir angee && cd angee
angee init . -t dev --yes --input celery_lane_routing=true \
  --input runtime_mode=docker \
  --input ingress_domain=dev.example.com \
  --input addons_profile=full
angee up
```

The Docker operator uses the host's own SSH for git (Sync base, source
fetches): `operator_home` defaults to the home of the user running `angee init`,
recorded as an absolute path, and the operator container runs with that `HOME`
and reads its `.ssh` read-only at the same path. Run `init` as the user who will
own the stack root, or pass `--input operator_home=/home/<user>`. That user's
`~/.ssh` must exist with the config and keys the stack's remotes need, and
`known_hosts` must list the git host. If the operator fails to start with
"bind source path does not exist: <home>/.ssh", create it
(`install -d -m 700 ~/.ssh`) and add the keys.

The ARP source is opt-in (`--input include_arp=true`). For a deployment
that fetches it over SSH with a deploy key behind a host alias, also pass
`--input arp_repo=git@github-example:org/repo.git`; both are recorded
answers, so a later stack update keeps the remote instead of resetting it to
the https default.

`init` renders from the published template registry in seconds; `angee up`
pulls the images, cuts the `workspaces/src` framework workspace, starts every
container (operator and edge included), and runs the first provision —
migrations, permissions, starting data and the first administrator. Demo data
loads only when `ANGEE_RESOURCE_INCLUDE_DEMO` is set. First boot is
**5–10 minutes**; follow it with `docker compose logs -f django`. Then open
`https://dev.example.com` and sign in as `admin` with the generated password:

```sh
angee secret reveal admin-password
```

`addons_profile=full` composes the whole platform, including the Agents suite.
To put a Claude Code agent to work on the framework itself:

1. **Connect Anthropic**: Agents → Providers → **Connect** on the Anthropic
   card (your Claude account, or attach an API-key credential). The provider
   credential serves every Anthropic-model agent.
2. **Create the agent**: Agents → **New agent** — a Claude model, runtime
   **claude-code**, workspace template **src**, service inputs
   `{"flavor": "dev"}`. The seeded *Framework Dev Agent* under Agents →
   Templates shows the reference shape.
3. **Provision** the record: the operator cuts the agent its own src workspace
   (slots on a `<stack>/<agent>` branch) and builds its container — a
   few minutes the first time.
4. Work with it in the **Chat** on its session page, or hands-on inside the
   same workspace over `docker compose exec` (the dev flavor ships the
   interactive CLI, and the image already runs as the `node` user, so no
   `-u` is needed):

   ```sh
   # the service is agent-<workspace-slug>; the seeded agent is agent-angee-developer
   docker compose exec -it agent-angee-developer claude
   ```

Commits stay on the agent's workspace branch; publish with
`angee ws source push`. From here you are modifying Angee itself — the
workspace slots are the real framework repos.

### Optional Ollama inference

The dev stack can run one shared, operator-managed Ollama container for local
inference. It is disabled by default because the image and model store are large.
Enable it when rendering the stack:

```sh
angee init myproject --input enable_ollama=true --input ollama_port=11434 --input celery_lane_routing=true
cd myproject
angee dev
# In another shell after the stack is up:
docker compose -f docker-compose.yaml exec ollama ollama pull llama3.2
```

The model pull is deliberately manual; downloaded models persist in the stack's
`./ollama` store across restarts. The `ollama` inference backend defaults to
`http://localhost:11434/v1`, which reaches the published port from the local
Django and Celery processes. If `ollama_port` is changed or leased to a workspace,
set the Ollama inference provider row's `base_url` to
`http://localhost:<ollama_port>/v1`.

Native `uv sync --locked` installs the project's distributions on a stopped/new
host; it does not compose output. `uv run --no-sync python manage.py compose`
runs the native compiler before ordinary serving/management processes consume
its receipt. The authored `settings.py` calls `angee.base.conf.configure` and
`manage.py` delegates to `angee.server.management.execute`. Database changes
belong to the separate `manage.py provision` operation. `uv build` builds
archives only. [Checks](../checks.md#composition-and-schema) owns command context
and ordering. To work on a change in
isolation, add a Jujutsu (jj) workspace of the framework's source store under
the stack's `workspaces/` directory. Its bookmark is named `<stack>/<name>`, the
stack's name being the branch namespace so stacks sharing one source store or
one fork never collide (shared work uses a `feature/<topic>` bookmark instead).
The [workspace workflow](../../.agents/skills/angee-workspace/SKILL.md#create-workspace)
owns the commands.

A jj workspace is a second working copy of the source. It does not create an
isolated running host or database: run web checks and browser verification in
the stack's `src` workspace after merging the bookmark there. A stack rendered
with the defaults cuts its `src` workspaces as git worktrees, so do not create
workspaces with `angee ws create` there. A stack rendered with `slot_mode: jj`
cuts them as jj workspaces instead: there `angee ws create` makes them, and the
operator's workspace verbs sync and publish them
([Templates](../../templates/README.md#cut-workspace-slots-as-jj-workspaces)).

### Restart the running stack

The angee operator is the stack's monitoring and management service. It is not
part of the application: it supervises the frontend, the backend and the
workers, and it keeps running while it restarts them. Use it for every restart,
whether from the CLI, its API, or **Settings > Operator** in the app. Never kill
or relaunch processes by hand; a process started outside the operator is one it
can no longer see or restart. Run these from the controlling stack root
(`ANGEE_ROOT`):

```sh
# The whole application: deps on framework-dev stacks.
angee --root "$ANGEE_ROOT" job run deps --chained-restart

# Instance stacks start their dependency chain at native Python sync.
angee --root "$ANGEE_ROOT" job run py-sync --chained-restart

# Recompose after source changes when native packages are already synchronized.
angee --root "$ANGEE_ROOT" job run compose --chained-restart

# One or more services by name; also `start` and `stop`
angee --root "$ANGEE_ROOT" restart django celery-worker
```

- **Whole application.** This is the same as **Settings > Operator > Restart
  application**. The stack's restart job is `ANGEE_OPERATOR_RESTART_JOB` in its
  `angee.yaml`. The job runs, then its downstream jobs, then every service that
  waits on them restarts. On a dev stack that sequence is:
  - `deps` authors an absent lock once on a fresh generated host, then runs
    `pnpm install --frozen-lockfile`;
  - `py-sync` stops its declared held Django/workers and installs native packages;
  - `compose` holds the same Python consumers and emits verified model and capability artifacts;
  - `provision` performs native history checks, migrations and idempotent hooks;
  - `operator-schema` exports the daemon SDL; frontend dev/build waits for its
    inputs and Vite awaits shared generation before serving or bundling;
  - successful chained recovery reapplies held and dependent services once.

  A direct `compose` run holds Django and the workers so their serving leases
  cannot block publication. With `--chained-restart` it selects downstream jobs,
  not its `py-sync` prerequisite; dependency changes still require the
  whole-application restart.

  The operator keeps held services stopped across the entire selected job graph.
  Failure or cancellation leaves them stopped. Running `py-sync` or `compose`
  without `--chained-restart` intentionally leaves holds stopped; it never
  resumes consumers before required compose and provision steps. Plain service restarts remain
  separate operations.

  Postgres, Redis and the operator keep running, so the operator stays
  reachable throughout and reports the restart's progress.
- **Dependency changes.** Apply them with the whole-application restart. Never
  run `uv sync` or `uv lock` on the stack's venv while the stack is running:
  long-lived workers that later import a changed module mix old and new code and
  fail. The declared `py-sync` → `compose` → `provision` chain completes before held
  workers recover. Ordinary `uv run --no-sync` management and serving commands cannot
  trigger an implicit rebuild.
- **One service.** Use `angee --root "$ANGEE_ROOT" restart <name>` after
  changing its definition. From angee-operator v0.30.0, `start` applies the
  current definition to a stopped service but leaves a running one alone.
  Restart the process-compose supervisor to load newly added local services.
- **Operator API.** Every operator command is also an API call. The stack's
  operator serves GraphQL at `http://127.0.0.1:<operator port>/graphql`, with
  `Authorization: Bearer <operator token>`:
  - `jobRun(name, chainedRestart: true)` starts the whole-application restart;
  - `jobRunOperation(id)` follows its progress;
  - `jobRunPreview(name, chainedRestart: true)` lists the jobs and services it
    would touch, without running anything;
  - `serviceRestart(name)`, `serviceStart(name)` and `serviceStop(name)` act on
    one service.

  `angee --operator <url>`, or `ANGEE_OPERATOR_URL`, sends the CLI's commands to
  that API instead of running the operator in-process against `--root`.

#### Graceful Celery restarts

On a warm stop the supervisor signals the Celery parent. Docker's Tini
already forwards SIGTERM to its direct child. The
[stack template](../../templates/stacks/_shared/stack-body.yaml.jinja)
sets these limits in both modes.

| Service | Stop grace | Work allowed to finish |
| --- | ---: | --- |
| `celery-worker`, `celery-workflows`, `celery-agents`, `celery-bulk` | 60 s | Turn settlement, workflow interruption or a sync checkpoint |
| `celery-queues` | 70 s | Live session shutdown and child cleanup (about 65 s) |
| `celery-control` | 30 s | Bounded ticks and recovery sweeps |
| `celery-beat` | 10 s | Scheduler shutdown |

The operator stops held services one at a time. With all seven roles,
allow up to about six minutes for Celery stops alone. On workers running
turns, keep the grace at least 30 seconds above `ANGEE_JOBS_DRAIN_DELAY`
(default 10 seconds). That typically leaves 50 seconds for interruption
and settlement. Celery task limits can cut this short, and a blocked
call or database can outlast the grace and require recovery. On Linux
the drain cannot protect a replacement prefork child created after a child
crash. See [worker shutdown](../stack.md#celery-worker-shutdown).

**First upgrade.** The first stop still uses the old live definition.
In process mode a group SIGTERM can kill prefork children immediately.
The old 10-second grace in either mode leaves no room after the drain delay.

1. Upgrade to **angee-operator v0.30.0 or later** and confirm the version
   before re-rendering. Upgrade the host CLI for process stacks and the
   operator image for Docker. Update the framework to a release with both
   the worker drain and the new template.
2. Follow [staged enablement](#stage-celery-lane-changes) for new lanes.
   Preview with `angee --root "$ANGEE_ROOT" stack update --template --dry-run --input celery_lane_routing=false`.
   Check the role graces above and `stop_parent_only: true` on every local
   Celery service, including beat. Docker services omit the field.
3. **Quiesce fully.** Pause submissions, approval resumptions and new
   workflow dispatch. Drain pending deliveries and wait for all active
   work to finish. Run the [turn and workflow checks](../../src/angee/agents/README.md#deploying-or-rolling-back-turn-leases)
   with ingress closed. Keep it closed through verification.
4. Apply the previewed inputs without `--dry-run` and run the
   [whole-application chained restart](#restart-the-running-stack).
   Use `restart` for changed services. A plain `start` can leave the old
   definition running.
5. Verify the **live** definitions. In process-compose, inspect
   `GET /process/info/<name>` for each Celery role. Expect a command
   beginning with `exec`, and `shutDownParams` with `parentOnly: true` and
   `shutDownTimeout` in seconds as above. For Docker, inspect each
   container's `Config.StopTimeout` and check that Tini is PID 1.
   On a test stack, restart a worker during a long turn. Check for warm
   shutdown, a drain after the configured delay if still busy, and no
   `WorkerLostError`. Confirm the turn finishes or settles as interrupted
   and the replacement worker runs the next message.

**Rollback.** Pause submissions and resumptions. Complete the
[lane rollback checks](../../src/angee/jobs/README.md#rolling-back-to-a-template-without-lane-coverage)
before removing queue coverage. Keep the new operator
while you re-render and apply the previous template and run the same
chained restart. This stop uses the new grace. Verify that the manifest
omits `stop_parent_only` and the live definitions again show 10 seconds
and no `parentOnly`. Only then downgrade the operator. Older versions
reject the field even if set to false. Reverting the drain code leaves
failed turns failed.

### Profile live requests

[`angee.server`](../../src/angee/server/autoconfig.py) profiles live HTTP requests
with [django-silk](https://github.com/jazzband/django-silk) when a project opts in.
Silk records each request's headers, body and response, and every ORM statement
with its traceback and timing, into the project database, and serves a UI over
them. It is a development and staging tool: enabling it adds silk's tables, and
system check `angee.server.E002` refuses it with `DEBUG` off unless the project
sets `ANGEE_PROFILING_ALLOW_PRODUCTION: true` in `settings.yaml` (an environment
string is not accepted).

1. Install the extra: add `"angee-server[profiling]"` to the project's
   `[project].dependencies` in its `pyproject.toml`.
2. Opt in: add `silk` to `INSTALLED_APPS` in the stack's `settings.yaml`.
3. Apply both with the whole-application restart from the stack root,
   `angee --root "$ANGEE_ROOT" job run deps --chained-restart`. The chain installs
   the extra, recomposes, and `provision` applies silk's migrations.
4. Sign in to the app as a platform admin, then open `/profiling/` on the Django
   server's own address, using the app's host name so its session cookie applies.
   The UI dev proxy and the ingress route only the app's API paths.

With `silk` rooted, the server puts silk's middleware first, so it records the
queries of every middleware after it, and mounts silk's UI at `profiling/` beside
Django's own static view, which serves silk's stylesheets and scripts under
`/static/` only while `DEBUG` is on. Production serving of `/static/` is the
ingress's job: the stack ingress forwards `/static/*` to Django, which has no
static view with `DEBUG` off, so there silk's UI renders unstyled. Only
signed-in users that the `ANGEE_PROFILING_PERMISSION` hook admits can open it;
IAM fills the hook with its platform-admin check. Silk keeps the latest 1,000
requests and skips the stack's readiness probe. Its cProfile profiler stays off,
which is silk's default; set `SILKY_PYTHON_PROFILER: true` only while you profile
one request at a time. Any `TEMPLATES` or `SILKY_*` value in `settings.yaml`
replaces the server's default for that setting. Silk's middleware is
synchronous, so Django runs each profiled request through a thread on the ASGI
stack, and the recorded timings include that thread handoff.

Silk profiles requests on a running stack;
[`measure_graphql_document`](../../src/angee/graphql/testing/documents.py)
replays one GraphQL document in-process as one actor and pins its statement
ceiling in tests ([GraphQL Document Budgets](../checks.md#graphql-document-budgets)).
Find a slow request with silk, then pin the fix with a document budget.

To turn profiling off, remove `silk` from `INSTALLED_APPS` and restart; silk's
tables remain. To drop them, run `uv run --no-sync python manage.py migrate silk zero`
from the stack root first, while `silk` is still installed.

## What's needed for agents to self-build?

Angee is built so an agent can drive the entire loop, because every operation is
exposed on the same CLI + REST + GraphQL surface a human uses. Two layers
cooperate:

- **The operator gives agents a control plane.** An agent declares Sources,
  creates source **Workspaces**, inspects per-slot Git state, and integrates
  changes through workspace source operations. Running-host isolation requires
  a separately configured stack; a source workspace alone does not provide it.
  Publication and production promotion remain separate authorized operations.
  This loop is described in full under
  [What "Self-Building" Looks Like](https://docs.angee.ai/guide/concepts#what-self-building-looks-like).
- **The framework gives agents a native package build.** Inside the host, an agent
  changes source models and addons, runs the explicit native `compose` job, and
  authors native migrations with `uv run --no-sync python manage.py makemigrations`.
  Native `runtime/<label>/migrations/` packages are reviewed and committed. Native
  migration checks validate tracked history; `uv build` builds distribution wheels. The operator's declared DAG installs packages and
  composes artifacts before running `manage.py provision`, then starts services.
  Provision uses the prebuilt registry for read-only drift validation, migrate,
  policy sync and declared addon commands; it never compiles or rewrites history.
  Each capability and fact has one owner, so an agent changes that owner rather
  than re-deriving or monkey-patching it.

In short, agents self-build because the operator makes the *lifecycle*
scriptable and the framework makes the *application* a deterministic build from
source — the same contracts, whether a human or an agent is at the controls. The
shared slash commands and sub-agents that support this work live in
[`.agents/`](../../.agents/README.md).

## Where to next

This page is part of `docs/howto/` — the human-readable guide. It points at the
docs that own each detail:

- **[Glossary](../glossary.md)** — the shared vocabulary (addon, composer, host,
  source model, seams…).
- **[Opinionated stack](../stack.md)** — which library owns which concern, and
  what is locked versus proposed.
- **[Development guidelines](../guidelines.md)** — the process and coding
  principles for all work here.
- **[Backend guidelines](../backend/guidelines.md)** and
  **[Frontend guidelines](../frontend/guidelines.md)** — the language-specific
  rules.
- **[Composer](../composer.md)** — how addon contracts become a runnable
  project.
- **[`AGENTS.md`](../../AGENTS.md)** — root rules and how the framework composes.
- **[docs.angee.ai](https://docs.angee.ai)** — the operator: concepts, the
  `angee.yaml` manifest, templates, commands, and the REST + GraphQL API.

As the docs grow, deeper how-to guides will join this folder and generated API
references (extracted from the code's own docstrings) will live alongside them —
the code stays the spec; these guides carry the intent.
