"""One write boundary for admitted grants, with transactional guards and origin audit.

Callers retain their existing authorization: a record's declared share permission,
a group's write permission, or its owning system flow. This boundary never widens
that admission. REBAC owns tuple validation, exact versus filtered deletion,
consistency tokens and audit persistence. The backend writers and native audit
emitter compose here because the higher-level writers cannot carry a reason.
"""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import ExitStack
from functools import partial

from django.db import router, transaction
from rebac import ObjectRef, RelationshipTuple, SubjectRef, backend, current_actor, emit_audit_event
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
    additions, removals = tuple(grants), tuple(revocations)
    if not additions and not removals:
        return 0
    removed = 0
    relationship_model = active_relationship_model()
    using = router.db_for_write(relationship_model)
    engine = backend()
    actor = current_actor()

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
            targets = [
                RelationshipTuple(
                    resource=ObjectRef(row.resource_type, row.resource_id), relation=row.relation,
                    subject=SubjectRef.of(row.subject_type, row.subject_id, row.optional_subject_relation),
                    caveat_name=row.caveat_name,
                )
                for row in relationship_model.objects.using(using).filter(**lookups).select_for_update()
            ]
            removed += len(targets)
            record_zookie(
                engine.delete_relationship(removal) if isinstance(removal, RelationshipTuple)
                else engine.delete_relationships(removal)
            )
            for target in targets:
                audit(PermissionAuditEvent.KIND_RELATIONSHIP_REVOKE, target)
        if additions:
            record_zookie(engine.write_relationships(additions))
            for grant in additions:
                audit(PermissionAuditEvent.KIND_RELATIONSHIP_GRANT, grant)
    return removed
