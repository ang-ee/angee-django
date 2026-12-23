"""One write boundary for admitted grants, with transactional guards and origin audit.

Callers retain their existing authorization: a record's declared share permission,
a group's write permission, or its owning system flow. This boundary never widens
that admission. REBAC owns tuple validation, exact versus filtered deletion,
consistency tokens and audit persistence. The backend writers and native audit
emitter compose here because the higher-level writers cannot carry a reason.

Grant reconciliation contract
-----------------------------

1. The caller serializes admission and release for the same mark.
   ``reconcile_grants(operation, *, origin, mark=None)`` runs ``operation(stage)``
   atomically. Each ``stage(tuples, *, standing=False)`` takes effect immediately.
   It returns the number of newly created tuples. When the operation returns
   normally, even early or empty, release the mark's claims outside the union
   of its marked stages once. Standing stages only ensure shares.
   A standing-only operation omits the mark, releases nothing and needs no
   system context. A marked reconcile requires ``is_sudo()`` or raises
   ``PermissionDenied`` before calling the operation. Exceptions roll back the
   attempt and propagate unless retried.
2. Compare once per stage without locking, using the existing OR builder.
   Order, keep and release by the six identity fields (resource type and ID,
   relation, subject type and ID, optional subject relation). An existing tuple
   is already granted only if its caveat name, context and expiry also match.
   A metadata difference is a real write. A satisfied claim stays untouched
   even if the audit reason ``origin`` changes. Adding or removing a claim alone
   writes only ``GrantOrigin``. Neither case writes the tuple, sends
   ``pre_grant_write``, emits an audit event or records a zookie.
   A tuple stores one set of metadata for all claims. A marked stage changing
   expiry also changes the standing share's expiry. Conflicting metadata for
   one identity within an attempt raises ``ValueError``, even across stages.
3. Acquisition and release both lock the tuple ``FOR UPDATE`` until commit.
   Under READ COMMITTED, read its claims in a separate statement after the
   lock is granted. A subquery in the locking statement could miss a claim
   committed during the wait. If acquisition wins, release sees the new claim
   and keeps the tuple. If release deletes it first, acquisition inserts it again.
   On a unique-key conflict, decide the stage again against the winning rows,
   locking and rechecking them or inserting any that disappeared. Keep the
   library write batched.
4. A standing writer can create a tuple between a marked stage's read and
   its write. Treat a claimless row as standing and add the ``""`` claim before
   the mark unless this attempt created that very row. A single module-level
   ``post_save`` receiver on the two relationship models records all written
   primary keys and which were created. Match the active write's model and
   connection in a ``ContextVar``.
5. A new standing tuple needs no claim row. Adding a standing share to a
   marked tuple adds ``""``. Release deletes the tuple only if it removed its
   own mark and no other claim remains.
6. Both kinds of stage and the final releases share one order and retry scope.
   Lock existing rows in ascending canonical identity order. Take a row below
   one already held with ``select_for_update(nowait=True)``. Discovering an
   earlier key alone never replays the callback. Roll back and retry the whole
   operation on an out-of-order insert conflict, lock unavailability (55P03)
   or deadlock (40P01). Use ``is_unique_violation`` and ``is_lock_conflict``
   from ``angee.base.transactions``, including SQLite's busy and locked codes.
   The stage error determines retry and the final exception even if the callback
   catches it and a later query fails in the aborted transaction.
   On retry, lock only known keys that exist, in order, and decide
   all changes anew. Never reserve absent keys with placeholders or advisory
   locks. After three attempts in total, raise the last error to the caller.
   A nested call retries within its own savepoint boundary. Locks held by the
   outer transaction remain held.
7. The same tuple locking rules apply to ``Relationship`` and
   ``RelationshipRegistry``. The verb takes no shared principal or company lock.
   Both writers lock existing tuples before sending ``pre_grant_write`` for
   the batch or stage. IAM's receiver then locks accounts for member-only role
   grants outside the tuple order. A mark's first claim on an existing shared
   tuple holds ``FOR UPDATE`` until commit, so new bills for one company can
   still queue on those tuples. Registry endpoint interning in ``upsert_refs_bulk``
   uses ``ON CONFLICT DO NOTHING`` and can wait on another transaction's
   uncommitted endpoint outside the canonical order.
8. Keep admission checks and exact versus filtered deletion. Use one
   ``ExitStack`` per attempt, entering ``pre_grant_write`` contexts for each
   stage's real changes and for final deletions. Audit each changed tuple once
   after commit. Collect native zookies per attempt and call ``record_zookie``
   once for real changes after the verb's transaction or savepoint succeeds.
   Marked acquisition in ``write_grants`` and release in ``release_grants`` use
   the same per-tuple steps. ``write_grants`` still writes and audits every
   addition.
9. ``move_subject_grants`` re-points one subject's tuples as a single write
   under these rules: it locks the source tuples and their re-pointed keys in
   one canonical pass, reads their claims after the lock, guards once, revokes
   the sources and acquires each claim with the same per-tuple steps.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import ExitStack
from contextvars import ContextVar
from dataclasses import replace
from functools import partial
from typing import Any, Protocol

from django.apps import apps
from django.db import IntegrityError, connections, router, transaction
from django.db.models import Case, Exists, OuterRef, Q, QuerySet, When
from django.db.models.signals import post_save
from django.dispatch import receiver
from rebac import (
    ObjectRef,
    PermissionDenied,
    RelationshipTuple,
    SubjectRef,
    Zookie,
    backend,
    current_actor,
    emit_audit_event,
)
from rebac.actors import is_sudo
from rebac.consistency import record_zookie
from rebac.models import PermissionAuditEvent, active_relationship_model
from rebac.models.relationship import WIRE_VALUE_FIELDS
from rebac.types import RelationshipFilter

from angee.base.signals import pre_grant_write
from angee.base.transactions import is_lock_conflict, is_unique_violation

type _Key = tuple[str, ...]
type _Removal = RelationshipTuple | RelationshipFilter
_IDENTITY_FIELDS = WIRE_VALUE_FIELDS[:-1]
_ATTEMPTS = 3
_writing: ContextVar[_GrantWrite | None] = ContextVar("grant_write", default=None)


class GrantStage(Protocol):
    """Ensure one batch immediately and return the number of newly created tuples."""

    def __call__(self, tuples: Iterable[RelationshipTuple], *, standing: bool = False) -> int: ...


def _validate(origin: str, *marks: str | None) -> None:
    if not origin.strip():
        raise ValueError("Grant writes require a named origin.")
    if any(value is not None and (not value.strip() or len(value) > 255) for value in marks):
        raise ValueError("A grant lifecycle marker must be nonempty and at most 255 characters.")


def _key(grant: RelationshipTuple) -> _Key:
    return grant.canonical_key()[:-1]


def _observed(rows: QuerySet[Any]) -> dict[_Key, Any]:
    return {_key(_tuple(row)): row for row in rows}


def _tuple(row: Any) -> RelationshipTuple:
    return RelationshipTuple(
        resource=ObjectRef(row.resource_type, row.resource_id), relation=row.relation,
        subject=SubjectRef.of(row.subject_type, row.subject_id, row.optional_subject_relation),
        caveat_name=row.caveat_name, caveat_context=row.caveat_context or {}, expires_at=row.expires_at,
    )


@receiver(post_save, sender="rebac.Relationship", dispatch_uid="angee.base.grants.created.relationship")
@receiver(post_save, sender="rebac.RelationshipRegistry", dispatch_uid="angee.base.grants.created.relationshipregistry")
def _remember_write(sender: type, *, instance: Any, created: bool, using: str, **kwargs: Any) -> None:
    """A copied context on a contender's connection cannot prove that we inserted its row."""
    write = _writing.get()
    if write is not None and sender is write.rows.model and connections[using] is write.connection:
        write.written.add(instance.pk)
        if created:
            write.created.add(instance.pk)


class _GrantWrite:
    """One admitted transaction's native writes and the claims protected by their tuple locks."""

    def __init__(self, origin: str) -> None:
        model = active_relationship_model()
        self.using = router.db_for_write(model)
        self.connection = connections[self.using]
        self.rows = model.objects.using(self.using)
        origins = apps.get_model("base", "GrantOrigin")
        self.field = origins.relationship_field()
        self.claims = origins.objects.using(self.using)
        self.origin = origin
        self.actor = current_actor()
        self.engine = backend()
        self.contexts = ExitStack()
        self.written: set[int] = set()
        self.created: set[int] = set()
        self.locked: set[_Key] = set()
        self.highest: _Key = ()
        self.insert_conflict: IntegrityError | None = None

    def matching(self, keys: Iterable[_Key]) -> QuerySet[Any]:
        condition = Q(*(
            Q(**dict(zip(_IDENTITY_FIELDS, key, strict=True))) for key in keys
        ), _connector=Q.OR)
        return self.rows.filter(condition) if condition else self.rows.none()

    def marked(self, mark: str) -> dict[_Key, Any]:
        ids = self.claims.filter(origin=mark).values(self.field)
        return _observed(self.rows.filter(pk__in=ids))

    def lock(self, observed: dict[_Key, Any]) -> dict[_Key, Any]:
        """Use wire order even when registry IDs or the database collation sort differently."""
        locked = {key: row for key, row in observed.items() if key in self.locked}
        ordered = sorted(observed.keys() - self.locked)
        for earlier in (True, False):
            ids = [observed[key].pk for key in ordered if (key < self.highest) == earlier]
            if not ids:
                continue
            rows = self.rows.filter(pk__in=ids)
            if len(ids) > 1:
                rows = rows.order_by(Case(*(When(pk=pk, then=index) for index, pk in enumerate(ids))))
            for row in rows.select_for_update(of=("self",), nowait=earlier):
                key = _key(_tuple(row))
                locked[key] = row
                self.highest = max(self.highest, key)
        self.locked.update(locked)
        return locked

    def guard(self, additions: tuple[RelationshipTuple, ...], removals: tuple[_Removal, ...]) -> None:
        if additions or removals:
            pre_grant_write.send(
                sender=write_grants, grants=additions, revocations=removals, origin=self.origin,
                contexts=self.contexts, using=self.using,
            )

    def audit(self, kind: str, target: RelationshipTuple) -> None:
        transaction.on_commit(partial(
            emit_audit_event, kind, actor=self.actor, target_repr=str(target),
            reason=self.origin, defer_to_commit=False,
        ), using=self.using)

    def owners(self, ids: Iterable[int]) -> dict[int, set[str]]:
        """Take a fresh statement snapshot after acquiring the tuple locks."""
        result: dict[int, set[str]] = {pk: set() for pk in ids}
        if result:
            claims = self.claims.filter(**{f"{self.field}__in": result})
            for pk, mark in claims.values_list(self.field, "origin"):
                result[pk].add(mark)
        return result

    def record(self, zookie: Zookie) -> None:
        record_zookie(zookie)

    def acquire(
        self, additions: tuple[RelationshipTuple, ...], mark: str | None, held: Iterable[int] = (),
    ) -> int:
        """Attach claims under lock and count the tuples the native batch inserted."""
        self.written.clear()
        self.created.clear()
        self.insert_conflict = None
        if additions:
            with _writing.set(self):
                try:
                    zookie = self.engine.write_relationships(additions)
                except IntegrityError as error:
                    if is_unique_violation(error):
                        self.insert_conflict = error
                    raise
            self.record(zookie)
            keys = [_key(grant) for grant in additions]
            self.highest = max(self.highest, max(keys))
            self.locked.update(keys)
            for grant in additions:
                self.audit(PermissionAuditEvent.KIND_RELATIONSHIP_GRANT, grant)

        ids = self.written.union(held)
        existing = ids - self.created
        claims = self.owners(existing) if existing else {}
        new_claims = []
        for pk in ids:
            owners = claims.get(pk, set())
            # A bare row is standing unless this marked write created it.
            standing = bool(owners) if mark is None else not owners and pk not in self.created
            if standing and "" not in owners:
                new_claims.append(self.claims.model(**{f"{self.field}_id": pk}, origin=""))
            if mark is not None and mark not in owners:
                new_claims.append(self.claims.model(**{f"{self.field}_id": pk}, origin=mark))
        if new_claims:
            self.claims.bulk_create(new_claims)
        return len(self.created)

    def release(
        self, mark: str, locked: dict[_Key, Any], additions: tuple[RelationshipTuple, ...] = (),
    ) -> int:
        """Drop only this mark under lock, deleting exactly the tuples that lose their last owner."""
        owners = self.owners(row.pk for row in locked.values())
        dropped = [pk for pk, marks in owners.items() if mark in marks]
        last = tuple(_tuple(row) for row in locked.values() if owners[row.pk] == {mark})
        self.guard(additions, last)
        if dropped:
            self.claims.filter(origin=mark, **{f"{self.field}__in": dropped}).delete()
        for target in last:
            self.revoke(target, [target])
        return len(last)

    def revoke(self, removal: _Removal, targets: list[RelationshipTuple]) -> None:
        self.record(
            self.engine.delete_relationship(removal) if isinstance(removal, RelationshipTuple)
            else self.engine.delete_relationships(removal)
        )
        for target in targets:
            self.audit(PermissionAuditEvent.KIND_RELATIONSHIP_REVOKE, target)


class _Reconciliation(_GrantWrite):
    """Attempt-local state. Only identities to lock survive a retry."""

    def __init__(self, origin: str, mark: str | None, known: set[_Key]) -> None:
        super().__init__(origin)
        self.mark = mark
        self.known = known
        self.desired: dict[_Key, RelationshipTuple] = {}
        self.kept: set[_Key] = set()
        self.failure: Exception | None = None
        self.zookie: Zookie | None = None

    def record(self, zookie: Zookie) -> None:
        # Local REBAC issues monotonically increasing tokens for native changes.
        self.zookie = zookie

    def stage(self, tuples: Iterable[RelationshipTuple], *, standing: bool = False) -> int:
        if self.failure is not None:
            raise self.failure
        try:
            if not standing and self.mark is None:
                raise ValueError("A marked stage requires a lifecycle mark.")
            desired: dict[_Key, RelationshipTuple] = {}
            for grant in tuples:
                key = _key(grant)
                if self.desired.setdefault(key, grant) != grant:
                    raise ValueError(f"Conflicting metadata for grant {grant}.")
                desired[key] = grant
            if not standing:
                self.kept.update(desired)
            return self.ensure(desired, None if standing else self.mark) if desired else 0
        except Exception as error:
            # Even a callback that handles the exception must not commit a partial stage.
            self.failure = error
            raise

    def ensure(self, desired: dict[_Key, RelationshipTuple], mark: str | None) -> int:
        claims = self.claims.filter(**{self.field: OuterRef("pk")})
        claimed = Exists(claims.filter(origin=mark or ""))
        satisfied = claimed if mark is not None else claimed | ~Exists(claims)
        guarded: set[_Key] = set()
        attempt = 0
        while True:
            attempt += 1
            pending = desired.copy()
            observed = {}
            for row in self.matching(desired).annotate(satisfied=satisfied):
                grant = _tuple(row)
                key = _key(grant)
                if row.satisfied and grant == desired[key]:
                    del pending[key]
                else:
                    observed[key] = row
            if not pending:
                return 0
            self.known.update(pending)
            locked = self.lock(observed)
            # A contender may have changed the metadata or deleted the row while we waited.
            held = {key: row.pk for key, row in locked.items() if _tuple(row) == pending[key]}
            additions = tuple(grant for key, grant in pending.items() if key not in held)
            self.guard(tuple(grant for grant in additions if _key(grant) not in guarded), ())
            guarded.update(map(_key, additions))
            try:
                return self.acquire(additions, mark, held.values())
            except IntegrityError as error:
                # REBAC's write savepoint has rolled back the complete native batch.
                missing = pending.keys() - locked.keys()
                if not missing or self.insert_conflict is not error:
                    raise
                if min(missing) < self.highest or attempt == _ATTEMPTS:
                    raise

    def finish(self) -> None:
        if self.failure is not None:
            raise self.failure
        if self.mark is not None:
            obsolete = {key: row for key, row in self.marked(self.mark).items() if key not in self.kept}
            self.known.update(obsolete)
            self.release(self.mark, self.lock(obsolete))


def reconcile_grants[T](
    operation: Callable[[GrantStage], T], *, origin: str, mark: str | None = None,
) -> T:
    """Run a replayable operation and return its successful result.

    Call ``stage(tuples)`` for this mark or ``stage(tuples, standing=True)`` for
    standing shares. Serialize callers of the same mark. A normal return
    releases obsolete claims, including when the marked set is empty.
    """
    _validate(origin, mark)
    if mark is not None and not is_sudo():
        raise PermissionDenied("Reconciling grant origins requires an admitted system lifecycle.")

    known: set[_Key] = set()
    attempt = 0
    while True:
        attempt += 1
        write = _Reconciliation(origin, mark, known)
        with transaction.atomic(using=write.using):
            try:
                with write.contexts:
                    if known:
                        write.lock(_observed(write.matching(known)))
                    result = operation(write.stage)
                    write.finish()
            except Exception as error:
                failure = write.failure or error
                if attempt == _ATTEMPTS or not (failure is write.insert_conflict or is_lock_conflict(failure)):
                    raise failure
                transaction.set_rollback(True, using=write.using)
                continue
        if write.zookie is not None:
            record_zookie(write.zookie)
        return result


def write_grants(
    *,
    grants: Iterable[RelationshipTuple] = (),
    revocations: Iterable[RelationshipTuple | RelationshipFilter] = (),
    origin: str,
    mark: str | None = None,
    release: str | None = None,
) -> int:
    """Apply admitted changes atomically and return the number of revoked rows.

    ``RelationshipTuple`` revocations are exact, including blank caveat and userset;
    ``RelationshipFilter`` retains REBAC's wildcard-on-empty semantics. Receivers of
    ``pre_grant_write`` enter invariant contexts around the complete change. Each
    changed tuple has one audit event with its origin; absent revocations have none.
    Audit callbacks run only after the relationship write database commits.
    """

    _validate(origin, mark, release)
    if release is not None and not is_sudo():
        raise PermissionDenied("Releasing grant origins requires an admitted system lifecycle.")
    additions, removals = tuple(grants), tuple(revocations)
    if release is not None and any(not isinstance(row, RelationshipTuple) for row in removals):
        raise ValueError("A grant origin can be released only from exact tuples.")
    if not additions and not removals:
        return 0

    write = _GrantWrite(origin)
    with transaction.atomic(using=write.using), write.contexts:
        exact = {_key(row) for row in removals if isinstance(row, RelationshipTuple)}
        observed = _observed(write.matching(exact.union(map(_key, additions))))
        filters = {}
        for removal in removals:
            if isinstance(removal, RelationshipFilter):
                matches = _observed(write.rows.filter(**removal.lookups()))
                filters[removal] = tuple(matches)
                observed.update(matches)
        locked = write.lock(observed)
        if release is not None:
            removed = write.release(release, {key: row for key, row in locked.items() if key in exact}, additions)
        else:
            write.guard(additions, removals)
            removed = 0
            for removal in removals:
                keys = filters[removal] if isinstance(removal, RelationshipFilter) else (_key(removal),)
                # After waiting, recheck mutable caveats and audit overlapping removals just once.
                wildcard = isinstance(removal, RelationshipFilter) and not removal.caveat_name
                targets = [
                    _tuple(locked.pop(key)) for key in keys
                    if key in locked and (wildcard or locked[key].caveat_name == removal.caveat_name)
                ]
                if targets or isinstance(removal, RelationshipFilter):
                    removed += len(targets)
                    write.revoke(removal, targets)
        if additions:
            # An explicit batch always writes every addition, including the race winner.
            for attempt in range(_ATTEMPTS):
                try:
                    write.acquire(additions, mark)
                    break
                except IntegrityError as error:
                    if error is not write.insert_conflict or attempt + 1 == _ATTEMPTS:
                        raise
    return removed


def release_grants(mark: str, *, origin: str) -> int:
    """End one admitted lifecycle without removing standing or other live origins."""

    if not is_sudo():
        raise PermissionDenied("Releasing grant origins requires an admitted system lifecycle.")
    _validate(origin, mark)
    write = _GrantWrite(origin)
    with transaction.atomic(using=write.using), write.contexts:
        return write.release(mark, write.lock(write.marked(mark)))


def move_subject_grants(
    source: SubjectRef, target: SubjectRef, *, origin: str, keep: Iterable[ObjectRef] = (),
) -> None:
    """Re-grant every stored tuple naming ``source`` as its subject to ``target``, then revoke the source's.

    One locked write: the source tuples and their re-pointed identities are
    locked in canonical order and their claims read after the lock (rules 3 and
    6 above). Each tuple keeps its caveat, expiry and every lifecycle claim, so a
    later release of a claim revokes the moved grant too; a claimless tuple
    moves as a standing share. A tuple ``target`` already holds on the same
    terms only gains the claims; one it holds on different terms raises
    ``ValueError`` and nothing changes. Tuples on a ``keep`` resource, or on
    ``target`` itself, stay with ``source``. Callers retain their admission, as
    for :func:`write_grants`; ``pre_grant_write`` guards the change.
    """

    _validate(origin)
    skipped = {(ref.resource_type, ref.resource_id) for ref in (*keep, target.object)}
    write = _GrantWrite(origin)
    with transaction.atomic(using=write.using), write.contexts:
        rows = write.rows.filter(subject_type=source.subject_type, subject_id=source.subject_id)
        moving = {key: row for key, row in _observed(rows).items() if key[:2] not in skipped}
        moved = {key: _moved(_tuple(row), target) for key, row in moving.items()}
        locked = write.lock({**moving, **_observed(write.matching(map(_key, moved.values())))})
        moving = {key: row for key, row in locked.items() if key in moving}
        owners = write.owners(row.pk for row in moving.values())
        # A tuple's first mark creates it; its later marks, and a tuple target already holds, only claim.
        created: dict[str, list[RelationshipTuple]] = {}
        claimed: dict[str, list[_Key]] = {}
        for key, row in sorted(moving.items()):
            old, new = _tuple(row), moved[key]
            held = locked.get(_key(new))
            if held is not None and _terms(_tuple(held)) != _terms(old):
                raise ValueError(f"Grant {new} is already held on different terms.")
            first, *later = sorted(owners[row.pk]) or [""]
            if held is None:
                created.setdefault(first, []).append(new)
            else:
                later.append(first)
            for mark in later:
                claimed.setdefault(mark, []).append(_key(new))
        revoked = tuple(_tuple(row) for row in moving.values())
        write.guard(tuple(grant for grants in created.values() for grant in grants), revoked)
        for grant in revoked:
            write.revoke(grant, [grant])
        for mark in sorted(created.keys() | claimed.keys()):
            existing = [row.pk for row in write.matching(claimed.get(mark, ()))]
            write.acquire(tuple(created.get(mark, ())), mark or None, existing)


def _moved(grant: RelationshipTuple, target: SubjectRef) -> RelationshipTuple:
    subject = SubjectRef.of(target.subject_type, target.subject_id, grant.subject.optional_relation)
    return replace(grant, subject=subject)


def _terms(grant: RelationshipTuple) -> tuple[Any, ...]:
    return grant.caveat_name, grant.caveat_context, grant.expires_at
