"""Two live parties holding one phone number are proposed, for review only, as one person."""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import system_context, to_subject_ref

from angee.iam.testing import create_user

Handle = apps.get_model("parties", "Handle")
Organization = apps.get_model("parties", "Organization")
Party = apps.get_model("parties", "Party")
Person = apps.get_model("parties", "Person")


def _held(owner: Any, party: Any, value: str, platform: Any = Handle.Platform.PHONE) -> Any:
    """A handle of ``owner``'s that ``party`` holds, as an address book or a chat contact states it."""

    handle = Handle._base_manager.create(platform=platform, value=value, created_by=owner)
    Party.objects.assert_handle(party, handle, asserted_by=owner)
    handle.refresh_from_db()
    return handle


def _person(owner: Any, name: str) -> Any:
    return Person._base_manager.create(display_name=name, created_by=owner)


def _proposals() -> dict[frozenset[Any], Any]:
    """The same-number rule's pair statements, by their two parties."""

    rule = str(to_subject_ref(Party.objects.rule_source("same_number")))
    rows = Party.same_as.model.statements.model._base_manager.filter(asserted_by=rule).select_related("subject")
    return {frozenset((row.subject.left_id, row.subject.right_id)): row for row in rows}


def _review(owner: Any) -> list[frozenset[Any]]:
    return [frozenset((pair.left.pk, pair.right.pk)) for pair in Party.objects.with_actor(owner).same_as_pairs()]


def test_a_card_number_and_a_chat_account_on_two_contacts_are_proposed_for_review(db: None) -> None:
    """The exact twin on another contact: a 0.4 pair in the same-as review, citing a handle of each; never merged."""

    del db
    owner = create_user("same-number-twin")
    with system_context(reason="test same number"):
        ada = _person(owner, "Ada Example")
        chat = _person(owner, "Ada (WhatsApp)")
        card = _held(owner, ada, "+44 20 7946 0958")
        account = _held(owner, chat, "+442079460958", Handle.Platform.WHATSAPP)
        assert Party.objects.reconcile_same_numbers() == 1
        assert Party.objects.reconcile_same_numbers() == 0

    statement = _proposals()[frozenset((ada.pk, chat.pk))]
    assert statement.confidence == 0.4 < Party.REVIEW_CONFIDENCE
    assert (statement.status, statement.applied) == ("asserted", True)
    assert {ref["id"] for ref in statement.evidence} == {card.sqid, account.sqid}
    assert _review(owner) == [frozenset((ada.pk, chat.pk))]
    ada.refresh_from_db()
    chat.refresh_from_db()
    assert (ada.merged_into_id, chat.merged_into_id) == (None, None)


def test_two_cards_of_one_book_sharing_a_number_are_proposed(db: None) -> None:
    """One source's two cards: the address-pair rule leaves them as its distinct records; this rule proposes them."""

    del db
    owner = create_user("same-number-cards")
    with system_context(reason="test same number"):
        first = _person(owner, "Sam Example")
        second = _person(owner, "Samantha Example")
        _held(owner, first, "+44 20 7946 0958")
        _held(owner, second, "+44 (20) 7946-0958")
        assert Party.objects.reconcile_same_numbers() == 1

    rule = str(to_subject_ref(Party.objects.rule_source("same_as")))
    assert not Party.same_as.model.statements.model._base_manager.filter(asserted_by=rule).exists()
    assert set(_proposals()) == {frozenset((first.pk, second.pk))}


def test_a_national_format_card_and_a_held_international_number_are_a_lower_pair(db: None) -> None:
    """A number only read as the other side's (``national_number``'s reading) proposes at 0.3; the key at 0.4."""

    del db
    owner = create_user("same-number-national")
    with system_context(reason="test same number"):
        ada = _person(owner, "Ada Example")
        chat = _person(owner, "Ada (WhatsApp)")
        _held(owner, ada, "020 7946 0958")
        _held(owner, chat, "+442079460958", Handle.Platform.WHATSAPP)
        assert Party.objects.reconcile_same_numbers() == 1
        assert _proposals()[frozenset((ada.pk, chat.pk))].confidence == 0.3

        # The card's party gains the number as its key: the pair is stated again at the higher confidence.
        _held(owner, ada, "+44 20 7946 0958", Handle.Platform.IMESSAGE)
        assert Party.objects.reconcile_same_numbers() == 1
        assert Party.objects.reconcile_same_numbers() == 0

    statement = _proposals()[frozenset((ada.pk, chat.pk))]
    assert (statement.confidence, statement.status) == (0.4, "asserted")


def test_a_person_and_an_organization_or_three_holders_pair_nobody(db: None) -> None:
    """A company's number on a person's card is where they work; a household line is shared."""

    del db
    owner = create_user("same-number-shared")
    with system_context(reason="test same number"):
        ada = _person(owner, "Ada Example")
        acme = Organization._base_manager.create(display_name="Acme Ltd", created_by=owner)
        _held(owner, ada, "+44 20 7946 0958")
        _held(owner, acme, "+442079460958", Handle.Platform.WHATSAPP)
        for name, value, platform in (
            ("Kim Home", "+44 20 7946 0959", Handle.Platform.PHONE),
            ("Lee Home", "+442079460959", Handle.Platform.WHATSAPP),
            ("Max Home", "+44 (20) 7946-0959", Handle.Platform.IMESSAGE),
        ):
            _held(owner, _person(owner, name), value, platform)
        assert Party.objects.reconcile_same_numbers() == 0

    assert _proposals() == {}


def test_a_shared_handle_and_another_owner_pair_nobody(db: None) -> None:
    """A number a shared sender carries is no evidence; nor is another user's contact holding the number."""

    del db
    owner = create_user("same-number-owner")
    other = create_user("same-number-other")
    with system_context(reason="test same number"):
        _held(owner, _person(owner, "Ada Example"), "+44 20 7946 0958")
        _held(other, _person(other, "Eve Example"), "+442079460958", Handle.Platform.WHATSAPP)
        line = _held(owner, _person(owner, "Updates"), "+44 20 7946 0957")
        _held(owner, _person(owner, "Notices"), "+442079460957", Handle.Platform.WHATSAPP)
        assert Party.objects.reconcile_same_numbers(shared={line.pk}) == 0

    assert _proposals() == {}


def test_a_dismissed_pair_is_never_proposed_again(db: None) -> None:
    """Keep-separate outlasts the evidence leaving and returning: the rule's statement is withdrawn, never restated."""

    del db
    owner = create_user("same-number-dismissed")
    with system_context(reason="test same number"):
        ada = _person(owner, "Ada Example")
        chat = _person(owner, "Ada (WhatsApp)")
        _held(owner, ada, "+44 20 7946 0958")
        _held(owner, chat, "+442079460958", Handle.Platform.WHATSAPP)
        assert Party.objects.reconcile_same_numbers() == 1

    Party.objects.apply_same_as_pair(
        left_id=ada.public_id, right_id=chat.public_id, survivor="left", action="keep_separate", actor=owner,
    )
    with system_context(reason="test same number"):
        assert Party.objects.reconcile_same_numbers() == 0
        assert _review(owner) == []

        # A third holder makes the number shared: the pair loses its support and the rule withdraws it.
        third = _person(owner, "Third Example")
        _held(owner, third, "+44 20 7946 0958", Handle.Platform.IMESSAGE)
        assert Party.objects.reconcile_same_numbers() == 1
        assert _proposals()[frozenset((ada.pk, chat.pk))].status == "withdrawn"

        # The evidence returns; the person's decision stands and nothing is proposed again.
        third.trash(reason="test")
        assert Party.objects.reconcile_same_numbers() == 0
        assert _proposals()[frozenset((ada.pk, chat.pk))].status == "withdrawn"
        assert Party.same_as.kept_separate(ada, chat)
    assert _review(owner) == []


def test_a_pair_is_withdrawn_when_a_party_leaves_the_partition(db: None) -> None:
    """A trashed contact holds no number for its owner: the pair it was in is withdrawn."""

    del db
    owner = create_user("same-number-trashed")
    with system_context(reason="test same number"):
        ada = _person(owner, "Ada Example")
        chat = _person(owner, "Ada (WhatsApp)")
        _held(owner, ada, "+44 20 7946 0958")
        _held(owner, chat, "+442079460958", Handle.Platform.WHATSAPP)
        assert Party.objects.reconcile_same_numbers() == 1
        chat.trash(reason="test")
        assert Party.objects.reconcile_same_numbers() == 1
        assert Party.objects.reconcile_same_numbers() == 0

    assert _proposals()[frozenset((ada.pk, chat.pk))].status == "withdrawn"


def test_a_steady_run_issues_no_query_per_pair(db: None) -> None:
    """Nothing to change: the owners' numbers, the rule's statements and the decided pairs are read in bulk."""

    del db
    owner = create_user("same-number-steady")

    def measure() -> int:
        Party.objects.reconcile_same_numbers()
        with CaptureQueriesContext(connection) as queries:
            assert Party.objects.reconcile_same_numbers() == 0
        return len(queries.captured_queries)

    with system_context(reason="test same number"):
        _held(owner, _person(owner, "Card 0"), "+44 20 7946 0900")
        _held(owner, _person(owner, "Chat 0"), "+442079460900", Handle.Platform.WHATSAPP)
        few = measure()
        for index in range(1, 6):
            _held(owner, _person(owner, f"Card {index}"), f"+44 20 7946 09{index:02d}")
            _held(owner, _person(owner, f"Chat {index}"), f"+4420794609{index:02d}", Handle.Platform.WHATSAPP)
        many = measure()

    assert len(_proposals()) == 6
    assert many == few


def test_a_pair_the_address_rule_supports_is_that_rules(db: None) -> None:
    """Proposed first by one number, the pair yields when two sources link it: the address-pair rule states it."""

    del db
    owner = create_user("same-number-yields")
    with system_context(reason="test same number"):
        ada = _person(owner, "Ada Example")
        other = _person(owner, "A. Example")
        card = _held(owner, ada, "+44 20 7946 0958")
        _held(owner, other, "+442079460958", Handle.Platform.WHATSAPP)
        assert Party.objects.reconcile_same_numbers() == 1
        assert Party.objects.reconcile_same_as() == 0

        # A second source claims the card's number for the other contact: one address, two sources.
        Party.objects.propose_claimed_handle_as_system(other, card, evidence=card, reason="tests.claim")
        assert Party.objects.reconcile_same_as() == 1
        assert Party.objects.reconcile_same_numbers() == 0

    same_as = str(to_subject_ref(Party.objects.rule_source("same_as")))
    pair = Party.same_as.model._base_manager.get()
    current = pair.statements.model._base_manager.filter(subject=pair, superseded__isnull=True)
    assert {(row.asserted_by == same_as, row.status) for row in current} == {(True, "asserted"), (False, "withdrawn")}
    assert _review(owner) == [frozenset((ada.pk, other.pk))]
