"""Evidence-backed handle suggestions follow their evidence; a person's dismissal outlasts both."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from django.apps import apps
from rebac import system_context, to_subject_ref

from angee.iam.testing import create_user
from angee.integrate.testing.records import make_integration
from angee.messaging.backends import ParsedHandle, ParsedMessage, ParsedPart

Channel = apps.get_model("messaging", "Channel")
Handle = apps.get_model("parties", "Handle")
Message = apps.get_model("messaging", "Message")
Part = apps.get_model("messaging", "Part")
Party = apps.get_model("parties", "Party")

Evidence = tuple[Any, Any, Callable[[bool], None]]
"""The owner, the suggested party, and a switch that removes or restores the supporting evidence."""


def _display_names() -> Evidence:
    """An unresolved phone shares its full display name with a handle of the party bearing that name."""

    owner = create_user("suggestion-owner")
    with system_context(reason="fixtures.load"):
        ada = Party._base_manager.create(display_name="Ada Lovelace", created_by=owner)
        email, phone = (
            Handle._base_manager.create(platform=platform, value=value, display_name="Ada Lovelace", created_by=owner)
            for platform, value in (
                (Handle.Platform.EMAIL, "ada@example.com"),
                (Handle.Platform.PHONE, "+442079460958"),
            )
        )
        Party.objects.assert_handle(ada, email, asserted_by=owner)

    def name(supported: bool) -> None:
        with system_context(reason="fixtures.load"):
            phone.display_name = "Ada Lovelace" if supported else "Switchboard"
            phone.save(update_fields=("display_name",))

    return owner, ada, name


def _signatures() -> Evidence:
    """A resolved sender signs with a number nobody else in the owner's mail signs with."""

    channel = make_integration("suggestion-mail", model=Channel, backend_class="manual")
    with system_context(reason="fixtures.load"):
        ada = Party._base_manager.create(display_name="Ada", created_by=channel.owner)
        bob = Party._base_manager.create(display_name="Bob", created_by=channel.owner)

    def signed(party: Any, address: str) -> None:
        parsed = ParsedMessage(
            external_id=address,
            platform="email",
            subject="Hello",
            sender=ParsedHandle(platform="email", value=address),
            body=ParsedPart(role="signature", text=f"{party.display_name}\n+44 20 7946 0958"),
        )
        with system_context(reason="fixtures.load"):
            [message] = Message.objects.ingest([parsed], channel=channel)
            Party.objects.assert_handle(party, message.sender, asserted_by=channel.owner)

    def bob_signs(supported: bool) -> None:
        # A second signer makes the number a switchboard's, nobody's own.
        if not supported:
            signed(bob, "bob@example.com")
            return
        with system_context(reason="fixtures.load"):
            Part._base_manager.filter(message__sender__value="bob@example.com").update(role="body")

    signed(ada, "ada@example.com")
    return channel.owner, ada, bob_signs


def _national_numbers() -> Evidence:
    """A card's number, written as dialled at home, is the owner's WhatsApp account in exactly one of its regions."""

    owner = create_user("national-owner")
    with system_context(reason="fixtures.load"):
        ada = Party._base_manager.create(display_name="Ada", created_by=owner)
        card = Handle._base_manager.create(platform=Handle.Platform.PHONE, value="06 12 34 56 78", created_by=owner)
        Party.objects.assert_handle(ada, card, asserted_by=owner)
        Handle._base_manager.create(platform=Handle.Platform.WHATSAPP, value="+33612345678", created_by=owner)

    def unambiguous(supported: bool) -> None:
        # The same digits dialled in the Netherlands are another number the owner holds: no longer one reading.
        with system_context(reason="fixtures.load"):
            if supported:
                Handle._base_manager.filter(value="+31612345678").delete()
            else:
                Handle._base_manager.create(platform=Handle.Platform.WHATSAPP, value="+31612345678", created_by=owner)

    return owner, ada, unambiguous


@pytest.mark.parametrize(
    ("kind", "evidence"),
    [("display_name", _display_names), ("signature_phone", _signatures), ("national_number", _national_numbers)],
)
def test_a_suggestion_follows_its_evidence_and_a_dismissal_outlasts_it(
    db: None, kind: str, evidence: Callable[[], Evidence]
) -> None:
    owner, party, supported = evidence()
    statements = Party.statements.model._base_manager
    rule = str(to_subject_ref(Party.objects.rule_source(kind)))

    assert Party.objects.reconcile_suggestions() == 1
    suggestion = statements.get(subject=party, asserted_by=rule)
    assert (suggestion.status, suggestion.applied) == ("asserted", False)
    assert Party.objects.reconcile_suggestions() == 0

    dismissal = suggestion.with_actor(owner).dismiss()
    assert Party.objects.reconcile_suggestions() == 0

    supported(False)
    assert Party.objects.reconcile_suggestions() == 1
    suggestion.refresh_from_db()
    assert suggestion.status == "withdrawn"

    supported(True)
    assert Party.objects.reconcile_suggestions() == 0
    suggestion.refresh_from_db()
    dismissal.refresh_from_db()
    assert suggestion.status == "withdrawn"
    assert (dismissal.is_dismissed, dismissal.status, dismissal.applied) == (True, "asserted", True)


def test_a_trashed_party_is_no_display_name_evidence(db: None) -> None:
    """A party that left its owner's partition (trashed) suggests nothing by its name."""

    del db
    owner, ada, _supported = _display_names()
    with system_context(reason="fixtures.load"):
        ada.trash(reason="test")
        assert Party.objects.reconcile_suggestions() == 0
