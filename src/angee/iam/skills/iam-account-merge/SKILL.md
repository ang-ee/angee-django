---
name: iam-account-merge
description: "Merges a person's second account into the one they keep on a running stack: pick the kept account, list the reference refusals, revoke the merged account's elevated roles, rehearse the merge in a rolled-back transaction, apply it, take over the freed username and email, and let derived data recompute. Uses MergeableMixin.merge and its MergePolicy references; names which owner a refusal belongs to."
---

# IAM Account Merge

One person holds two accounts on a stack (a bootstrap administrator and a later personal sign-in, say)
and their integrations, contacts, grants and trees are split between them. A platform administrator
merges the second account into the one the person keeps. The merged account ends as an inactive
redirect that signs nobody in; everything the person owned moves to the kept account. IAM and the
shared merge own every verb used here; the agent orders, rehearses and calls them. Nothing here changes
code: a refusal that needs a code change is reported to its owner. The contract is
[Merging accounts](../../README.md#merging-accounts), pinned by `src/angee/iam/tests/test_iam_user_merge.py`.

## Use when

- "Merge my two accounts", "fold the admin account into my own", "one person, two logins".
- An integration, contact card or tree shows under the wrong account of the same person.
- Not for two contact cards of one person (`parties-review`), and not for authoring a model's merge
  declarations (`angee-models`, then the merge paragraph of
  [Persistence primitives](../../../../../docs/backend/guidelines.md#persistence-primitives)).

## Owners

| File or module | Owns | Reference |
|---|---|---|
| `src/angee/base/models/merge.py` | The merge verb: actor admission, locks, the fold, the refusal list | `MergeableMixin.merge`, `MergeableMixin.merge_blockers`, `reference_blockers`, `MERGE_LIMIT` |
| `src/angee/base/models/merge_references.py` | What each pointing row does: move, keep as history, block, or unite with the kept side's row of the same key | `MergePolicy`, `MergeContractMixin.merge_policies`, `MergeContractMixin.merge_identity`, `Reference.unite` |
| `src/angee/base/models/rules.py`, `src/angee/base/models/hierarchy.py` | A binding column a merge may rebind; same-key trees joined under their partners | `PersistenceRulesMixin.binding_move_reasons`, `HierarchyMixin.unite_branches` |
| `src/angee/base/checks.py` | Every column a merge moves is admitted by its write rules | `check_merge_moves` (`angee.E061`) |
| `src/angee/iam/models.py` | The account's own merge: who may be merged away, carried audience, grant moves, the retired redirect; protection; the account update | `User.validate_merge`, `User.merge_fields`, `User.move_merged_grants`, `User.retire_merged`, `UserQuerySet.protection_condition`, `User.protected_against`, `User.update_account`, `PROTECTED_ACCOUNT_MESSAGE` |
| `src/angee/iam/roles.py`, `src/angee/iam/schema.py` | Role revocation, and the Permissions page's mutation that calls it | `revoke_role`, `IAMPermissionHubMutation.revoke_role` |
| `src/angee/base/grants.py` | Memberships, roles and direct grants moved with their lifecycle claims | `move_subject_grants` |
| `src/angee/graphql/merge.py` | The shared GraphQL merge verb for any mergeable model | `MergeMutation.merge_records` |
| `src/angee/resources/managers.py`, `src/angee/workflows/managers.py` | Merge guards (`ANGEE_MERGE_GUARDS`): a resource-loaded record, an unfinished run | `seeded_record_merge_guard`, `unfinished_run_merge_guard` |
| `src/angee/provenance/models.py` | Why the merge cannot be undone: accounts keep no history | `Changeset.revert` |

## Reuse first

- `User.merge(records=[...])` on the kept account, or `merge_records(target_type: "auth/user", ...)` through
  GraphQL: one verb, never row updates, raw SQL or a per-table script.
- The Permissions page (its admin-gated `revoke_role` mutation) and `User.update_account` to unprotect the
  merged account: never a direct write to `is_staff`, `is_superuser` or a relationship row, and never the
  ungated `revoke_role` function under a system context.
- `User.merge_blockers()` to list the reference refusals in one read, before the first rehearsal.
- `rebac.actor_context(admin)` so the merge runs as the administrator: the verb authorizes that actor
  (`write` on the kept account, `delete` on the merged one) and records the changeset as theirs.

## Steps

Run stack commands from the stack root with the stack's own interpreter
([Composition and schema](../../../../../docs/checks.md#composition-and-schema)):
`uv run --no-sync python -u manage.py shell < <script>`. `-u` prints as the script runs.

1. **Pick the kept account.** Keep the account that is protected (staff, a superuser, or holds the platform
   admin role): a protected account is never merged away, and the kept one may be protected
   (`User.validate_merge`). Keep the person account the person signs in with when neither is protected. The
   actor is a platform administrator other than the merged account; the kept account itself qualifies.
   **Owner rule:** an account action refuses the actor's own account
   ([Merging accounts](../../README.md#merging-accounts)).

2. **Back up.** A merge cannot be reverted: accounts keep no history, so `Changeset.revert` refuses an
   account merge. Take and verify a database dump before applying
   ([Database backups](../../../../../.agents/skills/angee-runtime/references/backups.md)).

3. **List the reference refusals**, read-only:

   ```python
   from django.contrib.auth import get_user_model
   User = get_user_model()
   merged = User._base_manager.get(username="<merged username>")
   for condition, message in User.merge_blockers():
       if User._base_manager.filter(condition, pk=merged.pk).exists():
           print(message)
   ```

   Each line names a model whose `BLOCK` reference points at the merged account. The rest of the refusals
   (merge guards, unique collisions, write rules, protection) appear only in a rehearsal; step 6 sorts them.

4. **Revoke the merged account's elevated roles** on the Permissions page, as a platform administrator, and
   note each one: a role is the one unprotect step a rehearsal cannot roll back, and an abandoned merge
   grants it again there. Staff and superuser are cleared inside the rehearsal and the apply transaction:
   `merged.with_actor(admin).update_account({"is_staff": False, "is_superuser": False})`, after which
   `merged.protected_against(admin)` is `False`.

5. **Rehearse in a rolled-back transaction** until it passes:

   ```python
   from django.db import transaction
   from rebac import actor_context

   with transaction.atomic(), actor_context(admin):
       merged.with_actor(admin).update_account({"is_staff": False, "is_superuser": False})
       assert not merged.protected_against(admin)
       kept.merge(records=[merged.public_id])
       ...  # print the counts you will compare after the real run
       transaction.set_rollback(True)
   ```

   Count what should move (integrations, contact cards, grants, owned rows of the trees the person keeps)
   on both accounts before and inside the rehearsal; print counts only.

6. **Read each refusal as its owner's.** A refusal is the owning model's answer, not an obstacle to delete
   rows around:

   | Refusal | Owner and fix |
   |---|---|
   | `<rows> still refer to it.` from an append-only model (a decision the account asked) | Refuses by contract ([Merging accounts](../../README.md#merging-accounts)): the account cannot be merged while those rows name it; report it |
   | `<rows> still refer to it.` from another model | Its undeclared generic pointer (default `BLOCK`): history declares `KEEP`, a row that follows its record `MOVE` (`MergeContractMixin.merge_policies`) |
   | `… is loaded from <addon> resources, which would recreate it; keep it instead.` | `seeded_record_merge_guard`: a resource-loaded account (a seeded administrator) is the one to keep; swap the two accounts |
   | `Workflow runs still working on this record (…) must finish or be canceled first.` | `unfinished_run_merge_guard`: let the runs finish or cancel them |
   | `This record (…) is shared or named in access rules; remove that first.` | `MergeableMixin.validate_fold`: remove the share or rule naming the merged account first |
   | `This account is protected: …` | Step 4 is incomplete; read the role grants again |
   | `Both records already have <rows> with the same …` | A unique set including the account. Rows of one key on both sides that are one fact declare `merge_identity`; same-key trees that are one record declare `UNITE` on the owner column |
   | `{'<field>': ['This binding changes only through its declared move verb.']}` or `['This identity or receipt is immutable.']` | The pointing model's write rules refuse the merge's reason; it admits `MERGE_REASON` for that column (`binding_move_reasons`, `immutable_write_reasons`), which `angee.E061` checks |
   | `Both accounts hold the same grant on different terms; …` | `User.move_merged_grants`: revoke or align the merged account's copy of that grant first |
   | `The record that is kept refers to … change that first.` | A row of the kept account points at the merged one; change it through its owner |
   | `Another account is already named merged-…` | `User.retire_merged`: rename that account first |
   | `Only canonical records can be merged.` | One of the two is already merged or trashed: merge into its survivor |
   | `Only person accounts can be merged.` | The kept account is not a person account (`User.validate_merge`) |
   | a deactivation refusal | The merged account is a service principal, still protected, or the actor's own (`User.validate_merge`) |

   A fix in a model is a code change in its addon: stop, report the refusal, the model and the declaration
   it needs, and wait for that change to reach the stack. Never delete or rewrite the colliding rows by hand.

7. **Apply** the same block without `set_rollback`, soon after the rehearsal passed. Integrations keep their
   credentials, so no reconnect is needed; grants, contact cards and declared trees move or unite; the
   merged account becomes `merged-<public id>` with no email and an unusable password.

8. **Take over the freed names.** `kept.with_actor(admin).update_account({"username": ..., "email": ...,
   "first_name": ..., "last_name": ...})`. The person's contact card follows the account name. The retired
   account's sessions stop loading and its outstanding sign-in links stay with it; the person signs in with
   the kept account's credentials.

9. **Recompute derived data.** Rows the merge moved are current at once; data an addon derives per account
   on a schedule (rules, measures, caches) catches up on its next run. Run an addon's documented job for the
   kept account now when the person is waiting; the addon's own guide names it.

10. **Re-measure and report.** Rerun the counts of step 5: the merged account owns nothing it should not,
    the kept account holds the sum. Report counts only.

## Do not

- Merge an account away while it is protected, or unprotect it by a column write: step 4 uses IAM's verbs.
- Delete, re-key or reassign rows by hand to get past a refusal: the owning model declares its merge (step 6).
- Apply before a rehearsal has passed on the same stack state (step 5).
- Run the merge under `system_context` or `sudo`: it authorizes and records the acting administrator.
- Copy names, usernames, emails or record ids into notes, commits, pull requests or hosted services.

## Verify

- `merged.merged_into_id == kept.pk`, `merged.is_active is False`, `merged.has_usable_password() is False`.
- `User.merge_blockers()` matches nothing for the merged account, and the step 5 counts moved.
- The person signs in with the kept account and sees their integrations, contacts and trees.
- Framework checks for the verb: `src/angee/iam/tests/test_iam_user_merge.py` and `tests/test_merge.py`
  ([Python and composition contracts](../../../../../docs/checks.md#python-and-composition-contracts)).

## Pitfalls

- A merge needs the `merged_into` column on the user table: a host that predates it runs
  `makemigrations iam` and migrates once ([Merging accounts](../../README.md#merging-accounts)).
- A sync worker writing rows that point at the merged account can deadlock the merge's bulk re-pointing. The
  merge is one transaction and rolls back whole: rerun it once that sync settles.
- A rehearsal passes only for the stack state it ran on: a sync that lands rows between rehearsal and apply
  can add a refusal. Apply soon after, and read a new refusal as in step 6.
- Planner statistics drift after a large merge moves many rows; when reads slow down afterwards, see
  [Data health](../../../../../.agents/skills/angee-runtime/references/data-health.md).

## Read next

- [IAM README: Merging accounts](../../README.md#merging-accounts), [Provenance README](../../../provenance/README.md)
- [Persistence primitives](../../../../../docs/backend/guidelines.md#persistence-primitives) (the merge paragraph)
- Skills: `angee-runtime`, `parties-review`, `angee-design`
