# Opinionated Stack

This file is the source of truth for the libraries Angee binds and what each one
owns. The stack is opinionated so product and addon work starts from settled
choices instead of re-litigating infrastructure. If a concern is listed here,
use the library's native shape and keep Angee as thin glue.

Dependency changes must update this file in the same change.

## How The Stack Is Locked

- `docs/stack.md` owns concern boundaries: which library owns which job, and
  what thin glue Angee adds.
- Each distribution owns static `[project].dependencies` in its `pyproject.toml`.
  The framework root is the `angee` meta-distribution, pinning every member at one
  release. Addons declare compatible
  ranges and direct fork references. Native uv workspace/path sources select
  development members; `uv.lock` pins the resolved graph. `uv sync` installs
  packages; the operator runs explicit `compose` and `provision` jobs afterward.
  Use `uv add` / `uv lock`; do not use `pip install` by hand.
- Package `package.json` files own scripts and declared JavaScript dependencies.
  The installing workspace's `pnpm-workspace.yaml` owns membership and its
  `pnpm-lock.yaml` pins the resolved graph. In a materialized source workspace,
  the stack root owns the install; never run `pnpm install` in a source slot.
  Standalone repository CI uses the repository workspace. Use pnpm at the owning
  root, not npm or yarn; see [Checks](checks.md) for execution contexts.
  The shared [install policy](../packages/scripts/pnpm-policy.cjs) disables pnpm's
  optimistic repeat-install shortcut so native package `prepare` scripts run
  even when dependencies are unchanged. In particular, `@angee/metadata` owns
  the compiled headless module consumed by plain Node code generation.
  Its `prepare` uses TypeScript build mode to reuse unchanged output; the native
  build information lives inside `dist`, so deleting the output also invalidates
  the cache. Explicit package builds remain clean builds for publication.
- A dependency change is complete only when the concern row here and the owning
  Python/addon/package manifest plus the owning lockfile agree.

## Backend

The **local backend is the only supported REBAC permission backend**:
django-zed-rebac ships no other, so Angee selects none. Field-backed and
constant-backed relations and SQL read scopes require the local Django rows.
See the [REBAC rules](backend/guidelines.md#rebac); do not mirror these facts
into a remote permission store.

| Pick | Owns | Angee adds |
|---|---|---|
| Python >= 3.14 | Runtime and typing | Project conventions |
| tomlkit >= 0.13 | TOML authoring that preserves fixture document structure | The [base testing extra](../src/angee/base/pyproject.toml) declares it for native addon distribution fixtures in `angee.base.testing.packages`; production package reads use native `tomllib` |
| packaging | PEP 508 requirement parsing/markers and distribution-name normalization | The native compiler projects active requirements onto declared component entry points; `extra=""` selects activation edges |
| tldextract >= 5.3, < 6 | Public Suffix List registrable-domain parsing, including private suffixes | Bundled PSL snapshot with request-time networking disabled |
| Python stdlib `zipfile` + `sqlite3` | ZIP and unencrypted iPhone-manifest IO | Dependency-free [`integrate_iphone.archives`](../src/angee/integrate_iphone/archives.py) interprets validated ZIP entries. [`storage.archives`](../src/angee/storage/archives.py) owns path safety and byte budgets; [`Drive.local_file_path`](../src/angee/storage/models.py) resolves readable live local files. Messaging adapters compose these owners without activating the iPhone storage-mount capability. |
| Django >= 6.1.2, < 6.2 | ORM, migrations, admin, auth contract, app registry, URL `include()`, `ASGIHandler`, `ManagementUtility`, response security headers (`SecurityMiddleware`, `ContentSecurityPolicyMiddleware` with per-view `csp_override`), the template engine (standalone `Engine`, `Library`, loaders, `Context`, autoescape, dates and numbers localised under `translation.override`) | Abstract bases and build-time composition into runtime apps; the optional server addon installs both security middlewares and composes addon URLconfs, ASGI contributions and command contexts over those native owners. [`base.expressions`](../src/angee/base/expressions.py) supplies an ordered JSON subquery across PostgreSQL/SQLite and adapts Django's text SHA256 to PostgreSQL's built-in digest without requiring pgcrypto. [`angee.messaging_templates`](../src/angee/messaging_templates/engine.py) renders message templates on a standalone `Engine` with one allowlisted library of Django's own tags and filters. It relies on internals Django does not document, within the `< 6.2` cap: `Engine.default_builtins`; the compile functions its library registers by name (`defaulttags.do_if`, `do_for`, `do_with`, `comment` and `templatetag`; `loader_tags.do_include`, `do_extends` and `do_block`), Django's filter callables as `defaultfilters.register.filters` holds them, the name `Library.filter` records on each (`_filter_name`), and the `IncludeNode(template, extra_context=, isolated_context=)` constructor its budgeted include calls; `Context.new`, which `IncludeNode.render` calls under `only`, and the instance `__dict__` that `BaseContext.__copy__` carries into the copy; `ForNode.nodelist_loop`, which its budgeted loop replaces; `django.template.base.tag_re`, `DebugLexer` positions and the `Lexer` tokens' `token_type` and `contents`; `django.utils.timezone.template_localtime`, which `TemplateWalk.prepare` applies before asking the `date` filter whether it can print a value; and, read by its [walker](../src/angee/messaging_templates/walker.py), `Template.nodelist`, `Node.get_nodes_by_type` and `child_nodelists`, `TextNode.s`, `VariableNode.filter_expression`, `FilterExpression.var`/`.filters`/`.is_var`/`.token`, `Variable.var`/`.lookups`/`.literal`/`.translate`, `IfNode.conditions_nodelists` with the `smartif` operators' `id`/`first`/`second` and `TemplateLiteral.value`, `ForNode.loopvars`/`.sequence`/`.nodelist_empty`, `WithNode.extra_context`/`.nodelist`, `IncludeNode.template`/`.extra_context`/`.isolated_context`, `ExtendsNode.parent_name`/`.blocks`/`.nodelist` and `BlockNode.name`/`.nodelist`. The node-walk test in [`test_messaging_templates_render.py`](../src/angee/messaging_templates/tests/test_messaging_templates_render.py) pins them, with the walker's node table against each node's `child_nodelists` and every allowlisted filter's flags and signature, and is the guard every Django upgrade runs. Its [HTML checks](../src/angee/messaging_templates/html_checks.py) also read the standard library `html.parser.HTMLParser`'s undocumented `rawdata` and `cdata_elem` after a form is fed, which the same module's checks of a form's end pin. |
| django-cte >= 5, < 6 | Statement-local common table expressions over native Django querysets, including compound bodies | The record [timeline read](../src/angee/timeline/reading.py) shares its readable kinds' union across the page, kind totals and folded children of one statement; each branch keeps its own read scope ([owning manifest](../src/angee/timeline/pyproject.toml)). Workflows walks a run's ancestors and descendants as one recursive expression (`WorkflowRunQuerySet.about` and `concerns` in [`workflows.managers`](../src/angee/workflows/managers.py); [owning manifest](../src/angee/workflows/pyproject.toml)) |
| strawberry-graphql (ang-ee fork) + strawberry-graphql-django (ang-ee fork, imported as `strawberry_django`) >= 0.89.2 | Strawberry: schema, object/input/enum/union/lazy types, scalars, extensions, the Channels subscription transport and the Django view; strawberry-django: GraphQL types, dataloaders, schema printing, nested query optimization through the active schema's merged definitions, and the create resolver, which without a pre-save hook persists through `manager.create(**kwargs)`; on a REBAC manager that composes `RebacQuerySet.insert`, so queryset factories and the candidate gate run for GraphQL creates. Upstream PR strawberry-graphql/strawberry-django#959 proposes persisting the same prepared instance the resolver validated. The fork (tag `angee/v0.89.2.2`) backports upstream #979 (released in 0.93.1): a mutation that sets a many-to-many list adds entries through the related manager, so `m2m_changed` and REBAC's M2M edge gate run | Merge addon schema parts into named schemas, public-ID decoding, `changes` subscription shortcuts, emit SDL, serve per name; the write backend passes no pre-save hook |
| graphql-core >= 3.3.1, < 3.4 | GraphQL input coercion, validation diagnostics and execution | The [GraphQL manifest](../src/angee/graphql/pyproject.toml) owns the version contract. `GraphQLSchemas.resource_filter` uses native `coerce_input_value` and `validate_input_value` before Strawberry argument conversion, preserving field-specific Django validation errors for stored conditions |
| django-choices-field | Enum-backed model fields, precise nullable descriptors, and runtime generic field subscriptions | Base owns `StateField` and the implementation field; its [manifest](../src/angee/base/pyproject.toml) pins the native correction |
| django-countries >= 9, < 10 | Configurable ISO 3166-1 country choices, overrides, localized names, and translated display names | `angee.parties.fields.CountryCodeField` preserves configured codes and names, stores alpha-2 as a plain string, and exposes the upstream choices through resource metadata |
| pycountry >= 26, < 27 | Complete ISO country code and official/common-name lookup | `angee.parties.fields.CountryCodeField` uses the upstream catalogue only when the configured django-countries catalogue has no match |
| strawberry-django-aggregates >= 0.15.0, < 0.16 | Aggregation over each field's stored type (a subclass that returns its base field's values aggregates as that field, so a timestamp subclass keeps its date buckets), JSON-path grouping, canonical group naming/type helpers, blank-allowed choice buckets distinct from null, caller-owned to-one group expressions and to-one relation-key overrides (unreadable parents merge into one exact null bucket), group key encoders and exact grouped cardinality, group order by a group key in either direction with explicit null placement, plus in-memory grouping of computed rows over an abstract row model (`make_row_model`/`compute_row_aggregation`) | Declarative dimensions/measures, schema-owned bucket value mappings, public-ID key encoding and actor-scoped related-axis expressions; a list's groups read orders by its axis's label then identity in the direction `GroupAxis.direction` gives, nulls last ([`test_group_rows.py`](../src/angee/graphql/tests/test_group_rows.py) pins it on both backends) |
| strawberry-django-hasura >= 0.15, < 0.16 | Hasura's full `order_by` enum with explicit, engine-independent null placement (`asc` nulls last, `desc` nulls first, `*_nulls_first`/`*_nulls_last`); caller-declared insert and update root arguments and input-extension fields forwarded in the write envelope; expose Django models in the Hasura GraphQL dialect (`_bool_exp`/`_aggregate`/`x_by_pk`/`_set`, exact `Decimal` filters, nested to-one filter paths, nested to-many `NestedInsert`), resource-local lookup types, lazy filter queryset preparation from the translated Django predicate, declared queryset sort aliases with lazy expression preparation from resolved ordering and stable paging ties, named generated resource members, request-bound grouped-expression providers, exact grouped-count roots, caller-declared group fields (`GroupField`) resolved once per groups page from one `GroupFieldBatch`, plus computed (non-model) sources via a `run_query` `RowSource`, including grouped roots over the declared group columns exposed as `HasuraResource.row_model` | Composes it as the model emitter (`hasura_model_resource`, incl. actor-safe related grouping and `lines=` editable-child nested inserts) and the pydantic computed-source emitter (`hasura_pydantic_resource`, incl. `groupable` columns whose query axes read that row model); declares `<res>_group.rows`, each group's first page, through `group_rows_field`; finalizes one `DataResourceQuery` from the composed schema and executable capabilities, consumed by `@angee/metadata`'s `ResourceQuery` |
| pydantic >= 2.14 | Typed declaration defaults, validation/parsing and JSON serialization | [Base](../src/angee/base/pyproject.toml) derives config defaults and projects FormSpec. [GraphQL](../src/angee/graphql/pyproject.toml) owns resource envelope aliases, exclusions and computed Hasura rows. [Operator Workers](../src/angee/operator_jobs/pyproject.toml) serializes and validates its cached projection. |
| jsonschema[format-nongpl] >= 4.26 + referencing >= 0.37 | Native Draft 2020-12 validation, format assertions and reference-registry traversal | The [base manifest](../src/angee/base/pyproject.toml) owns these libraries. `base.validators` validates native schemas, `base.schemas.references` resolves root-local references, and `workflows.schemas` owns workflow structural proofs |
| Standard library `xml.etree.ElementTree` on Expat >= 2.7.2 | Parsing untrusted XML with [Expat's amplification protections](https://docs.python.org/3/library/xml.html#xml-security) | `angee.integrate.xml.parse_untrusted_xml` is the one parser: `XMLParser(target=…)` in bounded feeds, refusing any document type at its declaration. CardDAV's WebDAV answers and the workflow HTTP request step compose it; `angee.integrate`'s `AppConfig.ready()` registers the Expat floor check (`angee.E035`) |
| jsonpointer >= 3.1 | RFC 6901 parsing, resolution and updates | `extraction.pointers` restricts traversal to JSON objects and arrays for retained evidence |
| Babel >= 2.19, < 3 | CLDR locale validation and regional date patterns | Consumers use native `Locale` and date-pattern APIs; the dependency stays in the consuming addon manifest. A document locale is distinct from a person's ISO 639 spoken-language list. |
| pypdfium2 >= 4.30 + Pillow >= 11 | PDF text/raster acquisition and image decoding | `extraction` prepares bounded document carriers once for recognition |
| AnyIO >= 4 | Level cancellation at the cleanup deadline | [TurnExecution](../src/angee/agents/sessions.py) uses one cancel scope across successive toolset and model exits. The inner asyncio work timeout delivers the initial cooperative cancellation. |
| pydantic-ai-slim >= 2.66 | Native model/message/usage protocols, structured and multimodal one-shot requests, document/query embeddings, agent loops and MCP toolsets | `agents.InferenceModel.infer` owns the direct-request envelope, structured-output decoding and normalized usage while preserving native response types, and `Agent.infer` sends that one request for an agent with its instructions and the current date (`render_current_date`, in Django's current time zone: the project's `TIME_ZONE` unless a caller activated one) as native instruction parts (the keyword `instructions` of `inference_request_parameters`, the date a dynamic part after the static ones), its credential and runtime request settings (the `agent_call` workflow step); `InferenceModel.embed` records normalized usage through the agents usage owner and delegates execution to `InferenceBackend.embed` through the same provider owners, including Ollama's OpenAI-compatible endpoint. `InferenceModel.require_usable` owns actor read access, deployment approval and declared model capability; `objects.choose` decides a role's model (the run's, the step's configured one, then the catalogue default) and `objects.usable` yields these deployments with catalogue defaults first; `InferenceBackend` owns the shared endpoint and typed transient-error classification; vendor addons own SDK and transport policy. The OpenAI addon requires `pydantic-ai-slim[openai]>=2.66` for native `OpenAICompatibleProvider` embedding support. For the Ollama `nomic-embed-text` family, the provider binding applies the model's search task prefix to document and query inputs. Vector reuse includes this effective input contract in the deployment fingerprint. Ollama accepts configured local or remote endpoints with environment proxies, redirects and SDK retries disabled (callers own retries within their execution budget), shows the output schema in instructions, maps provider `keep_alive` and `generation_limit` through its OpenAI-compatible SDK request, and keeps `num_ctx` in the deployed Modelfile. `agents_runtime_pydantic` adds only the MCP extra and bounded sessions, which trim each request in `before_model_request` so the instruction prefix settles against the trimmed history; its runner sends the current date as the named dynamic instruction `current_date` with `on_change='append'`, so a new day keeps the cached instruction prefix |
| Celery + Redis + django-celery-beat + billiard | Task transport, worker execution, retries, queue routing and periodic dispatch | The [Jobs addon](../src/angee/jobs/pyproject.toml) pins Celery from Git for revoked and expired task handling in the threads pool, shutdown, routing and hard timeout fixes. Celery requires billiard >= 4.3.2. Jobs pins django-celery-beat for Django 6.1 support. The host supplies the broker. The [stack](../src/angee/jobs/README.md#workers-and-routing) supervises one standalone `celery-beat` because beat has no leader lock. A two-thread `celery-control` worker consumes only `ANGEE_CONTROL_QUEUE` with prefetch disabled. Threads rely on application bounds. [Job kinds](../src/angee/jobs/kinds.py) declare pool and recovery contracts. The [settings router](../src/angee/jobs/lanes.py) selects destinations by exact task name. [Worker startup](../src/angee/jobs/bootsteps.py) checks physical subscriptions, pool and turn settlement grace. The [coverage check](../src/angee/jobs/README.md#worker-coverage) compares the rendered layout with worker replies and reads priority depths and unacknowledged deliveries through an isolated Redis connection on the verified Kombu release. [Maintenance reports](../src/angee/jobs/README.md#maintenance-reports) combine this evidence with addon-owned database observations. The operator still verifies the manual fences. The general prefork worker consumes `celery` and every optional lane without routed dedicated capacity. [Stage lane changes](howto/getstarted.md#stage-celery-lane-changes) to keep every queue covered. Live sessions use dedicated threads queues for cooperative shutdown. `python manage.py celery` loads Django before invoking the native CLI. [Worker startup](../src/angee/jobs/celery.py) supports macOS spawn with namespace settings. [Spawned children](../src/angee/jobs/bootsteps.py) finish Django setup before loading the ORM scheduler. The default task base is Celery's `DjangoTask`, with attribution from provenance when enabled. Addons declare `CELERY_BEAT_SCHEDULE` entries. At startup [DatabaseScheduler](../src/angee/jobs/scheduler.py) updates declared `PeriodicTask` rows and prunes removed ones. It maps relative `options.expires` values (seconds or a `timedelta`) to `expire_seconds`, rounded up to whole seconds, and absolute datetimes to `expires`. Beat restores expiry on publication, including zero. Rows retain run state and the enabled flag. A failed read keeps the last schedule. [enqueue_task](../src/angee/jobs/enqueue.py) sends on commit or immediately outside a transaction. [task_time_budget](../src/angee/jobs/timeouts.py) reserves settlement time below both worker limits. Jobs defaults `CELERY_WORKER_PREFETCH_MULTIPLIER` to `1`. The [workflow adapter](../src/angee/workflows_celery/delivery.py) sends identifiers and registers ticks and cancellation as control, executions and wakes as workflow. Models and managers own state changes and authoritative row locks. Advisory task locks are optional. [Decision reminders](../src/angee/decisions_celery/tasks.py) use periodic delivery. The [decision contract](../src/angee/decisions/contracts.py) validates alternatives, record actions and continuation outcomes with Pydantic. Decisions records the chosen keys while askers apply actions through record owners. The selected workflow scheduler wakes waiters on answered decisions. |
| python-dateutil | RFC-5545 recurrence-rule parsing and expansion (`rrulestr`); calendar arithmetic (`relativedelta`) | `angee.scheduling` owns recurrence — `RecurrenceField` (a validated RRULE column) + `Recurrence.occurrences(window, zone=)` and `Recurrence.get_occurrence_after`, bounded, timezone-aware expansion in a named zone or the project `TIME_ZONE` — and due rules: a `DueRule` in a `DueRuleField`, whose calendar offsets and alignments are `relativedelta` steps |
| phonenumbers | Region-aware telephone parsing, validation, matching, and E.164 formatting | `parties.Handle.normalize_value` parses phone/WhatsApp values with `region=None`, so canonical E.164 input requires a leading `+country` code; invalid, impossible, or region-unknown values use the digit-only comparison fallback, and signature evidence mines only `PhoneNumberMatcher` matches through the same owner |
| channels + channels-redis + uvicorn | ASGI/WebSocket transport and serving; Redis-backed channel layer for cross-process fanout | The GraphQL Channels owner validates WebSocket Origins against the request origin and Django CSRF trusted origins, with loopback allowed in DEBUG; GraphQL subscription mounting; uvicorn serves the composed ASGI app and sends the host lifespan that enters explicit addon contexts; MCP contributes FastMCP's public `app.lifespan(app)` in every worker, and GraphQL a lifespan that warms the console's REBAC read scopes in a daemon thread. GraphQL selects `CHANNEL_REDIS_URL`, then `REDIS_URL`, then a Redis `CELERY_BROKER_URL`; in-memory delivery is allowed for DEBUG hosts without a Celery broker or explicit isolated tests (`angee.graphql.E003`; `enqueue_task` sends through `send_task`, which never runs eagerly). Change-group membership is a lease each live subscriber renews, so members orphaned by a restart expire, and the layer's Redis socket reads outlast its blocking receive because redis-py 8 defaults every read to 5 s (`angee.graphql.constants`). channels-redis pools connections per event loop, and `async_to_sync` outside a loop starts a new loop per call, so [change broadcasts](../src/angee/graphql/publishing.py) from sync code (Celery tasks, commands, request threads) run on one long-lived loop per process, started again if it stopped, and a send waits at most the layer's socket read timeout before it is cancelled. Each in-memory layer uses one event loop for its live [subscriptions](../src/angee/graphql/subscriptions.py). Even deferred worker sends wake the queues on that loop. After the last subscriber leaves, deferred sends use the transport thread so they can finish while the runner exits. |
| django-zed-rebac >= 0.51.0, < 0.52 | Native REBAC engine, Zed composition/introspection, actor-scoped reads and writes over live ORM-backed relations compiled into one actor-independent statement, kept per process including reads bounded to the ids they name (the ids bound in power-of-two slots) (equal permission id sets across embedded SELECT scopes share one outer `WITH RECURSIVE` in dependency order; differently bound templates and writes retain nested definitions; parametric embeddings share one application-clock instant per outer SELECT; `django-cte>=5.0.1,<5.1`, tested at 5.0.1), a permission's constant arms, its own and those inherited through single-path field arrows, found once per policy and actor shape for every grant profile (GraphQL's serving lifespan finds the console's at worker start), decided per arm by one witness statement inside an evaluator scope, so permissions whose arms overlap share answers (a positive inherited answer compiles the target as its constant recheck with live-target membership, so an administrator's inherited reads skip whole-table enumeration; once per request per distinct arm and database alias wherever the decision cache may keep it: for a type none of whose decisions reads a model column, following the compiler's dependency graph; where one does, as through Angee's field-backed `auth/user#person`, an actor who holds an arm is decided again at each read), statements inside an evaluator scope compiled for the stored grants their actor can hold (one profile statement per scope, actor and database reads which stored relations name the actor, directly, by wildcard or through stored subject sets; an arm outside that profile is left out in granting positions only, never under a subtraction; on PostgreSQL a constant arm left out keeps `(SELECT FALSE)` in its place, so the planner sizes each id set as the full statement does; the profile reads at most 1,000 rows that name the actor and 1,000 that name its subject sets, and past that knows a relation by name on every type, so its cost does not grow with the one grant a [Changeset](../src/angee/provenance/models.py) writes for its actor; a point check reads the profile again before it answers no; the profile is read again after a library relationship write, and at each compile while the transaction holds uncommitted relationship writes, until that transaction ends; `REBAC_ACTOR_PROFILES`, on by default), gated-field projections decided once per batch, display rows for unreadable to-one targets a read joins or reads on a caller-supplied to-one level (`REBAC_DISPLAY_FIELDS`), the lazy explicit-actor `permission_expression` row projection, including a per-row actor supplied by `SubjectIdentity`, batched candidate checks (`held`, `held_many`), memberships and stored relationship cleanup; declared base-manager preservation and one schema snapshot per queryset fetch; save-authorized Django uniqueness/constraint validation; public `proposed_forward_relationships`, `generic_target`, `model_identities`, `resource_id_attr` and `user_subject_type` identity/projection owners; shared stored-relationship `referencing()` queries; native database-alias and manager checks | The [base addon](../src/angee/base/pyproject.toml) owns the dependency; GraphQL adds its compatible native extra and the dev group adds CEL validation fixtures. REBAC SELECT roots share id sets automatically; the [timeline](../src/angee/timeline/reading.py) opts its plain `with_cte` roots in through public `rebac.share_id_sets`, preserving each branch's authorization and one statement per read. Addon schema composition, caveat refusal (`angee.E024`), [filtered visibility](backend/guidelines.md#rebac), resource grant policy and IAM product surfaces compose those public owners; [GraphQL permission projections](../src/angee/graphql/capabilities.py) and roster readability compose `permission_expression`; change-subscription field redaction composes the batched field visibility (`visible_id_sets`); [`ReferenceDisplayRead`](../src/angee/graphql/field_types.py) answers a display row's declared fields. The swappable [Changeset](../src/angee/provenance/models.py) projects admitted actor tuples from the loaded schema. A [workflow step body](../src/angee/workflows/runner.py) reads inside one evaluator scope, as a request and a GraphQL operation do. Native Django 6.1 fetch modes pass through the model construction chain |
| django-axes >= 9.0 | Login failure throttling at Django's `authenticate()`/auth-backend signal seam | IAM composes the app, standalone backend, and middleware so password and other credential GraphQL logins (an emailed sign-in link, `angee.iam_messaging`) stay thin `authenticate(request=...)` callers, one attempt per request (`angee.iam.auth.authenticate_once`); IAM's autoconfig owns the policy (one-hour cool-off, no reset on success, and the username and spent-credential whitelist callables, which use axes 9's `AXES_USERNAME_CALLABLE(request, credentials)` and `AXES_WHITELIST_CALLABLE` signatures) |
| django-sqids + sqids | Opaque external IDs and the native reversible codec | The [base manifest](../src/angee/base/pyproject.toml) declares both libraries; `base.models.identity.SqidMixin` and `base.fields.identity.SqidField` own model identity and NULL-safe join decoding; GraphQL owns its boundary scalar |
| django-simple-history >= 3.13, < 4 | Shadow history tables, field copying, and revert; the stock release is declared by the [provenance manifest](../src/angee/provenance/pyproject.toml) | [`HistoryMixin`](../src/angee/provenance/contrib/angee/history.py) and [`StatementRecords`](../src/angee/provenance/statements.py) compose source/donor tracking and typed assertions; `ModelHistory`/`ModelHistoryManager` subclass 3.13's generator and bulk-construction internals (`bulk_history_create`, `custom_historical_attrs`, the historical class's `tracked_fields` and `get_default_history_user`), which sets the floor and the major cap; `ModelHistory` wraps the native `instance` reconstruction so excluded columns load as system bookkeeping; statement registration is separate from history; [`changeset()`](../src/angee/provenance/context.py) attributes history to the Django-swappable [`Changeset`](../src/angee/provenance/models.py); captured addons declare `angee.provenance` for that default storage |
| django.contrib.postgres | PostgreSQL full-text search (`SearchVectorField`, `GinIndex`, `SearchQuery`, `SearchRank`) | `messaging.Fragment.search` indexes each unique immutable text once; `knowledge_graph_pgvector.Passage.search` supplies the hybrid retrieval's lexical arm with the `simple` configuration. Messaging's SQLite test backend leaves the search vector NULL; pgvector retrieval requires PostgreSQL |
| pgvector (PostgreSQL extension) + pgvector-python (`pgvector >= 0.5.1, < 0.6`) | Vector storage and distance operators; native Django `VectorField` and `CosineDistance` | The [knowledge_graph_pgvector manifest](../src/angee/knowledge_graph_pgvector/pyproject.toml) owns the Python dependency. `PassageEmbedding` stores vectors without a fixed dimension and ranks readable passages by exact cosine distance within one embedding deployment; SQLite refuses this backend. The native `pre_migrate` receiver prepares vector and the pg_trgm extension required by retained migration histories. The server extension is a [PostgreSQL prerequisite](checks.md#local-postgresql-prerequisites) |
| semantic-text-splitter >= 0.33, < 0.34 | Markdown-aware passage splitting and source offsets through `MarkdownSplitter` | The [knowledge_graph_pgvector manifest](../src/angee/knowledge_graph_pgvector/pyproject.toml) owns the dependency. Knowledge's Markdown structure supplies section boundaries; passage hash diffs preserve unchanged embeddings |
| cryptography | Encryption primitives | The [base manifest](../src/angee/base/pyproject.toml) owns `base.fields.encrypted.EncryptedField` (Fernet at rest, secret by type) |
| django-import-export >= 4.4 + tablib | Native Dataset parsing, model field coercion, instance loading, import lifecycle, row results and transactions. Integrate's [FieldMapping](../src/angee/integrate/mappings.py) binds external property IDs to native Field and Widget conversion. [Parties](../src/angee/parties/pyproject.toml) and [Projects](../src/angee/projects/pyproject.toml) declare the native fields for their replica targets | Source grouping/diagnostic indexes, tier/xref/adoption policy and canonical ledger/grant hooks; models select native resource subclasses for domain manager persistence. `WorkflowDefinitionResource` delegates each row to `WorkflowManager.install_definition`; the selected-database resource transaction surrounds the complete load. The bounded declaration-constraint evaluator remains because Django Q.check fails open on database errors |
| pyyaml | YAML parsing substrate | The resource loader reads YAML resource files. django-yamlconf consumes project settings YAML. knowledge_graph_pgvector reads evaluation golden sets and [jobs status](../src/angee/jobs/README.md#worker-coverage) reads the rendered stack with `safe_load`. |
| ruamel.yaml | Comment/format-preserving round-trip YAML editing | The `AddonInstaller`'s `settings.yaml` `INSTALLED_APPS` install/disable edit — the one writer that must preserve operator comments and layout (pyyaml round-trips lose them); not used at boot |
| django-compose >= 0.1.0.dev15, < 0.2 | Native component index/app closure, isolated selection inspection, settings composition, `Composable` declarations, emitted artifacts/receipts, verified serving, explicit provision/readiness, migration authoring and adoption (`makemigrations --adopt`), the drop guard at `makemigrations` and `migrate`, and launcher (`execute(..., utility_class=)`) | Angee adds base deployment glue and capability integrations; it does not maintain a second compiler, and the compiler has no URL, ASGI or command-context vocabulary ([serving](composer.md#serving)). Every importing manifest declares the same released range. Native uv records the resolved distribution artifacts in the lock. Optional compiler co-development uses a separate disposable check environment |
| django-yamlconf | Native YAML overlays, merge syntax and source provenance | `angee.base.conf` loads bounded authored/deployment settings; `django_compose.conf` composes ordered app contributions and owns strict error handling without losing structural provenance |
| django-environ | Typed boot environment access and URL parsers | `angee.base.conf` reads Angee deployment env vars and honors the standard service URLs a deployment injects — `DATABASE_URL`→`DATABASES`, `CACHE_URL`→`CACHES` — override-safe (an explicit project setting wins), falling back to the SQLite/Django floor when unset. |
| psycopg pool | Bounded PostgreSQL connections per process through Django's native `OPTIONS.pool` | `angee.base.conf` maps `ANGEE_DB_POOL`, `ANGEE_DB_POOL_MIN_SIZE`, `ANGEE_DB_POOL_MAX_SIZE`, and `ANGEE_DB_POOL_TIMEOUT` into the PostgreSQL database config when enabled. The stack template enables it only for production Django workers; Celery and management jobs keep Django's short-lived connection default. |
| psycopg prepared statements | Statements a PostgreSQL connection prepares and plans once, through Django's native `server_side_binding` and `prepare_threshold` options, and psycopg's per-connection cap on them | `angee.base.conf` sets both options on a PostgreSQL `DATABASE_URL` when `ANGEE_DB_PREPARED_STATEMENTS` is on (off by default) and refuses a URL that names them; the ASGI server applies `ANGEE_DB_PREPARED_STATEMENTS_MAX` to each connection it opens. [Prepared statements](#prepared-statements) says when it pays, what it costs and where it must stay off. |
| sentry-sdk >= 2.71 | Error and event transport; its Django, Celery and logging integrations; `SENTRY_DSN` / `SENTRY_ENVIRONMENT` / `SENTRY_RELEASE` read from the environment | [`angee.base.conf`](../src/angee/base/conf/__init__.py) starts it when `SENTRY_DSN` is set (stack input `sentry_dsn`), after addon settings compose or before a composition failure propagates. Initialization disables default PII, frame-local variables and request-body capture. GraphQL's [autoconfig](../src/angee/graphql/autoconfig.py) excludes native Strawberry HTTP error capture through `SENTRY_DISABLED_INTEGRATIONS`, and [`AngeeSchema`](../src/angee/graphql/schema.py) writes nothing to Strawberry's `strawberry.execution` logger. Unexpected resolver errors arrive once through the logging integration as the schema sanitizer's record (class, path, frames; no exception value, request text or variable) |
| django-silk >= 5.6, < 6 | Live request recording: headers, bodies, responses, each ORM statement with its traceback and timing, optional cProfile profiling, and the inspection UI; its own middleware, models, migrations and `SILKY_*` settings | Opt-in at the [server](../src/angee/server/autoconfig.py): the `profiling` extra installs it and a project roots `silk` in `INSTALLED_APPS`. The server then prepends silk's middleware, mounts its UI at `profiling/` (assets through Django's DEBUG-only static view) for actors the `ANGEE_PROFILING_PERMISSION` hook admits (IAM contributes platform admins) and refuses it with `DEBUG` off unless `ANGEE_PROFILING_ALLOW_PRODUCTION` is true (`angee.server.E002`). Off by default: no app, middleware, route or tables |
| django-anymail | Vendor-neutral Django email backend API across transactional ESPs, plus the deterministic test backend | `angee.messaging` renders outbound `Message` parts and envelopes into `AnymailMessage` and delivers them through the one mailer a deployment names `MAILERS["transport"]` (an Anymail ESP backend with `ANYMAIL`/`ANYMAIL_*` settings, or Django's SMTP backend); Django's default mailer is messaging's system mailer, which records each email Django sends on the system channel as system mail. An unconfigured stack declines delivery without touching Django's implicit localhost SMTP backend |
| requests >= 2.32 / urllib3 >= 2.2 | The HTTP transport under Anymail's requests-based ESP backends, and its exception types | `angee.messaging` email delivery reads the transport error Anymail chains: a connect timeout or a new-connection/DNS failure was never sent and retries; other transport failures after sending began settle as uncertain. No Angee code sends HTTP through requests |
| pyjwt[crypto] >= 2.15 | JWT/JOSE signature + claims verification, JWKS parsing and the JWK-set TTL cache | OIDC id_token verification for connect and login (`OAuthClientProtocol.verify_id_token` in `angee.integrate`); kept because `authlib.jose` is deprecated. The JWKS client replaces only `PyJWKClient.fetch_data` with the pinned integrate transport; 2.15 is the floor because from it `get_jwk_set` validates, parses and caches whatever `fetch_data` returns. The OAuth2 token exchange itself is owned by authlib |
| authlib >= 1.8.0 + joserfc >= 1.6.8 | OAuth2/OIDC client protocol — authorization-code + refresh-token requests, client authentication, PKCE (RFC 7636), token revocation (RFC 7009), and the JWT bearer assertion grant (RFC 7523 §2.1); its `OAuth2Client` and `AssertionClient` are `httpx2.Client`s. joserfc is Authlib's JOSE engine: its `RSAKey` is the key type Authlib's assertion signer takes, since Authlib deprecates string keys | Thin per-`OAuthClient` `OAuth2Client` adapter behind the stable `OAuthClientProtocol` seam, driven over the integrate `PinnedTransport`, plus the non-standard JSON-token-body shim; id_token verification stays on pyjwt. The `jwt_bearer` credential kind (`JwtBearerCredentialHandler`) mints per-scope access tokens with `AssertionClient` over the same transport and validates its PEM with `RSAKey.import_key`. Earlier releases build the client on httpx, which cannot drive an httpx2 transport |
| httpx2 >= 2.10, < 3 | HTTP client/transport for all integrate outbound calls — the maintained httpx fork Authlib builds its OAuth client on | `integrate.http.PinnedTransport` — an SSRF-pinned httpx2 transport that resolves once and dials a validated IP (judgement owned by `integrate.net.is_unsafe_address`) with system-store TLS from the stdlib context. Composed by `HttpClient` (the integration backends, including bounded method-preserving same-origin redirects) and by the OAuth client (handed to Authlib's `OAuth2Client`); the honest `Angee-Integrate/1.0` UA and an injected transport test seam ride on it |
| httpcore2 >= 2.10, < 3 | httpx2's low-level connection pool + network backend; each httpx2 release pins its exact httpcore2 | `integrate.http._PinnedBackend` subclasses `httpcore2.SyncBackend` and overrides `connect_tcp` to dial the validated IP; `PinnedTransport` swaps it into the pool's `_network_backend`. Named and bounded directly because the SSRF pin owns httpcore2's `SyncBackend`/`ConnectionPool` API, not just via httpx2 |
| httpx >= 0.28.1, < 0.29 | The legacy HTTP types pydantic-ai's `ModelSettings.timeout` contract names and its remaining httpx-based provider paths raise | `agents` composes native timeout values and transport exception types for inference validation; retry classification reads pydantic-ai's typed provider failures first (`InferenceBackend.TRANSIENT_MODEL_ERRORS`), since the anthropic and openai SDKs now transport over httpx2; integrate's outbound HTTP does not use it |
| FastMCP >= 3.4.7 + mcp | MCP server framework and protocol SDK — tool registration, StreamableHTTP, bearer auth, middleware and native host/origin protection | The `angee.mcp` addon owns mounting and actor-scoped tool execution; its [manifest](../src/angee/mcp/pyproject.toml) owns the supported FastMCP and SDK versions |
| agent-client-protocol | ACP protocol, schemas, JSON-RPC and version negotiation (core SDK only) | The agents [manifest](../src/angee/agents/pyproject.toml) pins the SDK; `agents` adds the Channels transport and maps ACP methods to the session verbs |
| typesafe-sdk >= 0.7.5, < 0.8 | Decision inference: native typed decision questions, answers, probabilities and usage over System One. The framework's accepted decision-inference owner | `angee-agents` depends on it directly: the public `decide` contract of `InferenceBackend`, `InferenceProvider` and `InferenceModel` takes and returns its types, and `InferenceModel.decide` owns actor/deployment/capability admission. Vendor backends implement `decide`; the Ollama backend composes the SDK with its existing explicit endpoint policy and disabled environment proxies/redirects. Decision models remain separate from chat, mapping and OCR |
| anthropic | Anthropic Claude API SDK — Messages API client, model catalogue, retries, typed SDK models | `agents_integrate_anthropic` maps Angee inference providers/models to the SDK and contributes the backend into `ANGEE_INFERENCE_BACKEND_CLASSES` |
| openai | OpenAI Python SDK — Chat Completions client for OpenAI and compatible endpoints, model catalogue, retries, typed SDK models | `agents_integrate_openai` maps Angee inference providers/models to the SDK and contributes the reusable backend into `ANGEE_INFERENCE_BACKEND_CLASSES`; compatible addons such as Ollama specialize it without another dependency |
| python-magic | MIME detection from file bytes | Storage finalize detection, with a filename fallback, and the inline-image rule (`require_image`), without one; both require the system libmagic, whose database decides which image types (such as HEIC) are recognised |
| vobject | vCard parse + serialise | `parties_integrate_carddav` parses CardDAV vCards into parties/handles/addresses (and serialises for round-trip). It is not used for iCalendar: its VTIMEZONE registry is process-wide |
| icalendar (python-icalendar) | RFC 5545 iCalendar parsing, per-feed VTIMEZONE definitions on zoneinfo, and Windows-to-IANA zone names | `calendar_integrate_ics` parses ICS feeds (VEVENT, VTIMEZONE, RRULE, EXDATE, RECURRENCE-ID) into calendar events, and `calendar_integrate_google` parses a Google event's `recurrence` lines; `calendar.backends` reads a parsed VEVENT's one series rule (`series_rule`, the first RRULE) and its EXDATEs (`excluded_dates`) for both. The adapter resolves every TZID itself per parse (IANA, Windows names through icalendar's table, else the feed's own VTIMEZONE through `Timezone.to_tz(lookup_tzid=False)`); it never reads a zone through icalendar's process-wide TZID cache, which parsing fills |
| IMAPClient | IMAP4rev1 protocol client — TLS/STARTTLS, LOGIN/XOAUTH2 auth, modified-UTF-7 folder names, SPECIAL-USE flags, typed UID SEARCH/FETCH responses | `messaging_integrate_imap` drives incremental mailbox sync over it with one `SyncStream` cursor per mailbox; MIME parsing stays on the stdlib `email` package |
| Python stdlib `mailbox.mbox` | Plain mbox archive envelopes and message boundaries | `messaging_integrate_imap` imports Storage Files through `workflows_integrate`'s reviewed archive workflow and native continuation checkpoints, using the live MIME parser and Messaging's historical, preserving ingest. |
| slack-sdk | Official Slack Web API and Socket Mode clients — user-token authentication, cursor pagination, typed API failures, and native rate-limit retry handlers | `messaging_integrate_slack` adds a retry deadline and sleep cap, serially polls one channel per workspace install and maps conversations onto chat threads in bounded, resumable pages; recently active thread parents carry independent reply watermarks so replies newer than the conversation history watermark still land. The supported deployment is a bring-your-own internal Slack app: internal apps retain the high-volume `conversations.history`/`conversations.replies` limits needed for backfill and polling, while distributed non-Marketplace apps are subject to the 2025 one-request-per-minute/15-object throttle and are not viable for this bridge. Polling remains the correctness foundation: the channel's live session (`slack` queue) runs the stream sync on its interval, and an optional app-level token adds Socket Mode (the SDK's builtin client), whose user-scoped `message` events land at once while the timed sync fills whatever a disconnect missed. A refused app-level token leaves the session syncing on its interval; a changed one restarts the session. |
| mail-parser-reply | Email body segmentation — splits a plain-text body into replies at multi-language attribution headers ("On …, X wrote:", Outlook From:-blocks, "-----Original Message-----") and detects signatures (the RFC 3676 `--` delimiter and salutation tails like "Best regards,") and trailing disclaimers | `messaging_integrate_imap`'s `split_plain_text` drives it with a curated language set (`cs`, `de`, `en`, `es`, `fr`, `it`, `nl`; the parser module says why the rest misread English) to role-tag body/quoted/signature parts, tagging an older reply's signature as quoted; quote-marker stripping stays local so a quoted paragraph content-addresses to the original body's `Fragment` rows |
| neonize | WhatsApp Web multi-device protocol — whatsmeow (Go) via a bundled platform library: QR-code device pairing, the encrypted session store (SQLite), connect/message/receipt event callbacks, media download + decrypt | `messaging_integrate_whatsapp` declares process isolation: each live channel runs in a fresh interpreter through `angee.integrate.session_process`, so native failures cannot abort other accounts or the Celery worker. Cross-process task locks are required. Events map through its parser onto `Message.objects.ingest`; its backend key contributes the `whatsapp` segment to `angee.integrate.live.session_store_path` (`ANGEE_DATA_DIR/<backend key>/<sqid>`). WhatsApp rejects outdated whatsmeow builds, so the floor follows neonize releases; connect refusals whatsmeow will not reconnect from (outdated client, connect failure, temporary ban) end the session as transient `IntegrationError`s that the integrate retry policy schedules |
| qrcode[pil] | QR code generation — segment/error-correction encoding, PNG rendering via Pillow | Worker-only `angee.integrate.session._qr_data_uri` renders pairing payloads to PNG data-URIs carried in bridge `sync_progress`; the `[pil]` extra declares the Pillow renderer directly rather than leaning on a vendor SDK's transitive Pillow |
| telethon | Telegram MTProto client protocol — user-account auth (QR + 2FA), session persistence, update/event callbacks, media download | `messaging_integrate_telegram` runs one live session per channel on the dedicated `telegram` queue; `angee.integrate.live.session_store_path` owns its store convention at `ANGEE_DATA_DIR/<backend key>/<sqid>`, and events map through the addon's identity rules onto `Message.objects.ingest`. Use the published PyPI release with `>=1.44`; the addon owns Telegram protocol adaptation through Telethon |
| discord.py | Discord Gateway bot client — bot-token login, Gateway events/reconnects, REST history, and rate-limit handling | `messaging_integrate_discord` runs one sanctioned bot connection per channel on the dedicated `discord` queue and maps every invited guild channel (plus DMs sent to the bot) into threads. Enable the privileged `MESSAGE_CONTENT` intent in the Developer Portal. A bot cannot read the user's personal DMs or uninvited guilds; self-bot/user-token access violates Discord's Terms of Service and is explicitly out of scope. |
| signal-cli >= 0.14.6 (system binary) | Signal linked-device protocol, encrypted account store, JSON-RPC receive stream, and attachment download | `messaging_integrate_signal` runs one native signal-cli child per channel on the dedicated `signal` queue and keeps its config under `ANGEE_DATA_DIR/signal/<sqid>`. Install the native Homebrew build on supported macOS hosts or the upstream `-Linux-native` release on Linux rather than adding a Python/JRE dependency. Pin the exact binary release in deployment, monitor upstream releases, and update inside Signal's roughly three-month client capability clock: an obsolete linked device can be remotely unlinked, and no version pin is durable indefinitely. `SIGNAL_CLI_BIN` may select the pinned executable path. |
| matrix-nio[e2e] + vodozemac | Matrix client protocol and E2EE — password login, sync, lazy-member filters, authenticated media, Olm/Megolm decryption of encrypted rooms and attachments over the audited Rust vodozemac ratchets (wheels for every supported platform, no C toolchain) | `messaging_integrate_matrix` puppets one user's own Matrix account on the dedicated `matrix` queue and keeps nio's peewee crypto store under `ANGEE_DATA_DIR/matrix/<sqid>`. ISC + Apache-2.0. vodozemac owns the native cryptography; nio ships no cross-signing, so the addon's `recovery.py` ports mautrix's MPL-2.0 SSSS + self-signing round onto pycryptodome (`pycryptodome` and `unpaddedbase64` are declared directly because that module imports them). E2EE is mandatory and imports fail fast when its boundary is incomplete. |
| cryptg | Native AES-IGE for MTProto — the encryption hot path | Declared directly rather than via Telethon's optional extra, so the maintained native implementation is locked instead of falling back to pure-Python `pyaes` on a long-lived ingester |
| markdown-it-py | CommonMark tokenizer with source line spans (block token `.map`) and native inline extension rules | `knowledge` slices doc sections by heading without re-rendering — the `MarkdownPage` structure methods (`parse_outline`/`outline`, `section_range`, `spliced_section`, `spliced_unique`) shared by the `outline` read field and the section-anchored patch write. `knowledge_integrate_notion` translates vendor tags through an inline rule while preserving Markdown code and escapes; Python's `HTMLParser` owns tag attributes. `messaging_templates` renders Markdown rows with raw HTML off, Django template spans kept whole (`tag_re`), and a text renderer over the same tokens; its inline rules read `StateInline`'s `src`, `pos`, `posMax`, `env` and `md` and `markdown_it.helpers.parseLinkLabel`, and its `url` filter writes a link through the public `MarkdownIt.normalizeLink`, percent-encoded and in punycode as Markdown links are, before it keeps only an absolute link of its own four schemes. Because it reads those internals, its manifest caps the library below 5 (`>=4.2,<5`), and a guard test in [`test_messaging_templates_render.py`](../src/angee/messaging_templates/tests/test_messaging_templates_render.py) pins them for an upgrade. |
| uv | Python dependency resolution and workspaces | Workspace layout |

Money representation: money stays native — a `DecimalField` (default
`max_digits=18, decimal_places=6`) paired with `MoneyField`'s `currency_field`
path declaration, never a money library. `angee.money` owns the currency
catalogue, dated exchange rates, and conversion; the reference currency is a
required project setting. Contextual rate histories carry an explicit canonical
record context and reference currency, never fall back to global history, and
resolve source priority before effective date.

State-transition library choice: `angee.base.models.transitions` is deliberately owned
in-repo. `django-fsm-2` and `viewflow.fsm` were evaluated and rejected because
Angee's guard is REBAC permission-as-query with a settings-backed policy overlay
and field-owned assignment guards, which a user-callable permission hook cannot express.

Tree library choice: `HierarchyMixin`'s materialized path is deliberately owned
in-repo. `django-tree-queries` and `treebeard` were evaluated and rejected
because the indexed path-prefix subtree test composes into the Hasura
`_bool_exp` filter dialect and REBAC subtree scoping as a plain column predicate;
recursive CTE ownership does not.

Implementation-registry choice: [`angee.base.implementations`](../src/angee/base/implementations.py) owns
Angee's settings-keyed composition contract, shared by `ImplClassField` and
rowless selectors. Each base names its setting. The bound Django field validates
its full mapping; addons register native system checks for rowless contracts.
Checks and choices project that same mapping, without a registry-of-registries. Native enum construction belongs to
[`ImplClassField`](../src/angee/base/fields/implementation.py); model-owned picker
policy and GraphQL adaptation compose through `angee.graphql.impl`. Python entry points were
evaluated and rejected because composition facts belong to project settings,
not package metadata.
Declared function hooks belong to [`angee.base.hooks`](../src/angee/base/hooks.py): addons
register Django checks for the settings they own, and callers use `resolve_hook`
or `resolve_hooks`. Resource sources and trigger sources are implementation class registries,
not caller-maintained loaders.

**REBAC base managers.** Models declare their base manager through Django's
`Meta.base_manager_name`; the pinned REBAC revision preserves declared managers
across abstract-fragment and concrete-parent inheritance, and requires a `TrackedQuerySet`.
[`AppendOnlyModel`](../src/angee/base/models/append_only.py) declares its guarded base manager
and checks that its default manager composes `AppendOnlyQuerySet`.

Audit-history exclusions: `django-easy-audit` was evaluated and rejected because
GPL code is incompatible with a framework composed into commercial consumers.
`django-reversion-compare` was evaluated and rejected for the same GPL reason;
`django-simple-history` owns snapshots and revert.

HubSpot client choice: `hubspot-api-client` was evaluated and rejected because it
hard-codes the v3/v4 paths HubSpot is retiring. `hubspot-sdk` was rejected as an
alpha. [`parties_integrate_hubspot`](../src/angee/parties_integrate_hubspot/client.py)
calls the date-versioned REST paths through `integrate.http.HttpClient` and
validates each answer with pydantic.

Tavily client choice: `tavily-python` and the agent library's Tavily tool would
add a second HTTP and tool-policy owner. [`mcp_integrate_tavily`](../src/angee/mcp_integrate_tavily/mcp_tools.py)
calls Tavily's search REST endpoint through `integrate.http.HttpClient` and
projects the bounded response with pydantic, so no vendor SDK is installed.

Message template engine choice: Django's, restricted as its row says; python-liquid
was evaluated and rejected: Django adds no dependency, escapes what filters build
from values, isolates includes and looks filters up at compile. Its missing render
limits and strict undefined values are the addon's walker and per-pass work budget.

### Worker observations

The [Operator Workers bridge](../src/angee/operator_jobs/README.md) composes
the Jobs snapshot with Operator access and Django's shared cache. The page
subscribes to service state and polls the snapshot and latest operation only
while visible. The deployment gate remains the
[fresh CLI check](../src/angee/jobs/README.md#worker-coverage).

### Celery worker shutdown

The [shared stack template](../templates/stacks/_shared/stack-body.yaml.jinja)
sets each Celery role's `ANGEE_JOBS_STOP_GRACE` to its supervisor grace in
seconds. The general, workflow, agents and bulk workers each get 60 seconds.
In process mode angee-operator v0.30.0
or later compiles `stop_parent_only: true` into an `exec` command and
parent-only SIGTERM. In Docker, Tini forwards the signal to its direct
child. This gives Celery time to drain its pool before forced shutdown.

On Linux, a replacement prefork child created after a crash can still
be killed during warm shutdown. Its parent-death signal follows the
billiard supervisor thread that created it. That thread can exit before
the replacement finishes. Increasing the grace cannot prevent this.

Follow the [upgrade and rollback procedure](howto/getstarted.md#graceful-celery-restarts).
Upgrade the operator before re-rendering and quiesce fully for the first
restart. On rollback verify the reverted live definitions before downgrading.

### Stack serve mode

Both stack templates take `serve_mode: development | production`. The framework
template also chooses `runtime_mode: process | docker`; the instance template
remains Docker only. Production serving requires Docker mode; the framework
Copier validator marks production with process mode invalid. A process render
still uses the complete development stack if validation is bypassed. Framework development
runs the autoreloading ASGI `runserver` and Vite HMR. Its single process
serializes synchronous GraphQL requests, so local page-burst timings do not
represent production concurrency.
Instances keep their built SPA and single uvicorn worker in development.
Production uses `manage.py serve` to run the configured `angee.server.application`
under uvicorn without autoreload. GraphQL's ready-phase `SchemaIntegration` emits
SDL during compose; `schema --check` is read-only. Serving children consume verified output
without regenerating artifacts. Development composition runs in the native
launcher parent before its reloader child.
`serve_workers` defaults to two. Each worker is a spawned process that loads the
whole application, about 550 MiB with nothing shared, so size the count to the
host's memory; `0` opts into CPU count (at least two), and any other value must be at
least two. Uvicorn starts the ASGI lifespan in every worker. The MCP session
manager and process memory are worker-local; Redis owns shared cache and channel
fanout. The [Jobs services](../src/angee/jobs/README.md#workers-and-routing)
run independently of HTTP worker capacity.

REBAC compiles a whole permission once per policy and actor shape to learn
whether its constant arms hold outright, and every signed-in user, admin or
member, has one shape, so the first signed-in read of each resource in a worker
would pay that compile (about half a second for a person). Each worker's GraphQL
lifespan ([`angee.graphql.asgi`](../src/angee/graphql/asgi.py)) pays it at startup
instead: a daemon thread compiles the read scope of every resource the console
schema exposes for a placeholder user subject, never running them, while the
worker reports ready and serves. A failure is logged and leaves each read to
compile its own. The answers live on the policy, so a policy published to a
running stack (`rebac sync`) starts without them and each first read pays again;
provision syncs before workers start, so a restart is warmed. The statements
compiled for each grant profile, about 10 ms each, stay first-use.
`ANGEE_GRAPHQL_WARM_READ_SCOPES` switches it off; only a served lifespan reads it,
so commands and Celery never warm, and the test hosts set it off.

Production framework stacks build the frontend after codegen with
`pnpm --dir <web_path> build`. Caddy serves `dist` with an `index.html` SPA
fallback, answers the composed standalone pages (`runtime/web/pages.caddy`)
ahead of the declared Django paths it proxies (`INGRESS_DJANGO_PATHS` in
[`angee.web.build`](../src/angee/web/build.py), published in the web manifest as
`ingressDjangoPaths`), and strips `/operator` only for the
narrow `/operator/graphql` route. It answers with
`Cache-Control: public, max-age=31536000, immutable` only for an existing file
the build names by its content: Vite writes all it emits under `assets/` as
`<name>-<hash>.<ext>` (the app's Vite config changes neither the directory nor
the name patterns), the composed themes sheet inside the app's stylesheet and
the emission of a deployment's selected named asset among them. The rule reads
the hash in the file name, never the directory alone, and takes an
eight-character tail without an upper-case letter for a word or a date: the
rare hash without one is not kept. Documents are revalidated, content-hashed
assets are kept: the app document however it is reached (`/`, its own name, a
route or a missing file that falls back to it) and each standalone page, by its
paths and by its built file, answer `Cache-Control: no-cache`
(`INGRESS_DOCUMENT_CACHE_CONTROL`), stored but checked by ETag before each use,
so no visitor holds a document naming hashed files a deploy has deleted. No
answer carries both headers, and what Django answers keeps its own. The build's
`.vite/` manifests and every file kept or rewritten under a stable name (a
host's public-directory files, a named asset under its own name) carry no cache
header. When the build wrote a sidecar beside a file
(`<file>.br`, `.zst`, `.gz`) and the client accepts that encoding, the ingress
sends the sidecar, brotli first (`INGRESS_PRECOMPRESSED`, for the app's files
and the standalone pages alike); a file without one is compressed on the fly as
before. It sets the operator allowed origin to the
stack's browser origin. The inner Caddy waits for the edge's Compose alias on
public ingress and trusts its connected Compose network CIDRs with strict
right-to-left client IP parsing. It forwards the verified client IP as a single
`X-Forwarded-For` address. Django trusts the connected default network CIDR for
uvicorn's forwarded headers. Container IP changes within either network do not
leave stale trusted addresses; each container derives its CIDR at startup.
Localhost has no edge hop for the frontend. The local instance template still binds its
ingress to localhost. The public `/operator/graphql` route is unauthenticated
at the edge and reaches the operator daemon, which holds the Docker socket;
expose this route only with the operator's own request authorization in place.

Production Django enables psycopg's pool with zero minimum connections,
`db_pool_max_size: 2` per worker and `db_pool_timeout: 5` seconds by default.
The pool default's concurrency rationale lives beside
[`angee.base.conf`](../src/angee/base/conf/__init__.py). The earlier 16-connection page-load count
came from persistent per-thread connections before pooling, not 16 simultaneous
connections needed by one worker. The pool waits at most five seconds for a
free connection before raising a pool timeout error. Confirm the bound under a
page burst with a live subscription. Size the stack so **`serve_workers ×
db_pool_max_size + Celery connections + management-job connections ≤ PostgreSQL
max_connections`**, with headroom for administration. The actual worker count is CPU count when the
input is zero. Include one extra [turn keeper connection](../src/angee/agents/README.md#turn-leases)
per Celery process executing agent turns, shared by its task threads and
closed when idle. The default `celery-agents` adds one full application
process, up to eight task connections and one shared keeper connection.
Allow a prefork parent and one application process per child for the optional
`celery-bulk` worker. Follow the [forward and rollback checks](../src/angee/agents/README.md#deploying-or-rolling-back-turn-leases)
for surviving attempts. Celery and one-shot management jobs have no pool
and close connections after use. Development also has no pool. Django persistent
connections remain disabled under ASGI. A `DATABASE_URL` that supplies
non-zero `CONN_MAX_AGE` fails when the pool is enabled; zero is accepted by
Django's native pool. An explicit `DATABASES` project
setting remains authoritative. The framework template's Playwright image must
match the `@angee/e2e` version in `pnpm-lock.yaml`, enforced by the stack
template test.

Web processes bound each PostgreSQL statement to `ANGEE_WEB_STATEMENT_TIMEOUT`
seconds (default 60, `0` disables), so a query outlives its request by at most
that long; [`angee.server`](../src/angee/server/signals.py) applies it to every connection the
serving process opens, in development and production. Celery workers,
migrations, imports, the operator's jobs and other management commands never
load that entrypoint and keep the server's own timeout. Change it in project
settings or through the `ANGEE_WEB_STATEMENT_TIMEOUT` environment variable.

#### Prepared statements

`ANGEE_DB_PREPARED_STATEMENTS` (off by default) makes a PostgreSQL connection prepare
the statements it repeats, through Django's native `server_side_binding` and
`prepare_threshold` options
([`enable_prepared_statements`](../src/angee/base/conf/__init__.py)). psycopg prepares a
statement on its second execution on a connection. PostgreSQL plans a prepared
statement for its values on its first five executions, may then build a generic plan,
and keeps reusing it without planning again while its estimated cost is no higher than
the plans it replaced (`plan_cache_mode = auto`, which the framework never changes).

**Set it on the web service only.** In a stack, put it in the Django web service's
environment, beside the `ANGEE_DB_POOL` the stack template sets there. Set as a project
setting or in an environment shared by every service, it also reaches Celery workers and
management jobs (see *Workers and jobs* below).

**Where it applies.** Only the `default` database that a `DATABASE_URL` builds with one
of the four PostgreSQL engines django-environ selects, PostGIS among them, as with
`ANGEE_DB_POOL` and the [JIT rule](backend/guidelines.md#rules); a project-defined
`DATABASES` and any other engine, a custom backend path included, are left alone.
Server-side binding is verified on the `postgresql` engine only, not on PostGIS or the
django-prometheus engines, so a PostGIS host verifies its geometry reads and writes, and
a django-prometheus host its reads and writes, before turning the switch on. While
the setting is on, a `DATABASE_URL` that names `server_side_binding` or
`prepare_threshold` stops the boot, as the pool refuses a URL's `CONN_MAX_AGE`, even where
a project-defined `DATABASES` takes precedence. While it is off, the URL builds exactly
what django-environ parses, with `-c jit=off` before its libpq `options`.

**It pays only while each connection's working set stays under its cap.**
`ANGEE_DB_PREPARED_STATEMENTS_MAX` (default 100, psycopg's own) is each connection's
`prepared_max` in psycopg, which enforces it only when the connection runs a statement
new to it: it then drops the least recently used prepared statement past the cap, one for
each new statement. A statement prepared on its second execution is added without
dropping any, so the cap is not a hard bound and a connection can hold up to twice as
many. psycopg also remembers only a cap's worth of statements it has run once; one pushed
out of that list before its second execution starts over, so above the cap only the
statements a session repeats most are prepared, and the gain shrinks to theirs. The
ASGI server applies the cap to every connection it opens, pooled or not, and stops at
boot on a value that is not a whole number of at least 1; processes that do not serve
HTTP (Celery workers, `migrate`, other commands) keep psycopg's 100. Statement text
differs between actors with different grant profiles, so the working set grows with the
number of such actors a connection serves.

What the setting saves is PostgreSQL parsing a repeated statement again and, once it
runs on a generic plan, planning it again. It pays where that is a large share of a
read's time: wide statements, as permission-scoped reads are, over data on which they
execute quickly. Planning is saved only from the execution on which a statement takes
its generic plan, and the gain is largest while the cap holds the connection's whole
working set.

**Generic plans can be slower.** PostgreSQL chooses a generic plan on estimated cost, not
on the values of the request, and for skewed values (one very large tenant, one very
active user) it can be much slower than a plan made for those values. Compare the host's
own reads with the setting on and off; if they slow down with it on, turn it off.

**It costs PostgreSQL memory.** A prepared statement holds its query tree, and its
generic plan once chosen, in the backend process of its connection for as long as it
stays prepared, so each connection holds the trees and plans of its working set, up to
twice its cap. Both grow with the statement, and a permission-scoped read is wide. The
bound is
**`serve_workers × db_pool_max_size × 2 × ANGEE_DB_PREPARED_STATEMENTS_MAX × statement size`**:
every pooled connection of every web worker can hold twice the cap of statements, though
a connection normally holds only what its working set needs. Raising the cap, the pool or
the worker count raises the bound in proportion; measure the backends' memory on the host
before raising any of them.

**Schema changes need the operator's chained restart.** A migration that changes the
type of a column a prepared statement returns (a `CharField`'s `max_length`, a
`DecimalField`'s precision, an integer to a big integer) makes that statement fail with
"cached plan must not change result type", on every request on each connection that
prepared it, until that connection discards its prepared statements (the next
paragraph), the pool closes it as idle (`max_idle`, 600 s by default) or old
(`max_lifetime`, 3,600 s by default), or the service restarts. A
statement that only filters on the changed column plans again and keeps working; adding
a column, a default or an index, or dropping `NOT NULL`, is harmless. Apply schema
changes through the operator's chained restart, which holds the services stopped while
migrations run; never migrate against serving workers with the setting on.

**A rollback or a DDL statement can discard a connection's prepared statements.** A
transaction rollback always does: Django's `connection.rollback()`, which a failed
outermost `atomic` block runs (a permission denial or an integrity error inside one),
makes psycopg deallocate every statement the connection prepared. A rollback to a
savepoint, which a failed nested `atomic` block runs, and an `ALTER` or a `DROP` are
statements psycopg executes like any other. At Angee's threshold, they discard only
when the connection has prepared statements and the command is new to psycopg's cache.
Django numbers its savepoints, so a rollback to one normally has new text. If nothing
is prepared, psycopg just counts the rollback. Repeating the same text while that
count remains prepares the rollback itself and discards nothing.

A task that runs each item in a nested `atomic` block normally loses all its prepared
statements each time it rolls an item back. A discard also clears execution counts,
so later items pay for planning again until PostgreSQL can reuse a generic plan.
Count a discard when the psycopg connection's `_prepared._names` is nonempty immediately
before the rollback and empty immediately afterwards.

**Keep it off behind PgBouncer older than 1.22, or with `max_prepared_statements = 0`, or
where psycopg runs on a libpq older than 17.** psycopg sends `DEALLOCATE ALL` when it
discards a connection's statements, which PgBouncer accepts from 1.22, and PgBouncer
routes a session's named prepared statements in transaction pooling only while
`max_prepared_statements` is above 0. To drop a single statement past the cap, psycopg
sends the protocol's Close message, which PgBouncer routes, only on libpq 17 or later; on
an older libpq it sends `DEALLOCATE _pg3_N`, which PgBouncer does not route. The
`psycopg[binary]` wheel the framework locks bundles libpq 18, and
`psycopg.pq.version()` reports the one in use. psycopg's own pool (`ANGEE_DB_POOL`) is
fine.

**Server-side binding limits.** Under server-side binding PostgreSQL receives each
parameter apart from the statement text. Four things Django's default binding accepts
then fail:

- **An untyped parameter in raw SQL.** `%s IS NULL` raises "could not determine data type
  of parameter"; an addon's raw SQL casts it (`%s::text IS NULL`).
- **`GROUP BY` over a nested expression that carries a parameter.** Where a parameterised
  annotation is grouped by and also used inside another selected expression, PostgreSQL
  does not see the two as one expression and raises "must appear in the GROUP BY clause"
  ([Django ticket 34255](https://code.djangoproject.com/ticket/34255)). An expression
  Django groups by its position in the select list is unaffected.
- **More than 65,535 parameters in one statement.** Django does not split an `__in` list
  on PostgreSQL, so `pk__in` with more values fails with the setting on and passes with
  it off. A list of thousands of values binds as one parameter through
  [`InArray`](../src/angee/base/expressions.py), which also spares each statement holding
  it a placeholder per value to split and parse.
- **Several commands with parameters in one raw statement.** PostgreSQL refuses it
  ("cannot insert multiple commands into a prepared statement"); without parameters such
  a statement still runs.

**Workers and jobs.** Where the setting reaches them, Celery workers and management jobs
(the provision job's `migrate` among them) bind parameters on the server and prepare
repeated statements under psycopg's cap of 100. Their connections close after each task
or command, so prepared statements occupy memory without carrying over to the next task,
and the savepoint rollbacks described above can discard them even sooner. Migrations
still pass: a statement carrying several commands, as Django's schema editor sends to add
a foreign-key column, is never prepared, and a single-command DDL statement is prepared
only if the same text runs twice on one connection, which is harmless. The server-side
binding limits above apply there too.

## Frontend

| Pick | Owns | Angee adds |
|---|---|---|
| React 19 | View library | Component conventions |
| TypeScript >= 6 | Language and type system | Branded boundary types |
| valibot | Runtime schemas, parsing and inferred wire types for generated metadata and opaque GraphQL JSON values | Domain owners declare supported contracts and preserve the permitted extension keys |
| ajv >= 8.20 + ajv-formats >= 3.0 | Draft 2020-12 JSON Schema validation, discriminated unions and format assertions | `@angee/ui/views/json-schema` composes the FormSpec annotation vocabulary and maps validation issues into React Hook Form; the dynamic compiler and formats stay behind this optional subpath. Ordinary FormSpec parsing uses the generated standalone validator |
| json-schema-to-typescript >= 16 + Ajv standalone + esbuild >= 0.28 | Native FormSpec type and validator source generation | Repository `pnpm generate:form-spec` explicitly supplies the canonical `base/schemas/form_spec.schema.json`, emits wire types and standalone browser validation, and bundles only native runtime helpers using exact tool versions; `pnpm check:form-spec` verifies committed outputs, and package builds consume them without generating sources; generated ordinary-form code imports no compiler or formats |
| @refinedev/core | Resource registry, standard data hooks, react-query cache/invalidation, auth/i18n/live provider contracts | Angee projects emitted `angee.resources` metadata to refine resources and mounts one composed `<Refine>` root with named providers and the TanStack Router binding. The shared [pnpm install policy](../packages/scripts/pnpm-policy.cjs) supplies core's omitted `graphql` package metadata so its public `DocumentNode` types resolve against Angee's GraphQL 16 transport instead of a provider-private copy. It backports upstream [Refine PR #7426](https://github.com/refinedev/refine/pull/7426) to 5.0.12 so only a transport that reads the lazy signal opts into Query cancellation. It also fixes `useInvalidate` placing `invalidationOptions` in query filters instead of Query's second argument, so live callbacks honor `cancelRefetch: false`, and makes `useSubscription` track channel, parameters, provider and callback changes so mounted live reads follow navigation. |
| @refinedev/hasura + graphql-request 5 + graphql 16 | Hasura GraphQL data provider (`_bool_exp`, `order_by`, `_aggregate`, `_by_pk`, `_set`) and authored `meta.gqlQuery` / `meta.gqlMutation` execution | Angee pins `idType: "String"` and `namingConvention: "hasura-default"`, uses refine-compatible GraphQL document ASTs, and applies session/CSRF or service auth at the transport boundary. A list read's order goes on the wire as an ordered list of single-key objects (`ResourceQuery.toOrderBy`), since a GraphQL server reads one object's keys in its input type's own field order. The stock 7.0.1 `generateSorting` merges a read's `sorters` into one object, so the shared [install policy](../packages/scripts/pnpm-policy.cjs) patches it to return one object per sorter in the order given ([patch notes](../packages/scripts/patches/README.md)) |
| graphql-ws 6 + 5 | GraphQL WebSocket lifecycle for the Hasura live provider and daemon-owned operator transport | Endpoint derivation, connection params, retry policy, and the operator daemon subscription + raw log socket transport — request/response now rides a Refine `operator` data provider, leaving only the intrinsically streaming surfaces on this ws transport. Two majors resolve honestly: the Hasura live provider pulls `graphql-ws@6` (the peer of `@refinedev/hasura@7`), while the operator daemon transport pins `^5.16.2` |
| GraphQL Code Generator (client-preset) + @graphql-typed-document-node/core + graphql-tag | Generated TypeScript schema and operation types from emitted Django SDL and daemon-owned SDL, as `TypedDocumentNode` documents; `graphql-tag` parses the schema-independent core document | `@angee/app` owns the one `angee-web-codegen` CLI: it reads `runtime/web/manifest.json`, generates each Django schema from `runtime/schemas/<schema>.graphql` (routing documents by filename: `documents.ts`/`documents.console.ts` → console, `documents.public.ts` → public), derives authored action/aggregate/group/delete-preview/repair-choices/save documents, and emits the composed `runtime/web/app.ts`. The operator daemon joins the same pass as an external `web/package.json` `angee.codegen` entry — its committed SDL read straight from the operator package, scanning only `documents.daemon.ts`, with a bare `typescript` types module the console re-exports. Addon-authored operations carry no hand-written result/variables types; the framework's `BaseImplChoices` is hand-typed against its core-owned Python projection so the React packages remain independent of a composed schema fixture. |
| TanStack Router | Type-safe routing and search params | `defineAddon` to `createApp` route composition and flat URL search codec |
| react-hook-form >= 7.92 | Native values, dirty/touched state, validation execution, errors and submission | Angee field/relation/required policy, action dialogs, atomic line diffs and Refine core read/write transport; resetDefaultValues advances submitted defaults while preserving later edits |
| TanStack Table | Native pagination/sorting/selection state, row models and commands, including the order of a browser list's groups | Thin adapters to `@angee/metadata`'s ResourceQuery for predicates, row accessors and group identity; Refine transport, route/favorite state and grouped/board presentation; the URL and a saved view keep the whole sort order (`sort=status:asc,rank:desc`); the table state hands the table each group axis's key ascending, ahead of that order, and the axis's column carries the direction `GroupAxis.direction` gives in its own comparator (`GroupAxis.compareGroups`), which `sortUndefined` cannot express: the library turns a missing value with a descending key and never ties two |
| TanStack Query | One native authored-read cache, finite/infinite options, observers, retries, cancellation and mutation state | Provider/document/variables identity, canonical model invalidation interests, deduplicated Refine auth/notification policy and operator snapshot cache writes. The app's [connection boundary](../packages/app/src/providers/connection.tsx) composes one bounded recovery query over the shared transport gate; no per-request outage retry loops or mutation replay. UI event mutations use native `useMutation` terminal handling; when the surface owns error feedback, Refine's native per-call `errorNotification: false` prevents a competing notification while retaining auth error handling. Messaging owns fixed-window reads and retained-ID revalidation over native InfiniteData; see [migration notes](frontend/upstream-reuse.md) |
| TanStack Virtual >= 3.14.10 | Row and column virtualization, native end anchoring | Long-list wiring; transcripts compose the native `anchorTo: "end"` lifecycle |
| nuqs | Type-safe URL query state | Remaining chrome query state such as top-menu tabs. Routed fixtures use its native TanStack Router adapter; the shared [install policy](../packages/scripts/pnpm-policy.cjs) pins and patches 2.10.1 to read the complete query snapshot from router history, preserving unrelated search keys in memory histories. |
| i18next | Runtime translation, plural defaults and interpolation | `@angee/ui` owns the shared native initializer and provider-less defaults; `@angee/app` owns the composed active instance and provider; addons contribute namespace-relative bundles |
| date-fns + @date-fns/tz | Date and relative-time formatting; calendar-bucket arithmetic in a named timezone | Date and timestamp widgets; `@angee/storybook` resource snapshots bucket date groups as the server does |
| @number-flow/react | Animated numeric text, Intl formatting and reduced-motion-aware transitions | `MetricTile` provides the typed numeric path, binds shared motion tokens and keeps animation opt-in |
| use-debounce | Debounced React values and callbacks | Search and filter inputs; the pause before a preview reads a record form's unsaved edits |
| Tailwind 4 | Token styling engine | Semantic token set |
| tailwind-merge | Safe class merging | `cn()` helper |
| lucide-react | Icons | Name-referenced icon registry |
| Vite | Bundling, dev server, HMR | Project integration |
| `node:zlib` (Node's standard library) | Brotli and gzip encoding of a build's emitted text | [`angee:precompressed`](../packages/app/config/vite.ts) writes `<file>.br` (quality 11) and `<file>.gz` (level 9) beside each `.js`, `.mjs`, `.css`, `.html`, `.svg` and `.json` file a build emits of 1 kB or more, never a sidecar that is not smaller than its source, through a pool of at most four files at once (`precompressConcurrency`). The ingress serves a sidecar a browser accepts. Its on-the-fly `encode zstd gzip` cannot do this: stock Caddy has no brotli encoder and Safari accepts no zstd, so without sidecars a phone gets gzip. The output is the same bytes for the same input, and no dependency is added: `vite-plugin-compression2` is the maintained plugin for the same job, and the swap if zstd sidecars, per-file patterns or archives are wanted. |
| @sentry/react >= 11.4 | Browser error capture and the React 19 root error handler (`reactErrorHandler`) | `bootApp` takes `errorReporting`; [`startErrorReporting`](../packages/app/src/error-reporting.ts) imports the SDK only for a non-empty DSN (`VITE_SENTRY_DSN`, stack input `sentry_web_dsn`) and gives the app root uncaught, caught and recoverable handlers that keep React's console output. It starts Sentry's feedback form (`feedbackIntegration`), which the console's right-edge Feedback tab opens; feedback names the signed-in person (id, username, email), and error events leave the person out |
| @agentclientprotocol/sdk | ACP v1/v2 clients — JSON-RPC sessions, list/load/resume, prompt/cancel, permissions and session updates | [One chat runtime](../src/angee/agents/web/src/useAcpRuntime.ts) selects the SDK client from the endpoint's protocol version; v2 uses the SDK's `experimental` surface, pinned together with the Python SDK. [WebSocket transport](../src/angee/agents/web/src/acp-transport.ts) composes the SDK stream with routed tokens or same-origin cookies |
| @assistant-ui/react | Chat thread UI — message store, composer, tool-call rendering | ACP-streaming runtime adapter and styled thread surface |
| streamdown + unist-util-visit | Streaming Markdown rendering and HTML syntax tree traversal | Agent chat renders empty link destinations as prose, removes `picture`/`source`, and closes every image source before Streamdown's link hardening; model-authored replies cannot trigger image loads. |
| @noble/hashes | Portable audited SHA-256 for browser file bytes, including non-secure LAN HTTP origins where WebCrypto digest is unavailable | `@angee/storage` emits the lowercase content hash used by upload deduplication and finalize verification |
| react-pdf (+ pdfjs-dist) | Inline PDF rendering (pdf.js) | storage file previewer |
| @vidstack/react | Inline video/audio player | storage file previewer |
| heic-to | Client-side HEIC/HEIF decode to a displayable image (current libheif-wasm) | storage HEIC previewer |
| postal-mime | Browser-side RFC 822 / MIME parsing: multipart bodies, transfer encodings, charsets, encoded headers and inline parts | messaging's email previewer (`message/rfc822`, lazy-loaded); the HTML alternative renders in `@angee/ui`'s `MessageHtmlFrame` sandbox |
| survey-core + survey-js-ui 3.2.7 (MIT) | Public questionnaire rendering: question types, pages, validation in the browser, a form's texts in each language and the completed page, from a JSON definition | The web forms addon's [standalone page](../src/angee/webforms/web/src/standalone/form.ts) renders a published version with them and loads nothing of the app. Angee owns the stored definition (a checked subset of the SurveyJS schema), the server-side answer checks and the [token bridge](../src/angee/webforms/web/src/standalone/surveyjs-bridge.css) that sets SurveyJS's design tokens from the semantic token set. Both packages are pinned to one exact version, since SurveyJS's breaking changes cluster on those token names; the commercial `survey-creator-*` packages stay out |
| pnpm | JavaScript dependency resolution and workspaces | Workspace layout |
| Node >= 22.13 | JavaScript build runtime | Project runtime |

Chat-UI library choice: `@assistant-ui/react` owns the chat-UX surface (composed
over ACP); CopilotKit and `@headlessui/react` were evaluated and rejected, and
TanStack AI is a watch item.
The agents fragment owns shared chat presentation and ACP transport.

## Hasura Dialect Rule

`strawberry-django-hasura`, the operator daemon SDL, `@refinedev/hasura`, and
Angee's refine/data glue share one Hasura-default wire contract. Because the
daemon already speaks this contract, the operator web package consumes it as a
Refine `operator` data provider (bearer-authed `createAngeeHasuraDataProvider`)
for request/response, the same shape as the `console`/`public` providers; only
its live subscriptions and the raw log socket stay on the daemon ws transport.
Grouped
resources must keep the DDN/NDC-preview shape:
`<resource>_groups(group_by, where, having, order_by, limit, offset): [<resource>_group!]!`,
with each group returning a typed `key: <Model>GroupKey!` and the free
`aggregate: <Model>Aggregate!`. The stock `<resource>_aggregate` root remains
the unmodified refine/Hasura aggregate surface; grouped roots are authored
operations owned by the dialect adapters.

Future grouped features such as bucket ordering, bucket predicates, additional
date extraction, or JSON drill-down operators must be added at the dialect
owners together: the Django adapter, operator SDL, emitted resource metadata,
and the refine authored-operation helpers. Do not add frontend-only group
semantics or local provider dialects.

Named upstream gap: `strawberry-django-hasura` needs native `filter_expressions`
for model resources with Django-owned computed predicates. Until that API exists,
[`hasura_model_resource`](../src/angee/graphql/data/hasura.py) bridges native
input extensions into the dependency's dataclass filter visitor and scalar
comparison types. That bridge relies on upstream internals; move it upstream
and delete the local adapter when the dependency owns computed model filters.
An addon composing onto another addon's model contributes such a filter through
the same bridge by declaring `hasura_filter_expressions` (name → provider taking
the target queryset) on its extension base, so the owner's resource never names
it; intake's `requester_name` and `requested_by_viewer` on `projects.Task` are
the example. A provider owns its access rule: filter only on what every reader
of the row already sees, or on the actor alone.

## Rendered Binding

Angee's frontend is Refine-native: the app composes one `<Refine>` root, resource
metadata projects into refine resources, and the rendered binding owns only
domain presentation over native TanStack and RHF state, with Refine core owning
resource transport/auth/live integration. The active frontend owners are
`@angee/app`, `@angee/refine`, `@angee/metadata`, and `@angee/ui`.

| Pick | Owns | Angee adds |
|---|---|---|
| @base-ui/react | Headless primitives: dialog, popover, menu, tabs, tooltip, field, toolbar, combobox, select, scroll area, and related UI | Styled binding and composition rules; controlled `open`/`onOpenChange` owns popover/dialog transition timing |
| @floating-ui/react-dom | Floating-element positioning and virtual anchors | Popover and menu anchoring |
| @angee/logo-react | Angee brand logo and cube marks | Brand lockup in the public layout |
| react-markdown + remark-gfm + rehype-slug + github-slugger | Markdown rendering (GitHub-flavored), stable heading IDs and repeated-heading suffixes | Markdown registers an inline micromark token for wikilinks and decodes their literal title and label through micromark. Routed documents scope heading IDs by their stable document identity. Standalone previews scope their headings to each instance. The route fragment scrolls to its heading once the prose mounts. Knowledge’s Python outline addresses source sections by heading path. |
| jsdiff (`diff`) | Word-level text comparison (`diffWords`) | `@angee/ui` [TextDiff](../packages/ui/src/fragments/TextDiff.tsx) marks removals and additions with native `<del>`/`<ins>` and names the change count for assistive technology |
| tailwind-variants | Variant recipes with slots | Component recipes |
| tw-animate-css | Tailwind 4 animation utilities | Motion tokens |
| cmdk | Command menu | Spotlight command surface |
| react-day-picker | Calendar | Date widgets |
| react-resizable-panels | Split panes | Layout and inspector panes |
| CodeMirror 6 (+ @codemirror/lang-json) | Text / Markdown / JSON editor | Markdown and JSON widget editors (shared `useCodeMirrorEditor`) |
| @xyflow/react | node/edge graph canvas | `@angee/ui` [GraphView](../packages/ui/src/views/GraphView.tsx) canvas and [GraphEditor](../packages/ui/src/views/GraphEditor.tsx) editing controls |
| @dagrejs/dagre | directed-graph layout | `@angee/ui` [layoutGraph and placeGraphNodeBeside](../packages/ui/src/views/graph-layout.ts) placement helpers |
| FullCalendar (Standard: `@fullcalendar/react` + `@fullcalendar/daygrid` + `@fullcalendar/timegrid` + `@fullcalendar/list` + `@fullcalendar/interaction`) | Month/week/day/list event calendar, drag/resize/select | `@angee/ui` `CalendarView` renders server-expanded occurrences and wires interactions to auto-CRUD; code-split behind a lazy import and themed through the token set |
| ReUI Base UI Gantt (vendored MIT) + @date-fns/tz | Date-scaled rows, bar layout, zoom, timeline navigation and timezone arithmetic | `@angee/ui` GanttView lazy-loads the drawing layer; the `gantt` collection kind composes native list queries and shared resource filter/search/group/saved-view state, pages related rows with all their bars, preserves empty rows, and disables drag/resize writes. Source, local adaptations and license: `packages/ui/src/views/gantt/UPSTREAM.md` and `LICENSE`. |
| @dnd-kit | Drag and drop | Board and rail interactions |
| Native browser drag/drop | File drag enter/leave/drop events and `DataTransfer.files` | `@angee/ui` upload drop target primitive |

Event-calendar library choice: FullCalendar Standard (all five packages MIT)
owns the month/week/day/list event surface. `@schedule-x` was evaluated and rejected
because its drag-and-drop and drag-to-create plugins — exactly the two
interactions a framework calendar primitive requires — are premium/paid, a
license cliff on code every consumer inherits (revisit only if it relicenses).
FullCalendar's commercial `@fullcalendar/resource-*` views stay out, a separate
license decision at the W4/W5 resource calendars. Distinct from `react-day-picker`
above, which owns the date-picker day grid behind date widgets, not an event
calendar.

## Tooling

| Pick | Owns | Angee adds |
|---|---|---|
| Cobra | `angee` CLI implementation | Dev supervisor, init, workspaces, templates; stack lifecycle requires native operator job holds and isolated dependency jobs. The [reusable workflow](../.github/workflows/reusable-checks.yml) owns the required release in its `angee-version` default |
| hatchling | Native Python distribution metadata and wheel/editable/sdist build lifecycle | Addon distributions compose the published hatch-angee defaults. Composition is a separate native job. Packaging does not provision databases |
| hatch-angee >= 1.1, < 2 | In-place addon layout and metadata defaults over Hatchling; native PEP 517 wheel/editable/sdist hooks | One addon entry point determines package layout; the [upstream authoring contract](https://github.com/ang-ee/hatch-angee#readme) defines opt-in entry-point generation and direct-reference defaults. Explicit Hatch configuration wins. The published backend owns no dependency graph, marketplace taxonomy or runtime hooks |
| ruff | Python lint and format | Repo checks |
| angee-mypy + angee-django-stubs[compatible-mypy] | Python and Django ORM type checking, model descriptors, manager factories, generic constructors, and TextChoices enums | Published Angee distributions pinned by the dev manifest preserve native manager contracts and relation identities without installing competing upstream distributions; their native modules remain `mypy`, `mypy_django_plugin` and `django_stubs_ext`; native compiler and `angee.provenance.typing` plugins compose through mypy's plugin list; the native Django plugin consumes the declared model registry in [`tests.typing_settings`](../tests/typing_settings.py), isolated from the live stack and pytest |
| pytest + pytest-django + pytest-xdist + pytest-randomly | Backend tests, native test-database setup, rollback isolation by default with transactional flush only where commits are real, worker isolation, opt-in randomized ordering, and native subtests (pytest 9) that report each test a [composed host](../tests/composed_host.py) ran | Synthetic projects for shared contracts and native `pytest.ini` configurations for [isolated addon test hosts](checks.md#isolated-addon-test-hosts); a session permission baseline synchronized once in the generic [`django_db_setup`](../src/angee/base/testing/fixtures.py) that each `db` test rolls back over; CI schedules SQLite tests by file |
| pytest-split | Partitioning collected tests into disjoint duration-balanced shards | Framework SQLite/PostgreSQL and consumer CI shards, plus the framework's committed [`.test_durations`](../.test_durations); [Checks](checks.md#what-ci-actually-runs) owns scheduling and when to refresh timings |
| sqlparse >= 0.6, < 0.7 | Django's SQL tokenizer and parser, including outer statements after CTE definitions | The `angee-base[testing]` extra declares its direct use by [`angee.base.testing.queries`](../src/angee/base/testing/queries.py); query budgets classify outer statements without counting permission CTE bodies as data loads |
| Hypothesis | Property-based and stateful (`RuleBasedStateMachine`) tests of domain owners | Order-, time- and transition-sensitive owner contracts (state machines, planners, reconcilers) are checked against a small oracle instead of hand-picked examples; examples run inside a rolled-back transaction |
| html5lib >= 1.1, < 2 | The WHATWG HTML tokeniser and tree construction in pure Python: a document read as a browser reads it | Test-only, in the dev group: the [message template property tests](../src/angee/messaging_templates/tests/test_messaging_templates_render.py) read every rendered message with it, independent of the standard library `html.parser` the [HTML checks](../src/angee/messaging_templates/html_checks.py) are built on, so a difference between the two readers is what they find; they read a mail's bytes in the character set it declares. Its known differences from a current browser, foreign content (`svg`, `math`) and `isindex`, have no admitted input, since none of them is on the checks' element list. The `lint-imports` contract on test support keeps it out of production sources |
| import-linter + Grimp | Declarative import-boundary contracts and the native Python import graph | Framework layering contracts live in `pyproject.toml` `[tool.importlinter]` and run as `lint-imports`. Grimp also supplies import evidence for [changed-path tests](checks.md#what-ci-actually-runs) |
| iniconfig | Pytest's native INI syntax and config values | Changed-path selection reads the addon's declared pytest test root. Pytest owns all collection and file patterns |
| Faker | Test and seed data generation | Bulk lorem fixtures (e.g. `seed_lorem_notes`) |
| Vitest | TypeScript and React tests | Frontend unit checks; optional peer for `@angee/refine/testing`, which owns provider spies, and the `@angee/app/vitest` config entry. Tests declare direct workspace dependencies for fixture owners such as `@angee/metadata/testing`. |
| happy-dom | DOM environment for Vitest | Per-file env opt-in for hook and component tests |
| @testing-library/react | React component and hook test rendering | Provider-wrapped render and hook harnesses |
| Playwright | Browser tests | `@angee/e2e` harness: workspace-isolated runner, role `storageState` login, GraphQL `api` fixture, Page Object base ([E2E guide](frontend/e2e.md)) |
| @playwright/mcp | Interactive browser-driving for host coding agents | Repo-root `.mcp.json` server (npx-run, pinned), using Playwright MCP's native per-project persistent profile in the OS cache; source checkouts own no browser state. The agent navigates to the stack's configured `ANGEE_UI_PORT`. Container MCP services keep their declared stack-owned profile mount. Distinct from `@angee/e2e` (the deterministic test runner) and `agents.MCPServer` (the MCP config rendered for operator-provisioned product agents) |
| Storybook | Component workshop | `@angee/ui` and addon previews; the workshop package's story check composes its stories through the portable-stories API (`composeStories` over the preview's annotations) |
| GitHub Actions | CI | Implemented build/type/test lanes and repository policies; [Checks](checks.md#what-ci-actually-runs) distinguishes local requirements and manual browser verification |
| Copier | Project and addon templates | Angee templates |

## Proposed, Not Locked

| Pick | Role |
|---|---|
| Yjs + Hocuspocus | Collaborative editing |
| django-ninja | Typed REST sidecars (callbacks, webhooks, health) — over the locked pydantic |
| boto3 | S3-compatible storage backend (S3 / R2 / MinIO presigned IO) |
| ansi-to-react | ANSI log panels |
| simple-icons + @lobehub/icons | Brand and vendor SVG icon registry |

## Change Policy

- Add a dependency only with an owner row here.
- Remove a dependency by deleting its row.
- Swap a dependency by updating the row and explaining why in the change.
- Move proposed picks into a locked section before shipping code that depends on
  them.
