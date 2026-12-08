"""A subject's explicit reset withdraws stances without erasing authorship or history."""

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from rebac import (
    RelationshipTuple,
    actor_context,
    delete_relationship,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)

from angee.iam.testing import create_platform_admin, create_user
from tests.extcontrib.models import Claimed


def test_subject_withdrawal_preserves_history_and_unrelated_stances(db):
    admin = create_platform_admin("statement-reset-admin")
    outsider = create_user("statement-reset-outsider")
    with system_context(reason="tests.statement.reset"):
        selected = Claimed.objects.create(name="Selected")
        other = Claimed.objects.create(name="Unrelated")
    with actor_context(admin):
        first = selected.with_actor(admin).statements.set(aspect="tax", values={"vat": "PL1234567890"})
        second = other.with_actor(admin).statements.set(aspect="tax", values={"vat": "PL0987654321"})
    before = first.history.count()
    with pytest.raises(PermissionDenied):
        selected.withdraw_statements(actor=outsider)
    assert selected.withdraw_statements(actor=admin) == 1
    first.refresh_from_db()
    second.refresh_from_db()
    assert first.status == "withdrawn" and second.status != "withdrawn"
    # Native transition and survivorship each retain a receipt: stance, then no longer applied.
    assert first.history.count() == before + 2
    assert list(first.history.order_by("-history_id").values_list("status", "applied")[:2]) == [
        ("withdrawn", False), ("withdrawn", True),
    ]
    assert first.asserted_by == second.asserted_by
    assert first.vat == "PL1234567890"
    assert selected.withdraw_statements(actor=admin) == 0
    with pytest.raises(ValidationError, match="retained"):
        first.delete()


def test_subject_manager_can_withdraw_a_sources_revoked_stance(db):
    admin = create_platform_admin("statement-reset-admin")
    writer = create_user("statement-reset-source")
    with system_context(reason="tests.statement.reset"):
        subject = Claimed.objects.create(name="Selected")
        grant = RelationshipTuple(to_object_ref(subject), "writer", to_subject_ref(writer))
        write_relationships([grant])
    with actor_context(writer):
        statement = subject.with_actor(writer).statements.set(aspect="tax", values={"vat": "PL1234567890"})
    delete_relationship(grant)
    assert not subject.with_actor(writer).has_access("write")
    assert subject.withdraw_statements(actor=admin) == 1
    statement.refresh_from_db()
    assert statement.status == "withdrawn"
    assert statement.asserted_by == str(to_subject_ref(writer))
