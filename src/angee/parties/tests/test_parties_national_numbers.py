"""A national-format number suggests, for review only, the party of the one international number it can be."""

from __future__ import annotations

from typing import Any

from django.apps import apps
from rebac import system_context, to_subject_ref

from angee.iam.testing import create_user

Handle = apps.get_model("parties", "Handle")
Party = apps.get_model("parties", "Party")


def _card(owner: Any, name: str, value: str, *, platform: Any = Handle.Platform.PHONE) -> tuple[Any, Any]:
    """A party holding one resolved handle, as an address book states it."""

    party = Party._base_manager.create(display_name=name, created_by=owner)
    handle = Handle._base_manager.create(platform=platform, value=value, created_by=owner)
    Party.objects.assert_handle(party, handle, asserted_by=owner)
    return party, handle


def _number(owner: Any, value: str, *, platform: Any = Handle.Platform.WHATSAPP) -> Any:
    """An unresolved handle the owner's chat bridge brought in."""

    return Handle._base_manager.create(platform=platform, value=value, created_by=owner)


def _suggestions() -> dict[tuple[Any, Any], Any]:
    """The national-number rule's statements, by (party, handle)."""

    rule = str(to_subject_ref(Party.objects.rule_source("national_number")))
    rows = Party.statements.model._base_manager.filter(asserted_by=rule)
    return {(row.subject_id, row.handle_id): row for row in rows}


def test_national_readings_read_a_number_in_each_region_and_keep_only_valid_ones() -> None:
    """A number dialled at home reads as its international number per region; a number with ``+`` reads as itself."""

    assert Handle.national_readings("phone", "020 7946 0958", ["GB", "FR"]) == {"+442079460958"}
    assert Handle.national_readings("phone", "06 12 34 56 78", ["FR", "NL", "GB"]) == {"+33612345678", "+31612345678"}
    assert Handle.national_readings("phone", "12345", ["GB", "FR"]) == frozenset()
    assert Handle.national_readings("phone", "+44 20 7946 0958", ["GB"]) == frozenset()
    assert Handle.national_readings("signal", "0612345678", ["FR"]) == frozenset()
    assert Handle.national_readings("imessage", "ada@example.com", ["GB"]) == frozenset()
    assert (Handle.phone_region("+442079460958"), Handle.phone_region("+80012345678")) == ("GB", "")
    assert Handle.phone_region("02079460958") == ""


def test_a_card_number_in_national_format_is_suggested_for_its_chat_account_and_never_linked(db: None) -> None:
    """The card's party is a 0.3 suggestion on the WhatsApp account; accepting it is the person's step."""

    del db
    owner = create_user("national-one-region")
    with system_context(reason="test national number"):
        ada, card = _card(owner, "Ada", "020 7946 0958")
        chat = _number(owner, "+442079460958")
        signal = _number(owner, "+44 20 7946 0958", platform=Handle.Platform.SIGNAL)
        assert Party.objects.reconcile_suggestions() == 2
        suggestions = _suggestions()
        assert Party.objects.reconcile_suggestions() == 0

    assert set(suggestions) == {(ada.pk, chat.pk), (ada.pk, signal.pk)}
    statement = suggestions[ada.pk, chat.pk]
    assert statement.confidence == 0.3 < Party.REVIEW_CONFIDENCE
    assert (statement.status, statement.applied) == ("asserted", False)
    assert [ref["id"] for ref in statement.evidence] == [card.sqid]
    chat.refresh_from_db()
    assert chat.party_id is None

    with system_context(reason="test national number"):
        statement.with_actor(owner).confirm()
        # The accepted account is now a twin of the Signal one (``normalized_twin``'s); this rule restates nothing.
        assert Party.objects._reconcile_national_numbers() == 0
    chat.refresh_from_db()
    statement.refresh_from_db()
    assert chat.party_id == ada.pk
    assert statement.status == "asserted"


def test_a_national_number_nobody_holds_is_suggested_the_party_of_its_international_number(db: None) -> None:
    """The reverse side: an unresolved national number is suggested the party holding the number it reads as."""

    del db
    owner = create_user("national-reverse")
    with system_context(reason="test national number"):
        ada, chat = _card(owner, "Ada", "+442079460958", platform=Handle.Platform.WHATSAPP)
        card = _number(owner, "020 7946 0958", platform=Handle.Platform.PHONE)
        Party.objects.reconcile_suggestions()

    statement = _suggestions()[ada.pk, card.pk]
    assert [ref["id"] for ref in statement.evidence] == [chat.sqid]
    card.refresh_from_db()
    assert card.party_id is None


def test_a_number_two_regions_read_as_two_held_numbers_suggests_nothing(db: None) -> None:
    """Which number the digits are is unknown, so neither holder is suggested."""

    del db
    owner = create_user("national-ambiguous")
    with system_context(reason="test national number"):
        _card(owner, "Ada", "06 12 34 56 78")
        _number(owner, "+33612345678")
        _number(owner, "+31612345678")
        assert Party.objects.reconcile_suggestions() == 0

    assert _suggestions() == {}


def test_an_invalid_number_and_resolved_handles_are_left_alone(db: None) -> None:
    """No valid reading, or both sides already held: the rule states nothing."""

    del db
    owner = create_user("national-left-alone")
    with system_context(reason="test national number"):
        _card(owner, "Short", "12345")
        _number(owner, "+4412345")
        _card(owner, "Ada", "020 7946 0958")
        _card(owner, "Ada (WhatsApp)", "+442079460958", platform=Handle.Platform.WHATSAPP)
        assert Party.objects.reconcile_suggestions() == 0

    assert _suggestions() == {}


def test_suggestions_stay_inside_the_owner_partition(db: None) -> None:
    """Another user's account of the number, or the number of a trashed card, is suggested nothing."""

    del db
    owner = create_user("national-owner")
    other = create_user("national-other")
    with system_context(reason="test national number"):
        _card(owner, "Ada", "020 7946 0958")
        stranger = _number(other, "+44 (20) 7946-0958")
        gone, _ = _card(owner, "Gone", "020 7946 0959")
        orphan = _number(owner, "+442079460959")
        gone.trash(reason="test")
        assert Party.objects.reconcile_suggestions() == 0

    assert _suggestions() == {}
    stranger.refresh_from_db()
    orphan.refresh_from_db()
    assert (stranger.party_id, orphan.party_id) == (None, None)
