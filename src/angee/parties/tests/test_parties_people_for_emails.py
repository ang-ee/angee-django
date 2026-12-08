"""Who an email address names: ``PartyManager.people_for_emails``, its bases, and what is nobody's answer."""

from __future__ import annotations

from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import system_context

from angee.parties.managers import EmailBasis, EmailHolder

Handle = apps.get_model("parties", "Handle")
Organization = apps.get_model("parties", "Organization")
Party = apps.get_model("parties", "Party")
Person = apps.get_model("parties", "Person")

pytestmark = pytest.mark.django_db


@pytest.fixture
def owner(db: None) -> Any:
    del db
    with system_context(reason="tests.people_for_emails.owner"):
        user = get_user_model().objects.create_user(audience="member", username="email-owner")
    with system_context(reason="tests.people_for_emails"):
        yield user


def _person(owner: Any, name: str) -> Any:
    return Person.objects.create(display_name=name, created_by=owner)


def _holds(party: Any, value: str, owner: Any, *, confidence: float = 1.0) -> Any:
    """State ``value`` as ``party``'s by a matching rule: at full confidence it resolves the handle, below it claims."""

    handle = Handle.objects.upsert(platform="email", value=value, created_by_id=owner.pk)
    rule = Party.objects.rule_source("display_name")
    Party.objects.assert_handle(party, handle, asserted_by=rule, confidence=confidence)
    handle.refresh_from_db()
    return handle


def _answer(*emails: str) -> list[tuple[str, Any, EmailBasis, Any]]:
    return [
        (holder.email, holder.person.pk, holder.basis, holder.handle.pk if holder.handle else None)
        for holder in Party.objects.people_for_emails(emails)
    ]


def test_the_person_holding_an_address_answers_any_spelling_of_it(owner: Any) -> None:
    """Handles compare by their normalized value, so the row another spelling made still answers."""

    ada = _person(owner, "Ada Example")
    handle = _holds(ada, "Ada.Example@Example.COM", owner)
    assert handle.party_id == ada.pk

    assert _answer("ada.example@example.com") == [("ada.example@example.com", ada.pk, EmailBasis.HELD, handle.pk)]
    assert Party.objects.people_for_emails(["ada.example@example.com"]) == [
        EmailHolder("ada.example@example.com", Person._base_manager.get(pk=ada.pk), EmailBasis.HELD, handle)
    ]


def test_an_account_answers_its_own_person(owner: Any) -> None:
    grace = get_user_model().objects.create_user(audience="member", username="grace-account", email="grace@example.com")
    person = Party.objects.for_user(grace)

    assert _answer("Grace@Example.com") == [("Grace@Example.com", person.pk, EmailBasis.ACCOUNT, None)]
    # The account's person also holding the address names them on both bases.
    handle = _holds(Party._base_manager.get(pk=person.pk), "grace@example.com", owner)
    assert _answer("grace@example.com") == [
        ("grace@example.com", person.pk, EmailBasis.ACCOUNT, handle.pk),
        ("grace@example.com", person.pk, EmailBasis.HELD, handle.pk),
    ]


def test_an_account_without_a_person_answers_nobody_and_the_lookup_creates_none(owner: Any) -> None:
    """The verb reads and never writes: a caller that needs the account's person asks for it itself."""

    get_user_model().objects.create_user(audience="member", username="grace-account", email="grace@example.com")
    people = Person._base_manager.count()

    assert _answer("grace@example.com") == []
    assert Person._base_manager.count() == people


def test_one_claimant_answers_a_held_by_nobody_address_and_two_answer_nobody(owner: Any) -> None:
    """A claim below the review threshold resolves no handle; its one claimant is the answer, two decide nothing."""

    ada, grace = _person(owner, "Ada Example"), _person(owner, "Grace Example")
    handle = _holds(ada, "family@example.com", owner, confidence=0.4)
    assert handle.party_id is None

    assert _answer("family@example.com") == [("family@example.com", ada.pk, EmailBasis.CLAIM, handle.pk)]
    _holds(grace, "family@example.com", owner, confidence=0.4)
    assert _answer("family@example.com") == []


def test_a_trashed_person_an_organization_and_a_merged_away_row_are_nobodys_answer(owner: Any) -> None:
    trashed = _person(owner, "Trashed Example")
    _holds(trashed, "trashed@example.com", owner)
    trashed.trash(reason="Removed by its holder")
    company = Organization.objects.create(display_name="Example Ltd", created_by=owner)
    _holds(company, "info@example.com", owner)
    retired, survivor = _person(owner, "Ada Old"), _person(owner, "Ada New")
    handle = _holds(retired, "ada@example.com", owner)
    Party._base_manager.filter(pk=retired.pk).update(merged_into=survivor)

    assert _answer("trashed@example.com", "info@example.com") == []
    # A merged-away holder answers through its survivor.
    assert _answer("ada@example.com") == [("ada@example.com", survivor.pk, EmailBasis.HELD, handle.pk)]


def test_a_holder_that_is_no_live_person_leaves_the_claims_to_answer(owner: Any) -> None:
    """An organization's or a trashed person's address names its one claimant; two claimants name nobody.

    That is how a person minted earlier for such an address is found again. A
    live person holding an alias of it (a Gmail dot, a handle of its own) holds the address.
    """

    company = Organization.objects.create(display_name="Example Ltd", created_by=owner)
    handle = _holds(company, "info.example@gmail.com", owner)
    assert handle.party_id == company.pk
    ada, grace = _person(owner, "Ada Example"), _person(owner, "Grace Example")
    _holds(ada, "info.example@gmail.com", owner, confidence=0.4)
    trashed = _person(owner, "Trashed Example")
    old = _holds(trashed, "old@example.com", owner)
    trashed.trash(reason="Removed by its holder")
    _holds(ada, "old@example.com", owner, confidence=0.4)

    assert _answer("info.example@gmail.com", "old@example.com") == [
        ("info.example@gmail.com", ada.pk, EmailBasis.CLAIM, handle.pk),
        ("old@example.com", ada.pk, EmailBasis.CLAIM, old.pk),
    ]
    _holds(grace, "info.example@gmail.com", owner, confidence=0.4)
    assert _answer("info.example@gmail.com") == []
    spelling = _holds(grace, "infoexample@gmail.com", owner)
    assert spelling.pk != handle.pk and spelling.party_id == grace.pk
    assert _answer("info.example@gmail.com") == [("info.example@gmail.com", grace.pk, EmailBasis.HELD, spelling.pk)]


def test_a_live_person_stating_another_letter_case_of_an_organizations_address_takes_its_one_handle(
    owner: Any,
) -> None:
    """Another letter case is the organization's own handle: the person's statement lands on that row.

    Who answers is then who holds that row, the winner of its statements by
    ``PartyStatement.sort_key`` (here the person's, stated later at the same rank and confidence), as for the exact
    spelling.
    """

    company = Organization.objects.create(display_name="Example Ltd", created_by=owner)
    handle = _holds(company, "info@example.com", owner)
    grace = _person(owner, "Grace Example")
    landed = _holds(grace, "INFO@example.com", owner)

    assert landed.pk == handle.pk and landed.value == "info@example.com"
    assert _answer("info@example.com") == [("info@example.com", grace.pk, EmailBasis.HELD, handle.pk)]


def test_the_answer_keeps_the_callers_preference_order_and_reads_any_batch_in_bounded_queries(owner: Any) -> None:
    people = [_person(owner, f"Person {index}") for index in range(5)]
    for index, person in enumerate(people):
        _holds(person, f"person{index}@example.com", owner)
    _holds(people[0], "weak@example.com", owner, confidence=0.4)

    assert [person for _email, person, _basis, _handle in _answer("person3@example.com", "person1@example.com")] == [
        people[3].pk,
        people[1].pk,
    ]
    with CaptureQueriesContext(connection) as one:
        Party.objects.people_for_emails(["person0@example.com"])
    with CaptureQueriesContext(connection) as many:
        answer = Party.objects.people_for_emails(
            [*(f"person{index}@example.com" for index in range(5)), "weak@example.com", "nobody@example.com"]
        )
    assert len(answer) == 6
    assert len(many.captured_queries) == len(one.captured_queries)
