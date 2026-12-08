"""Generic scope demo regressions for framework-owned REBAC machinery."""

from __future__ import annotations

from copy import copy

import pytest
from rebac import RelationshipTuple, system_context, to_object_ref, to_subject_ref, write_relationships
from rebac.backends import backend

from angee.base.permissions import candidate_relationships
from tests.conftest import create_user
from tests.scopedemo.models import SCOPE_MEMBER_RELATION, Scope, ScopedDocChild


@pytest.mark.django_db
def test_parent_scope_member_reaches_child_scope() -> None:
    """The generic field-backed parent relation grants descendant reach."""

    member = create_user("scope-parent-member")
    outsider = create_user("scope-outsider")
    with system_context(reason="test scopedemo hierarchy reach"):
        parent = Scope.objects.create(name="Parent")
        child = Scope.objects.create(name="Child", parent=parent)
    write_relationships(
        [
            RelationshipTuple(
                resource=to_object_ref(parent),
                relation=SCOPE_MEMBER_RELATION,
                subject=to_subject_ref(member),
            )
        ]
    )

    assert backend().check_access(
        subject=to_subject_ref(member),
        action="read",
        resource=to_object_ref(child),
    )
    assert not backend().check_access(
        subject=to_subject_ref(outsider),
        action="read",
        resource=to_object_ref(child),
    )


@pytest.mark.django_db
def test_mti_candidate_checks_changed_scope_at_its_parent() -> None:
    actor = create_user("mti-scope-member")
    with system_context(reason="tests.mti.candidate"):
        allowed = Scope.objects.create(name="Allowed")
        denied = Scope.objects.create(name="Denied")
        row = ScopedDocChild.objects.create(title="Scoped child", scope=allowed)
    write_relationships([
        RelationshipTuple(
            resource=to_object_ref(allowed), relation=SCOPE_MEMBER_RELATION, subject=to_subject_ref(actor),
        ),
    ])
    assert candidate_relationships(row, "write").allows(actor, "write")
    proposed = copy(row)
    proposed.scope = denied
    assert not candidate_relationships(proposed, "write").allows(actor, "write")
    row.refresh_from_db()
    assert row.scope_id == allowed.pk
