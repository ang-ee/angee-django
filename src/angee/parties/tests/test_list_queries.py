"""Contact list projections keep related reads bounded by the page."""

from functools import partial

import pytest
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from rebac import SubjectRef, actor_context, system_context

from angee.base.testing.permissions import grant_test_relation
from angee.base.testing.queries import assert_flat_list_queries
from angee.graphql.testing.documents import measure_graphql_document
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.nexus import schema as nexus_schema
from angee.parties import schema as parties_schema

Person = apps.get_model("parties", "Person")
Organization = apps.get_model("parties", "Organization")
Handle = apps.get_model("parties", "Handle")
Address = apps.get_model("parties", "Address")
Party = apps.get_model("parties", "Party")
Tie = apps.get_model("nexus", "Tie")
Cadence = apps.get_model("nexus", "Cadence")


@pytest.mark.django_db
@pytest.mark.parametrize(("root", "field"), [
    (root, field) for root in ("parties", "people")
    for field in ("concrete_kind", "handles { id }", "addresses { id }", "merge_scalar_fields")
] + [("parties", "tie { id }"), ("parties", "cadence { id }"), ("organizations", "handles { id }")])
def test_contact_fields_are_flat(root, field, record_property):
    actor = create_user("contact-list-reader")

    def make_rows(size):
        with system_context(reason="tests.contact_list.seed"):
            model = Organization if root == "organizations" else Person
            for index in range(size):
                party = model.objects.create(display_name=f"Contact {index}", owner=actor)
                Handle.objects.create(party=party, platform="email", value=f"contact-{index}@example.com")
                Address.objects.create(party=party)

    schema = addon_schema(parties_schema.schemas, "console", nexus_schema.schemas)
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root=root, selection=f"id {field}",
        make_rows=make_rows, actor=actor,
    )
    record_property("queries_2_and_12", [read.statements for read in reads])


@pytest.mark.django_db
def test_viewer_ties_without_user_are_null(record_property):
    with system_context(reason="fixtures.load"):
        group = apps.get_model("iam", "Group").objects.create(name="Contact readers")
        actor = SubjectRef.of("auth/group", str(group.pk), "member")
        identity = Person.objects.create(display_name="Contact without a user")
        grant_test_relation(Party.objects.get(pk=identity.pk), "editor", actor)
    parties = []

    def make_rows(size):
        with system_context(reason="fixtures.load"):
            for index in range(size):
                party = Person.objects.create(display_name=f"Target {index}")
                parties.append(party)
                grant_test_relation(Party.objects.get(pk=party.pk), "editor", actor)
                Tie.objects.create(party_a=identity, party_b=party, message_count=17)

    schema = addon_schema(parties_schema.schemas, "console", nexus_schema.schemas)
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema, user=AnonymousUser()),
        root="parties", selection="id tie { id }", make_rows=make_rows, actor=actor,
        arguments='where: {display_name: {_like: "Target %"}}',
    )
    assert all(row["tie"] is None for read in reads for row in read.data["parties"])
    with actor_context(actor):
        assert Tie.objects.measurements().count() == 12
        assert Party.objects.identity_for_user_id(None) is not None
        for party in parties:
            row = Party.objects.get(pk=party.pk)
            assert nexus_schema.PartyNexusExtension.tie.base_resolver.wrapped_func(row, None) is None
    record_property("queries_2_and_12", [read.statements for read in reads])


@pytest.mark.django_db
def test_viewer_relations_preserve_private_measurement_gates():
    owner, viewer = create_user("tie-owner"), create_user("tie-reader")
    with system_context(reason="fixtures.load"):
        # Canonical party_a owns the measurements. The reader may see its name, not its metrics.
        target = Person.objects.create(display_name="Target", owner=owner)
        target_parent = Party.objects.get(pk=target.pk)
        identity = Person.objects.for_user(viewer)
        tie = Tie.objects.create(party_a=target, party_b=identity, message_count=17, gravity=0.8)
        cadence = Cadence.objects.create(party=target, user=viewer, cadence_days=14)
    grant_test_relation(target_parent, "viewer", viewer)
    schema = addon_schema(parties_schema.schemas, "console", nexus_schema.schemas)
    document = "{ parties { id tie { id message_count } cadence { id cadence_days } } }"
    read = measure_graphql_document(schema, document, {}, actor=viewer)
    row = next(row for row in read.data["parties"] if row["id"] == target.sqid)
    assert row["tie"] is None
    assert row["cadence"] == {"id": cadence.sqid, "cadence_days": 14}
    with actor_context(viewer):
        assert Tie.objects.for_parties(identity, target) is None
    # The same row becomes eligible only after its owning write permission changes.
    grant_test_relation(target_parent, "editor", viewer)
    read = measure_graphql_document(schema, document, {}, actor=viewer)
    row = next(row for row in read.data["parties"] if row["id"] == target.sqid)
    assert row["tie"] == {"id": tie.sqid, "message_count": 17}
    with actor_context(viewer):
        assert Tie.objects.for_parties(identity, target).pk == tie.pk


@pytest.mark.django_db
def test_viewer_tie_from_user_is_not_reused_without_user():
    viewer = create_user("tie-cache-viewer")
    with system_context(reason="fixtures.load"):
        identity = Person.objects.for_user(viewer)
        party = Person.objects.create(display_name="Target", owner=viewer)
        tie = Tie.objects.create(party_a=identity, party_b=party)
        group = apps.get_model("iam", "Group").objects.create(name="Contact reader")
    resolve = nexus_schema.PartyNexusExtension.tie.base_resolver.wrapped_func
    with actor_context(viewer):
        row = Party.objects.get(pk=party.pk)
        assert resolve(row, None).pk == tie.pk
    with actor_context(SubjectRef.of("auth/group", str(group.pk), "member")):
        assert resolve(row, None) is None


@pytest.mark.django_db
def test_populated_viewer_relations_are_flat(record_property):
    actor = create_user("populated-tie-reader")
    expected = {}

    def make_rows(size):
        with system_context(reason="fixtures.load"):
            identity = Person.objects.for_user(actor)
            for index in range(size):
                party = Person.objects.create(display_name=f"Contact {index}", owner=actor)
                tie = Tie.objects.create(party_a=identity, party_b=party, message_count=index, gravity=0.8)
                cadence = Cadence.objects.create(party=party, user=actor, cadence_days=14)
                expected[party.sqid] = (tie.sqid, index, cadence.sqid)

    schema = addon_schema(parties_schema.schemas, "console", nexus_schema.schemas)
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root="parties",
        selection="id tie { id message_count } cadence { id cadence_days }",
        actor=actor, make_rows=make_rows, arguments='where: {display_name: {_like: "Contact %"}}',
    )
    for row in reads[1].data["parties"]:
        assert (row["tie"]["id"], row["tie"]["message_count"], row["cadence"]["id"]) == expected[row["id"]]
        assert row["cadence"]["cadence_days"] == 14
    record_property("queries_2_and_12", [read.statements for read in reads])
