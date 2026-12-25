"""The insert owner default, the owning-container flag and ownerless inserts."""

from typing import Any

import pytest
from django.core.exceptions import ValidationError
from rebac import actor_context, system_context
from rebac.schema import parse_zed
from rebac.testing import install_schema

from .models import OwnedRow, OwnershipContainer

SCHEMA = parse_zed("""
definition auth/user {}
definition base_suite/owned_row {
    relation owner: auth/user // rebac:field=owner
    permission read = owner
    permission create = authenticated
    permission write = owner
    permission delete = owner
    permission manage = owner
    permission write__owner = manage
}
""")


@pytest.fixture(autouse=True)
def ownership_schema(db: None) -> None:
    install_schema(SCHEMA)


def test_owner_defaults_to_actor_and_explicit_attribution_takes_precedence(users: Any) -> None:
    actor, author = users.create(username="actor"), users.create(username="author")
    with actor_context(actor):
        direct = OwnedRow.objects.create()
        delegated = OwnedRow.objects.create(created_by=author)
    assert direct.owner_id == direct.created_by_id == actor.pk
    assert delegated.owner_id == delegated.created_by_id == author.pk


def test_explicit_owner_wins_without_rewriting_attribution(users: Any) -> None:
    actor, owner = users.create(username="actor"), users.create(username="owner")
    with actor_context(actor):
        row = OwnedRow.objects.create(owner=owner)
    assert (row.owner_id, row.created_by_id) == (owner.pk, actor.pk)


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("owns_items", [False, True])
def test_container_flag_controls_only_the_insert_owner_default(
    cached: bool, owns_items: bool, users: Any,
) -> None:
    actor = users.create(username="actor")
    container = OwnershipContainer.objects.create(owns_items=owns_items)
    values = {"container": container} if cached else {"container_id": container.pk}
    with actor_context(actor):
        row = OwnedRow.objects.create(**values)
        assert row.container_owns_items() is owns_items
    assert row.owner_id == (None if owns_items else actor.pk)


def test_pinned_actor_drives_both_audit_and_owner_defaults(users: Any) -> None:
    pinned, ambient = users.create(username="pinned"), users.create(username="ambient")
    row = OwnedRow().with_actor(pinned)
    with actor_context(ambient):
        row.save()
    assert row.owner_id == row.created_by_id == pinned.pk


def test_ownerless_insert_keeps_the_author_and_sets_no_owner(users: Any) -> None:
    actor = users.create(username="actor")
    row = OwnedRow()
    with actor_context(actor):
        row.save(ownerless=True)
    with system_context(reason="test.ownerless.inspect"):
        row.refresh_from_db()
    assert (row.owner_id, row.created_by_id) == (None, actor.pk)


@pytest.mark.parametrize(("existing", "has_owner"), [(False, True), (True, False)])
def test_ownerless_intent_refuses_existing_rows_or_explicit_owners_before_queries(
    existing: bool, has_owner: bool, django_assert_num_queries: Any, users: Any,
) -> None:
    actor = users.create(username="actor")
    row = OwnedRow(owner=actor if has_owner else None)
    with actor_context(actor):
        if existing:
            row.save(ownerless=True)
        with django_assert_num_queries(0), pytest.raises(ValidationError) as caught:
            row.save(ownerless=True)
    assert "owner" in caught.value.message_dict
