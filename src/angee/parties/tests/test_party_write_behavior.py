"""Party write behavior."""

from __future__ import annotations

from io import StringIO

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management import call_command
from rebac import system_context

Address = apps.get_model("parties", "Address")
Handle = apps.get_model("parties", "Handle")
Party = apps.get_model("parties", "Party")


def test_handle_upsert_collision_refreshes_existing_row(db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Handle upsert collision refreshes existing row."""
    del db
    with system_context(reason="handle refresh fixture"):
        source = Handle.objects.upsert(platform="email", value="old@example.test", external_id="stable-account")
        existing = Handle.objects.upsert(platform="email", value="new@example.test", display_name="Before")
        owner = Handle.objects
        refreshed = owner.upsert(
            platform="email", value="new@example.test", external_id="stable-account", display_name="After"
        )
        existing.refresh_from_db()
        source.refresh_from_db()
    assert refreshed.pk == existing.pk
    assert existing.display_name == "After"
    assert source.value == "old@example.test"


def test_stale_owner_repair_unowns_a_handle_a_suggestion_decided(db: None) -> None:
    """The explicit command re-resolves a stale owner once."""
    del db
    owner = get_user_model().objects.create_user(audience="member", username="stale-owner-repair-owner")
    with system_context(reason="stale owner fixture"):
        party = Party._base_manager.create(display_name="Ada Lovelace", created_by=owner)
        handle = Handle._base_manager.create(platform="phone", value="+14155552671", created_by=owner)
        Party.objects.assert_handle(party, handle, asserted_by=owner, confidence=0.3)
        Handle._base_manager.filter(pk=handle.pk).update(party=party)
        Party._base_manager.filter(pk=party.pk).update(handle_count=1)

    output = StringIO()
    call_command("resolve_stale_owners", stdout=output)
    with system_context(reason="stale owner repeat"):
        repeated = Handle.objects.resolve_stale_owners()
        handle.refresh_from_db()
        party.refresh_from_db()
    assert output.getvalue() == (
        "Stated 0 stored holder(s); left 0 confirmed and 0 contested holder(s) for a person; "
        "re-resolved 1 stale holder(s).\n"
    )
    assert repeated == (0, (), (), 0, 0)
    assert handle.party_id is None
    assert party.handle_count == 0


def test_primary_address_save_demotes_previous_primary(db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Primary address save demotes previous primary."""
    del db
    with system_context(reason="primary address fixture"):
        party = Party._base_manager.create(display_name="Customer")
        previous = Address._base_manager.create(party=party, is_primary=True)
        selected = Address._base_manager.create(party=party)
        selected.is_primary = True
        selected.save(update_fields=["is_primary"])
        previous.refresh_from_db()
        selected.refresh_from_db()
    assert selected.is_primary is True
    assert previous.is_primary is False
