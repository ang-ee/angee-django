---
name: angee-permissions
description: "Declares and wires REBAC permissions for an Angee addon: permissions.zed, roles and role anchors, permissions.extends.zed fragments, rebac_resource_type, rebac_grantable, field gates, field-backed conditional access, resolver delegation, system context, rebac sync, per-actor tests."
---

# Angee Permissions

## Use when

- "Add a `permissions.zed` for the new model" / "who can read or write `<app>/<model>`".
- "Let `<consumer>` reviewers see another addon's records" / "extend `messaging/thread` read".
- "Make the record shareable" / "add a `reader` grant" / "gate the `salary` field".
- "Access depends on a column" / "only when `visibility = record`" / "public rows".
- "`rebac.E009`", "`rebac.W016`", "permission denied after a zed change", "write a test that proves alice sees it and bob does not".

## Owners

| File or module | Owns | Reference |
|---|---|---|
| `<addon>/permissions.zed` | Every definition the addon owns: relations, permissions, revision header | `definition notes/note` and its ownership gate in `examples/src/example/notes/permissions.zed` |
| `<addon>/permissions.extends.zed` | Relations, uniquely owned permission declarations and arms contributed to definitions owned elsewhere | `examples/src/example/notes/permissions.extends.zed`, `tests/extcontrib/permissions.extends.zed` |
| `Model.Meta.rebac_resource_type` | Binds a model to its definition | `Note` and its `Meta.rebac_resource_type` in `examples/src/example/notes/models.py` |
| `angee.base.models.roles.role_anchor` | Table-less anchor model for a `<ns>/role` namespace | `src/angee/base/models/roles.py`, `TagRole` in `src/angee/tags/models.py` |
| `Model.rebac_grantable` + `AngeeModel.grant_record_access` | The direct-share surface and its permission policy | `src/angee/base/models/base.py`, `require_access` |
| `src/angee/base/build.py` | Fragment merge, field-gate ownership, emitted `runtime/permissions/<package>.zed`, effective schema artifact projection; AppConfig owns the schema declaration | `merged_schemas`, `_merge_definition`, `PermissionIntegration`, `composed_grants`, `field_gate_owners` |
| `src/angee/base/permissions.py` | `declared_grants`, `effective_rebac_definition`, `subject_reaches_user`, `candidate_relationships` | whole file |
| `src/angee/base/checks.py` | `angee.E024` (no caveats, `check_rebac_caveats`), `angee.E045` (`owner` relation needs `OwnerMixin`, `check_ownership`) | whole file |
| `src/angee/base/models/ownership.py` | `angee.E022` and `angee.E027`: the `transfer` + `write__owner` gate every `OwnerMixin` model's definition carries | `OwnerMixin.check` |
| `src/angee/iam/permissions.zed` | `auth/user`, `iam/kind`, `auth/group`, `angee/role` — the subjects every addon targets | whole file |
| `src/angee/graphql/actions.py` | `authorized_action_target`, `authorized_permission_target` resolver preflight | `src/angee/graphql/trash.py` (`trash_target`) |
| `src/angee/base/apps.py` | REBAC synchronization contribution to upstream provisioning | `BaseConfig.compose_provision`; explicit `ANGEE_REBAC_FORCE_OVERWRITE` setting |

Parsing, sync, point checks, actor-scoped querysets and gated-field projection are
`django-zed-rebac` (`docs/stack.md#backend`); the test session's `django_db_setup`
(`src/angee/base/testing/fixtures.py`) binds the merged inputs and syncs them once
into the test database, and each test requesting `db` rolls back over it.

## Reuse first

- Subjects: `auth/user`, `auth/group#member`, `angee/role:admin#member`, `authenticated` (iam zed above). Never declare a second user, group or admin vocabulary.
- Universal admin reach: `relation admin: angee/role // rebac:const=admin` + `admin->member` (every definition in `src/angee/tags/permissions.zed`, `src/angee/money/permissions.zed`).
- Named addon role: `definition <ns>/role` + `role_anchor("<ns>/role")` + `relation manager: <ns>/role // rebac:const=<key>` + `manager->effective_member` (tags, money, storage, portfolio).
- Owner column: compose `angee.base.models.ownership.OwnerMixin`, back `owner` with `rebac:field=owner`, declare `transfer` and `write__owner = transfer` (notes). `angee.E045` rejects any other `owner` relation; `angee.E022/E027` reject a missing gate.
- Row-dependent sharing: `rebac:field={"path":…,"filters":{…}}` (notes extends `storage/file`), `rebac:const={"target_id":"shared","filters":{…}}` + `shared_reader = authenticated` (money/rate, dashboards).
- Live user facts: `rebac:attribute={"field":…,"value":…}` on `iam/kind`; compose `iam/kind:person#active_member`, never a copy.
- Display fields: `Meta.rebac_display_fields = ("name",)` (or REBAC's `display.declare`) names the non-relation columns a reader sees of a to-one target they may not read, which REBAC delivers as a display row (`REBAC_DISPLAY_FIELDS` on) whether it joins the target (`rebac_select_related`) or reads it on a to-one `Prefetch` level, as `actor_scoped_to_one` and `actor_scoped_public_id` do for a page and for one row. To-many levels, relation filters and ordering stay identity or NULL (`docs/backend/guidelines.md#persistence-primitives`, "Unreadable references retain identity; declared display fields appear on every to-one reference"). `("id",)` keeps the target identity-only, as every framework model does. Never declare a column a field gate guards (REBAC leaves it out) or a relation (`angee.E066`). A to-one `Prefetch` level of a declaring model filters only on its key, matching key and display fields, the default manager's filters included, or REBAC raises `PermissionDenied` (`docs/backend/guidelines.md#rebac`, "Load independently guarded relations"): a trashable declaring model names `is_trashed` too, which `angee.E066` requires.
- Edge seams other addons already own: `tags/tag_assignment`, `storage/file_attachment`, `knowledge/record_binding`, `messaging/thread_attachment`, `projects/task` — each declares `target_*`/`subject_*` arms for you to union into (notes extends file); `decisions/decision` takes arms on its own `read` and `write` (`src/angee/workflows/permissions.extends.zed`).
- Native API: `.with_actor(user)`, `.as_user(user)`, `.with_action(perm)`, `.for_write()`, `.readable(field)`, `.sudo(reason=…)`, `.system_context(reason=…)` (rebac `RebacQuerySet` in `managers.py`), `has_access` (rebac `mixins.py`), `check_new` (rebac `preflight.py`); Angee adds `AngeeModel.require_access` (`base.py`) and `rebac_grantable` + `angee.graphql.sharing` for shares.

## Steps

1. **Bind the model to a resource type** in the abstract source model's `Meta` (notes; mixin list trimmed).
   ```python
   class Note(OwnerMixin, AuditMixin, AngeeDataModel):
       rebac_grantable = {"reader": "share", "editor": "share"}   # step 5

       class Meta:
           abstract = True
           rebac_resource_type = "notes/note"
   ```
   If the addon needs a named role → declare `definition notes/role { relation member: auth/user | angee/role:admin#member }` in the zed and, beside the models, `NotesRole = role_anchor("notes/role")` (module-level, direct call; the bound name must match `name`, `role_anchor` in `src/angee/base/models/roles.py`).
   **Owner rule:** `rebac_resource_type` is a library `Meta` option (`REBAC_META_OPTIONS`, read by `PermissionIntegration.model_declaration` in `build.py`) that the composer carries onto the runtime class; a registry, AppConfig attribute or string table naming the same binding is the duplicate `docs/guidelines.md#dont-repeat-yourself-dry` tells you to delete.

2. **Write `permissions.zed`** beside `models.py` (one per app; `AppConfig.rebac_schema` declares the native schema path). This is the complete `notes/note` definition; a model composing `OwnerMixin` needs the `transfer` + `write__owner` pair or `angee.E022`/`angee.E027` fire (`OwnerMixin.check` in `ownership.py`).
   ```zed
   // @rebac_package: notes
   // @rebac_package_version: 0.1.0
   // @rebac_schema_revision: 6

   definition notes/note {
       relation owner: auth/user // rebac:field=owner
       relation editor: auth/user | auth/group#member
       relation reader: auth/user | auth/group#member
       relation reviewer: auth/user // rebac:field=reviewer
       relation admin: angee/role // rebac:const=admin
       relation trigger_editor: notes/role // rebac:const=trigger_editor

       permission create = authenticated
       permission read   = owner + editor + reader + reviewer + trigger_editor->member + admin->member
       permission write  = owner + editor + trigger_editor->member + admin->member
       permission share  = owner + editor + admin->member
       permission delete = owner + admin->member
       permission transfer = owner + admin->member
       permission write__owner = transfer
       permission read__is_starred  = owner
       permission read__reminder_at = owner
       permission write__status = owner + editor + trigger_editor->member + admin->member
   }
   ```
   Bump `@rebac_schema_revision` on every edit of this file. A relation stores a plain subject or userset; arrows compute reach (`manager->effective_member`), never `#effective_member` in an allowed subject. Parenthesize `(a - b) + c`. Write `read` so the store can scope lists; `create` is evaluated on the unsaved candidate's field/const relations.
   **Owner rule:** reach is schema, membership is data (`rebac.memberships`, grants). When a subject must reach a row, the arm belongs here: `docs/backend/guidelines.md#rebac` ("Visibility and access are REBAC-native, always") rules out a Python provider, `visible_to` or queryset filter as the access decision; Python still narrows a verb's candidate rows.

3. **Express row-dependent access as a live backed relation, never a caveat.** Three shapes, all evaluated against the Django rows:
   ```zed
   // a related row admits only under a column condition (notes → storage/file)
   relation note_record: notes/note // rebac:field={"path":"attachments__note","filters":{"visibility":"record"}}
   permission read_granted = note_record->read

   // the row's own columns admit everyone signed in (money/rate, dashboards)
   relation shared: money/rate // rebac:const={"target_id":"shared","filters":{"context_object_id":""}}
   permission shared_reader = authenticated          // arrow-only; check `read`, never this
   permission read = shared->shared_reader + admin->member

   // a live column fact as a fixed container (iam/kind)
   relation active_member: auth/user // rebac:attribute={"field":"kind","resource":"person","value":"person","filters":{"is_active":true}}
   ```
   If the condition is a request value (time, IP, a flag the caller passes) → it is not expressible; scoped querysets carry no caveat context (`angee.E024`, `check_rebac_caveats` in `checks.py`). Put the fact on a column and back the relation with it.
   **Owner rule:** the column owns the fact and the zed reads it (`docs/backend/guidelines.md#rebac`, "no tuple mirrors the column"; `docs/guidelines.md#put-behavior-on-the-owning-object`). A tuple mirror or a Python re-decision of the same condition is a second implementation; orchestrating the verb around the check is not.

4. **Contribute to another addon's definition from `permissions.extends.zed`** (sibling file, own revision header). Name only existing definitions; add relations and uniquely owned capability permissions, and union arms into permissions the base declares. New field gates additionally require that same addon's concrete donor column.
   ```zed
   // @rebac_package: notes
   // @rebac_schema_revision: 3

   definition storage/file_attachment {
       relation note: notes/note // rebac:field=target
       permission target_write = note->write
   }

   definition messaging/thread {
       relation note_record: notes/note // rebac:field={"path":"attachments__…","filters":{"attachments__role":"chatter"}}
       permission chatter_read = note_record->read   // a record's own chatter; read_granted takes grants for any conversation
   }
   ```
   If your role must be elevated → union it into `iam/protected#member`; if it manages people → union into `auth/user#list` and IAM's own account actions (`tests/extcontrib/permissions.extends.zed`); an action another addon contributes (`issue_sign_in_link`) is that addon's declaration, which no other fragment can extend yet. If the model composes `TaggedModel` → declare the `target`-backed relation on `tags/tag_assignment` or `tags.E002` (`TagAssignment.check` in `src/angee/tags/models.py`) fails startup. Collisions (reused relation or newly introduced permission names), unknown targets, and native-invalid references raise `SchemaExtensionError` (`build.py`).
   **Owner rule:** the target addon owns the seam, the contributor owns its vocabulary and revision (`docs/backend/guidelines.md#rebac`, "A consumer addon contributes…", "the contribution is revisioned by the contributing addon"). The composer emits the merged `runtime/permissions/<package>.zed` (`docs/composer.md#flow`); do not hand-edit or commit it.

5. **Declare direct sharing and field gates on the model.** `rebac_grantable` maps a stored (unbacked) relation to the permission that manages it, or to a `RecordGrant(permission, gettext_noop("Label"))` that also names it in Share (`RecordGrant` in `src/angee/base/permissions.py`; unlabelled relations are named after themselves); `angee.E015-E017` (`AngeeModel._check_rebac_grantable` in `base.py`) validate it against the effective definition. Field gates are `read__<field>` / `write__<field>` permissions in the zed (`write__<field>` is enforced on update only; keep protected creation values out of insert inputs).
   - Gates in the owning zed: any permission. Gates in a fragment: only on a concrete column *your* package's donor (`extends` model) contributes to that target; `_id` attnames, base and many-to-many fields are refused and a second package cannot extend your gate (`_merge_definition` in `build.py`).
   - A materialized MTI child inherits no `rebac_grantable` from its concrete parent (`composed_grants` in `build.py`); declare the child's own surface or it has none.
   - Gated fields project as `None` under the default `REBAC_FIELD_READ_MODE="redact"` (`SETTINGS` in `src/angee/base/autoconfig.py`); they are never filterable or sortable. Filter on `queryset.readable(field)` (as `UserQuerySet.search_users` in `src/angee/iam/models.py` does); write targets load with `.for_write()`.
   **Owner rule:** `rebac_grantable` is the one share declaration; `grant_record_access`/`revoke_record_access`/`direct_record_access` and `validate_record_access_target/subject` (`base.py`) own the policy and GraphQL sharing dispatches to them (`docs/backend/guidelines.md#direct-record-access`).

6. **Delegate from resolvers and verbs.** Resolve the target through the exact permission and let the owner act:
   ```python
   target = authorized_permission_target(info, model, target_id, "delete",
                                         shape=lambda rows: rows.trash_targets())
   target.trash(reason=reason)                     # trash_target in src/angee/graphql/trash.py
   ```
   - Instance verbs: `self.require_access("write")`; unsaved rows: native `create` on `insert()`, or `candidate_relationships(instance, action).allows(subject, action)` (`permissions.py`) for a preflight on a row that is not the stored one.
   - Factories and verbs that validate a row before saving it decide that save first, so a refused caller runs none of its validators (`docs/backend/guidelines.md#rebac`). Which pre-check: `require_access("create")` or `rebac.check_new` when the create gate reads only the candidate's own fields; `require_save_allowed(instance)` (`permissions.py`, REBAC's `check_save` rehearsal) when it reads what `save()` sets. The rule's limit: validation a model performs in its own `save()`, before the save gate, runs before the decision, so a model that needs the guarantee validates in `clean()`.
   - Framework-internal writes: `with system_context(reason="<owner>.<verb>")` only for named system work (`RetainedReferenceQuerySet.update` in `audit.py` for delete retention, `OwnerMixin.transfer_ownership` in `ownership.py` for transfer validation). `system_grant_record_access` requires that scope (`base.py`).
   - Two-phase destructive verbs check the public permission, then run the destructive work elevated, and test the deny branch.
   **Owner rule:** the resolver's budget is input, context, dispatch, result; the access decision lives in the zed and the model (`docs/guidelines.md#keep-policy-above-detail`, `docs/backend/guidelines.md#graphql-actor-and-write-contracts`). Cross-owner orchestration inside the verb is legitimate under `docs/guidelines.md#put-behavior-on-the-owning-object`; a second decision is not.

7. **Sync the stored schema.** `rebac sync` parses every effective `permissions.zed` (the merged file for extended packages) and persists it into the `Schema*` tables; the system checks compare models with *that stored* schema and gate every `rebac` subcommand (`docs/backend/guidelines.md#rebac`, "`rebac sync` persists the zed into DB `Schema*` tables"). Three distinct operations:
   - Ordinary sync after a zed edit on a running stack: `rebac sync` (`docs/checks.md#composition-and-schema`), then restart Django through the operator (`docs/howto/getstarted.md#restart-the-running-stack`). `rebac sync --check` is the drift gate; `rebac check` validates without writing.
   - Retirement of removed definitions, packages or backings: provision's sync step runs `--skip-checks sync --prune-stale --yes` after `migrate` and before `check` (`BaseConfig.compose_provision` in `src/angee/base/apps.py`, `docs/backend/guidelines.md#rebac`, "Native `rebac --skip-checks sync --prune-stale --yes` retires removed package-managed declarations"). When a type was renamed or removed, run the same order by hand: `migrate`, then `rebac sync --prune-stale --yes`, then `check`.
   - Deliberate overwrite: `--force-overwrite` (explicit `ANGEE_REBAC_FORCE_OVERWRITE` setting) replaces locally managed live policy. Use it only when that replacement is the decision (`docs/backend/guidelines.md#rebac`, "`--force-overwrite` remains a separate explicit choice"); it is not part of an ordinary sync.
   `rebac.W016` names backed relations an earlier sync stored that the installed apps no longer declare as stored (a backing you renamed, removed or changed): until the sync runs, the checks judge what the apps declare in their place, so `migrate` and the retirement order above run without `--skip-checks`, and the warning clears once the sync has written them. `check --fail-level WARNING` fails on it until then, so run that check after the sync. The deferral covers only a relation whose managed record names that row and still holds what the sync wrote; a relation an administrator edited is checked as it is stored and stays `rebac.E009`. `rebac.E009` is the library's backing check (`check_field_backed_relations` in `rebac/checks.py`): a backing that does not fit the models, or a policy filter that names a database-generated column, raised on what the apps declare while W016 holds; a role or anchor type it cannot resolve needs its `role_anchor` (`roles.py`).

   **Owner rule:** sync, prune and overwrite are the library's command options; Angee adds only the merged-file emission and path wiring (the `build.py` module docstring) and provision's step order (`BaseConfig.compose_provision`).

8. **Write permission tests that assert visibility per actor.** Use a non-admin reader and a non-reader; assert through the actor-scoped manager and the point check, not through `sudo()`.
   ```python
   def test_reader_grant_redacts_owner_only_fields(self) -> None:
       self.welcome.with_actor(self.alice).grant_record_access("reader", self.bob)
       bob_view = Note.objects.as_user(self.bob).get(sqid=self.welcome.sqid)
       self.assertIsNone(bob_view.is_starred)            # read__is_starred = owner
       self.assertEqual(list(Note.objects.as_user(self.carol).filter(pk=self.welcome.pk)), [])
   ```
   Composed host (`NotesAuthorizationTests` in `examples/src/example/notes/tests/test_rebac.py`): `TransactionTestCase`, `call_command("rebac", "sync")` in `setUp`, seed through `resources load`. Source-addon tests (`tests/test_scopedemo.py`): request `db` (the session baseline has merged every fragment and synced it with `--force-overwrite` into the disposable test database) and `backend().check_access(subject=…, action=…, resource=to_object_ref(row))`. Field-backed and const-backed reach leaves no tuples: assert `active_relationship_model().objects.filter(resource_type=…)` is empty when that is the design.
   **Owner rule:** tests exercise the composed runtime model and the schema the fixtures sync (`docs/checks.md#source-addon-test-models`); a test-local schema is justified only where no addon owns the definition, as `tests/scopedemo/permissions.zed` does.

## Do not

- Caveated subjects or `with` contexts in any zed → `angee.E024` (`check_rebac_caveats` in `src/angee/base/checks.py`); use step 3.
- A Python provider, `visible_to`, `is_superuser` branch or queryset filter as authorization → `docs/backend/guidelines.md#rebac` ("Visibility and access are REBAC-native, always").
- Editing a framework addon's `permissions.zed` to name your role → `docs/backend/guidelines.md#rebac` ("A consumer addon contributes…"); use `permissions.extends.zed`.
- A fragment permission that reuses a name another contributor declared → `_merge_definition` (`build.py`) raises: a fragment declares a capability permission once, and only the owner's own permissions take other fragments' arms. A `read` arm on a definition that owns `read_granted` bypasses its withholding → `docs/backend/guidelines.md#rebac` ("Permission fragments widen `read_granted`"); union there. On `messaging/thread` a record's chatter arm goes to `chatter_read`, which the inbox's `read_inbox` skips; `messaging.E003` (`check_messaging_seals` in `src/angee/messaging/checks.py`, a seal through `check_sealed_permissions` in `src/angee/base/checks.py`) refuses an arm on a thread or message `read` or `read_inbox`, or on a permission `SEALED` keeps closed to fragments because it applies the system channel's seal or `& read` (fragments widen `integrate/integration` instead; the thread's `write` is the known open one, and widening `read_granted` reaches system threads too, `src/angee/messaging/README.md#system-mail`), and `storage.E001` (`check_derived_permissions` in `src/angee/storage/checks.py`) one on `storage/file` `read`, `write` or `share`.
- `#effective_member` inside a relation's allowed subjects → invalid schema; store the role and arrow (`docs/backend/guidelines.md#rebac`, "Relations constrain stored subjects").
- Mirroring a column into tuples, or a remote backend → `docs/stack.md#backend` (local backend only).
- A private share mutation, Django group M2M, or `auth.Permission` sync → `docs/backend/guidelines.md#rebac` ("Declare direct sharing once"; "Membership has one store").
- `system_context` around a user-requested write because it inserts a row → `docs/backend/guidelines.md#rebac` ("Reserve `system_context`/`asystem_context` for named system-owned work").
- Checking `shared_reader` or any arrow-only permission directly or as a field gate → `docs/backend/guidelines.md#rebac` ("Row-dependent shared visibility").
- `--force-overwrite` as the routine zed sync → `docs/backend/guidelines.md#rebac` ("`--force-overwrite` remains a separate explicit choice"); step 7 names the three operations.
- Hand-editing `runtime/permissions/*.zed` or committing it → `docs/composer.md#flow` (generated output).

## Verify

Select checks for the changed permission boundary under the [verification policy](../../../docs/checks.md#verification-policy).

- Commands and roots: [Python contracts](../../../docs/checks.md#python-and-composition-contracts), [composition and schema](../../../docs/checks.md#composition-and-schema), [browser verification](../../../docs/checks.md#browser-verification). Per-actor tests use the owning host's synchronized REBAC baseline; relevant system checks are `angee.E015-E017`, `E022`, `E024`, `E027`, `E045`, `E066`, `rebac.E009`, `rebac.W016` and `tags.E002`.
- Done means: the test module proves read/write/deny for at least owner, grantee and outsider; `check` is clean; a grant through the share surface appears in `direct_record_access()`; a backed relation leaves no stored tuples.
- False greens: a green unit suite with a live "select_related(<Model>) loaded N related row(s) outside actor scope" failure (`docs/backend/guidelines.md#rebac`, "Keep `select_related` for unguarded rows or selections already restricted to readable targets, or a target whose model declares display fields"); admin-only tests that hide a leaked system scope ("User-requested reads and writes retain their actor scope").

## Pitfalls

- After a rename or retirement, until `rebac sync` runs, `rebac.W016` lists what the store still holds as the previous sync wrote it, and the checks judge the source in its place; reads that reach those relations raise `SchemaError`, and `check --fail-level WARNING` fails, until then (`docs/backend/guidelines.md#rebac`, "`rebac sync` persists the zed into DB `Schema*` tables"; step 7).
- `role_anchor` wrapped in a helper captures the helper's module and the composer fails at emission on the mis-capture; call it at module level or pass `module=__name__` (`src/angee/base/models/roles.py`).
- A const-backed role target without its own `definition` + anchor makes a non-member check raise instead of deny (`docs/backend/guidelines.md#rebac`, "Const-backing").
- SQLite's `REBAC_DEPTH_LIMIT` of 8 silently drops rows inherited through deeper hierarchies (`docs/backend/guidelines.md#rebac`, "`REBAC_DEPTH_LIMIT` bounds compiled SQL nesting"; `SETTINGS` in `src/angee/base/autoconfig.py`).
- `select_related` of a REBAC-guarded relation inside an actor-scoped queryset passes admin-only unit tests and fails live for a reader who may not read the target, unless the target's model declares display fields (`docs/backend/guidelines.md#rebac`, "Keep `select_related` for unguarded rows or selections already restricted to readable targets"; `docs/backend/guidelines.md#persistence-primitives`, "Unreadable references retain identity; declared display fields appear on every to-one reference").
- Force-login in tests needs the IAM backend ([authorization pitfalls](references/pitfalls.md)).

## Read next

- [Authorization pitfalls](references/pitfalls.md)
- `docs/backend/guidelines.md#rebac`, `#graphql-actor-and-write-contracts`, `#direct-record-access`, `#rules`
- `docs/stack.md#backend` (django-zed-rebac row), `docs/glossary.md` (REBAC, Actor, Role, Relation, Binding, Kind)
- `docs/checks.md#composition-and-schema`, `docs/composer.md#flow`, `docs/howto/getstarted.md#restart-the-running-stack`
- Skills: `slice`, `angee-workspace`
