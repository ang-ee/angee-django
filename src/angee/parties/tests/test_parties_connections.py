"""Social connection imports land through the party and relationship managers."""

from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import system_context

from angee.integrate.states import StreamKind
from angee.integrate.testing.records import current_stream, make_integration
from angee.messaging.backends import ManualChannelBackend, ParsedHandle
from angee.parties.connections import ParsedConnection
from angee.provenance.statements import SourceKind

Channel = apps.get_model("messaging", "Channel")
Handle = apps.get_model("parties", "Handle")
Organization = apps.get_model("parties", "Organization")
Party = apps.get_model("parties", "Party")
Person = apps.get_model("parties", "Person")
RecordLink = apps.get_model("integrate", "RecordLink")
Relationship = apps.get_model("parties", "Relationship")
RelationshipKind = apps.get_model("parties", "RelationshipKind")


def test_connection_replay_keeps_one_person_and_its_source_relationships(db, monkeypatch):
    """A replayed export record lands on the same Person, link and edges."""

    del db
    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    with system_context(reason="parties.connection.replay"):
        user = get_user_model().objects.create_user(audience="member", username="connection-owner")
        channel = make_integration("connection-replay", model=Channel, backend_class="manual")
        for slug in ("acquaintance", "employee"):
            RelationshipKind.objects.get_or_create(slug=slug, defaults={"name": slug.title()})
        stream = current_stream(channel, "connections", kind=StreamKind.RECORD_REPLICA)
        link = RecordLink.objects.observe(stream, "friend:42")
        parsed = ParsedConnection(
            handle=ParsedHandle(platform="facebook", value="friend42", external_id="42", display_name="Friend"),
            organization="Example employer",
            title="Researcher",
        )
        (first,) = Party.objects.ingest_connections(
            [(parsed, link)], created_by_id=user.pk, asserted_by=channel.integration_ptr,
        )
        (second,) = Party.objects.ingest_connections(
            [(parsed, link)], created_by_id=user.pk, asserted_by=channel.integration_ptr,
        )
        anchor = Party.objects.for_user(user)

        assert first.pk == second.pk
        assert Person.objects.filter(pk=first.pk).count() == 1
        link.refresh_from_db()
        assert link.target_object_id == str(first.pk)
        assert Relationship.objects.filter(party_id=anchor.pk, other_party_id=first.pk).count() == 1
        assert Relationship.objects.filter(party_id=first.pk, other_name="Example employer").count() == 1
        first.refresh_from_db()
        assert first.handle_count == 1
        assert Handle.objects.get(platform="facebook", value="friend42").party_id == first.pk


def test_a_reimport_renames_or_drops_the_employer_on_the_links_own_edge(db, monkeypatch):
    """A free-text employer is a value of the link's own edge, for the connections import as for a directory."""

    del db
    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    with system_context(reason="parties.connection.employer"):
        user = get_user_model().objects.create_user(audience="member", username="connection-employer-importer")
        channel = make_integration("connection-employer", model=Channel, backend_class="manual")
        for slug in ("acquaintance", "employee"):
            RelationshipKind.objects.get_or_create(slug=slug, defaults={"name": slug.title()})
        stream = current_stream(channel, "connections", kind=StreamKind.RECORD_REPLICA)
        link = RecordLink.objects.observe(stream, "friend:7")
        handle = ParsedHandle(platform="facebook", value="friend7", external_id="7", display_name="Friend")

        def land(organization):
            parsed = ParsedConnection(handle=handle, organization=organization, title="Researcher")
            (person,) = Party.objects.ingest_connections(
                [(parsed, link)], created_by_id=user.pk, asserted_by=channel.integration_ptr,
            )
            edges = Relationship.objects.filter(party_id=person.pk, kind__slug="employee")
            claims = dict(Relationship.statements.model.objects.filter(link=link).values_list("subject_id", "status"))
            return [(edge.pk, edge.other_name, claims.get(edge.pk)) for edge in edges.order_by("pk")]

        ((edge, name, status),) = land("Example employer")
        assert (name, status) == ("Example employer", "asserted")
        assert land("Renamed employer") == [(edge, "Renamed employer", "asserted")]
        assert land("") == [(edge, "Renamed employer", "withdrawn")]


def test_a_connection_handle_is_identified_by_an_identifier_or_its_typed_confidence():
    """A name alone never identifies an account; an adapter's confidence overrides the inference."""

    named = ParsedHandle(platform="facebook", value="Friend", display_name="Friend")
    assert not Handle.identified_connection(named)
    assert Handle.identified_connection(ParsedHandle(platform="facebook", value="friend42", external_id="42"))
    assert Handle.identified_connection(ParsedHandle(platform="email", value="friend@example.test"))
    assert Handle.identified_connection(ParsedHandle(platform="facebook", value="Friend", confidence=1.0))


def test_a_reimport_of_a_handle_an_organization_holds_lands_on_the_imports_earlier_person(db, monkeypatch):
    """An organization is nobody's person: the import finds the person its earlier run linked, and mints none."""

    del db
    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    with system_context(reason="parties.connection.organization_holder"):
        user = get_user_model().objects.create_user(audience="member", username="connection-organization-importer")
        channel = make_integration("connection-organization", model=Channel, backend_class="manual")
        RelationshipKind.objects.get_or_create(slug="acquaintance", defaults={"name": "Acquaintance"})
        stream = current_stream(channel, "connections", kind=StreamKind.RECORD_REPLICA)
        link = RecordLink.objects.observe(stream, "friend:9")
        parsed = ParsedConnection(
            handle=ParsedHandle(platform="facebook", value="friend9", external_id="9", display_name="Friend")
        )
        (first,) = Party.objects.ingest_connections(
            [(parsed, link)], created_by_id=user.pk, asserted_by=channel.integration_ptr,
        )
        company = Organization.objects.create(display_name="Example Ltd", created_by=user)
        Handle.objects.filter(platform="facebook", value="friend9").update(party=company)

        (second,) = Party.objects.ingest_connections(
            [(parsed, link)], created_by_id=user.pk, asserted_by=channel.integration_ptr,
        )

        assert second.pk == first.pk
        assert Person.objects.count() == 2  # The importer's own person and the friend.


def test_a_reimport_whose_earlier_person_is_trashed_mints_a_new_one(db, monkeypatch):
    """A trashed person is nobody's: the import's fallback to its earlier run's person passes over them."""

    del db
    monkeypatch.setattr(ManualChannelBackend, "source_kind", SourceKind.IMPORT)
    with system_context(reason="parties.connection.trashed"):
        user = get_user_model().objects.create_user(audience="member", username="connection-trashed-importer")
        channel = make_integration("connection-trashed", model=Channel, backend_class="manual")
        RelationshipKind.objects.get_or_create(slug="acquaintance", defaults={"name": "Acquaintance"})
        stream = current_stream(channel, "connections", kind=StreamKind.RECORD_REPLICA)
        link = RecordLink.objects.observe(stream, "friend:11")
        parsed = ParsedConnection(handle=ParsedHandle(platform="facebook", value="Friend", display_name="Friend"))
        (first,) = Party.objects.ingest_connections(
            [(parsed, link)], created_by_id=user.pk, asserted_by=channel.integration_ptr,
        )
        first.trash(reason="Removed by its holder")

        (second,) = Party.objects.ingest_connections(
            [(parsed, link)], created_by_id=user.pk, asserted_by=channel.integration_ptr,
        )

        assert second.pk != first.pk
        assert not Person._base_manager.get(pk=second.pk).is_trashed
