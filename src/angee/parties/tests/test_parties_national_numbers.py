"""A national-format number suggests, for review only, the party of the one international number it can be."""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import actor_context, system_context, to_subject_ref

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


def test_an_unread_number_and_resolved_handles_are_left_alone(db: None) -> None:
    """No reading is a number the owner has, or both sides are already held: the rule states nothing.

    Two parties holding the two sides are a same-person pair for review, which
    the ``same_number`` rule proposes (``test_parties_same_numbers``), not this one.
    """

    del db
    owner = create_user("national-left-alone")
    with system_context(reason="test national number"):
        _card(owner, "Short", "12345")
        _card(owner, "Elsewhere", "020 7946 0957")
        _number(owner, "+442079460956")
        _card(owner, "Ada", "020 7946 0958")
        _card(owner, "Ada (WhatsApp)", "+442079460958", platform=Handle.Platform.WHATSAPP)
        assert Party.objects.reconcile_suggestions() == 0

    assert _suggestions() == {}


def test_bare_international_digits_read_in_the_region_of_their_calling_code(db: None) -> None:
    """A number stored without its ``+`` is read as its own international number too."""

    del db
    owner = create_user("national-bare-digits")
    with system_context(reason="test national number"):
        ada, _ = _card(owner, "Ada", "442079460958", platform=Handle.Platform.WHATSAPP)
        chat = _number(owner, "+442079460958", platform=Handle.Platform.IMESSAGE)
        Party.objects.reconcile_suggestions()

    assert set(_suggestions()) == {(ada.pk, chat.pk)}


def test_suggestions_stay_inside_the_owner_partition(db: None) -> None:
    """Another user's holder of the number is no evidence for the owner's card, nor is a trashed card."""

    del db
    owner = create_user("national-owner")
    other = create_user("national-other")
    with system_context(reason="test national number"):
        card = _number(owner, "020 7946 0958", platform=Handle.Platform.PHONE)
        _card(other, "Eve", "+44 (20) 7946-0958", platform=Handle.Platform.WHATSAPP)
        gone, _ = _card(owner, "Gone", "020 7946 0959")
        orphan = _number(owner, "+442079460959")
        gone.trash(reason="test")
        assert Party.objects.reconcile_suggestions() == 0

    assert _suggestions() == {}
    card.refresh_from_db()
    orphan.refresh_from_db()
    assert (card.party_id, orphan.party_id) == (None, None)


def test_a_suggestion_is_withdrawn_when_its_holder_is_trashed(db: None) -> None:
    """The card's party leaving the partition takes its suggestion with it."""

    del db
    owner = create_user("national-trashed-holder")
    with system_context(reason="test national number"):
        ada, _ = _card(owner, "Ada", "020 7946 0958")
        chat = _number(owner, "+442079460958")
        assert Party.objects.reconcile_suggestions() == 1
        ada.trash(reason="test")
        assert Party.objects.reconcile_suggestions() == 1

    assert _suggestions()[ada.pk, chat.pk].status == "withdrawn"


def test_a_steady_run_reads_each_owner_once_whatever_the_number_of_cards(db: None) -> None:
    """Nothing to change means no per-card query: the owner's numbers and partition are read once."""

    del db
    owner = create_user("national-steady")

    def measure() -> int:
        Party.objects._reconcile_national_numbers()
        with CaptureQueriesContext(connection) as queries:
            assert Party.objects._reconcile_national_numbers() == 0
        return len(queries.captured_queries)

    with system_context(reason="test national number"):
        _card(owner, "Card 0", "020 7946 0900")
        _number(owner, "+442079460900")
        few = measure()
        for index in range(1, 6):
            _card(owner, f"Card {index}", f"020 7946 09{index:02d}")
            _number(owner, f"+4420794609{index:02d}")
        many = measure()

    assert many == few


def test_a_merge_of_two_cards_holding_one_national_number_leaves_one_suggestion_for_review(db: None) -> None:
    """The merge collapses the two suggestions onto the survivor; the rule still links nothing and restates nothing."""

    del db
    owner = create_user("national-merged")
    with system_context(reason="test national number merged"):
        ada, _ = _card(owner, "Ada", "020 7946 0958")
        twin, _ = _card(owner, "Ada L", "442079460958")
        chat = _number(owner, "+442079460958")
        Party.objects.reconcile_suggestions()
        assert set(_suggestions()) == {(ada.pk, chat.pk), (twin.pk, chat.pk)}

    with actor_context(owner):
        Party.objects.get(pk=ada.pk).with_actor(owner).merge(records=[twin.public_id])
    with system_context(reason="test national number merged refresh"):
        Party.objects.reconcile_suggestions()
        again = Party.objects.reconcile_suggestions()
        current = list(Party.statements.filter(handle=chat).current())

    chat.refresh_from_db()
    assert again == 0 and chat.party_id is None
    assert [(row.subject_id, row.confidence, row.applied) for row in current] == [(ada.pk, 0.3, False)]
