"""Apply admitted relationship changes and account for their lifecycle claims."""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import ExitStack
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import replace
from functools import reduce
from itertools import batched
from operator import or_
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED

from django.db import DatabaseError, connections, router, transaction
from django.db.models import Model, Q, QuerySet
from django.db.models.functions import Collate
from psycopg.errors import DeadlockDetected, SerializationFailure, UniqueViolation
from rebac import ObjectRef, PermissionDenied, RelationshipTuple, SubjectRef, backend, current_actor, emit_audit_event
from rebac.actors import is_sudo
from rebac.consistency import record_zookie
from rebac.models import PermissionAuditEvent, active_relationship_model
from rebac.models.relationship import (
    WIRE_IDENTITY_FIELDS,
    WIRE_PROJECTION_FIELDS,
    RelationshipQuerySet,
    RelationshipRegistryQuerySet,
)
from rebac.types import RelationshipFilter

from angee.base.batching import query_batch_size
from angee.base.models.grants import GrantOrigin, GrantOriginQuerySet
from angee.base.signals import pre_grant_write

type _Rows = RelationshipQuerySet | RelationshipRegistryQuerySet
type _Key = tuple[str, ...]
type _Stored = dict[_Key, tuple[int, RelationshipTuple]]

_snapshot_ids: ContextVar[tuple[str, frozenset[int]] | None] = ContextVar("grant_snapshot_ids", default=None)


class _GrantRace(DatabaseError):
    """The write reached a relationship outside its captured state."""


def check_grant_snapshot(instance: Model, using: str, **kwargs: object) -> None:
    """Retry an update or filtered deletion that encounters a concurrent insert."""
    snapshot = _snapshot_ids.get()
    if snapshot is not None and using == snapshot[0] and not instance._state.adding:
        if instance.pk not in snapshot[1]:
            raise _GrantRace("A relationship appeared after the grant snapshot.")


def _key(edge: RelationshipTuple) -> _Key:
    return edge.canonical_key()[:-1]


def _audit_metadata(edge: RelationshipTuple | None) -> dict[str, object] | None:
    if edge is None:
        return None
    return {
        "caveat_name": edge.caveat_name,
        "caveat_context": deepcopy(edge.caveat_context) if edge.caveat_context else None,
        "expires_at": edge.expires_at.isoformat() if edge.expires_at is not None else None,
    }


def _snapshot(rows: _Rows) -> _Stored:
    return _snapshot_values(rows.wire_projection(identity_probes=True))


def _snapshot_values(rows: QuerySet) -> _Stored:
    entries = {}
    for row in rows.values("pk", *WIRE_PROJECTION_FIELDS):
        edge = RelationshipTuple(
            ObjectRef(row["resource_type"], row["resource_id"]),
            row["relation"],
            SubjectRef.of(row["subject_type"], row["subject_id"], row["subject_relation"]),
            row["caveat_name"],
            row["caveat_context"] or {},
            row["expires_at"],
        )
        entries[_key(edge)] = (row["pk"], edge)
    return entries


def _select_keys(rows: _Rows, keys: Iterable[_Key]) -> _Stored:
    selected = {}
    size = min(100, query_batch_size(rows, width=len(WIRE_IDENTITY_FIELDS)))
    for batch in batched(sorted(set(keys)), size):
        predicates = (Q(**dict(zip(WIRE_IDENTITY_FIELDS, key, strict=True))) for key in batch)
        matches = _snapshot(rows.filter(reduce(or_, predicates)))
        selected.update((key, matches[key]) for key in batch if key in matches)
    return selected


def _lock_snapshot(rows: _Rows, wanted: _Stored) -> _Stored:
    connection = connections[rows.db]
    result = {}
    available = rows.select_related(None)
    if connection.vendor == "postgresql":
        ordering = tuple(Collate(field, "C") for field in (*WIRE_IDENTITY_FIELDS[:-1], "subject_relation"))
    else:
        ordering = (*WIRE_IDENTITY_FIELDS[:-1], "subject_relation")
    for batch in batched(sorted(wanted), query_batch_size(rows)):
        ids = [wanted[key][0] for key in batch]
        # Project the native endpoints before ordering both layouts by wire identity.
        query = available.filter(pk__in=ids).wire_projection(identity_probes=True).order_by(*ordering)
        if connection.features.has_select_for_update_of:
            query = query.select_for_update(of=("self",))
        else:
            query = query.select_for_update()
        result.update(_snapshot_values(query))
    return result


def _lock_marks(using: str, marks: Iterable[str]) -> None:
    connection = connections[using]
    ordered = sorted(set(marks))
    if ordered and connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            for mark in ordered:
                cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"angee.grant:{mark}"])


def write_grants(
    *,
    grants: Iterable[RelationshipTuple] = (),
    revocations: Iterable[RelationshipTuple | RelationshipFilter] = (),
    origin: str,
    mark: str | None = None,
    release: str | None = None,
    actor: SubjectRef | None = None,
) -> int:
    """Write grants and return the number of native tuples revoked.

    A grant is standing unless assigned a lifecycle mark. Explicit revocations
    delete matching tuples with their claims. A release names the claim to
    remove from exact revocations and preserves tuples still retained elsewhere.
    Exact revocations match blank caveats and subject relations literally.
    The resolved actor overrides attribution. The ambient actor remains the audit origin.
    """
    return _write(grants, tuple(revocations), origin=origin, mark=mark, release=release, actor=actor)


def reconcile_grants(mark: str, grants: Iterable[RelationshipTuple], *, origin: str) -> int:
    """Set a system lifecycle's desired grants and revoke its unshared obsolete tuples."""
    return _write(grants, None, origin=origin, mark=mark, release=mark)


def release_grants(mark: str, *, origin: str) -> int:
    """Remove a system lifecycle's claims while preserving standing and other claims."""
    return reconcile_grants(mark, (), origin=origin)


def _write(
    grants: Iterable[RelationshipTuple],
    revocations: tuple[RelationshipTuple | RelationshipFilter, ...] | None,
    *,
    origin: str,
    mark: str | None,
    release: str | None,
    actor: SubjectRef | None = None,
) -> int:
    if not origin.strip():
        raise ValueError("Grant writes require a named origin.")
    marks = tuple(value for value in (mark, release) if value is not None)
    limit = GrantOrigin.MAX_MARK_LENGTH
    if any(not value.strip() or len(value) > limit for value in marks):
        raise ValueError(f"Grant marks require between 1 and {limit} characters.")
    if revocations is None and release is None:
        raise ValueError("Reconciling grants requires a mark.")
    if release is not None:
        if not is_sudo():
            raise PermissionDenied("Releasing grants requires an admitted system lifecycle.")
        if any(isinstance(item, RelationshipFilter) for item in revocations or ()):
            raise ValueError("Releasing a grant claim requires an exact tuple.")
    desired = {}
    for edge in grants:
        key = _key(edge)
        if key in desired:
            raise ValueError(f"Duplicate grant identity: {edge}")
        desired[key] = replace(edge, caveat_context={}) if edge.caveat_context is None else edge
    if not desired and revocations == ():
        return 0

    model = active_relationship_model()
    using = router.db_for_write(model)
    rows = model.objects.using(using)
    for attempt in range(3):
        try:
            with transaction.atomic(using=using), ExitStack() as contexts:
                _lock_marks(using, marks)
                return _apply(
                    rows, desired, revocations, origin=origin, mark=mark, release=release, actor=actor, contexts=contexts,
                )
        except DatabaseError as exc:
            cause = exc.__cause__
            sqlite_code = getattr(cause, "sqlite_errorcode", 0)
            retry = isinstance(exc, _GrantRace) or isinstance(
                cause, (UniqueViolation, DeadlockDetected, SerializationFailure),
            )
            if attempt == 2 or not (retry or (sqlite_code & 255) in (SQLITE_BUSY, SQLITE_LOCKED)):
                raise
    raise AssertionError("Grant retries exhausted.")


def _apply(
    rows: _Rows,
    desired: dict[_Key, RelationshipTuple],
    revocations: tuple[RelationshipTuple | RelationshipFilter, ...] | None,
    *,
    origin: str,
    mark: str | None,
    release: str | None,
    actor: SubjectRef | None,
    contexts: ExitStack,
) -> int:
    using = rows.db
    ambient = current_actor()
    claims: GrantOriginQuerySet = GrantOrigin.objects.using(using)
    reconciling = revocations is None
    if revocations is None:
        claimed = claims.filter(origin=release).relationship_ids()
        revocations = tuple(
            edge for key, (_, edge) in _snapshot(rows.filter(pk__in=claimed)).items() if key not in desired
        )
    if not desired and not revocations:
        return 0
    pre_grant_write.send(
        sender=write_grants, grants=tuple(desired.values()), revocations=revocations,
        origin=origin, contexts=contexts, using=using,
    )

    exact = {edge.canonical_key() for edge in revocations if isinstance(edge, RelationshipTuple)}
    exact_keys = {key[:-1] for key in exact}
    filters = tuple(item for item in revocations if isinstance(item, RelationshipFilter))
    wanted = _select_keys(rows, desired.keys() | exact_keys)
    for selection in filters:
        wanted.update(_snapshot(rows.filter(**selection.lookups())))
    locked = _lock_snapshot(rows, wanted)
    stored_claims = claims.claims(tuple(pk for pk, _ in locked.values()))
    removed = {}
    engine = backend()

    targets = {
        key: (pk, edge) for key, (pk, edge) in locked.items()
        if (key in exact_keys if reconciling else edge.canonical_key() in exact)
    }
    if release is not None:
        released = tuple(pk for pk, _ in targets.values() if release in stored_claims[pk])
        claims.detach(released, release)
        targets = {key: item for key, item in targets.items() if stored_claims[item[0]] == {release}}
        for pk in released:
            stored_claims[pk].remove(release)
    for key, (pk, edge) in targets.items():
        with _snapshot_ids.set((using, frozenset({pk}))):
            record_zookie(engine.delete_relationship(edge))
        removed[key] = edge
        del locked[key]
    for selection in filters:
        matched = _snapshot(rows.filter(**selection.lookups()))
        if any(key not in locked or locked[key][0] != pk for key, (pk, _) in matched.items()):
            raise _GrantRace("A revocation filter reached a relationship outside the snapshot.")
        if matched:
            with _snapshot_ids.set((using, frozenset(pk for pk, _ in matched.values()))):
                record_zookie(engine.delete_relationships(selection))
            for key, (_, edge) in matched.items():
                removed[key] = edge
                del locked[key]

    touched = {
        key: edge for key, edge in desired.items()
        if key not in locked or locked[key][1] != edge
    }
    if touched:
        with _snapshot_ids.set((using, frozenset(pk for pk, _ in locked.values()))):
            record_zookie(engine.write_relationships(touched.values()))
    missing = desired.keys() - locked.keys()
    inserted = _select_keys(rows, missing)
    if inserted.keys() != missing:
        raise _GrantRace("The acquired grant disappeared.")
    added_claims = []
    for key in desired:
        pk, _ = locked[key] if key in locked else inserted[key]
        existing = stored_claims[pk] if key in locked else set()
        if mark is None:
            if "" not in existing and (existing or key in inserted):
                added_claims.append((pk, ""))
        elif mark not in existing:
            if not existing and key in locked:
                added_claims.append((pk, ""))
            added_claims.append((pk, mark))
    if added_claims:
        claims.attach(added_claims)

    for key in sorted(removed.keys() | touched.keys()):
        before = locked[key][1] if key in locked else removed.get(key)
        after = inserted[key][1] if key in inserted else touched.get(key)
        emit_audit_event(
            PermissionAuditEvent.KIND_RELATIONSHIP_REVOKE
            if after is None else PermissionAuditEvent.KIND_RELATIONSHIP_GRANT,
            actor=ambient if actor is None else actor,
            origin=ambient,
            target_repr=str(before if after is None else after),
            before=_audit_metadata(before),
            after=_audit_metadata(after),
            reason=origin,
            using=using,
        )
    return len(removed)
