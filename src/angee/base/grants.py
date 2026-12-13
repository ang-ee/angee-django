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
   On normal return, even early or empty, release the mark's claims outside
   the union of its marked stages once. Standing stages only ensure shares.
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
   ``post_save`` receiver records ``created=True`` for the attempt's own writes
   in a ``ContextVar``. Match the connection, model and locked primary key.
5. A new standing tuple needs no claim row. Adding a standing share to a
   marked tuple adds ``""``. Release deletes the tuple only if it removed its
   own mark and no other claim remains.
6. Both kinds of stage and the final releases share one order and retry scope.
   Lock existing rows in ascending canonical identity order. Take a row below
   one already held with ``select_for_update(nowait=True)``. Discovering an
   earlier key alone never replays the callback. Roll back and retry the whole
   operation on an out-of-order insert conflict, lock unavailability (55P03)
   or deadlock (40P01). Use ``angee.base.transactions.sqlstate`` and the
   ``LOCK_CONFLICT_SQLSTATES`` subset of ``RETRYABLE_SQLSTATES``.
   A failed stage flags the attempt and retains the error even if the callback
   catches it. On retry, lock only known keys that exist, in order, and decide
   all changes anew. Never reserve absent keys with placeholders or advisory
   locks. After three attempts in total, raise the last error to the caller.
   A nested call retries within its own savepoint boundary. Locks held by the
   outer transaction remain held.
7. The same tuple locking rules apply to ``Relationship`` and
   ``RelationshipRegistry``. The verb takes no shared principal or company lock.
   IAM's ``pre_grant_write`` receiver still locks accounts for member-only role
   grants outside this order. A mark's first claim on an existing shared tuple
   holds ``FOR UPDATE`` until commit, so new bills for one company can still
   queue on those tuples.
8. Keep admission checks and exact versus filtered deletion. Use one
   ``ExitStack`` per attempt, entering ``pre_grant_write`` contexts for each
   stage's real changes and for final deletions. Audit each changed tuple once
   after commit. Collect native zookies per attempt and call ``record_zookie``
   once for real changes after the verb's transaction or savepoint succeeds.
   Marked acquisition in ``write_grants`` and release in ``release_grants`` use
   the same per-tuple steps. ``write_grants`` still writes and audits every
   addition.
"""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import ExitStack
from functools import partial

from django.apps import apps
from django.db import router, transaction
from django.db.models import Q
from rebac import ObjectRef, PermissionDenied, RelationshipTuple, SubjectRef, backend, current_actor, emit_audit_event
from rebac.actors import is_sudo
from rebac.consistency import record_zookie
from rebac.models import PermissionAuditEvent, active_relationship_model
from rebac.models.relationship import WIRE_VALUE_FIELDS
from rebac.types import RelationshipFilter

from angee.base.signals import pre_grant_write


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

    if not origin.strip():
        raise ValueError("Grant writes require a named origin.")
    if any(value is not None and (not value.strip() or len(value) > 255) for value in (mark, release)):
        raise ValueError("A grant lifecycle marker must be nonempty and at most 255 characters.")
    if release is not None and not is_sudo():
        raise PermissionDenied("Releasing grant origins requires an admitted system lifecycle.")
    additions, removals = tuple(grants), tuple(revocations)
    if release is not None and any(not isinstance(row, RelationshipTuple) for row in removals):
        raise ValueError("A grant origin can be released only from exact tuples.")
    if not additions and not removals:
        return 0
    removed = 0
    relationship_model = active_relationship_model()
    using = router.db_for_write(relationship_model)
    engine = backend()
    actor = current_actor()
    origins = apps.get_model("base", "GrantOrigin")
    origin_field = origins.relationship_field()

    def audit(kind: str, target: RelationshipTuple) -> None:
        transaction.on_commit(partial(
            emit_audit_event, kind, actor=actor, target_repr=str(target), reason=origin, defer_to_commit=False,
        ), using=using)

    with transaction.atomic(using=using), ExitStack() as contexts:
        pre_grant_write.send(
            sender=write_grants, grants=additions, revocations=removals, origin=origin, contexts=contexts, using=using,
        )
        for removal in removals:
            if isinstance(removal, RelationshipTuple):
                lookups = dict(zip(WIRE_VALUE_FIELDS, removal.canonical_key(), strict=True))
            else:
                lookups = removal.lookups()
            rows = relationship_model.objects.using(using).filter(**lookups).select_for_update()
            if release is not None:
                retained = []
                for row in rows:
                    claims = origins.objects.using(using).filter(**{origin_field: row})
                    if not claims.filter(origin=release).delete()[0]:
                        continue
                    if not claims.exists():
                        retained.append(row)
                rows = retained
            targets = [
                RelationshipTuple(
                    resource=ObjectRef(row.resource_type, row.resource_id), relation=row.relation,
                    subject=SubjectRef.of(row.subject_type, row.subject_id, row.optional_subject_relation),
                    caveat_name=row.caveat_name,
                )
                for row in rows
            ]
            if release is not None and not targets:
                continue
            removed += len(targets)
            record_zookie(
                engine.delete_relationship(removal) if isinstance(removal, RelationshipTuple)
                else engine.delete_relationships(removal)
            )
            for target in targets:
                audit(PermissionAuditEvent.KIND_RELATIONSHIP_REVOKE, target)
        if additions:
            before = {}
            if mark is not None:
                for grant in additions:
                    lookups = dict(zip(WIRE_VALUE_FIELDS, grant.canonical_key(), strict=True))
                    before[grant.canonical_key()] = (
                        relationship_model.objects.using(using).filter(**lookups).select_for_update().first()
                    )
            record_zookie(engine.write_relationships(additions))
            if mark is None:
                # A standing write retains all matching marked tuples in one query.
                grant_filter = Q(*(
                    Q(**{name: value for name, value in zip(
                        WIRE_VALUE_FIELDS, grant.canonical_key(), strict=True,
                    )}) for grant in additions
                ), _connector=Q.OR)
                native_rows = relationship_model.objects.using(using).filter(grant_filter).values("pk")
                claims = origins.objects.using(using).filter(**{f"{origin_field}__in": native_rows})
                ids = claims.values_list(f"{origin_field}_id", flat=True).distinct()
                origins.objects.using(using).bulk_create(
                    [origins(**{f"{origin_field}_id": pk}, origin="") for pk in ids], ignore_conflicts=True,
                )
            for grant in additions:
                lookups = dict(zip(WIRE_VALUE_FIELDS, grant.canonical_key(), strict=True))
                if mark is not None:
                    row = relationship_model.objects.using(using).get(**lookups)
                    claims = origins.objects.using(using).filter(**{origin_field: row})
                    if before[grant.canonical_key()] is not None and not claims.exists():
                        claims.create(**{origin_field: row}, origin="")
                    claims.get_or_create(**{origin_field: row}, origin=mark)
                audit(PermissionAuditEvent.KIND_RELATIONSHIP_GRANT, grant)
    return removed


def release_grants(mark: str, *, origin: str) -> int:
    """End one admitted lifecycle without removing standing or other live origins."""

    if not is_sudo():
        raise PermissionDenied("Releasing grant origins requires an admitted system lifecycle.")
    origins = apps.get_model("base", "GrantOrigin")
    field = origins.relationship_field()
    using = router.db_for_write(active_relationship_model())
    grants = [
        RelationshipTuple(
            resource=ObjectRef(row.resource_type, row.resource_id), relation=row.relation,
            subject=SubjectRef.of(row.subject_type, row.subject_id, row.optional_subject_relation),
            caveat_name=row.caveat_name,
        )
        for claim in origins.objects.using(using).filter(origin=mark).select_related(field)
        if (row := getattr(claim, field)) is not None
    ]
    return write_grants(revocations=grants, origin=origin, release=mark)
