"""Organizations and employment land from a source through the parties verbs.

``PartyManager.ingest_organization`` lands a neutral ``ParsedOrganization`` on the
Organization its link names, minting one for an unbound link, and
``RelationshipManager.land_employment`` is the one verb stating a person's
employers, tracked organizations or free-text names, for a source link.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from rebac import actor_context, system_context

from angee.integrate.states import StreamKind
from angee.integrate.testing.records import current_stream, make_integration
from angee.messaging.backends import ManualChannelBackend
from angee.parties.backends import ParsedAddress, ParsedOrganization, organization_projection
from angee.parties.managers import Employment
from angee.parties.mappings import PartyFieldMapping, PartyMappingConfig
from angee.provenance.statements import SourceKind

Address = apps.get_model("parties", "Address")
Channel = apps.get_model("messaging", "Channel")
Directory = apps.get_model("parties", "Directory")
Handle = apps.get_model("parties", "Handle")
Organization = apps.get_model("parties", "Organization")
Party = apps.get_model("parties", "Party")
Person = apps.get_model("parties", "Person")
RecordLink = apps.get_model("integrate", "RecordLink")
Relationship = apps.get_model("parties", "Relationship")
RelationshipKind = apps.get_model("parties", "RelationshipKind")

EXAMPLE = ParsedOrganization(
    display_name="Example Ltd",
    legal_name="Example Limited",
    domain="example.com",
    emails=(("hello@example.com", "work", True),),
    phones=(("+15550100", "", False),),
    addresses=(ParsedAddress(label="office", street="1 Main St", city="Springfield", country="USA"),),
)


@pytest.fixture
def source(db: None) -> SimpleNamespace:
    """A directory with an organizations stream, a people stream and the employee kind."""

    del db
    with system_context(reason="tests.organizations.seed"):
        directory = make_integration("organizations-source", model=Directory)
        RelationshipKind._base_manager.create(
            slug="employee",
            name="Employee",
            inverse_name="Employer",
            category="professional",
            other_party_kind="organization",
        )
        return SimpleNamespace(
            directory=directory,
            integration=directory.integration_ptr,
            owner=directory.owner,
            organizations=current_stream(directory, "organizations", kind=StreamKind.RECORD_REPLICA),
            people=current_stream(directory, "people", kind=StreamKind.RECORD_REPLICA),
        )


def _ingest(source: SimpleNamespace, link: Any, parsed: ParsedOrganization, *, target: Any = None) -> Any:
    with system_context(reason="tests.organizations.ingest"):
        return Party.objects.ingest_organization(
            parsed, stream=source.organizations, link=link, created_by_id=source.owner.pk, target=target
        )


def _legal(organization: Any) -> tuple[str, str]:
    with system_context(reason="tests.organizations.legal"):
        row = Organization._base_manager.get(pk=organization.pk)
        return row.legal_name, row.domain


def _stated(link: Any) -> dict[str, list[tuple[Any, Any, str]]]:
    """Every statement ``link`` holds, per statement table: key, last change and status."""

    return {
        model.__name__: sorted(model._base_manager.filter(link=link).values_list("pk", "updated_at", "status"))
        for model in (Party.statements.model, Organization.statements.model, Address.statements.model)
    }


def _handle_status(organization: Any, link: Any, value: str) -> str:
    return Party.statements.model._base_manager.get(subject_id=organization.pk, link=link, handle__value=value).status


def test_an_unbound_link_mints_one_organization_and_a_replay_changes_nothing(source: SimpleNamespace) -> None:
    """The first pass binds the link and states every fact; the same record again writes nothing."""

    with system_context(reason="tests.organizations.link"):
        link = RecordLink.objects.observe(source.organizations, "company-1")
    organization = _ingest(source, link, EXAMPLE)
    link.refresh_from_db()
    with system_context(reason="tests.organizations.read"):
        assert link.target_object_id == str(organization.pk)
        assert (organization.display_name, organization.legal_name, organization.domain) == (
            "Example Ltd",
            "Example Limited",
            "example.com",
        )
        handles = Handle._base_manager.filter(party_id=organization.pk)
        assert sorted(handles.values_list("platform", "value", "label", "is_preferred")) == [
            ("email", "hello@example.com", "work", True),
            ("phone", "+15550100", "", False),
        ]
        (address,) = Address._base_manager.filter(party_id=organization.pk)
        # The address lands in its stored form: the spelled-out country becomes its code.
        assert (address.label, address.street, address.country) == ("office", "1 Main St", "US")
        before = _stated(link)
        assert all(before.values())
        assert all(status == "asserted" for rows in before.values() for _pk, _at, status in rows)

    again = _ingest(source, link, EXAMPLE, target=organization)

    with system_context(reason="tests.organizations.replay"):
        assert again.pk == organization.pk
        assert Organization._base_manager.count() == 1
        assert Address._base_manager.filter(party_id=organization.pk).count() == 1
        assert _stated(link) == before


def test_a_changed_record_renames_clears_drops_and_respells_in_place(source: SimpleNamespace) -> None:
    """A rename, a cleared domain, a dropped phone and a respelled address restate the same rows."""

    with system_context(reason="tests.organizations.link"):
        link = RecordLink.objects.observe(source.organizations, "company-2")
    organization = _ingest(source, link, EXAMPLE)
    with system_context(reason="tests.organizations.read"):
        (address,) = Address._base_manager.filter(party_id=organization.pk)

    changed = replace(
        EXAMPLE,
        display_name="Example Group",
        legal_name="Example Group Limited",
        phones=(),
        addresses=(ParsedAddress(label="Office", street="1  MAIN st", city="springfield", country="US"),),
    )
    _ingest(source, link, changed, target=organization)
    # The domain is part of the legal identity: omitting it states it empty, beside the legal name.
    renamed = _ingest(source, link, replace(changed, domain=""), target=organization)

    with system_context(reason="tests.organizations.read"):
        assert renamed.pk == organization.pk
        assert (renamed.display_name, renamed.legal_name, renamed.domain) == (
            "Example Group",
            "Example Group Limited",
            "",
        )
        assert _handle_status(renamed, link, "hello@example.com") == "asserted"
        assert _handle_status(renamed, link, "+15550100") == "withdrawn"
        (respelled,) = Address._base_manager.filter(party_id=organization.pk)
        assert respelled.pk == address.pk
        assert (respelled.label, respelled.street, respelled.city) == ("Office", "1  MAIN st", "springfield")


def test_an_organization_lands_only_through_its_directorys_stream(source: SimpleNamespace) -> None:
    """A link of another stream, or a stream of an integration that is not a directory, is refused."""

    with system_context(reason="tests.organizations.foreign"):
        people_link = RecordLink.objects.observe(source.people, "company-3")
        other = make_integration("organizations-channel", model=Channel, backend_class="manual")
        foreign = current_stream(other, "organizations", kind=StreamKind.RECORD_REPLICA)
        foreign_link = RecordLink.objects.observe(foreign, "company-3")
        with pytest.raises(ValidationError, match="directory's stream"):
            Party.objects.ingest_organization(
                EXAMPLE, stream=source.organizations, link=people_link, created_by_id=source.owner.pk
            )
        with pytest.raises(ValidationError, match="directory's stream"):
            Party.objects.ingest_organization(
                EXAMPLE, stream=foreign, link=foreign_link, created_by_id=source.owner.pk
            )
        assert not Organization._base_manager.exists()


def test_the_organization_projection_ignores_collection_order() -> None:
    """Contact points compare as sets and addresses as a sorted list, as a contact's do."""

    shuffled = replace(
        EXAMPLE,
        emails=(("info@example.com", "", False), *EXAMPLE.emails, *EXAMPLE.emails),
        addresses=(ParsedAddress(street="2 Side St"), *EXAMPLE.addresses),
    )
    reordered = replace(
        shuffled,
        emails=tuple(reversed(shuffled.emails)),
        addresses=tuple(reversed(shuffled.addresses)),
    )
    assert organization_projection(shuffled) == organization_projection(reordered)
    assert organization_projection(EXAMPLE) != organization_projection(replace(EXAMPLE, domain=""))
    assert set(organization_projection(EXAMPLE)) == {
        "display_name",
        "legal_name",
        "domain",
        "emails",
        "phones",
        "addresses",
    }


def test_a_source_carrying_no_legal_identity_leaves_it_to_the_sources_that_do(source: SimpleNamespace) -> None:
    """Neither legal name nor domain withdraws this link's legal identity; either states it whole again."""

    unknown = replace(EXAMPLE, legal_name="", domain="")
    with system_context(reason="tests.organizations.link"):
        link = RecordLink.objects.observe(source.organizations, "company-legal")
    organization = _ingest(source, link, EXAMPLE)
    with system_context(reason="tests.organizations.register"):
        register = make_integration("legal-register", model=Directory)
        register_stream = current_stream(register, "organizations", kind=StreamKind.RECORD_REPLICA)
        register_link = RecordLink.objects.observe(
            register_stream, "register-1", target=Party._base_manager.get(pk=organization.pk)
        )
        # A lower-ranked source: the same kind, at a lower confidence.
        Organization._base_manager.get(pk=organization.pk).statements.set(
            aspect="legal_identity",
            values={"legal_name": "Example Registered Limited", "domain": "example.org"},
            asserted_by=register.integration_ptr,
            link=register_link,
            confidence=0.5,
        )
    assert _legal(organization) == ("Example Limited", "example.com")

    _ingest(source, link, unknown, target=organization)
    assert _legal(organization) == ("Example Registered Limited", "example.org")
    with system_context(reason="tests.organizations.read"):
        statement = Organization.statements.model._base_manager.get(subject_id=organization.pk, link=link)
        assert statement.status == "withdrawn"

    # Carrying either field states the whole aspect again, and it outranks the register.
    _ingest(source, link, replace(unknown, domain="example.net"), target=organization)
    assert _legal(organization) == ("", "example.net")


def test_a_passed_target_is_an_organization_and_never_rebinds_a_link(source: SimpleNamespace) -> None:
    """Binding lends the party to the directory's contact readers, so ingestion never moves a link."""

    with system_context(reason="tests.organizations.links"):
        person = Person.objects.create(display_name="Ada Example", created_by=source.owner)
        person_link = RecordLink.objects.observe(
            source.organizations, "company-person", target=Party._base_manager.get(pk=person.pk)
        )
        bound = RecordLink.objects.observe(source.organizations, "company-bound")
        unbound = RecordLink.objects.observe(source.organizations, "company-unbound")
    landed = _ingest(source, bound, EXAMPLE)
    with system_context(reason="tests.organizations.other"):
        other = Organization.objects.create(display_name="Other Ltd", created_by=source.owner)
    for link, target, message in (
        (person_link, None, "kind Organization"),
        (unbound, person, "kind Organization"),
        (bound, other, "never rebinds"),
        # The caller decides the target: none is no decision to mint beside a live bound one.
        (bound, None, "never rebinds"),
    ):
        with pytest.raises(ValidationError, match=message):
            _ingest(source, link, EXAMPLE, target=target)
    with system_context(reason="tests.organizations.read"):
        assert RecordLink.objects.get(pk=bound.pk).target_object_id == str(landed.pk)
        assert RecordLink.objects.get(pk=person_link.pk).target_object_id == str(person.pk)
        assert not Organization.statements.model._base_manager.filter(link__in=[person_link, unbound]).exists()
    # The link's own target is accepted; an existing organization new to its link is not (no matching is ruled).
    assert _ingest(source, bound, EXAMPLE, target=landed).pk == landed.pk
    with pytest.raises(ValidationError, match="not matched"):
        _ingest(source, unbound, EXAMPLE, target=other)
    with system_context(reason="tests.organizations.read"):
        assert RecordLink.objects.get(pk=unbound.pk).target_object_id is None


def test_a_link_returning_from_a_tombstone_keeps_its_own_organization(source: SimpleNamespace) -> None:
    """No admission applies to an organization, so its own is never new to its link, tombstoned or not."""

    with system_context(reason="tests.organizations.returning"):
        link = RecordLink.objects.observe(source.organizations, "company-returning")
    organization = _ingest(source, link, EXAMPLE)
    with system_context(reason="tests.organizations.returning"):
        RecordLink.objects.tombstone(link)

    assert _ingest(source, link, replace(EXAMPLE, display_name="Example Again"), target=organization).pk == (
        organization.pk
    )
    # Handed none, it does not mint a second one beside its own.
    with pytest.raises(ValidationError, match="never rebinds"):
        _ingest(source, link, EXAMPLE)
    with system_context(reason="tests.organizations.read"):
        assert list(Organization._base_manager.values_list("pk", flat=True)) == [organization.pk]
        assert Organization._base_manager.get(pk=organization.pk).display_name == "Example Again"


def test_an_existing_organization_new_to_its_link_is_refused_under_the_contact_locks(
    source: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Until organization matching is ruled, a record binds only the organization its link holds or one it mints.

    The ingest locks the passed organization and the record's handles before it
    decides, as a contact's does, so the refusal reads the locked rows.
    """

    with system_context(reason="tests.organizations.existing"):
        existing = Organization.objects.create(display_name="Example Ltd", created_by=source.owner)
        link = RecordLink.objects.observe(source.organizations, "company-existing")
    locked: list[set[Any]] = []
    lock = Party.objects.lock_contact

    def spy(*parties: Any, **kwargs: Any) -> Any:
        locked.append({party.pk for party in parties if party is not None})
        return lock(*parties, **kwargs)

    monkeypatch.setattr(Party.objects, "lock_contact", spy)

    with pytest.raises(ValidationError, match="not matched"):
        _ingest(source, link, EXAMPLE, target=existing)

    assert locked == [{existing.pk}]
    with system_context(reason="tests.organizations.read"):
        assert RecordLink.objects.get(pk=link.pk).target_object_id is None
        assert not Organization.statements.model._base_manager.filter(subject_id=existing.pk).exists()


def test_an_organization_named_only_legally_names_its_handles_so(source: SimpleNamespace) -> None:
    """A record with a legal name and no display name names the party and its handles by the legal name."""

    with system_context(reason="tests.organizations.link"):
        link = RecordLink.objects.observe(source.organizations, "company-legal-only")
    organization = _ingest(source, link, replace(EXAMPLE, display_name=""))
    with system_context(reason="tests.organizations.read"):
        assert organization.display_name == "Example Limited"
        names = set(Handle._base_manager.filter(party_id=organization.pk).values_list("display_name", flat=True))
        assert names == {"Example Limited"}


def test_the_organization_projection_compares_the_stored_form() -> None:
    """An organization takes the stored form a contact does, so a spelled-out country equals its code."""

    coded = replace(EXAMPLE, addresses=(replace(EXAMPLE.addresses[0], country="US"),))
    assert organization_projection(EXAMPLE) != organization_projection(coded)
    prepare = Party.objects.prepare_contact
    assert organization_projection(prepare(EXAMPLE)) == organization_projection(prepare(coded))
    assert prepare(EXAMPLE).addresses[0].country == "US"


@pytest.fixture
def employment(source: SimpleNamespace) -> SimpleNamespace:
    """A person a people link names, and two organizations the directory landed."""

    with system_context(reason="tests.organizations.employment"):
        person = Person.objects.create(display_name="Ada Example", created_by=source.owner)
        person_link = RecordLink.objects.observe(source.people, "ada", target=Party._base_manager.get(pk=person.pk))
        first_link = RecordLink.objects.observe(source.organizations, "company-a")
        second_link = RecordLink.objects.observe(source.organizations, "company-b")
    first = _ingest(source, first_link, replace(EXAMPLE, display_name="Example A", emails=(), phones=()))
    second = _ingest(source, second_link, replace(EXAMPLE, display_name="Example B", emails=(), phones=()))
    return SimpleNamespace(source=source, person=person, link=person_link, first=first, second=second)


def _land(employment: SimpleNamespace, *employers: Employment, link: Any = None) -> None:
    with system_context(reason="tests.organizations.land_employment"):
        Relationship.objects.land_employment(
            employment.person,
            employers,
            created_by_id=employment.source.owner.pk,
            asserted_by=employment.source.integration,
            link=link or employment.link,
        )


def _edges(employment: SimpleNamespace) -> dict[Any, tuple[Any, str, str, str]]:
    """The person's employment edges: counterparty, name, title and this link's statement status."""

    with system_context(reason="tests.organizations.edges"):
        statuses = dict(
            Relationship.statements.current().filter(link=employment.link).values_list("subject_id", "status")
        )
        return {
            edge.pk: (edge.other_party_id, edge.other_name, edge.title, statuses.get(edge.pk, ""))
            for edge in Relationship._base_manager.filter(party_id=employment.person.pk).order_by("pk")
        }


def test_employment_to_organizations_lands_one_edge_each_and_withdraws_the_dropped(
    employment: SimpleNamespace,
) -> None:
    """One organization, then two, then one removed: the removed edge keeps its row and loses the claim."""

    e = employment
    _land(e, Employment(e.first, "Engineer"))
    ((first_edge, first_fact),) = _edges(e).items()
    assert first_fact == (e.first.pk, "", "Engineer", "asserted")
    with system_context(reason="tests.organizations.read"):
        first_changed = Relationship._base_manager.get(pk=first_edge).updated_at

    _land(e, Employment(e.first, "Engineer"), Employment(e.second, "Advisor"))
    both = _edges(e)
    assert sorted(both.values()) == sorted(
        [(e.first.pk, "", "Engineer", "asserted"), (e.second.pk, "", "Advisor", "asserted")]
    )
    with system_context(reason="tests.organizations.read"):
        assert Relationship._base_manager.get(pk=first_edge).updated_at == first_changed

    _land(e, Employment(e.second, "Advisor"))
    after = _edges(e)
    assert set(after) == set(both)
    assert after[first_edge] == (e.first.pk, "", "Engineer", "withdrawn")
    assert sorted(fact[3] for fact in after.values()) == ["asserted", "withdrawn"]


def test_an_organization_employer_shares_the_edge_another_source_made(employment: SimpleNamespace) -> None:
    """A tracked pair is one edge: the source states the existing row instead of a second one."""

    e = employment
    with system_context(reason="tests.organizations.manual_edge"):
        manual = Relationship._base_manager.create(
            party_id=e.person.pk,
            other_party=e.first,
            kind=RelationshipKind.employee(),
            created_by=e.source.owner,
        )
    _land(e, Employment(e.first, "Engineer"))
    assert _edges(e) == {manual.pk: (e.first.pk, "", "Engineer", "asserted")}


def test_a_free_text_employer_keeps_one_edge_per_name_the_link_states(employment: SimpleNamespace) -> None:
    """The free-text path: a replay changes nothing, a rename renames in place, a drop withdraws."""

    e = employment
    _land(e, Employment("Example Works", "Engineer", "Platform"))
    ((edge, fact),) = _edges(e).items()
    assert fact == (None, "Example Works", "Engineer", "asserted")
    with system_context(reason="tests.organizations.read"):
        changed = Relationship._base_manager.get(pk=edge).updated_at

    _land(e, Employment("Example Works", "Engineer", "Platform"))
    with system_context(reason="tests.organizations.read"):
        assert Relationship._base_manager.get(pk=edge).updated_at == changed

    _land(e, Employment("Example Studio", "Lead"))
    assert _edges(e) == {edge: (None, "Example Studio", "Lead", "asserted")}

    _land(e, Employment("Example Studio", "Lead"), Employment("Example Lab", "Adviser"))
    named = _edges(e)
    assert named[edge] == (None, "Example Studio", "Lead", "asserted")
    assert sorted(named.values())[0][1:] == ("Example Lab", "Adviser", "asserted")

    # Naming a tracked organization instead withdraws the link's free-text edges, which keep their rows.
    _land(e, Employment(e.first, "Lead"))
    switched = _edges(e)
    assert len(switched) == 3
    assert [fact[3] for pk, fact in switched.items() if fact[0] is None] == ["withdrawn", "withdrawn"]
    assert [fact for fact in switched.values() if fact[0] is not None] == [(e.first.pk, "", "Lead", "asserted")]

    _land(e)
    assert {fact[3] for fact in _edges(e).values()} == {"withdrawn"}


def test_employment_needs_the_employee_kind_only_to_state_an_employer(employment: SimpleNamespace) -> None:
    """Without the kind no edge exists to withdraw; naming an employer is refused."""

    e = employment
    with system_context(reason="tests.organizations.no_kind"):
        RelationshipKind._base_manager.filter(slug="employee").delete()
        arguments: dict[str, Any] = {
            "created_by_id": e.source.owner.pk,
            "asserted_by": e.source.integration,
            "link": e.link,
        }
        Relationship.objects.land_employment(e.person, [], **arguments)
        with pytest.raises(ValidationError, match="employee.*RelationshipKind"):
            Relationship.objects.land_employment(e.person, [Employment("Example Works")], **arguments)
        with pytest.raises(ValidationError, match="non-empty name"):
            Relationship.objects.land_employment(e.person, [Employment("")], **arguments)
    assert _edges(e) == {}


def test_an_employer_named_twice_lands_once_as_its_first_naming(employment: SimpleNamespace) -> None:
    """A repeated organization or name is one employer: one edge each, stated as first named."""

    e = employment
    _land(
        e,
        Employment(e.first, "Engineer"),
        Employment(e.first, "Advisor"),
        Employment("Example Works", "Lead"),
        Employment("Example Works", "Other"),
    )
    assert sorted(_edges(e).values(), key=str) == sorted(
        [(e.first.pk, "", "Engineer", "asserted"), (None, "Example Works", "Lead", "asserted")], key=str
    )


def test_two_links_naming_one_organization_share_its_edge_and_claim(employment: SimpleNamespace) -> None:
    """One edge per pair, one claim per source and edge: the link that stated it last holds it.

    A link that no longer holds the claim drops nothing when it stops naming the
    employer. The known limit is the converse: the holding link's drop withdraws
    the claim while the other link still names the organization.
    """

    e = employment
    with system_context(reason="tests.organizations.second_link"):
        again = RecordLink.objects.observe(e.source.people, "ada-again", target=Party._base_manager.get(pk=e.person.pk))
    _land(e, Employment(e.first, "Engineer"))
    _land(e, Employment(e.first, "Engineer"), link=again)

    def claims() -> list[tuple[Any, Any, str]]:
        with system_context(reason="tests.organizations.claims"):
            return list(
                Relationship.statements.current()
                .filter(subject__party_id=e.person.pk)
                .values_list("subject__other_party_id", "link_id", "status")
            )

    with system_context(reason="tests.organizations.edges"):
        assert Relationship._base_manager.filter(party_id=e.person.pk).count() == 1
    assert claims() == [(e.first.pk, again.pk, "asserted")]
    _land(e)
    assert claims() == [(e.first.pk, again.pk, "asserted")]


@pytest.mark.parametrize(
    ("first_kind", "second_kind"), [("person", "organization"), ("organization", "organization"),
                                   ("organization", "person")],
)
def test_linked_replica_keeps_existing_handle_holders_and_its_party_type(
    source: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, first_kind: str, second_kind: str,
) -> None:
    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    mapper = PartyFieldMapping()
    config = PartyMappingConfig(kind_by_option={"business": "organization"}, kind_by_key={"second": second_kind})

    with system_context(reason="tests.linked_parties"):
        channel = make_integration("linked-party-replica", model=Channel)
        stream = current_stream(channel, "contacts", kind=StreamKind.RECORD_REPLICA)
        first_link = RecordLink.objects.observe(stream, "first")
        second_link = RecordLink.objects.observe(stream, "second")
        options = [{"id": "business"}] if first_kind == "organization" else []
        incoming = {
            "display_name": "First",
            "email": "shared@example.test",
            "work_email": "Shared@example.test",
            "phone": "+15035550100",
            "work_phone": "+15035550100",
        }
        first = mapper.project(
            {**incoming, "kind_options": options}, integration=channel, external_key="first", config=config
        )
        second = mapper.project(incoming, integration=channel, external_key="second", config=config)
        first_party = mapper.apply_record(first.values, link=first_link, owner=channel.owner, config=config)
        second_party = mapper.apply_record(second.values, link=second_link, owner=channel.owner, config=config)

        assert first_party.pk != second_party.pk
        child = Organization if second_kind == "organization" else Person
        assert child._base_manager.filter(pk=second_party.pk).exists()
        handles = Handle._base_manager.filter(value__in=[incoming["work_email"], incoming["work_phone"]])
        assert set(handles.values_list("party_id", "label")) == {(first_party.pk, "work")}
        assert handles.count() == 2
        mapper.apply_record(first.values, link=first_link, owner=channel.owner, config=config)
        assert set(handles.values_list("party_id", flat=True)) == {first_party.pk}
        claims = list(Party.statements.model._base_manager.filter(
            link=second_link, aspect="handle"
        ).values_list("confidence", flat=True))
        assert claims == [Party.CLAIM_CONFIDENCE] * 2

        mapper.withdraw_record(second_link)
        restored = mapper.apply_record(second.values, link=second_link, owner=channel.owner, config=config)
        assert restored.pk == second_party.pk
        wrong_kind = "person" if second_kind == "organization" else "organization"
        with pytest.raises(ValidationError, match=f"kind {wrong_kind.title()}"):
            mapper.apply_record(
                {**second.values, "kind": wrong_kind}, link=second_link, owner=channel.owner, config=config
            )
        assert second_link.target.pk == second_party.pk


def test_linked_company_relation_replaces_its_own_fallback_on_reference_pass(
    source: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    mapper = PartyFieldMapping()
    config = PartyMappingConfig.model_validate({
        "company_source": {"key": "contacts", "partition": "business-directory"},
        "kind_by_key": {"company": "organization"},
    })
    with system_context(reason="tests.linked_party_company"):
        channel = make_integration("linked-company-replica", model=Channel)
        stream = current_stream(
            channel, "contacts", partition="business-directory", kind=StreamKind.RECORD_REPLICA
        )
        link = RecordLink.objects.observe(stream, "person")
        row = {"display_name": "Contact", "company": "Employer from text", "company_relation": ["company"]}
        initial = mapper.project(row, integration=channel, external_key="person", config=config)
        assert initial.values["review"] == [
            {"field": "company_relation", "reason": "missing", "source_keys": ["company"]},
        ]
        contact = mapper.apply_record(initial.values, link=link, owner=channel.owner, config=config)
        fallback = Relationship._base_manager.get(party_id=contact.pk)
        assert (fallback.other_party_id, fallback.other_name) == (None, "Employer from text")

        company_link = RecordLink.objects.observe(stream, "company")
        company_record = mapper.project(
            {"display_name": "Company"}, integration=channel, external_key="company", config=config
        )
        company = mapper.apply_record(company_record.values, link=company_link, owner=channel.owner, config=config)
        resolved = mapper.project(row, integration=channel, external_key="person", config=config)
        assert resolved.dependency_digest != initial.dependency_digest
        assert not resolved.values["review"]
        assert mapper.apply_record(resolved.values, link=link, owner=channel.owner, config=config).pk == contact.pk
        edge = Relationship._base_manager.get(party_id=contact.pk, other_party_id=company.pk)
        assert edge.statements.current().get(link=link).status == "asserted"
        assert fallback.statements.current().get(link=link).status == "withdrawn"


def test_linked_organization_replays_stale_claims_below_the_competing_holds(
    source: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    mapper = PartyFieldMapping()
    config = PartyMappingConfig(default_kind="organization")
    with system_context(reason="tests.stale_party_holders"):
        channel = make_integration("stale-party-holder", model=Channel)
        stream = current_stream(channel, "contacts", kind=StreamKind.RECORD_REPLICA)
        holder_link = RecordLink.objects.observe(stream, "holder")
        claimant_link = RecordLink.objects.observe(stream, "claimant")
        holder_points = {"email": "replica+holder@gmail.com", "phone": "+15035550100"}
        claim_points = {"email": "replica+claimant@gmail.com", "phone": "+1 (503) 555-0100"}
        holder = mapper.project(
            {"display_name": "Real holder", **holder_points}, integration=channel, external_key="holder", config=config
        )
        claimant = mapper.project(
            {"display_name": "Claimant", **claim_points}, integration=channel, external_key="claimant", config=config
        )
        first = mapper.apply_record(holder.values, link=holder_link, owner=channel.owner, config=config)
        second = mapper.apply_record(claimant.values, link=claimant_link, owner=channel.owner, config=config)
        claims = Party.statements.model._base_manager.filter(link=claimant_link, aspect="handle")
        assert list(claims.values_list("confidence", flat=True)) == [Party.CLAIM_CONFIDENCE] * 2

        # Simulate an old cached holder pointer left behind after those claims lost.
        cached = Handle._base_manager.filter(value__in=claim_points.values())
        assert cached.update(party_id=second.pk) == 2

        mapper.apply_record(claimant.values, link=claimant_link, owner=channel.owner, config=config)
        assert list(claims.values_list("confidence", flat=True)) == [Party.CLAIM_CONFIDENCE] * 2
        resolved = Handle._base_manager.filter(value__in=holder_points.values())
        assert list(resolved.values_list("party_id", flat=True)) == [first.pk, first.pk]


@pytest.mark.parametrize(
    ("kind", "description"), [("organization", "Service description: Repairs"), ("person", "")],
)
def test_linked_party_composes_only_supplied_notes_in_each_subtype(
    source: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, kind: str, description: str,
) -> None:
    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    mapper = PartyFieldMapping()
    config = PartyMappingConfig.model_validate({"default_kind": kind})
    row = {
        "title": "Imported contact",
        "description": "Repairs",
        "supplier": " Example supplier ",
        "place": "North region, available by appointment",
        "site": "example.test/services?region=north",
        "hours": "Weekdays",
        "preferences": "Email for booking",
        "enabled": False,
    }
    field_map = {
        "display_name": "title", "organization_description": "description", "company": "supplier",
        "location": "place", "website": "site", "working_hours": "hours",
        "work_preferences": "preferences", "active_provider": "enabled",
    }
    mapper.validate_field_map(field_map)
    with system_context(reason="tests.linked_party_composed_notes"):
        channel = make_integration("linked-party-notes", model=Channel)
        stream = current_stream(channel, "contacts", kind=StreamKind.RECORD_REPLICA)
        link = RecordLink.objects.observe(stream, "party")
        cleaned = mapper.clean(row, field_map, config=config)
        projected = mapper.project(cleaned, integration=channel, external_key="party", config=config)
        target = mapper.apply_record(projected.values, link=link, owner=channel.owner, config=config)
        target.refresh_from_db()
        lines = [
            "Location: North region, available by appointment",
            "Website: example.test/services?region=north",
            "Working hours: Weekdays",
            "Work preferences: Email for booking",
            "Active provider: No",
        ]
        if description:
            lines[:0] = [description, "Company:  Example supplier "]
            assert target.display_name == "Imported contact"
            assert Organization._base_manager.get(pk=target.pk).legal_name == ""
            assert not Relationship._base_manager.filter(party_id=target.pk).exists()
        else:
            employment = Relationship._base_manager.get(party_id=target.pk)
            assert employment.other_name == " Example supplier "
            assert employment.other_party_id is None
        assert target.notes == "\n\n".join(lines)
        assert not Address._base_manager.filter(party_id=target.pk).exists()
        assert not Handle._base_manager.filter(party_id=target.pk).exists()


@pytest.mark.parametrize("kind", ["person", "organization"])
def test_contact_notes_retain_local_blank_and_distinguish_null_from_unbound(
    source: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    mapper = PartyFieldMapping()
    config = PartyMappingConfig.model_validate({"default_kind": kind})
    with system_context(reason="tests.linked_party_contact_coverage"):
        channel = make_integration("linked-party-coverage", model=Channel)
        stream = current_stream(channel, "contacts", kind=StreamKind.RECORD_REPLICA)
        link = RecordLink.objects.observe(stream, "party")
        row = {"display_name": "Contact"}
        unbound = mapper.project(row, integration=channel, external_key="party", config=config)
        assert "notes" not in unbound.values
        target = mapper.apply_record(unbound.values, link=link, owner=channel.owner, config=config)
        contact = target.statements.current().filter(aspect="contact", link=link)
        assert not contact.exists()

        slot = "company" if kind == "organization" else "active_provider"
        bound_null = mapper.project(
            {**row, slot: None}, integration=channel, external_key="party", config=config
        )
        assert bound_null.values["notes"] == ""
        mapper.apply_record(bound_null.values, link=link, owner=channel.owner, config=config)
        assert contact.get().applied

    with actor_context(channel.owner):
        target.with_actor(channel.owner).confirm_statement(aspect="contact", values={"notes": "", "avatar": None})

    with system_context(reason="tests.linked_party_contact_replay"):
        supplied = {"company": "Example company"} if kind == "organization" else {"location": "Another region"}
        later = mapper.project(
            {**row, **supplied}, integration=channel, external_key="party", config=config
        )
        assert mapper.apply_record(later.values, link=link, owner=channel.owner, config=config).pk == target.pk
        target.refresh_from_db()
        assert target.notes == ""
        source_notes = "Company: Example company" if kind == "organization" else "Location: Another region"
        assert contact.get().notes == source_notes
        assert not contact.get().applied

        mapper.apply_record(unbound.values, link=link, owner=channel.owner, config=config)
        assert contact.get().status == "withdrawn"
        target.refresh_from_db()
        assert target.notes == ""


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param(
            "Main Street 1, 110 00 Praha 1, Czech Republic",
            ParsedAddress(street="Main Street 1", postal_code="110 00", city="Praha 1", country="CZ"),
            id="full",
        ),
        pytest.param(
            "Main Street 1\n10115  Berlin",
            ParsedAddress(street="Main Street 1", postal_code="10115", city="Berlin"),
            id="full-lines-no-country",
        ),
        pytest.param("Prague", ParsedAddress(city="Prague"), id="place"),
        pytest.param(" Vienna ,  Austria ", ParsedAddress(city="Vienna", country="AT"), id="place-country"),
        pytest.param("", None, id="blank"),
        pytest.param("  \t\n ", None, id="whitespace"),
        pytest.param("North region, available by appointment", None, id="prose"),
        pytest.param("Springfield, IL", None, id="region-code-is-no-country"),
        pytest.param("NYC", None, id="abbreviation"),
        pytest.param("Germany", None, id="country-alone"),
        pytest.param("Prague / Berlin", None, id="several-places"),
        pytest.param("Main Street 1, 1012 AB Amsterdam", None, id="postcode-letters"),
        pytest.param("Example s.r.o., Main Street 1, 110 00 Praha 1", None, id="extra-part"),
    ],
)
def test_address_from_text_reads_only_the_forms_it_knows(text: str, expected: ParsedAddress | None) -> None:
    """A place, a place and its country, or a street and a postcode-led locality; anything else is no address."""

    assert Address.objects.from_text(text) == expected


@pytest.mark.parametrize("kind", ["person", "organization"])
@pytest.mark.parametrize(
    ("location", "expected"),
    [
        pytest.param(
            "Main Street 1, 110 00 Praha 1, Czech Republic", ("Main Street 1", "Praha 1", "110 00", "CZ"), id="full"
        ),
        pytest.param("Prague", ("", "Prague", "", ""), id="place"),
        pytest.param("", None, id="blank"),
        pytest.param("  \t\n ", None, id="whitespace"),
        pytest.param("North region, available by appointment", None, id="prose"),
    ],
)
def test_linked_party_location_lands_its_address(
    source: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    location: str,
    expected: tuple[str, str, str, str] | None,
) -> None:
    """A location the address owner reads is the party's primary address; its line stays in the notes."""

    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    mapper = PartyFieldMapping()
    config = PartyMappingConfig.model_validate({"default_kind": kind})
    with system_context(reason="tests.linked_party_location"):
        channel = make_integration("linked-party-location", model=Channel)
        stream = current_stream(channel, "contacts", kind=StreamKind.RECORD_REPLICA)
        link = RecordLink.objects.observe(stream, "party")
        projected = mapper.project(
            {"display_name": "Located", "location": location}, integration=channel, external_key="party", config=config
        )
        target = mapper.apply_record(projected.values, link=link, owner=channel.owner, config=config)
        target.refresh_from_db()
        rows = list(
            Address._base_manager.filter(party_id=target.pk).values_list(
                "street", "city", "postal_code", "country", "is_primary"
            )
        )
        stated = list(Address.statements.model._base_manager.filter(link=link).values_list("status", flat=True))

    if expected is None:
        assert rows == []
        assert stated == []
    else:
        assert rows == [(*expected, True)]
        assert stated == ["asserted"]
    if location.strip():
        assert f"Location: {location}" in target.notes
    else:
        assert "Location" not in target.notes


def test_a_changed_location_moves_the_primary_and_withdraws_the_old_address(
    source: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A respelled location restates its row; a changed one becomes the primary; a cleared one withdraws it."""

    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    mapper = PartyFieldMapping()
    config = PartyMappingConfig(default_kind="organization")
    with system_context(reason="tests.linked_party_location_change"):
        channel = make_integration("linked-party-location-change", model=Channel)
        stream = current_stream(channel, "contacts", kind=StreamKind.RECORD_REPLICA)
        link = RecordLink.objects.observe(stream, "supplier")

        def sync(location: str) -> Any:
            projected = mapper.project(
                {"display_name": "Supplier", "location": location},
                integration=channel, external_key="supplier", config=config,
            )
            return mapper.apply_record(projected.values, link=link, owner=channel.owner, config=config)

        def addresses(party: Any) -> list[tuple[str, str, bool, str]]:
            return [
                (row.street, row.city, row.is_primary, row.statements.current().get(link=link).status)
                for row in Address._base_manager.filter(party_id=party.pk).order_by("pk")
            ]

        party = sync("Prague")
        assert addresses(party) == [("", "Prague", True, "asserted")]

        sync("prague")
        assert addresses(party) == [("", "prague", True, "asserted")]

        sync("Main Street 1, 110 00 Praha 1, Czechia")
        assert addresses(party) == [
            ("", "prague", False, "withdrawn"),
            ("Main Street 1", "Praha 1", True, "asserted"),
        ]
        assert list(Address.objects.canonical().filter(party_id=party.pk).values_list("city", flat=True)) == [
            "Praha 1"
        ]

        sync("   ")
        assert addresses(party) == [
            ("", "prague", False, "withdrawn"),
            ("Main Street 1", "Praha 1", False, "withdrawn"),
        ]
        assert not Address.objects.canonical().filter(party_id=party.pk).exists()


def test_a_source_address_fills_only_an_empty_primary(source: SimpleNamespace) -> None:
    """The first address a source lands fills an empty primary; a live primary is never displaced."""

    office = ParsedAddress(label="office", street="1 Main St", city="Springfield", country="US")
    depot = ParsedAddress(label="depot", street="9 Dock Rd", city="Springfield", country="US")
    with system_context(reason="tests.organizations.link"):
        link = RecordLink.objects.observe(source.organizations, "company-primary")
    organization = _ingest(source, link, replace(EXAMPLE, addresses=(office, depot)))

    def primaries() -> list[str]:
        with system_context(reason="tests.organizations.read"):
            rows = Address._base_manager.filter(party_id=organization.pk, is_primary=True)
            return list(rows.values_list("label", flat=True))

    assert primaries() == ["office"]

    with system_context(reason="tests.organizations.choose_primary"):
        Address.objects.create(
            party_id=organization.pk, label="head office", city="Capital City", is_primary=True,
            created_by_id=source.owner.pk,
        )
    assert primaries() == ["head office"]

    _ingest(source, link, replace(EXAMPLE, addresses=(depot, office)), target=organization)
    assert primaries() == ["head office"]

    # The person's own address has no source statement to withdraw: it stays live and primary.
    _ingest(source, link, replace(EXAMPLE, addresses=()), target=organization)
    assert primaries() == ["head office"]


def test_a_withdrawn_primary_address_stops_being_primary(
    source: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A removed record's address is kept but no longer live, so it is no primary; the record's return restores it."""

    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    mapper = PartyFieldMapping()
    config = PartyMappingConfig(default_kind="organization")
    with system_context(reason="tests.linked_party_location_withdrawal"):
        channel = make_integration("linked-party-location-withdrawal", model=Channel)
        stream = current_stream(channel, "contacts", kind=StreamKind.RECORD_REPLICA)
        link = RecordLink.objects.observe(stream, "supplier")
        projected = mapper.project(
            {"display_name": "Supplier", "location": "Vienna, Austria"},
            integration=channel, external_key="supplier", config=config,
        )
        party = mapper.apply_record(projected.values, link=link, owner=channel.owner, config=config)
        (address,) = Address._base_manager.filter(party_id=party.pk)
        assert (address.city, address.country, address.is_primary) == ("Vienna", "AT", True)

        mapper.withdraw_record(link)
        address.refresh_from_db()
        assert address.statements.current().get(link=link).status == "withdrawn"
        assert not address.is_primary
        assert not Address._base_manager.filter(party_id=party.pk, is_primary=True).exists()

        mapper.apply_record(projected.values, link=link, owner=channel.owner, config=config)
        address.refresh_from_db()
        assert address.statements.current().get(link=link).status == "asserted"
        assert address.is_primary


def test_a_minted_replica_party_is_proposed_as_each_earlier_party_by_name_or_address(
    source: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source lists a supplier a person named from a bill: the review offers the pair, and the pair merges.

    A party of the same name, or holding the record's address, is proposed; one of a kind the record's party
    cannot merge with, and another record of the same stream, are not.
    """

    del source
    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    mapper = PartyFieldMapping()
    config = PartyMappingConfig(default_kind="organization")

    def apply(stream: Any, key: str, row: dict[str, Any]) -> Any:
        link = RecordLink.objects.observe(stream, key)
        projected = mapper.project(row, integration=stream.integration, external_key=key, config=config)
        return mapper.apply_record(projected.values, link=link, owner=stream.integration.owner, config=config)

    with system_context(reason="tests.replica_matches"):
        channel = make_integration("replica-matches", model=Channel)
        owner = channel.owner
        stream = current_stream(channel, "contacts", kind=StreamKind.RECORD_REPLICA)
        named = Party._base_manager.create(display_name="invented  supplier LTD", owner=owner, created_by=owner)
        addressed = Party._base_manager.create(display_name="Accounts desk", owner=owner, created_by=owner)
        handle = Handle._base_manager.create(platform="email", value="billing@supplier.example", created_by=owner)
        Party.objects.assert_handle(addressed, handle, asserted_by=owner)
        Person._base_manager.create(display_name="Invented Supplier Ltd", owner=owner, created_by=owner)
        sibling = apply(stream, "sibling", {"display_name": "Invented Supplier Ltd"})
        supplier = apply(stream, "supplier", {
            "display_name": "Invented Supplier Ltd", "email": "Billing@supplier.example",
        })

    review = Party.objects.with_actor(owner).same_as_pairs()
    paired = {
        (pair.right if pair.left.pk == supplier.pk else pair.left).pk
        for pair in review if supplier.pk in {pair.left.pk, pair.right.pk}
    }
    assert paired == {named.pk, addressed.pk}
    assert sibling.pk not in paired
    assert Organization._base_manager.filter(pk=supplier.pk).exists()

    (outcome,) = Party.objects.merge_duplicates(actor=owner, sets=[[named.public_id, supplier.public_id]])
    assert (str(outcome.outcome), outcome.survivor.pk) == ("merged", supplier.pk)
    with system_context(reason="tests.replica_matches"):
        assert Party._base_manager.get(pk=named.pk).merged_into_id == supplier.pk


def test_a_minted_replica_person_is_proposed_as_a_plain_party_of_its_name_never_as_an_organization(
    source: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    del source
    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    mapper = PartyFieldMapping()
    config = PartyMappingConfig()
    with system_context(reason="tests.replica_person_matches"):
        channel = make_integration("replica-person-matches", model=Channel)
        owner = channel.owner
        stream = current_stream(channel, "contacts", kind=StreamKind.RECORD_REPLICA)
        plain = Party._base_manager.create(display_name="Ada Contractor", owner=owner, created_by=owner)
        Organization._base_manager.create(display_name="Ada Contractor", owner=owner, created_by=owner)
        link = RecordLink.objects.observe(stream, "ada")
        projected = mapper.project({"display_name": "Ada Contractor"}, integration=channel, external_key="ada",
                                   config=config)
        person = mapper.apply_record(projected.values, link=link, owner=owner, config=config)
        assert Person._base_manager.filter(pk=person.pk).exists()
        assert [{pair.left.pk, pair.right.pk} for pair in Party.objects.same_as_pairs()] == [{plain.pk, person.pk}]
