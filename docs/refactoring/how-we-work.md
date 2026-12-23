# Base refactor: how we work

Task list: [dec-21-refactoring-plan.md](dec-21-refactoring-plan.md). Tasks are GitHub issues, one per chunk, with a checklist of task ids. Yevhen reviews every PR. Target: 15 Jan 2027; breaking the external API is allowed.

## One pattern, whole repo

1. Settle the pattern in `angee.base` and write it down.
2. Build a detector that lists every place breaking it: Ruff `banned-api` for removed imports, a Django system check for model rules (BS-26), ast-grep for code shapes. Skip it when there are only a few hits.
3. Move every usage in the same PR. One PR per task id.
4. Keep the detector on in CI.
5. Fix or comment on what you find along the way. Decisions that need review go in a comment for Yevhen.

## Done

- One documented pattern in `angee.base`; every addon usage moved.
- Base tests, the Notes example and the addons that import pass. Addons that can't run yet are named as unverified in the PR.
- The count of unresolved `angee.base` imports does not go up.

## Porting

- Port features, not code. Read the old code from git, rewrite it, and leave its bugs, dead options and hacks behind.
- A piece comes back only if something calls it. Zero callers: delete it.
- No workarounds. A missing piece in base is added to base, not copied into the caller.
- No compatibility imports or re-export shims during the refactor: fix callers end to end. This overrides the alias rule in `AGENTS.md` for this refactor, since the external API may break.

## Decision rules (first "yes" decides)

1. A library owns it (Django, rebac, django-compose) → use theirs; gap → upstream issue.
2. Another owner's concern → move it there.
3. Two mechanisms overlap → keep one. Authorization → rebac; integrity → the model.
4. Many input shapes or optional validation → one strict shape plus a system check.
5. Rule on many rows → QuerySet; one row → model; creating → manager.
6. A second table kept in sync with another → delete it.
7. A signal enforcing a rule → move it onto the model; signals only notify.
8. Nothing calls it → delete it.
9. Loose functions → their Django home: field, method, queryset, manager or mixin.
10. An established library solves it → propose adopting it.
11. Configuration in code → `autoconfig.py`.
12. A static file code could produce → generate it.
13. A check policing another addon → trust the addon, delete the check.

## Where validation lives (proposal, to agree with BS-06)

- Always true → DB constraint or field option.
- Input cleanup and friendly errors → the GraphQL mutation, derived from the model fields.
- Business state, who may, still fresh → model method (zed, revision check).
- Many rows or scoping → QuerySet. No `full_clean()` inside model methods.

## rebac: model field or zed-only

How they connect: `Meta.rebac_resource_type` is the name tag. `Group` row 7 is `auth/group:7` in zed, and rebac uses that name both ways (row → zed name, ledger entry → table row). rebac checks every Meta name against the zed files at startup.

Two ways to store a zed `relation`. Both are real data; they differ in where it lives:

- **Field-backed:** the link is already a model field. The zed relation points at it with an annotation, and rebac reads the column. The column is the only copy; tuple writes to it are refused.
  - FK / one-to-one: `relation author: auth/user // rebac:field=author`
  - M2M / reverse / filtered: `relation member: auth/user // rebac:field={"path":"members"}`
  - computed from a column: `relation owner: auth/user // rebac:attribute={"field":"id"}`
  - fixed target: `relation admin: angee/role // rebac:const=admin`
- **Zed-only (tuples):** no model field. The relation has no annotation. Links are rows in rebac's table, written with `rebac.memberships.grant(...)` / `write_relationships(...)` and read with `members_of(...)` / `lookup_subjects(...)` (references, not a QuerySet).

Never both for one link (rebac docs: "do not mirror one into the other").

Deciding for a new link (first "yes" decides):

1. Already a model field for business reasons? → field-backed.
2. Can point to more than one type (`auth/user | auth/group#member`)? → zed-only. Backings refuse subject sets.
3. Added by another addon than the model's owner? → zed-only (`permissions.extends.zed`, no migration on their model).
4. Sharing granted/revoked by people, or needs caveats/expiry? → zed-only.
5. Otherwise (the record's own data, one target type, listed on screens) → add a model field and back the relation with it.

Typo safety (tested): Meta names, zed rules and tuple relation names fail loudly. A wrong action name in code (`has_access("raed")`) silently returns `False`; tests with a positive check catch it.

## Conventions

- Comment only code that would surprise a reader.
- Exceptions subclass `Exception`; client-facing errors belong to GraphQL.
- Django file names (`checks.py`, `db/functions.py`). Django patterns first, then Angee.

## Which error to raise (first "yes" decides)

| Case | Raise | Browser gets |
|---|---|---|
| Input the user can fix | `ValidationError` on the field | `VALIDATION` + the message |
| Not signed in | rebac `MissingActorError` | `UNAUTHENTICATED` |
| User may not | `PermissionDenied` | `PERMISSION_DENIED` |
| Record missing or hidden | the model's `DoesNotExist` | `BAD_USER_INPUT` |
| Argument the UI should never send | `BadRequest` | `BAD_USER_INPUT` |
| State refuses, no Django type fits | `DomainError` subclass | its code |
| A bug | anything else | `INTERNAL`, logged |

Every answer also carries `kind`: `denial` (sign-in, permission), `internal` (a bug), or `refusal` (the rest). The frontend shows `refusal` and `denial` messages, so a new `DomainError` needs no frontend change. In-band envelopes (`ActionResult` and similar) carry only the code; the frontend names their denial codes in `write-outcome.ts`. Set `kind = "denial"` on a `DomainError` that refuses who may act. An answer built outside `process_errors` (a Strawberry permission's `error_extensions`, a middleware response) sets `kind` itself.

Subclass only when a caller catches it by name. Messages users see are plain sentences; limits come from settings.
