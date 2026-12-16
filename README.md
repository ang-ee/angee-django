# angee-django

**Developer framework and reusable addons for building Django + React applications
on the [Angee platform](https://angee.ai).**

[![License: LGPL v3](https://img.shields.io/badge/License-LGPL%20v3-blue.svg)](https://github.com/ang-ee/angee-django/blob/main/LICENSE)
[![Docs](https://img.shields.io/badge/docs-docs.angee.ai-1f6feb.svg)](https://docs.angee.ai)
![Python](https://img.shields.io/badge/python-3.14%2B-3776AB.svg)
![Django](https://img.shields.io/badge/django-6.1-092E20.svg)
![React](https://img.shields.io/badge/react-19-61DAFB.svg)
![Status](https://img.shields.io/badge/status-early%20alpha%20preview-orange.svg)

![Angee agent-native app collage](https://raw.githubusercontent.com/ang-ee/angee-django/main/docs/screenshots/angee-readme-collage.png)

> **For developers, not end users.** This repository is the framework source for
> teams building Angee applications and addons. If you want a product to use,
> start with a product-specific distribution built on Angee.

Public [feed streams and held replies](src/angee/posts/README.md) compose
[integration discovery](src/angee/integrate/README.md),
[delivery settlement](src/angee/messaging/README.md) and
[workflow conversations](src/angee/workflows_posts/README.md). Generic
[knowledge contribution workflows](src/angee/workflows_knowledge/README.md) compose the
same engine with actor-scoped page owners.

> **Public alpha / active refactor.** Angee is being opened while major addon,
> API, and UI surfaces are still moving. Use it for exploration and feedback,
> not production. Roadmap and compatibility guarantees are still in progress.

## What is this?

`angee-django` is the **framework**, the **framework addons** that ship with it, and
the first and default **Host** for Angee — a platform for building
**agent-native applications** that humans and agents operate together.

Angee comes in two halves:

- **The operator** — a Go control plane (repo
  [`ang-ee/angee-operator`](https://github.com/ang-ee/angee-operator)) that pulls source
  repositories and composes them into **Workspaces** (Sources and/or agentic
  configuration) and **Stacks** (dev or prod), running them on docker-compose or
  process-compose.
- **This repository** — the thin composition framework that assembles a working
  Django + GraphQL + React application from **addons**.

In one line: *the operator runs things; `angee-django` decides what those things
are.*

> **New here?** Start with **[Get Started](https://docs.angee.ai/guide/getstarted)**.

## Architecture at a glance

```text
   ┌──────────────────────────────────────────────────────────────┐
   │  angee operator   (Go control plane — CLI · REST · GraphQL)  │
   │  pulls git Sources → composes Workspaces (a set of Sources   │
   │  and/or agentic config) and Stacks (dev or prod), runs them  │
   └─────────────────────────────┬────────────────────────────────┘
                                 │ runs as a Service
   ┌──────────────────────────────────────────────────────────────┐
   │  angee-django   ·   THIS REPO   ·   the default Host         │
   │                                                              │
   │    addons  (source models · GraphQL · REBAC · React views)   │
   │        │                                                     │
   │        │  compose · explicit native composition               │
   │        ▼                                                     │
   │    runtime/   →   Django + GraphQL + React application       │
   └──────────────────────────────────────────────────────────────┘
```

## Requirements

- **Python ≥ 3.14** and [uv](https://docs.astral.sh/uv/)
- **Node ≥ 22.13** and [pnpm](https://pnpm.io/)
- The **`angee` CLI ≥ 0.29** — `brew install ang-ee/tap/angee`, or use the release
  installer below
- **Docker** (container Services), **process-compose** (local Services), and
  **git** (git Sources)

## Quick start

Before `angee init`, check for an existing current or ancestor
`angee.yaml`. If one exists, it already owns this checkout: use that
`ANGEE_ROOT` — never initialize a stack under a source checkout.

Angee runs as a **stack**: `angee init` renders a project host whose manifest
declares the consolidated framework and optional external repositories as
sources, and `angee dev` materializes them and boots. You normally work on this
source inside a framework-dev stack's `src` workspace.

```sh
brew install ang-ee/tap/angee      # or: curl -fsSL https://raw.githubusercontent.com/ang-ee/angee-operator/main/scripts/install.sh | sh
angee init myproject --input celery_lane_routing=true               # dev is the default template; add -y for non-interactive use
cd myproject
angee dev                          # install, compose, author a new host's history, provision, start
# Review and commit runtime/*/migrations.
```

The first `angee dev` authors a new host's initial migration history before it
provisions it ([project migration history](docs/composer.md#project-migration-history)).

On macOS, create the stack in a normal working directory, not under `/tmp`:
that symlinked path currently fails the operator's persistence check. `angee
dev` is the only supported way to bring the whole local stack up; `angee up`
starts container services only. Never start Django, Vite, Daphne, or workers by
hand. For the full onboarding path
(one-shot management commands and isolated workspaces), see
**[Get Started → Set it up](https://docs.angee.ai/guide/getstarted#set-it-up)**.

## Repository layout

This repository holds the framework's source surfaces together:

- **`src/angee/base/`** — model foundation, deployment settings and shared primitives.
- **`src/angee/server/`** — optional HTTP serving policy over native compiler seams.
- **`src/`** — the `angee.base` model foundation and capability addons,
  including provenance, jobs, web builds and GraphQL, with co-located web fragments.
  Generic composition is owned by the `django-compose` dependency.
- **`packages/`** — the published `@angee/*` React packages and workshops.
- **`examples/`** — showcase consumer addons and the reference e2e suite.
- **`templates/`** — Copier sources for projects, stacks, workspaces, and services.
- **`docs/`**, **`tests/`** — intent documentation and the merged contract suite.

The published [hatch-angee](https://github.com/ang-ee/hatch-angee) backend owns
addon layout and metadata defaults over Hatchling. The optional personal-messaging
bridges remain in `ang-ee/angee-messaging-bridges`.

The full annotated layout lives in
**[`AGENTS.md`](https://github.com/ang-ee/angee-django/blob/main/AGENTS.md)**.

## Documentation

This repo follows a simple rule: **the code is the spec; the docs carry the
intent.**

- **[Get Started](https://docs.angee.ai/guide/getstarted)** — what Angee is, what you can
  build, and your first run. Start here.
- **[Features](https://docs.angee.ai/guide/features)** — the complete capability list and how each
  part works.
- **[Glossary](https://docs.angee.ai/guide/glossary)** — shared vocabulary (addon, composer, host,
  source model, seams…).
- **[Opinionated stack](https://docs.angee.ai/guide/stack)** — which library owns which concern, and
  what is locked versus proposed.
- **[Development guidelines](https://docs.angee.ai/guide/guidelines)** ·
  **[Backend](https://docs.angee.ai/django/guidelines)** ·
  **[Frontend](https://docs.angee.ai/react/guidelines)** — process and language rules.
- **[Composer](https://docs.angee.ai/django/composer)** — how addon contracts become a runnable
  project.
- **[`AGENTS.md`](https://github.com/ang-ee/angee-django/blob/main/AGENTS.md)** — the constitution, repository layout, and how the
  framework composes.
- **[docs.angee.ai](https://docs.angee.ai)** — the full site: the operator's
  concepts, the `angee.yaml` manifest, templates, commands, and the REST +
  GraphQL API.

**Generated API references** — extracted from the code's own docstrings and
TSDoc on every docs build — are published on the site: the
**[backend / Python reference](https://docs.angee.ai/django/reference)** and the
**[frontend / React reference](https://docs.angee.ai/react/reference)**.

## Community & support

- **Docs & concepts** — [docs.angee.ai](https://docs.angee.ai).
- **Bugs & feature requests** — open an
  [issue](https://github.com/ang-ee/angee-django/issues).
- **Security reports** — please report **privately**; see the
  [Security Policy](https://github.com/ang-ee/angee-django/blob/main/SECURITY.md)
  (`security@angee.ai`). Do not open a public
  issue for vulnerabilities.

## Contributing

Contributions are welcome — this is a public alpha and feedback is especially
valuable. Start with
**[`CONTRIBUTING.md`](https://github.com/ang-ee/angee-django/blob/main/CONTRIBUTING.md)**,
which points at the constitution in
**[`AGENTS.md`](https://github.com/ang-ee/angee-django/blob/main/AGENTS.md)** and
the process in
**[development guidelines](https://docs.angee.ai/guide/guidelines)**.

- Bring the stack up with `angee --root "$angee_root" dev` against the resolved
  stack root containing `angee.yaml`; the framework source slot is not that root.
  Never start individual processes by hand; restart them through the angee
  operator, the stack's management service, which keeps running while it
  restarts the application
  ([Restart the running stack](docs/howto/getstarted.md#restart-the-running-stack)).
- Follow [Checks](docs/checks.md) for backend, frontend, schema, and browser
  verification before opening a pull request. It distinguishes prescribed local
  checks from the coverage currently provided by CI.
- By participating you agree to uphold our
  **[Code of Conduct](https://github.com/ang-ee/angee-django/blob/main/CODE_OF_CONDUCT.md)**.

Notable changes are recorded in
**[`CHANGELOG.md`](https://github.com/ang-ee/angee-django/blob/main/CHANGELOG.md)**.

## Roadmap & status

**Early alpha preview.** Production-readiness is targeted for **Q3 2026** —
a target, not a promise — and arrives capability-by-capability. See
[Get Started](https://docs.angee.ai/guide/getstarted#how-much-of-this-is-built-today)
for the
current built-versus-ahead breakdown.

## License

Copyright © 2026 Angee, Inc. Licensed under the **GNU Lesser General Public
License v3.0 or later** (LGPL-3.0-or-later). The LGPL is drafted as additional
permissions on top of the GPL, so both texts ship:
**[LICENSE](https://github.com/ang-ee/angee-django/blob/main/LICENSE)** (the
Lesser additional permissions) and
**[LICENSE.GPL](https://github.com/ang-ee/angee-django/blob/main/LICENSE.GPL)**
(the GNU General Public License v3.0 they extend).

Addons and applications built on Angee are yours to license as you choose,
including proprietary — the LGPL's terms apply to Angee itself.
