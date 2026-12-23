# Constitution coverage matrix

`AGENTS.md` owns the rules. This file maps each rule to what enforces it,
in four distinct columns that must not be confused:

- **Instruction** — a skill step an agent is told to follow. It holds only
  while the skill is loaded and followed.
- **Check** — an executable gate: a system check id, a test, a build
  refusal. It holds regardless of the agent.
- **Review** — a judgment a reviewer agent or the architect makes against
  the rule. It is the only enforcement for semantics.
- **Unwired** — what nothing enforces yet.

Skills live in `skills/`; the guard is `skills/angee-design` with its owner
index `references/owners.md`; the reviewers, the `coordinator` and the `builder`
are `agents/`; the loop is `skills/slice`. Six capability guides live beside their
engine as `src/angee/<addon>/skills/<name>/SKILL.md` and are loaded by explicit
path from the entry skills' *Read next* lists, never discovered. Loading: Claude Code reads `.claude/skills` (a link to
`skills/`) and may auto-invoke `angee-design` from its description, which
depends on the harness honouring descriptions; Codex
reads each skill's `agents/openai.yaml`, where only `angee-design` allows
implicit invocation. The `PreToolUse` hook `tools/owner-map-guard.py`
reminds once per session on the first source edit; it is advisory.

## Ownership and DRY

| Rule ([Constitution](../AGENTS.md#constitution), [Gate](../AGENTS.md#architecture-gate)) | Instruction | Check | Review | Unwired |
|---|---|---|---|---|
| Find the owner first | `angee-design` steps 1–4: name facts, look each up in the owner index, search two addons and sibling slots, decide the level | `tests/test_owner_index.py`: every index citation names a symbol its file declares, without a line; every public class a foundation models or fields module declares, and every addon manifest, has a row | `plan-reviewer` on the owner map when the gate requires one | semantic fit of an owner to a fact |
| One fact, one rule, one implementation | owner rules in every artifact skill name the file that owns each fact (manifest vs `AppConfig`, model vs zed vs `schema.py`, route vs menu, manifest vs resources) | composer refusal of duplicate build integrations; `angee.server.E001` (one URL pattern chain per contribution); the `lint-imports` contract *Addon app configs do not subclass the foundation config*; documentation link contract | `architecture-reviewer` DRY lens; deletion list in the owner map compared with the diff | — |
| Do not reinvent the wheel; lean on upstream | `angee-design` step 5 (wire the library's native type; a forwarding wrapper is deleted); *Reuse first* in every skill lists native APIs before Angee ones | `tests/test_stack.py` (every declared dependency has a stack row; task and web deps belong to their addons); `lint-imports` contracts (base serving entrypoints stay vendor-free, GraphQL wire contracts stay projection-free) | reviewers' defer-to-stack lens; [stack.md](../docs/stack.md#backend) records why in-repo owners were chosen over libraries | — |
| Compose reusable components, never reimplement locally | *Reuse first* and *Do not* in `angee-models`, `angee-pages`, `angee-forms`: mixins, fields, standard views, registered forms, containers | `angee.E045` (`owner` without `OwnerMixin`), `E021` (hierarchy manager), `E034` (append-only), `E001`–`E005` (impl registries), `tags.E002`; `architecture-guardrails.test.ts` | `architecture-reviewer`, `react-reviewer` | a parallel implementation under a new name that no check recognises |
| Extend a capability engine through its guide | `mcp-tools` (`src/angee/mcp/skills/mcp-tools/SKILL.md`), `jobs-tasks` (`src/angee/jobs/skills/jobs-tasks/SKILL.md`), `integrate-bridges` (`src/angee/integrate/skills/integrate-bridges/SKILL.md`), `workflow-definitions` (`src/angee/workflows/skills/workflow-definitions/SKILL.md`), `provenance-attribution` (`src/angee/provenance/skills/provenance-attribution/SKILL.md`) and `agent-composition` (`src/angee/agents/skills/agent-composition/SKILL.md`): each names the engine's owners, its native extension point and the artifact to author, so an extension composes the engine instead of re-deriving it | the addon's own checks per [checks.md](../docs/checks.md#python-and-composition-contracts) (`manage.py check`, the addon's test modules, `schema --check` where the guide emits schema); `test_agent_methodology.py` keeps every guide loadable and its links live | `architecture-reviewer`, `django-reviewer` | loading is explicit path only; no harness lists an addon-local guide |
| No parallel implementations beside an owner | `angee-framework` step 7: required imports survive only as narrow aliases in `CORE_ADDON_BINDINGS` | the `lint-imports` contract *Foundation stays below every capability addon* | `architecture-reviewer` | — |
| Less code; prefer deletion to abstraction | owner map carries a deletion list and a growth line; growth is legitimate only for missing behaviour or a missing owner ([DRY](../docs/guidelines.md#dont-repeat-yourself-dry)), otherwise it is the parallel-implementation signal | — | reviewers' lifted/unearned-code lens; net source growth on a redesign | — |
| Kill rot when encountered | every skill's *Sources* records doc-versus-code mismatches with the owner to change; `angee-framework` step 9 reconciles | `test_documentation_contracts.py` (links, anchors, documented commands and files) | the handover names blocked cleanup | — |
| Never quick-fix to make it run | *Verify* in every skill names false greens; [verification policy](../docs/checks.md#verification-policy) owns selection and evidence reuse | affected checks at their owning boundaries | independent code and evidence review; browser acceptance for changed UI | — |

## Native Django and the stack

| Rule ([Django-Native Rule](../docs/backend/guidelines.md#django-native-rule), [stack](../docs/stack.md)) | Instruction | Check | Review | Unwired |
|---|---|---|---|---|
| Coercion on fields, predicates on querysets, factories on managers, invariants as `Meta` constraints, refusals via `delete_blocker` + `pre_delete` | `angee-models` steps 3, 5, 6, 7 with their owner rules | `manage.py check`; `test_layering.py::test_blank_state_fields_use_null`; `makemigrations --check` | `django-reviewer` | — |
| No triggers, functions or `RunSQL` guards | `angee-models` *Do not* | — | `django-reviewer` | no static check for `RunSQL` or trigger DDL |
| Native Strawberry, Hasura emitters, thin resolvers | `angee-graphql` steps and resolver budget | `schema --check`; codegen; `test_compose.py::test_authored_documents_validate_against_the_root_closure` (every installed web addon's documents validate against its own closure's schemas, so a document never names a type only a dependent addon contributes) | `django-reviewer` | — |
| Settings through yamlconf and environ, one owner | `angee-addon` step 4 and *Do not*; `angee-project` | composer refusal of duplicate integrations; `test_layering.py::test_settings_merge_leaves_django_settings_unconfigured` (no `apps`/`autoconfig` module scope configures Django's settings); `angee.iam.E006` (every `AUTHENTICATION_BACKENDS` entry imports, and `SESSION_BACKEND` is listed) | — | — |
| Dependency placed with its owner, stack row and lock together | `angee-framework` step 6 | `tests/test_stack.py` | — | — |
| Deliberate in-repo owners (transitions, hierarchy, impl registries, hooks) not swapped on a whim | owner index rows link the recorded reasons | — | architect ruling (`angee-design` step 7) | — |

## Composition, permissions, data

| Rule | Instruction | Check | Review | Unwired |
|---|---|---|---|---|
| Composition belongs to the composer; generated output is never edited | `angee-models` step 8; `angee-runtime` | `angee check` drift; the `lint-imports` contract *Serving modules never import build owners*; the generated sentinel on clean | — | — |
| Serving never imports build owners | `angee-framework` step 2 | the `lint-imports` contract *Serving modules never import build owners*; `test_layering.py::test_generated_host_startup_and_provision_dispatch_never_load_the_compiler` | — | — |
| Serving policy is checked by the commands that serve | `angee-graphql` validators (`angee.graphql.E003` is a serving check) | `SERVING_TAG` in `src/angee/server/checks.py`: checks registered under it with `deploy=True` run for `serve`, `runserver` and plain `check`, never for build or data commands (`src/angee/server/tests/test_server_command_context.py`) | — | — |
| Authorization is REBAC-native and additive | `angee-permissions` steps 1–6 | `angee.E015`–`E017`, `E022`, `E024`, `E027`, `E045`; sealed permissions (`check_sealed_permissions` in `src/angee/base/checks.py`): `angee.iam.E001` (`auth/user#view_as`), `angee.iam.E003` (`auth/user#set_password`), `angee.iam.E004` (`auth/user#active_account`, `#nonstaff_account`), `integrate.E001` (`integrate/credential#replace_secret`), `messaging.E003` (thread and message `read`, `read_inbox`; the system channel's seal, `SEALED` in `src/angee/messaging/checks.py`), `storage.E001` (`storage/file` `read`, `write`, `share`); the system mail writer's direct callers, each with the permission that decides its send (`tests/test_messaging_system_mail_callers.py`); `angee.iam.E005` (every composed account action is one declared `auth/user` permission, offered once); `rebac sync --check` | `django-reviewer` | Django mail API callers, reached through `SystemMailer` |
| Live schema and database are not damaged | `angee-permissions` step 7 owns the sync decision (ordinary, retirement, deliberate overwrite); `angee-runtime` delegates to it and orders build, migrate, sync, resources; its backups reference owns the dump, disk guard and retention before irreversible data work | `migrate --check`; the drop guard; provision's drift refusal | operator assignment reads job logs | backup before a destructive migration is an instruction only |
| Seed data is declared, not scripted | `angee-resources` | catalogue tier checks; `resources load` on a scratch database | — | — |
| Pages compose standard views; forms follow the save contracts | `angee-pages`, `angee-forms` | `expectValidBaseAddon`; `containersFromChildren` tests; vitest | `react-reviewer`; browser acceptance | — |

## Naming, vocabulary, process

| Rule | Instruction | Check | Review | Unwired |
|---|---|---|---|---|
| One name per concept; no customer or product vocabulary in the framework | `angee-design` step 3 collision sweep; `angee-addon` and `angee-models` *Do not* | — | `architecture-reviewer` | no static check for customer names |
| Thin callers; debt removed at its owner | the owner map template records the thin-caller and debt checks the gate requires | — | `architecture-reviewer`, `django-reviewer` | — |
| Stop and ask when a shape is still ambiguous | `angee-design` step 7 | — | the architect | — |
| Tests are authored with the artifact | `angee-tests`; each artifact skill points at it | the checks per area | — | — |
| Tests reach owners through public seams and owner-shipped fakes, never by patching internals | `angee-tests` pitfalls (owner fakes) | `tests/test_patch_targets.py` refuses patches of underscore names, `type(<model, manager or queryset>)` and the workflow runner, with a small commented allowlist | `django-reviewer` | stubs of another owner's verb on a manager instance (no per-owner fault-injection seam yet) |
| Skills stay honest | every skill cites a definition by symbol and file, not by line, and names sources; the [current-contract and proposal rule](../AGENTS.md#constitution) owns instructional scope | `test_agent_methodology.py` (YAML frontmatter, skill-internal links only as `references/<file>`, `openai.yaml` policy true only for the guard, the `.claude/skills` link); `test_owner_index.py` (no line references outside `docs/`); `test_agent_owner_map_guard.py` | the prose properties (owner rules cite a rule with its condition, no absolutes, no private history, no time-sensitive wording) are review obligations on every skill change | — |

## End-to-end route for a complete addon

`angee-design` → `angee-addon` → `angee-models` and `angee-permissions` →
`angee-graphql` and `angee-resources` → `angee-forms` and `angee-pages`,
with `angee-tests` beside each artifact → `angee-project` (host selection)
→ `angee-runtime` (build, migrate, provision) → acceptance in the browser.
A framework seam change starts at `angee-framework` instead of
`angee-addon`.

## Unwired, in one place

- Semantic ownership and duplication under a new name: review obligations,
  never a check. The owner index improves discovery; it proves nothing.
- Role boundaries are instructions plus review: `tools/sync-adapters.py`
  emits no `tools:` allowlist and Codex metadata carries no tool restriction
  ([README](README.md#harness-permissions)).
- The guard is advisory: the hook reminds once per session and never
  blocks; invocation of `angee-design` depends on the harness honouring the
  description.
- No static check for customer names, triggers or `RunSQL` in migrations,
  or a backup before a destructive migration.
- Addon-local capability guides (`src/angee/<addon>/skills/<name>/SKILL.md`)
  are reached only by explicit path from the `angee-design` and `angee-addon`
  *Read next* lists: neither `.claude/skills` nor Codex discovers them, a
  source checkout is the prerequisite for loading one, and wheel delivery is a
  later phase. `test_agent_methodology.py` covers their frontmatter, links and
  invocation policy; nothing checks that an agent extending an engine loaded
  its guide.
