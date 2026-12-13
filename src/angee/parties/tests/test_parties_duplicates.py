"""A person's batch merge of duplicate sets: the certain pairs of the review, and a selection from a list."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import OperationalError, connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rebac import RelationshipTuple, actor_context, system_context, to_object_ref, to_subject_ref, write_relationships

from angee.iam.testing import create_user
from angee.parties.tests.test_parties_same_as import _address, _kept_separate, _pairs, _reconcile

Circle = apps.get_model("parties", "Circle")
CircleMember = apps.get_model("parties", "CircleMember")
Handle = apps.get_model("parties", "Handle")
Organization = apps.get_model("parties", "Organization")
Party = apps.get_model("parties", "Party")
Person = apps.get_model("parties", "Person")
Relationship = apps.get_model("parties", "Relationship")
RelationshipKind = apps.get_model("parties", "RelationshipKind")


def _people(owner: Any, *names: str, value: str = "zoe@example.com") -> list[Any]:
    """People ``owner`` owns, oldest first, on one address: the first states it, each other's source claims it."""

    handle = _address(owner, value)
    with system_context(reason="duplicates people"):
        people = [Person._base_manager.create(display_name=name, created_by=owner) for name in names]
        Party.objects.assert_handle(people[0], handle, asserted_by=owner)
        for person in people[1:]:
            Party.objects.propose_claimed_handle_as_system(person, handle, evidence=handle, reason="tests.claim")
    return people


def _merge(actor: Any, *sets: list[Any], certain: bool = False) -> list[tuple[str, Any, str]]:
    outcomes = Party.objects.merge_duplicates(
        actor=actor, sets=[[party.public_id for party in members] for members in sets], certain=certain,
    )
    return [(str(row.outcome), row.survivor.pk if row.survivor else None, row.reason) for row in outcomes]


def _certain(actor: Any) -> list[tuple[set[Any], Any]]:
    return [
        ({pair.left.pk, pair.right.pk}, pair.survivor.pk)
        for pair in Party.objects.certain_same_as_pairs(actor=actor)
    ]


def _merge_certain(actor: Any) -> list[tuple[str, Any, str]]:
    pairs = Party.objects.certain_same_as_pairs(actor=actor)
    return _merge(actor, *([pair.left, pair.right] for pair in pairs), certain=True)


def _merged_into(*parties: Any) -> list[Any]:
    with system_context(reason="duplicates readback"):
        return [Party._base_manager.get(pk=party.pk).merged_into_id for party in parties]


def _person_choices(owner: Any, survivor: Any) -> list[str]:
    """The aspects the batch recorded as ``owner``'s own choice on ``survivor``'s values."""

    with system_context(reason="duplicates readback"):
        return sorted(
            row.aspect
            for statements in (Party.statements, Person.statements)
            for row in statements.model._base_manager.filter(
                subject_id=survivor.pk, rank="preferred", asserted_by=str(to_subject_ref(owner)),
            )
        )


def test_a_certain_pair_merges_into_the_older_record_and_pins_nothing(db: None) -> None:
    """The person confirms the pair; what shows afterwards is the sources', no value is pinned as theirs."""

    del db
    owner = create_user("duplicates-certain")
    older, newer = _people(owner, "Zoë Example-Smith", "zoe example smith")
    assert _reconcile() == 1
    assert _certain(owner) == [({older.pk, newer.pk}, older.pk)]

    assert _merge_certain(owner) == [("merged", older.pk, "")]

    assert _merged_into(newer) == [older.pk]
    assert _person_choices(owner, older) == []
    with system_context(reason="duplicates readback"):
        assert Party._base_manager.get(pk=older.pk).display_name == "Zoë Example-Smith"
    assert _pairs() == []


SOURCE_CREATED = datetime(2019, 4, 2, 10, 30, tzinfo=UTC)
"""When an invented source says its record came into being."""


def _created_at(party: Any) -> Any:
    with system_context(reason="duplicates readback"):
        return Party._base_manager.get(pk=party.pk).created_at


def _versions(party: Any) -> int:
    with system_context(reason="duplicates readback"):
        return int(Person._base_manager.get(pk=party.pk).history.count())


def test_a_partys_creation_time_moves_only_earlier_and_a_move_that_moves_nothing_writes_nothing(db: None) -> None:
    del db
    owner = create_user("duplicates-backdate")
    (person,) = _people(owner, "Ada Example")
    inserted, versions = _created_at(person), _versions(person)

    with system_context(reason="duplicates backdate"):
        row = Party._base_manager.get(pk=person.pk)
        assert not row.backdate_creation(inserted + timedelta(days=1))
        assert not row.backdate_creation(timezone.now() + timedelta(days=30))
        assert not row.backdate_creation(None)
        assert (_created_at(person), _versions(person)) == (inserted, versions)

        assert row.backdate_creation(SOURCE_CREATED)
        assert not row.backdate_creation(SOURCE_CREATED)

    assert (_created_at(person), _versions(person)) == (SOURCE_CREATED, versions + 1)
    with system_context(reason="duplicates readback"):
        assert Party._base_manager.get(pk=person.pk).updated_at > inserted


def test_a_batch_keeps_the_record_its_sources_have_known_longest(db: None) -> None:
    """The record imported here last survives when its source says it came into being first."""

    del db
    owner = create_user("duplicates-source-oldest")
    imported_first, imported_last = _people(owner, "Zoë Example", "Zoe Example")
    with system_context(reason="duplicates a source's creation time"):
        Party._base_manager.get(pk=imported_last.pk).backdate_creation(SOURCE_CREATED)

    assert _merge(owner, [imported_first, imported_last]) == [("merged", imported_last.pk, "")]
    assert _merged_into(imported_first) == [imported_last.pk]


def test_a_survivor_a_person_chose_takes_the_earliest_creation_time_of_what_it_folds_in(db: None) -> None:
    del db
    owner = create_user("duplicates-hand-merge")
    older, younger = _people(owner, "Ada Example", "Ada Example")
    with system_context(reason="duplicates a source's creation time"):
        Party._base_manager.get(pk=older.pk).backdate_creation(SOURCE_CREATED)
    versions = _versions(younger)

    with actor_context(owner):
        Party.objects.get(pk=younger.pk).with_actor(owner).merge(records=[older.public_id])

    assert _merged_into(older) == [younger.pk]
    assert _created_at(younger) == SOURCE_CREATED
    with system_context(reason="duplicates readback"):
        moved = Person._base_manager.get(pk=younger.pk).history.filter(created_at=SOURCE_CREATED)
        assert moved.exists() and _versions(younger) > versions


def _organizations(owner: Any) -> list[Any]:
    handle = _address(owner, "office@example.com")
    with system_context(reason="duplicates organizations"):
        rows = [Organization._base_manager.create(display_name="Example Ltd", created_by=owner) for _ in range(2)]
        Party.objects.assert_handle(rows[0], handle, asserted_by=owner)
        Party.objects.propose_claimed_handle_as_system(rows[1], handle, evidence=handle, reason="tests.claim")
    return rows


def _an_account_person(owner: Any) -> list[Any]:
    handle = _address(owner, "zoe@example.com")
    with system_context(reason="duplicates an account's person"):
        person = Person.objects.for_user(owner)
        Party.objects.assert_handle(person, handle, asserted_by=owner)
        contact = Person._base_manager.create(display_name=person.display_name, created_by=owner)
        Party.objects.propose_claimed_handle_as_system(contact, handle, evidence=handle, reason="tests.claim")
    return [person, contact]


def _a_third_party_linked(owner: Any) -> list[Any]:
    older, newer, _third = _people(owner, "Zoë Example", "Zoe Example", "Zoe Example")
    return [older, newer]


@pytest.mark.parametrize(
    "arrange",
    [
        pytest.param(_organizations, id="not-people"),
        pytest.param(_an_account_person, id="an-accounts-own-person"),
        pytest.param(_a_third_party_linked, id="a-third-party-on-the-address"),
        pytest.param(lambda owner: _people(owner, "Zoë Example", "Zoe B. Example"), id="names-differ"),
        pytest.param(lambda owner: _people(owner, "Zoë Example", Party.PLACEHOLDER_NAME), id="a-name-missing"),
        pytest.param(lambda owner: _people(owner, "zoe@example.com", "Zoe@Example.com"), id="named-after-the-address"),
    ],
)
def test_a_pair_that_is_not_certain_is_not_listed_and_its_certain_merge_refuses(db: None, arrange: Any) -> None:
    del db
    owner = create_user("duplicates-not-certain")
    left, right = arrange(owner)
    _reconcile()
    assert frozenset({left.pk, right.pk}) in {frozenset(pair) for pair, _handles in _pairs()}

    assert _certain(owner) == []
    ((outcome, survivor, _reason),) = _merge(owner, [left, right], certain=True)
    assert (outcome, survivor) in {("not_certain", None), ("refused", None)}
    assert _merged_into(left, right) == [None, None]


def test_a_pair_that_stops_being_certain_after_the_list_is_reported_not_merged(db: None) -> None:
    del db
    owner = create_user("duplicates-stops-certain")
    older, newer = _people(owner, "Zoë Example", "Zoe Example")
    assert _reconcile() == 1
    listed = Party.objects.certain_same_as_pairs(actor=owner)
    with system_context(reason="duplicates a third party claims the address"):
        third = Person._base_manager.create(display_name="Zoe Example", created_by=owner)
        handle = Handle._base_manager.get(value="zoe@example.com")
        Party.objects.propose_claimed_handle_as_system(third, handle, evidence=handle, reason="tests.claim")

    assert _merge(owner, *([pair.left, pair.right] for pair in listed), certain=True) == [
        ("not_certain", None, "No longer a certain pair."),
    ]
    assert _merged_into(newer) == [None]


def test_a_set_of_three_folds_into_the_oldest_and_loses_no_value_unpinned(db: None) -> None:
    """The oldest survives; its values stand, an empty one takes the first merged record's that has one, unpinned."""

    del db
    owner = create_user("duplicates-three")
    oldest, middle, newest = _people(owner, "Ada Lovelace", "A. Lovelace", "Ada King")
    with system_context(reason="duplicates values on the records"):
        Person._base_manager.filter(pk=oldest.pk).update(nickname="Ada")
        Person._base_manager.filter(pk=middle.pk).update(nickname="Countess", given_name="Augusta", notes="Analyst")
        Person._base_manager.filter(pk=newest.pk).update(given_name="Ada", birthday=date(1815, 12, 10))

    assert _merge(owner, [newest, oldest, middle]) == [("merged", oldest.pk, "")]

    assert _merged_into(middle, newest) == [oldest.pk, oldest.pk]
    with system_context(reason="duplicates readback"):
        survivor = Person._base_manager.get(pk=oldest.pk)
        for statements in survivor.statement_managers():
            statements.resolve()
        survivor.refresh_from_db()
    assert (survivor.display_name, survivor.nickname, survivor.given_name, survivor.notes, survivor.birthday) == (
        "Ada Lovelace", "Ada", "Augusta", "Analyst", date(1815, 12, 10),
    )
    assert _person_choices(owner, oldest) == []


@pytest.mark.parametrize(
    ("arrange", "reason"),
    [
        pytest.param(
            _an_account_person, "An account's own person is merged by hand, on the compare page.", id="account",
        ),
        pytest.param(
            lambda owner: [*_organizations(owner), *_people(owner, "Example Ltd", value="ltd@example.com")],
            "Only people, or only organizations, merge together; a party of neither kind merges into either.",
            id="mixed-kinds",
        ),
    ],
)
def test_a_refused_set_leaves_its_records_and_the_next_set_still_merges(db: None, arrange: Any, reason: str) -> None:
    del db
    owner = create_user("duplicates-refused-set")
    refused = arrange(owner)
    older, newer = _people(owner, "Yan Example", "Yan Example", value="yan@example.com")

    assert _merge(owner, refused, [older, newer]) == [("refused", None, reason), ("merged", older.pk, "")]
    assert _merged_into(*refused[1:]) == [None] * len(refused[1:])


def test_a_set_holding_a_pair_a_person_kept_apart_refuses(db: None) -> None:
    """A batch never overrules a person's earlier decision, even between two records that are not the survivor."""

    del db
    owner = create_user("duplicates-kept-apart")
    oldest, middle, newest = _people(owner, "Zoë Example", "Zoe Example", "Zoe Example")
    _kept_separate(owner, middle, newest)

    assert _merge(owner, [oldest, middle, newest]) == [("refused", None, "A person kept two of these records apart.")]
    assert _merged_into(middle, newest) == [None, None]


def test_a_set_whose_member_changed_since_the_read_refuses_rather_than_shrinks(db: None) -> None:
    del db
    owner = create_user("duplicates-changed")
    oldest, middle, newest = _people(owner, "Zoë Example", "Zoe Example", "Zoe Example")
    with actor_context(owner):
        Party.objects.get(pk=oldest.pk).merge(records=[newest.public_id])

    assert _merge(owner, [oldest, middle, newest]) == [
        ("refused", None, "A record is trashed or already merged into another."),
    ]
    assert _merged_into(middle) == [None]


def test_the_owner_refuses_to_merge_a_person_with_an_organization(db: None) -> None:
    """Every merge entry refuses a mixed set, the compare page's included."""

    del db
    owner = create_user("duplicates-mixed-owner")
    with system_context(reason="duplicates mixed"):
        person = Person._base_manager.create(display_name="Example", created_by=owner)
        organization = Organization._base_manager.create(display_name="Example", created_by=owner)

    with actor_context(owner), pytest.raises(ValidationError, match="Only people, or only organizations"):
        Party.objects.get(pk=person.pk).merge(records=[organization.public_id])


def test_a_party_of_no_kind_merges_into_a_person_or_an_organization_and_adopts_its_kind(db: None) -> None:
    """A supplier a person named from a bill is a plain party: it folds into a person or an organization."""

    del db
    owner = create_user("duplicates-plain")
    with system_context(reason="duplicates plain parties"):
        person = Person._base_manager.create(display_name="Ada Example", created_by=owner)
        organization = Organization._base_manager.create(display_name="Example Ltd", created_by=owner)
        plain = [Party._base_manager.create(display_name=name, created_by=owner) for name in ("Ada", "Example")]
        introduced = Party._base_manager.create(display_name="Introduced", introduced_by=plain[1], created_by=owner)

    with actor_context(owner):
        Party.objects.get(pk=person.pk).merge(records=[plain[0].public_id])
        Party.objects.get(pk=organization.pk).merge(records=[plain[1].public_id])

    assert _merged_into(*plain) == [person.pk, organization.pk]
    with system_context(reason="duplicates readback"):
        assert Party._base_manager.get(pk=introduced.pk).introduced_by_id == organization.pk
        assert [Party._base_manager.get(pk=row.pk).concrete_kind for row in (person, organization)] == [
            "person", "organization",
        ]


def test_a_party_of_no_kind_takes_no_person_or_organization(db: None) -> None:
    """A survivor of no kind has no place for a person's or an organization's own facts."""

    del db
    owner = create_user("duplicates-plain-survivor")
    with system_context(reason="duplicates plain survivor"):
        plain = Party._base_manager.create(display_name="Example", created_by=owner)
        person = Person._base_manager.create(display_name="Example", created_by=owner)

    with actor_context(owner), pytest.raises(ValidationError, match="a party of neither kind merges into either"):
        Party.objects.get(pk=plain.pk).merge(records=[person.public_id])
    assert _merged_into(person) == [None]


def test_a_batch_set_with_a_party_of_no_kind_keeps_its_member_of_a_kind(db: None) -> None:
    """The older plain party adopts the organization's kind: the organization survives, though it is newer."""

    del db
    owner = create_user("duplicates-plain-batch")
    with system_context(reason="duplicates plain batch"):
        plain = Party._base_manager.create(display_name="Example Ltd", created_by=owner)
        organization = Organization._base_manager.create(display_name="Example Ltd", created_by=owner)
    assert _created_at(plain) <= _created_at(organization)

    assert _merge(owner, [plain, organization]) == [("merged", organization.pk, "")]
    assert _merged_into(plain) == [organization.pk]
    assert _created_at(organization) == _created_at(plain)


def _account(kind: str) -> Any:
    if kind == "person":
        return create_user("duplicates-person")
    if kind == "service":
        return get_user_model().objects.create_user(audience="member", username="duplicates-service", kind="service")
    with system_context(reason="duplicates an agent's account"):
        agent = apps.get_model("agents", "Agent").objects.create(
            name="Reviewer", owner=create_user("duplicates-agent-owner"), runtime_class="pydantic",
        )
    return agent.user


def _owned_people(account: Any) -> list[Any]:
    """Two people ``account`` owns, each claimed for one address by a source: a certain pair ``account`` reviews."""

    handle = _address(account, "zoe@example.com")
    with system_context(reason="duplicates an account's two people"):
        people = [
            Person._base_manager.create(display_name=name, created_by=account)
            for name in ("Zoë Example", "Zoe Example")
        ]
        for person in people:
            Party.objects.propose_claimed_handle_as_system(person, handle, evidence=handle, reason="tests.claim")
    return people


@pytest.mark.parametrize(
    "kind",
    [pytest.param("person", id="an-active-person"), pytest.param("service", id="a-service-account"),
     pytest.param("agent", id="an-agents-account")],
)
def test_only_a_person_manager_can_batch_merge(db: None, kind: str) -> None:
    """A batch confirms identity as a person; service and agent owners cannot confirm it."""

    del db
    account = _account(kind)
    older, newer = _owned_people(account)
    assert _reconcile() == 1

    assert bool(_certain(account)) is (kind == "person")
    outcomes = Person.objects.merge_duplicates(actor=account, sets=[[older.public_id, newer.public_id]])
    assert [(str(row.outcome), row.survivor.pk if row.survivor else None) for row in outcomes] == [
        ("merged", older.pk) if kind == "person" else ("refused", None),
    ]


def test_a_reader_who_may_not_change_the_records_merges_nothing(db: None) -> None:
    del db
    owner, reviewer = create_user("duplicates-writer"), create_user("duplicates-reader")
    older, newer = _people(owner, "Zoë Example", "Zoe Example")
    assert _reconcile() == 1
    with actor_context(owner):
        for record in Party.objects.filter(pk__in=(older.pk, newer.pk)):
            record.grant_record_access("viewer", reviewer)

    assert _certain(reviewer) == []
    assert _merge(reviewer, [older, newer]) == [
        ("refused", None, "Only a person managing every record may merge them in a batch."),
    ]


def refuse_merges(record: Any) -> str:
    """A merge guard an addon contributes to hold its records."""

    del record
    return "Held by a test addon."


def test_a_merge_the_owner_refuses_reports_its_reason(db: None) -> None:
    del db
    owner = create_user("duplicates-guarded")
    older, newer = _people(owner, "Zoë Example", "Zoe Example")

    with override_settings(ANGEE_MERGE_GUARDS=[f"{__name__}.refuse_merges"]):
        assert _merge(owner, [older, newer]) == [("refused", None, "Held by a test addon.")]


def _lock_conflict(sqlstate: str) -> OperationalError:
    cause = Exception("deadlock detected")
    cause.sqlstate = sqlstate  # type: ignore[attr-defined]  # the driver error psycopg raises carries its SQLSTATE
    error = OperationalError(str(cause))
    error.__cause__ = cause
    return error


def test_a_set_a_lock_conflict_stops_is_reported_and_the_next_set_still_merges(db: None) -> None:
    """A deadlock rolls back that set alone; the batch goes on."""

    del db
    owner = create_user("duplicates-stopped")
    first = _people(owner, "Zoë Example", "Zoe Example", value="zoe@example.com")
    second = _people(owner, "Yan Example", "yan example", value="yan@example.com")
    stopped: list[str] = []

    def deadlock_once(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        if not stopped and sql.lstrip().upper().startswith("UPDATE") and '"merged_into_id"' in sql:
            stopped.append(sql)
            raise _lock_conflict("40P01")
        return execute(sql, params, many, context)

    with connection.execute_wrapper(deadlock_once):
        outcomes = _merge(owner, first, second)

    assert [outcome for outcome, _survivor, _reason in outcomes] == ["stopped", "merged"]
    assert _merged_into(first[1], second[1]) == [None, second[0].pk]


def test_a_set_the_database_fails_is_its_own_outcome_and_the_next_set_still_merges(
    db: None, caplog: pytest.LogCaptureFixture,
) -> None:
    """Any other database failure (here a statement timeout) rolls that set back and reports it; the batch goes on."""

    del db
    owner = create_user("duplicates-failed")
    first = _people(owner, "Zoë Example", "Zoe Example", value="zoe@example.com")
    second = _people(owner, "Yan Example", "yan example", value="yan@example.com")
    failed: list[str] = []

    def time_out_once(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        if not failed and sql.lstrip().upper().startswith("UPDATE") and '"merged_into_id"' in sql:
            failed.append(sql)
            raise _lock_conflict("57014")
        return execute(sql, params, many, context)

    with connection.execute_wrapper(time_out_once), caplog.at_level("ERROR", logger="angee.parties.managers"):
        outcomes = _merge(owner, first, second)

    assert outcomes[0] == ("failed", None, Party.objects.FAILED_REASON)
    assert [outcome for outcome, _survivor, _reason in outcomes] == ["failed", "merged"]
    assert _merged_into(first[1], second[1]) == [None, second[0].pk]
    # The reason is for the person; the error itself is for an operator, in the log.
    assert "deadlock detected" not in outcomes[0][2]
    assert any(record.exc_info for record in caplog.records)


def test_a_batch_takes_at_most_fifty_sets_and_a_set_at_most_ten_records(db: None) -> None:
    del db
    owner = create_user("duplicates-caps")
    assert (Party.objects.BATCH_SETS, Party.objects.SET_MEMBERS) == (50, 10)
    with pytest.raises(ValidationError, match="at most 50"):
        Party.objects.merge_duplicates(actor=owner, sets=[["a", "b"]] * 51)
    many = _people(owner, *(f"Zoe Example {index}" for index in range(11)))

    assert _merge(owner, many) == [("refused", None, "Choose two to 10 records to merge as one.")]


def test_the_dialog_read_shows_disagreements_in_a_fixed_number_of_queries(db: None) -> None:
    """Each set's disagreeing fields, with what will show; the read costs the same for one set as for five."""

    del db
    owner = create_user("duplicates-preview")
    sets = [_people(owner, f"Zoë Example {index}", f"Zoe Example {index}", value=f"z{index}@example.com")
            for index in range(5)]

    def read(count: int) -> tuple[int, Any]:
        with CaptureQueriesContext(connection) as queries:
            previews = Party.objects.preview_duplicates(
                actor=owner, sets=[[party.public_id for party in members] for members in sets[:count]],
            )
        return len(queries.captured_queries), previews

    one, _previews = read(1)
    five, previews = read(5)
    assert one == five
    first = previews[0]
    assert (first.outcome, first.survivor.pk) == (None, sets[0][0].pk)
    assert [(row.field, row.values, row.shown) for row in first.disagreements] == [
        ("display_name", ("Zoë Example 0", "Zoe Example 0"), "Zoë Example 0"),
    ]


# The person's fields each ``read__<field>`` gate hides from a reader without ``read_private``, with two values each.
# A nickname is identity, read with the person like the name parts, so it is not one of them.
PRIVATE_FIELDS = {
    "birthday": (date(1990, 1, 2), date(1985, 3, 4)),
    "anniversary": (date(2010, 6, 1), date(2012, 7, 2)),
    "notes": ("Met at the fair.", "Supplier contact."),
    "first_met_note": ("At the fair", "On a call"),
}


def _private_pair(owner: Any, viewer: Any) -> list[Any]:
    """Two people ``owner`` owns that differ in every private field and in a public one; ``viewer`` reads them."""

    pair = _people(owner, "Zoe Example", "Zoe Example", value="private@example.com")
    with system_context(reason="duplicates private values"):
        for index, person in enumerate(pair):
            Person._base_manager.filter(pk=person.pk).update(
                given_name=("Zoe", "Zoey")[index], **{field: values[index] for field, values in PRIVATE_FIELDS.items()},
            )
    with actor_context(owner):
        for party in Party.objects.filter(pk__in=[person.pk for person in pair]):
            party.grant_record_access("viewer", viewer)
    return pair


def _direct_read(viewer: Any, person: Any) -> dict[str, Any]:
    """What ``viewer`` reads of ``person`` through the schema's own record read."""

    from angee.graphql.testing.documents import execute_schema, result_data
    from angee.parties.tests.test_parties_graphql import _schema

    fields = " ".join(["given_name", *PRIVATE_FIELDS])
    query = f"query($id: String!) {{ people_by_pk(id: $id) {{ {fields} }} }}"
    return result_data(execute_schema(_schema("console"), query, {"id": person.sqid}, user=viewer))["people_by_pk"]


def test_a_party_editor_reads_private_values_but_cannot_merge(db: None) -> None:
    """An editor reads private fields through the party but needs manage to preview a merge."""

    del db
    from angee.graphql.testing.documents import execute_schema, result_data
    from angee.parties.tests.test_parties_graphql import _schema

    owner, editor = create_user("duplicates-gate-owner"), create_user("duplicates-gate-editor")
    pair = _private_pair(owner, editor)
    with system_context(reason="duplicates party editor"):
        write_relationships([
            RelationshipTuple(
                resource=to_object_ref(Party._base_manager.get(pk=person.pk)), relation="editor",
                subject=to_subject_ref(editor),
            )
            for person in pair
        ])

    (preview,) = Party.objects.preview_duplicates(actor=editor, sets=[[person.public_id for person in pair]])

    person_read = _direct_read(editor, pair[0])
    party_read = result_data(execute_schema(
        _schema("console"), "query($id: String!) { parties_by_pk(id: $id) { notes first_met_note } }",
        {"id": pair[0].sqid}, user=editor,
    ))["parties_by_pk"]
    party_columns = {"notes", "first_met_note"}
    hidden = {field for field in PRIVATE_FIELDS.keys() - party_columns if person_read[field] is None}
    hidden |= {field for field in party_columns if party_read[field] is None}
    assert hidden == set()
    assert str(preview.outcome) == "refused"
    assert preview.disagreements == ()
    (owned,) = Party.objects.preview_duplicates(actor=owner, sets=[[person.public_id for person in pair]])
    assert {row.field for row in owned.disagreements} == {"given_name", *PRIVATE_FIELDS}


def test_a_refused_set_discloses_no_value_of_its_members(db: None) -> None:
    """An identity reader may not merge these records, so the preview shows nothing of their values."""

    del db
    from angee.graphql.testing.documents import execute_schema, result_data
    from angee.parties.tests.test_parties_graphql import _schema

    owner, viewer = create_user("duplicates-refused-owner"), create_user("duplicates-refused-viewer")
    pair = _private_pair(owner, viewer)

    (preview,) = Party.objects.preview_duplicates(actor=viewer, sets=[[person.public_id for person in pair]])
    document = """query($sets: [[ID!]!]!) {
      duplicate_set_previews(sets: $sets) { outcome members { id first_met_note } disagreements { field values } }
    }"""
    (row,) = result_data(execute_schema(_schema("console"), document, {"sets": [[p.sqid for p in pair]]}, user=viewer))[
        "duplicate_set_previews"
    ]

    assert (preview.outcome, preview.disagreements) == ("refused", ())
    assert (row["outcome"], row["disagreements"]) == ("REFUSED", [])
    assert [member["first_met_note"] for member in row["members"]] == [None, None]


def test_an_oversized_or_unreadable_set_is_refused_before_anything_is_locked(
    db: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Any signed-in account may name any public ids: size and readability are checked before a lock is taken."""

    del db
    owner, stranger = create_user("duplicates-prelock-owner"), create_user("duplicates-prelock-stranger")
    many = _people(owner, *(f"Zoe Example {index}" for index in range(30)), value="prelock@example.com")
    locked: list[int] = []
    original = Party.lock_merge_records.__func__  # type: ignore[attr-defined]

    def spy(cls: Any, records: Any) -> None:
        locked.append(len(records))
        original(cls, records)

    monkeypatch.setattr(Party, "lock_merge_records", classmethod(spy))

    assert _merge(owner, many) == [("refused", None, "Choose two to 10 records to merge as one.")]
    assert _merge(stranger, many[:10]) == [("refused", None, "A record is gone or you may not read it.")]
    assert locked == []
    assert [outcome for outcome, _survivor, _reason in _merge(owner, many[:2])] == ["merged"]
    # The set that passes locks its two records (the verb's pass, then the merge's own, already held).
    assert locked and set(locked) == {2}


def test_certain_pairs_come_in_batches_each_after_the_last(db: None) -> None:
    """The batch after a cursor starts past the last pair of the previous batch: every certain pair, once."""

    del db
    owner = create_user("duplicates-batches")
    made = [
        frozenset(person.pk for person in _people(owner, f"Zoe Example {index}", f"Zoe Example {index}",
                                                   value=f"batch{index}@example.com"))
        for index in range(5)
    ]
    _reconcile()

    batches, after = [], None
    while batch := Party.objects.certain_same_as_pairs(actor=owner, limit=2, after=after):
        batches.append([frozenset({pair.left.pk, pair.right.pk}) for pair in batch])
        after = batch[-1].id

    assert [len(batch) for batch in batches] == [2, 2, 1]
    assert sorted(pair for batch in batches for pair in batch) == sorted(made)


def test_the_review_counts_say_how_many_pairs_and_how_many_certain_the_reader_may_review(db: None) -> None:
    """Totals for the Review page, scoped as its reads are: every reviewable pair, and the certain among them."""

    del db
    from angee.graphql.testing.documents import execute_schema, result_data
    from angee.parties.tests.test_parties_graphql import _schema

    owner, other = create_user("duplicates-counts"), create_user("duplicates-counts-other")
    for index in range(3):
        _people(owner, f"Zoe Example {index}", f"Zoe Example {index}", value=f"sure{index}@example.com")
    for index in range(2):
        _people(owner, f"Zoe Example {index}", f"Zoe B. Example {index}", value=f"unsure{index}@example.com")
    # A pair whose cited address the reader cannot read is no pair of theirs to review.
    handle = _address(other, "concealed@example.com")
    with system_context(reason="duplicates concealed pair"):
        hidden = [Person._base_manager.create(display_name="Zoe Hidden", created_by=other) for _ in range(2)]
        Party.objects.assert_handle(hidden[0], handle, asserted_by=other)
        Party.objects.propose_claimed_handle_as_system(hidden[1], handle, evidence=handle, reason="tests.claim")
    _reconcile()

    counts = Party.objects.same_as_review_counts(actor=owner)
    document = "query { same_as_pair_counts { pairs certain } }"
    schema = result_data(execute_schema(_schema("console"), document, user=owner))["same_as_pair_counts"]

    assert (counts.pairs, counts.certain) == (5, 3)
    assert schema == {"pairs": 5, "certain": 3}


def _renamed(owner: Any, pair: list[Any]) -> None:
    del owner
    with system_context(reason="duplicates digest rename"):
        Person._base_manager.filter(pk=pair[1].pk).update(display_name="Zoe Renamed")


def _readdressed(owner: Any, pair: list[Any]) -> None:
    del owner, pair
    with system_context(reason="duplicates digest readdress"):
        handle = Handle._base_manager.get(value="digest@example.com")
        Handle.objects.reidentify(handle, expected_value=handle.value, value="moved@example.com")


def _restated(owner: Any, pair: list[Any]) -> None:
    with system_context(reason="duplicates digest restate"):
        handle = Handle._base_manager.get(value="digest@example.com")
        Party.objects.assert_handle(pair[1], handle, asserted_by=owner)


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(_renamed, id="a-name"),
        pytest.param(_readdressed, id="a-handle"),
        pytest.param(_restated, id="a-source"),
    ],
)
def test_a_set_whose_shown_facts_changed_since_the_preview_is_refused(db: None, change: Any) -> None:
    """The mutation echoes each set's digest of what the dialog showed; a changed set asks the person to look again."""

    del db
    owner = create_user("duplicates-digest-changed")
    pair = _people(owner, "Zoe Example", "Zoe Example", value="digest@example.com")
    ids = [[person.public_id for person in pair]]
    (preview,) = Party.objects.preview_duplicates(actor=owner, sets=ids)

    change(owner, pair)
    (outcome,) = Party.objects.merge_duplicates(actor=owner, sets=ids, digests=[preview.digest])

    assert (str(outcome.outcome), outcome.reason) == ("refused", Party.objects.CHANGED_REASON)
    assert _merged_into(pair[1]) == [None]


def test_an_unchanged_set_merges_with_the_digest_of_its_preview(db: None) -> None:
    del db
    owner = create_user("duplicates-digest-same")
    pair = _people(owner, "Zoe Example", "Zoe Example", value="digest@example.com")
    ids = [[person.public_id for person in pair]]
    (preview,) = Party.objects.preview_duplicates(actor=owner, sets=ids)
    (again,) = Party.objects.preview_duplicates(actor=owner, sets=ids)

    (outcome,) = Party.objects.merge_duplicates(actor=owner, sets=ids, digests=[preview.digest])

    assert preview.digest and preview.digest == again.digest
    assert str(outcome.outcome) == "merged"
    assert _merged_into(pair[1]) == [pair[0].pk]


PINNED_KEY = "angee-parties-pinned-digest-key"
PINNED_BASIS = {
    "name": "Ada Example",
    "address": [{"street": "1 Example Road", "locality": "Exampleton", "country": "GB"}],
    "handles": [{"id": "hdl_1", "platform": "email", "value": "ada@example.com", "status": "asserted"}],
}
# IdentityBasis.facts_hash of PINNED_BASIS under PINNED_KEY, computed by running the IdentityBasis class of the
# commit before the digest function was shared (5247a71d): a review issued before it still matches after it.
PINNED_IDENTITY_DIGEST = "f440c984d5c797c47ddad240250e7a665b422f0ebc6918971fb208dee470b192"


@override_settings(SECRET_KEY=PINNED_KEY)
def test_an_identity_digest_issued_before_the_shared_digest_function_still_matches() -> None:
    from angee.parties.managers import IdentityBasis

    assert IdentityBasis(party=None, current={}, complete=PINNED_BASIS).facts_hash == PINNED_IDENTITY_DIGEST


@override_settings(SECRET_KEY=PINNED_KEY)
def test_an_identity_digest_and_a_duplicate_set_digest_never_stand_for_each_other(db: None) -> None:
    """Each purpose keys its own digest: over the same facts they differ, and each is refused where the other is due."""

    del db
    from angee.parties.managers import DUPLICATE_SET_DIGEST, IDENTITY_BASIS_DIGEST, keyed_facts_digest

    assert keyed_facts_digest(IDENTITY_BASIS_DIGEST, PINNED_BASIS) == PINNED_IDENTITY_DIGEST
    assert keyed_facts_digest(DUPLICATE_SET_DIGEST, PINNED_BASIS) != PINNED_IDENTITY_DIGEST
    owner = create_user("duplicates-digest-purposes")
    pair = _people(owner, "Zoe Example", "Zoe Example", value="purpose@example.com")
    ids = [[person.public_id for person in pair]]
    (preview,) = Party.objects.preview_duplicates(actor=owner, sets=ids)
    identity = Party.objects.identity_basis(pair[0].public_id, actor=owner)
    keep = {"name_action": "keep", "address_action": "keep", "handle_action": "keep"}

    with actor_context(owner):
        replayed, _results = pair[0].with_actor(owner).apply_identity(
            expected_facts_hash=preview.digest, proposed={"name": "Zoe Example"}, choices=keep,
        )
    (outcome,) = Party.objects.merge_duplicates(actor=owner, sets=ids, digests=[identity.facts_hash])
    with actor_context(owner):
        matched, _results = pair[0].with_actor(owner).apply_identity(
            expected_facts_hash=identity.facts_hash, proposed={"name": "Zoe Example"}, choices=keep,
        )

    assert replayed == "conflict"
    assert (str(outcome.outcome), outcome.reason) == ("refused", Party.objects.CHANGED_REASON)
    assert matched != "conflict"


def _set_with(owner: Any, field: str, *values: Any, tag: str = "") -> list[Any]:
    """A set of people with one name, each stating ``values`` (``""`` or ``None``: left empty) for ``field``."""

    members = _people(owner, *("Zoe Example" for _ in values), value=f"{field}{tag}-{len(values)}@example.com")
    with system_context(reason="duplicates one-sided values"):
        for member, value in zip(members, values, strict=True):
            Person._base_manager.filter(pk=member.pk).update(**{field: value})
    return members


def _preview_of(actor: Any, members: list[Any]) -> Any:
    (preview,) = Party.objects.preview_duplicates(actor=actor, sets=[[member.public_id for member in members]])
    return preview


def _fields(rows: Any) -> dict[str, tuple[Any, ...]]:
    return {row.field: row.values for row in rows}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("notes", "Met at the fair.", id="a-party-field"),
        pytest.param("nickname", "Zo", id="a-person-field"),
    ],
)
def test_a_field_only_one_member_states_is_a_fill_and_no_disagreement(db: None, field: str, value: str) -> None:
    """Nothing is chosen and nothing is lost: the merge fills the survivor's empty field (``Party.merge_values``)."""

    del db
    owner = create_user(f"duplicates-one-sided-{field}")
    for tag, values in (("-survivor-empty", ("", value)), ("-other-empty", (value, ""))):
        preview = _preview_of(owner, _set_with(owner, field, *values, tag=tag))
        assert (preview.outcome, preview.disagreements) == (None, ())
        assert _fields(preview.fills) == {field: tuple(item or None for item in values)}


def test_two_stated_values_are_a_disagreement_that_keeps_every_members_value(db: None) -> None:
    del db
    owner = create_user("duplicates-two-stated")
    preview = _preview_of(owner, _set_with(owner, "nickname", "Zo", "Zed", ""))

    assert (_fields(preview.disagreements), preview.fills) == ({"nickname": ("Zo", "Zed", None)}, ())


def test_two_members_stating_one_value_and_a_third_leaving_it_empty_is_a_fill(db: None) -> None:
    del db
    owner = create_user("duplicates-one-value-and-empty")
    preview = _preview_of(owner, _set_with(owner, "nickname", "Zo", "Zo", ""))

    assert (preview.disagreements, _fields(preview.fills)) == ((), {"nickname": ("Zo", "Zo", None)})


def test_an_editor_without_merge_permission_is_offered_no_fills_or_disagreements(db: None) -> None:
    """A party editor can read private fields but may not preview a merge without manage."""

    del db
    owner, editor = create_user("duplicates-hidden-fill-owner"), create_user("duplicates-hidden-fill-editor")
    members = _set_with(owner, "birthday", date(1990, 1, 2), None)
    with system_context(reason="duplicates party editor"):
        write_relationships([
            RelationshipTuple(
                resource=to_object_ref(Party._base_manager.get(pk=member.pk)), relation="editor",
                subject=to_subject_ref(editor),
            )
            for member in members
        ])

    seen, owned = _preview_of(editor, members), _preview_of(owner, members)

    assert (str(seen.outcome), seen.disagreements, seen.fills) == ("refused", (), ())
    assert _fields(owned.fills) == {"birthday": ("1990-01-02", None)}


def test_the_digest_changes_when_a_fill_appears_or_changes(db: None) -> None:
    del db
    owner = create_user("duplicates-fill-digest")
    members = _set_with(owner, "nickname", "", "")
    plain = _preview_of(owner, members).digest

    def nickname(value: str) -> str:
        with system_context(reason="duplicates fill digest"):
            Person._base_manager.filter(pk=members[1].pk).update(nickname=value)
        return _preview_of(owner, members).digest

    appeared = nickname("Zo")
    changed = nickname("Zed")

    assert len({plain, appeared, changed}) == 3


def test_the_review_counts_stop_at_their_cap_and_say_so(db: None) -> None:
    """Exact in the rows' scope up to the cap, and say so past it; a reader who may not merge has no certain pair."""

    del db
    from angee.graphql.testing.documents import execute_schema, result_data
    from angee.parties.tests.test_parties_graphql import _schema

    owner, viewer = create_user("duplicates-counts-cap"), create_user("duplicates-counts-cap-viewer")
    parties = []
    for index in range(4):
        parties.extend(_people(owner, f"Zoe Example {index}", f"Zoe Example {index}", value=f"cap{index}@example.com"))
    _reconcile()
    with actor_context(owner):
        for party in Party.objects.filter(pk__in=[party.pk for party in parties]):
            party.grant_record_access("viewer", viewer)

    capped = Party.objects.same_as_review_counts(actor=owner, cap=3)
    exact = Party.objects.same_as_review_counts(actor=owner)
    document = "query { same_as_pair_counts { pairs certain capped } }"
    schema = result_data(execute_schema(_schema("console"), document, user=owner))["same_as_pair_counts"]

    assert tuple(capped) == (3, 3, True)
    assert tuple(exact) == (4, 4, False)
    assert schema == {"pairs": 4, "certain": 4, "capped": False}
    assert Party.objects.same_as_review_counts(actor=viewer).certain == 0



def test_a_grouping_text_field_has_a_row_whether_or_not_its_members_differ(db: None) -> None:
    """The members' values of a field the list grouped by, for a text merge field only; never a value sent."""

    del db
    owner = create_user("duplicates-grouping-rows")
    members = _set_with(owner, "family_name", "Clarke", "Clarke", tag="-grouped")
    ids = [[member.public_id for member in members]]

    (grouped,) = Party.objects.preview_duplicates(
        actor=owner, sets=ids, groupings=[["family_name", "birthday", "domain", "circle"]],
    )
    (plain,) = Party.objects.preview_duplicates(actor=owner, sets=ids)

    assert _fields(grouped.grouping) == {"family_name": ("Clarke", "Clarke")}
    assert (grouped.disagreements, grouped.fills, plain.grouping) == ((), (), ())
    assert grouped.digest != plain.digest


def test_the_merge_judges_a_grouped_set_with_the_previews_groupings(db: None) -> None:
    del db
    owner = create_user("duplicates-grouping-merge")
    members = _set_with(owner, "family_name", "Clarke", "Clarke", tag="-merged")
    ids = [[member.public_id for member in members]]
    groupings = [["family_name"]]
    (preview,) = Party.objects.preview_duplicates(actor=owner, sets=ids, groupings=groupings)

    with pytest.raises(ValidationError, match="grouping fields"):
        Party.objects.merge_duplicates(actor=owner, sets=ids, digests=[preview.digest], groupings=[])
    (outcome,) = Party.objects.merge_duplicates(actor=owner, sets=ids, digests=[preview.digest], groupings=groupings)

    assert str(outcome.outcome) == "merged"


def _sent_parties(sent: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return sorted((event["model"], event["id"]) for event in sent)


def test_a_batch_publishes_each_merged_record_once_after_its_sets(
    db: None, django_capture_on_commit_callbacks: Any,
) -> None:
    """Changes are muted while the request's sets merge; then each record of a merged set is published once."""

    del db
    from angee.graphql.testing import capture_broadcasts

    owner = create_user("duplicates-batch-broadcast")
    sets = [_people(owner, f"Zoe Example {i}", f"Zoe Example {i}", value=f"cast{i}@example.com") for i in range(3)]

    with capture_broadcasts() as sent, django_capture_on_commit_callbacks(execute=True):
        outcomes = _merge(owner, *sets)

    assert [outcome for outcome, _survivor, _reason in outcomes] == ["merged"] * 3
    assert _sent_parties(sent) == sorted(("parties.Party", person.public_id) for members in sets for person in members)


def _loser_with_many_rows(owner: Any, count: int) -> list[Any]:
    """A pair whose newer record holds ``count`` handles, circle memberships and relationships of its own."""

    pair = _people(owner, "Zoe Many", "Zoe Many", value="many@example.com")
    with system_context(reason="duplicates many rows"):
        kind = RelationshipKind._base_manager.create(slug="duplicates-sibling", name="Sibling")
        for index in range(count):
            Party.objects.assert_handle(pair[1], _address(owner, f"many-{index}@example.com"), asserted_by=owner)
            circle = Circle._base_manager.create(name=f"Many {index}", created_by=owner)
            CircleMember._base_manager.create(circle=circle, party=pair[1], created_by=owner)
            other = Party._base_manager.create(display_name=f"Other {index}", created_by=owner)
            Relationship._base_manager.create(party=pair[1], other_party=other, kind=kind, created_by=owner)
    return pair


def test_a_batch_publishes_each_row_its_merge_wrote_once_through_its_own_gate(
    db: None, django_capture_on_commit_callbacks: Any,
) -> None:
    """The re-pointed handles reach a handles viewer once each, after the request's sets, each through its read gate.

    Measured on SQLite with a newer record holding N handles, circle memberships and
    relationships: the batch broadcasts each row once (N handles and the 2 parties),
    where the same merge by hand broadcasts 92 changes at N=30, one party up to 32
    times. The publish after the sets costs 117, 197 and 317 statements, about 0.05,
    0.15 and 0.24 s, at N = 10, 30 and 60: about 4 statements a handle. The circle
    memberships and relationships are re-pointed by the base merge's bulk update
    (``Reference.move``), which no observer sees, by hand or in a batch.
    """

    del db
    from angee.graphql.access import ChangeReadGate
    from angee.graphql.testing import capture_broadcasts

    owner, stranger = create_user("duplicates-many-rows"), create_user("duplicates-many-rows-stranger")
    pair = _loser_with_many_rows(owner, 30)
    losing_handles = list(Handle._base_manager.filter(party=pair[1]))
    handles = sorted(handle.public_id for handle in losing_handles)

    with capture_broadcasts() as sent, django_capture_on_commit_callbacks(execute=True):
        outcomes = _merge(owner, pair)

    assert outcomes == [("merged", pair[0].pk, "")]
    moved_handles = Handle._base_manager.filter(pk__in=[handle.pk for handle in losing_handles])
    assert not moved_handles.exclude(party=pair[0]).exists()
    assert sorted(_sent_parties(sent)) == sorted(
        [("parties.Handle", public_id) for public_id in handles]
        + [("parties.Party", party.public_id) for party in pair]
    )
    readable, hidden = ChangeReadGate(Handle, to_subject_ref(owner)), ChangeReadGate(Handle, to_subject_ref(stranger))
    changes = [event for event in sent if event["model"] == "parties.Handle"]
    assert all(readable.filter(event) is not None for event in changes)
    assert all(hidden.filter(event) is None for event in changes)


def test_a_partly_failed_batch_still_publishes_what_merged(db: None, django_capture_on_commit_callbacks: Any) -> None:
    del db
    from angee.graphql.testing import capture_broadcasts

    owner = create_user("duplicates-partial-broadcast")
    first = _people(owner, "Zoë Example", "Zoe Example", value="partial-a@example.com")
    second = _people(owner, "Yan Example", "yan example", value="partial-b@example.com")
    failed: list[str] = []

    def time_out_once(execute: Any, sql: str, params: Any, many: bool, context: Any) -> Any:
        if not failed and sql.lstrip().upper().startswith("UPDATE") and '"merged_into_id"' in sql:
            failed.append(sql)
            raise _lock_conflict("57014")
        return execute(sql, params, many, context)

    with capture_broadcasts() as sent, django_capture_on_commit_callbacks(execute=True):
        with connection.execute_wrapper(time_out_once):
            outcomes = _merge(owner, first, second)

    assert [outcome for outcome, _survivor, _reason in outcomes] == ["failed", "merged"]
    assert _sent_parties(sent) == sorted(("parties.Party", person.public_id) for person in second)


def test_a_batch_mutes_only_its_own_writes(db: None, django_capture_on_commit_callbacks: Any) -> None:
    """The mute is context-local and ends with the request: another context and a later write still publish."""

    del db
    import contextvars

    from angee.base.signals import changes_muted, mute_changes
    from angee.graphql.testing import capture_broadcasts

    with mute_changes():
        assert changes_muted() and not contextvars.Context().run(changes_muted)
    owner = create_user("duplicates-mute-scope")
    members = _people(owner, "Zoe Example", "Zoe Example", value="scope@example.com")
    _merge(owner, members)
    assert not changes_muted()

    with capture_broadcasts() as sent, django_capture_on_commit_callbacks(execute=True):
        with system_context(reason="duplicates later write"):
            survivor = Party._base_manager.get(pk=members[0].pk)
            survivor.display_name = "Zoe Renamed"
            survivor.save(update_fields=["display_name"])

    assert ("parties.Party", members[0].public_id) in _sent_parties(sent)


def test_a_hand_merge_publishes_its_own_changes_as_before(db: None, django_capture_on_commit_callbacks: Any) -> None:
    del db
    from angee.graphql.testing import capture_broadcasts

    owner = create_user("duplicates-hand-broadcast")
    survivor, merged = _people(owner, "Zoe Example", "Zoe Example", value="hand@example.com")

    with capture_broadcasts() as sent, django_capture_on_commit_callbacks(execute=True):
        with actor_context(owner):
            Party.objects.get(pk=survivor.pk).merge(records=[merged.public_id])

    # The record merge's own writes publish row by row, as they always have: the merged record's trash and redirect.
    assert _sent_parties(sent) == [("parties.Party", merged.public_id)] * 2


def _merge_statements(actor: Any, *sets: list[Any]) -> tuple[int, int]:
    """Statements and actor-scoped statements a batch merge issues."""

    with CaptureQueriesContext(connection) as queries:
        Party.objects.merge_duplicates(actor=actor, sets=[[party.public_id for party in members] for members in sets])
    statements = [query["sql"] for query in queries.captured_queries]
    return len(statements), sum("rebac_ids" in sql for sql in statements)


def test_a_sets_merge_costs_a_counted_number_of_statements(db: None) -> None:
    """Each set's own reads, as the batch asks them: the batch permission and the members once for the batch.

    Per set, under its lock: the lock pass, the judgement (members, statements and handles through the actor,
    party kinds, keep-apart decisions, field values) and the record merge itself (``Party.merge``). The rows the
    sets wrote are published once for the request, on commit, outside this count
    (:func:`test_a_batch_publishes_each_row_its_merge_wrote_once_through_its_own_gate` measures that).

    The record merge also probes, once each, every reference it would move (``Party.moved_references()``, one
    ``exists()`` per merged record) and every merge blocker (``Party.merge_blockers()``, one ``exists()`` per set).
    Those lists grow with the models a run registers: collecting ``tests/test_task_create_access.py`` and
    ``tests/test_task_relation_freshness.py`` adds ``ProjectAccessTask`` and ``FreshnessTask``, whose subject
    references are two more probes (``scopedemo_projectaccesstask``, ``scopedemo_freshnesstask``), so the same set
    costs 360 statements with this file alone and 362 with every file collected. The pin counts the rest: 314
    statements, 23 of them actor-scoped, plus one probe for each entry of those two lists. Since django-zed-rebac
    0.50.3 a native relation load applies the reader's field gates: each of the four pair endpoints the record
    merge loads (``PairAspect.merge``) adds its gate decision, and outside an evaluator scope the policy revision
    check before it, eight statements per set, four of them actor-scoped.
    """

    del db
    owner = create_user("duplicates-statement-count")
    sets = [_people(owner, f"Zoe Example {i}", f"Zoe Example {i}", value=f"count{i}@example.com") for i in range(3)]

    one = _merge_statements(owner, sets[0])
    two = _merge_statements(owner, *sets[1:])
    probes = len(Party.moved_references()) + len(Party.merge_blockers())

    assert (two[0] - one[0] - probes, two[1] - one[1]) == (314, 23)


def _singles(owner: Any, count: int, tag: str) -> list[Any]:
    with system_context(reason="duplicates singles"):
        return [
            Person._base_manager.create(display_name=f"Single {tag} {index}", created_by=owner)
            for index in range(count)
        ]


def _derived(actor: Any, selected: list[Any]) -> Any:
    return Party.objects.selection_duplicate_sets(actor=actor, ids=[party.public_id for party in selected])


def _as_sets(found: Any) -> list[frozenset[str]]:
    return sorted((frozenset(members) for members in found.sets), key=sorted)


def test_fifty_selected_give_one_set_per_pair_among_them_and_the_rest_left_out(db: None) -> None:
    del db
    owner = create_user("selection-fifty")
    pairs = [_people(owner, f"Zoe Example {i}", f"Zoe Example {i}", value=f"sel{i}@example.com") for i in range(3)]
    _reconcile()
    singles = _singles(owner, 44, "fifty")

    found = _derived(owner, [party for pair in pairs for party in pair] + singles)

    assert _as_sets(found) == sorted((frozenset(party.public_id for party in pair) for pair in pairs), key=sorted)
    assert (found.left_out, found.explicit) == (44, False)


def test_a_chain_of_pairs_all_selected_is_one_set(db: None) -> None:
    del db
    owner = create_user("selection-chain")
    with system_context(reason="selection chain"):
        a, b, c = (Person._base_manager.create(display_name="Zoe Example", created_by=owner) for _ in range(3))
    for holder, claimant, value in ((a, b, "chain-ab@example.com"), (c, b, "chain-bc@example.com")):
        handle = _address(owner, value)
        with system_context(reason="selection chain"):
            Party.objects.assert_handle(holder, handle, asserted_by=owner)
            Party.objects.propose_claimed_handle_as_system(claimant, handle, evidence=handle, reason="tests.claim")
    _reconcile()

    found = _derived(owner, [a, b, c] + _singles(owner, 9, "chain"))

    assert _as_sets(found) == [frozenset({a.public_id, b.public_id, c.public_id})]


def test_a_pair_outside_the_selection_kept_apart_or_unreviewable_gives_no_set(db: None) -> None:
    del db
    owner, other = create_user("selection-excluded"), create_user("selection-excluded-other")
    kept = _people(owner, "Zoe Kept", "Zoe Kept", value="kept@example.com")
    outside = _people(owner, "Zoe Outside", "Zoe Outside", value="outside@example.com")
    hidden_handle = _address(other, "hidden@example.com")
    with system_context(reason="selection hidden pair"):
        hidden = [Person._base_manager.create(display_name="Zoe Hidden", created_by=other) for _ in range(2)]
        Party.objects.assert_handle(hidden[0], hidden_handle, asserted_by=other)
        Party.objects.propose_claimed_handle_as_system(
            hidden[1], hidden_handle, evidence=hidden_handle, reason="tests.claim",
        )
    reviewable = _people(owner, "Zoe Fine", "Zoe Fine", value="fine@example.com")
    _reconcile()
    _kept_separate(owner, kept[0], kept[1])

    found = _derived(owner, [*kept, outside[0], *hidden, *reviewable] + _singles(owner, 6, "excluded"))

    assert _as_sets(found) == [frozenset(party.public_id for party in reviewable)]


def test_three_to_ten_with_no_pair_are_one_explicit_set_and_eleven_are_none(db: None) -> None:
    del db
    owner = create_user("selection-explicit")
    three, eleven = _singles(owner, 3, "three"), _singles(owner, 11, "eleven")

    explicit, none = _derived(owner, three), _derived(owner, eleven)

    assert (explicit.sets, explicit.left_out, explicit.explicit) == (
        (tuple(party.public_id for party in three),), 0, True,
    )
    assert (none.sets, none.left_out, none.explicit) == ((), 11, False)


def test_a_selection_over_the_bound_is_refused_with_its_count(db: None) -> None:
    del db
    owner = create_user("selection-bound")
    ids = [f"pty_{index}" for index in range(Party.objects.SELECTION_LIMIT + 1)]

    with pytest.raises(ValidationError, match="1,001 are selected"):
        Party.objects.selection_duplicate_sets(actor=owner, ids=ids)


def test_a_batch_keeps_its_source_oldest_member_with_the_earliest_time_and_publishes_each_record_once(
    db: None, django_capture_on_commit_callbacks: Any,
) -> None:
    """The batch survivor is the earliest by its sources and keeps the set's minimum, published once."""

    del db
    from angee.graphql.testing import capture_broadcasts

    owner = create_user("duplicates-batch-source-dates")
    imported_first, imported_middle, imported_last = _people(
        owner, "Zoe Dated", "Zoe Dated", "Zoe Dated", value="dated@example.com",
    )
    with system_context(reason="duplicates sources' creation times"):
        Party._base_manager.get(pk=imported_last.pk).backdate_creation(SOURCE_CREATED)
        Party._base_manager.get(pk=imported_middle.pk).backdate_creation(SOURCE_CREATED + timedelta(days=200))
    members = [imported_first, imported_middle, imported_last]
    earliest = min(_created_at(member) for member in members)

    with capture_broadcasts() as sent, django_capture_on_commit_callbacks(execute=True):
        outcomes = _merge(owner, members)

    assert outcomes == [("merged", imported_last.pk, "")]
    assert _merged_into(imported_first, imported_middle) == [imported_last.pk, imported_last.pk]
    assert _created_at(imported_last) == earliest == SOURCE_CREATED
    parties = [pair for pair in _sent_parties(sent) if pair[0] == "parties.Party"]
    assert parties == sorted(("parties.Party", member.public_id) for member in members)


def test_a_hand_merge_into_the_youngest_is_published_with_the_earliest_time(
    db: None, django_capture_on_commit_callbacks: Any,
) -> None:
    """A survivor a person chose takes the earliest time of what it folds in, and its readers hear of it."""

    del db
    from angee.graphql.testing import capture_broadcasts

    owner = create_user("duplicates-hand-source-dates")
    older, younger = _people(owner, "Ada Dated", "Ada Dated", value="ada.dated@example.com")
    with system_context(reason="duplicates a source's creation time"):
        Party._base_manager.get(pk=older.pk).backdate_creation(SOURCE_CREATED)

    with capture_broadcasts() as sent, django_capture_on_commit_callbacks(execute=True), actor_context(owner):
        Party.objects.get(pk=younger.pk).with_actor(owner).merge(records=[older.public_id])

    assert _created_at(younger) == SOURCE_CREATED
    assert ("parties.Party", younger.public_id) in _sent_parties(sent)
