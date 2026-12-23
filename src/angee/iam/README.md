# IAM access and credential actions

`User.audience` is the account's workspace tier, independent of `kind`:
`member` or `guest`. Unclassified accounts default to guest. The person
factory defaults to member and accepts the creator's choice; system person
creation requires an explicit audience. Bootstrap administrators, superusers and
new service accounts are members. Service identity refresh preserves an existing
audience. OIDC first sign-in uses the OAuth client's `login_audience` (default
guest); configure the deployment's own provider as member. Linking an existing
account never reclassifies it. The tier does not yet participate in permission
declarations. R1 exposes no audience field in public output; it remains an
guarded input, with updates restricted to platform administrators. This avoids widening the existing `is_staff` disclosure
boundary without adding a permission declaration.

Only a platform administrator changes an existing account's audience, through
the existing protected-account guard. Instance saves, direct instance `save_base`
calls, queryset updates and bulk writes retain the guard. Django `loaddata` calls
`Model.save_base` directly and bypasses these guards; it is an operator path, not
an account-editing API. System writers may classify accounts, but cannot make a
superuser a guest or demote a holder of the platform-admin role. Guests cannot
hold member-only roles through groups or included roles either. IAM composes the
[shared grant writer](../base/grants.py) through `pre_grant_write`; all callers
keep their existing permission checks. Each grant and actual revocation has one
native `PermissionAuditEvent`, with its named origin in `reason`; revoking an
absent tuple writes no event. System record grants use their caller's system
reason. Events are committed only after the relationship write database commits.

Consumer addons extend `User.extra_member_only_roles()` through a composed user
donor and `super()`. Return `(ObjectRef, permission_name)` pairs for additional
role scopes; for company membership, return each company's object ref paired
with its stored member and manager relations. Enumerate every company through
its owning model's system queryset, independent of the caller's visibility.
Use positive membership scopes independent of the new audience column: the guard
asks REBAC for effective membership, including indirect grants. Both demotion and grant writes use the same hook;
the mandatory platform-admin scope cannot be removed by a donor. The grant guard
locks a user subject's row or a group/role subject's guest members, never unrelated
accounts, `FOR NO KEY UPDATE`: foreign-key checks on rows naming the account do
not wait for it. The hook guards tuple-backed membership: a field- or attribute-backed
relation also needs an invariant on the model write that changes that relation.
The hook alone does not guard those model writes.

IAM extends the compiler's native `makemigrations` writer to include the frozen
[classification operation](compose_migrations/iam/user_audience.py) immediately
after adding audience or creating User, including automatic authoring after the
`--adopt` step. On a fresh host it runs on an empty account table. It preserves
the compiler's drop guard and the host's dependency graph. Every existing account is
backfilled to member in batches of 500, except usernames explicitly listed in
`ANGEE_IAM_INITIAL_GUESTS` (empty by default). New database columns keep defaults,
so pre-R1 code can insert while those columns remain after a code rollback.

The database deployment check `angee.iam.E007` runs on the provision database
after migration and before bootstrap and resources. Ordinary pre-migration
checks omit it so they can run before the column exists and allow a repair.
It refuses provisioning only when active person accounts exist but none is a
member, the skipped-backfill signature. Empty installations pass. Account state
is the evidence, so copying templates, re-adopting or squashing migration history
does not invalidate a classified deployment. On refusal, verify which accounts
should be members and repair only those accounts; preserve legitimate guests.
Never rerun the blanket backfill on a classified deployment. Retain the callable
while any host migration imports it.

The Share dialog is IAM's one-record People surface. `record_readers` lists
named effective person readers through REBAC's subject lookup after the
model's declared share permissions are checked. Wildcard and authenticated
audiences have no finite person roster.
The lookup returns identities, not the relation paths that granted them. Exact
direct grants come from `record_access`, including groups, subject types and
each grantable relation; a reader may have more than one. A model owner
declares a component as a `<model>#access-roles` child (IAM's model-scoped
`iam#access-roles` container). It registers its live
role roster and admission/removal verbs with `useAccessRole`; IAM merges those
rows only with the effective readers returned by that lookup. A role
admission that requests a follow grants read and follows in one server
transaction. `ShareAccessRailGroup`, as a `<model>#rail` child, presents the
same Share adapter in the record rail. Direct relation labels come from scoped
resource vocabulary's `relations` map; an undeclared label displays the
lowercase relation id. A visibility policy offers only its owner-declared
values and states their consequence alongside the control. A model owner
registers one through a `<model>#access-visibility` child and
`useAccessVisibility`; proposals uses it for the round's opening policy and its
confirmed opening verb.

## The people directory

The interim policy scopes both directory and picker queries through
`auth/user#read`: an account reads itself, and platform administrators read
accounts. Private columns retain `read__<field>` gates for the account and
writers. `UserManager.directory` and `UserManager.colleagues` use this same
closed permission. Counterparty listings are deferred to area packages.

- **Query axes.** Gated columns are never filters, sorts or groups. The `users`
  resource filters activity through its `active` expression, REBAC's
  `readable("is_active")`, which is NULL wherever the viewer cannot read the
  field. The `iam.users.active` and `iam.users.deactivated`
  presets use it.

## Managed people

Saved User records inherit IAM's account actions as `iam.User#actions-menu`
children: deactivate/reactivate (`set_user_active`), rename (`rename_user`,
name fields only), give access (`issue_user_password`), reset access
(`reset_user_password`) and set a chosen password (`set_user_password`). Set
password confirms the new password locally; the other changing actions take an
explicit confirmation. The actions are an open set: `User.account_actions` names
them, and an addon contributes its own by extending it and
`User.account_action_blockers` through `super()`, running its action under
`User.lock_for_account_action`. Whatever its hook returns, the action first
meets IAM's person-kind and protected-account blockers
(`account_action_refusals`), which no override of that hook drops.
`account_action_blockers` is the one extension point: `account_action_error`,
`account_action_annotations`, `lock_for_account_action` and `account_actions_for`
are IAM's own, and a donor that overrode one would remove protection unreported.
The addon adds its `iam.User#actions-menu` child
(`AccountActionBar`, `offersAccountAction`), as
[`iam_messaging`](../iam_messaging/README.md)'s Send sign-in link does. Its
permission unions into `active_account_granted` or `nonstaff_account_granted`
when the action acts only on active or non-staff accounts; IAM derives
`active_account` and `nonstaff_account` from them and seals both
(`angee.iam.E004`). At start-up IAM refuses a composed action offered twice or
not declared on `auth/user` (`angee.iam.E005`). Changing actions take the revision the client read (the issue
actions excepted), check their own Zed permission on `auth/user`
(`set_active`, `rename`, `issue_password`, `reset_password`, `set_password`;
admin by default)
and refuse protected accounts: the actor's own, staff, superusers and effective
members of `iam/protected:main#member`, except Set password's administrative
admission described below. Issue and reset return the username with
a one-time secret, shown only in the shared `useSecretReveal` prompt with a copy
control; nothing reaches a record or query cache. Controls read the row's
`account_actions` projection, which batches the actions' own conditions and lists
each offered action by its Zed permission name.

The generic update runs through `write` plus `write__<field>` gates: identity,
credential and authority columns, a person's UI preferences and the account's
audit dates (`date_joined`, `last_login`) stay with administrators, and a
protected account also needs `administer`. People save their own preferences
through the self-service mutation, and IAM stamps `last_login` on sign-in in
place of Django's receiver. `last_login` reads through `read__last_login`.
An app mounts the managed people list on its own route
lazily, with `lazyRouteComponent(() => import("@angee/iam/users"), "UsersPage")`.
The users list renders `iam.users#columns` (username, email, staff, active,
last sign-in) and ships the `iam.users.active` and `iam.users.deactivated`
presets. A consumer makes its manager role a people manager, grants it these
powers and marks the role as elevated from its own fragment, as
[`tests/extcontrib`](../../../tests/extcontrib/permissions.extends.zed) does:

```zed
definition auth/user {
    relation manager: consumer/role // rebac:const=manager
    permission list = manager->effective_member
    permission write = manager->effective_member
    permission set_active = manager->effective_member
    permission rename = manager->effective_member
    permission issue_password = manager->effective_member
    permission reset_password = manager->effective_member
}
definition iam/protected {
    relation manager: consumer/role // rebac:const=manager
    permission member = manager->effective_member
}
```

## Merging accounts

One person with two accounts keeps one: a platform administrator merges the
other into it through the shared merge (`merge_records` with target type
`auth/user`, or `User.merge(records=[...])` on the account kept). It needs
`write` on the kept account and `delete` on the merged one. The merged account
ends inactive, so it meets deactivation's refusals: it is a person account, not
protected (staff, a superuser, an elevated role holder) and not the actor's own.
The kept account may be protected; it becomes a member when the merged one was.

Every reference follows its merge policy: what the merged account owns or wrote
moves (an integration and its credential together, so a bridge stays connected
without re-consent), its stances become the kept account's
([provenance](../provenance/README.md)), its memberships, roles and direct
grants move with their lifecycle claims, and its contact card links to the kept
account or, when that one has its own, folds into it
([parties](../parties/README.md)). History, append-only rows and outstanding
sign-in links stay with the merged account; an append-only row naming it (a
decision it asked) refuses the merge, as for every record.

The merged account stays as an inactive redirect (`merged_into`) with an
unusable password, so it signs nobody in and its sessions stop loading. Its
username becomes `merged-<public id>` and its email is cleared, so the kept
account can take either over afterwards through an ordinary account update.
Accounts keep no history, so an account merge cannot be reverted: the merge's
changeset offers no revert and `Changeset.revert` refuses it.
Adding the merge redirect gives the user table a `merged_into` column: a project
runs `makemigrations iam` and migrates once.
The [iam-account-merge](skills/iam-account-merge/SKILL.md) skill is the procedure
for a running stack: unprotect, rehearse in a rolled-back transaction, apply.

## Chosen passwords

The user menu's **Change password** form calls `change_password` in the same
session schema as preferences. `User.change_password` acts only on its actor's
own account and authenticates its current password through `authenticate_once`
before locking the row: the login throttle and one-attempt-per-request rule
apply. It rejects an unchanged password. The mutation has no user id.
Django's `update_session_auth_hash` keeps the current session signed in and
rotates its key; other sessions lose their valid password hash. Link-only and
OIDC-only accounts keep their sign-in method. The session user's boolean
`has_usable_password` hides the menu entry when explicitly false; an identity
payload without that fact leaves the entry visible. The server still refuses
accounts without a usable password. Under view-as the server returns null for
this fact, the menu omits Change password, and the preview rejects the mutation.

The user record's **Set password** action submits a chosen password through
`set_user_password(id, password, expected_revision)`, returning `ActionResult`.
`User.set_account_password` checks `set_password`, the shared account blockers
and the required observed revision before validation or hashing. Zed owns the
permission's `admin->member & write & write__password` intersection; IAM seals
it so fragments cannot bypass platform-admin membership or either write gate
(`angee.iam.E003`). Extending the protected-update permission `administer` does
not widen this audience. A concrete platform-administrator user can set another
person's password across **all protected classes**: peer administrators, staff,
superusers and holders of any elevated role, as well as ordinary accounts.
The actor's own account still requires Change password with the current password,
which keeps the requesting session; service and other non-person accounts remain
refused. Issue password, Reset password and the other account actions retain their
protected-account refusals. A successful set invalidates the target's existing
session hashes. After commit, IAM logs one
`set_password` event with `actor_public_id` and `target_public_id`; it records no
password, hash or validator message. Actorless system calls retain the full
protected-account refusal; other non-user subjects cannot set passwords.
**Contract change:** the raw `users` update input no longer accepts `password`.
Set a password with `set_user_password`; creation still accepts `password`.
Metadata updates and password changes are separate operations.

`User._set_validated_password` runs Django's configured validators with the user
as context, then hashes the value. Actor-requested `create_person` (including
GraphQL creation), Set password and Change password all use it. Trusted
`create_user`/`create_superuser` bootstrap, resource and OIDC paths keep Django's
native factory behavior; `create_person_as_system` creates passwordless people.

Both forms use masked inputs with explicit autocomplete and transient mutation
handling. Both confirm the new password locally; confirmation never reaches the server.
The new mutations return no password, and neither the form's record nor the
database stores a plaintext password.

## Login throttling

Every credential authenticates through Django's `authenticate()`, as the
request's one attempt (`angee.iam.auth.authenticate_once`): a second attempt in
the same HTTP request (aliased or batched fields) is refused with "Only one
sign-in attempt is allowed per request." before `authenticate()` runs.

IAM owns the axes policy in its autoconfig. `AXES_COOLOFF_TIME` lifts a lockout
after an hour, and nothing else does: a successful sign-in clears no failures,
so a client cannot reset its count by signing in to an account it holds. Axes
records each failure under the client's IP address and a username, which
`AXES_USERNAME_CALLABLE` sets: for a password, the sign-in name; for another
credential, the account it names as `sign_in_account`, unmasked (the string it
carries, for an account that does not exist). IAM leaves axes locking out by IP
address. A deployment that adds `username` to `AXES_LOCKOUT_PARAMETERS`
throttles each account under those keys, separately per credential, and never
under an empty username. A credential backend that refuses a genuine but spent
credential calls `mark_spent_credential`; `AXES_WHITELIST_CALLABLE`
(`spent_credential`) exempts that attempt only, only for credentials naming the
same account, and the mark ends with the attempt. A project that sets its own
whitelist callable loses that exemption.

Every session records `angee.iam.auth.SESSION_BACKEND`, IAM's `ModelBackend`,
whatever credential opened it: a credential's sign-in binds it, as OIDC login
does, so a session outlives its credential's backend.
Start-up refuses an `AUTHENTICATION_BACKENDS` entry that does not import, and a
list without `SESSION_BACKEND` (`angee.iam.E006`): Django imports backends only
when someone signs in.

## Presence

`current_user { permitted(refs: [String!]!) }` answers which
`<app_label.ModelName>#<permission>` refs the identity (the viewed one in a
preview) holds at type level: the engine's create-path evaluation of a
candidate row with no proposed relationships, once per ref inside one evaluator
scope, so role- and const-backed arms and the administrator set decide and a
row-dependent arm is false. An unknown model or permission is an error; anonymous sessions have no
identity and hold none. The web shell asks once per identity load for every
`requires` its menus and container children declare and leaves out what the
identity lacks; the server still decides data, row verbs and field values. The
users list's last sign-in column (`iam.last-login`) requires
`iam.User#read__last_login`, so it shows to people managers; its `self` arm is
row-dependent and holds at no type level. The users menu entry requires
`iam.User#list`.

## Demo accounts

Demo resources use predictable credentials for disposable development and test
hosts. The resource ledger identifies accounts created by the demo. If a
username or person email is already in use by an unrelated account, the demo
load fails and rolls back. A reload preserves existing credentials, profiles,
and account flags for its recorded accounts. Deleting an account through
Django detaches its demo ledger target so a later account at the same primary
key cannot receive demo grants through that ledger. Review the existing
account and ledger links when upgrading databases previously loaded with
username adoption or restored with reused account IDs. Database restores
bypass Django's deletion receivers.
