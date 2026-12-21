"""Tests for the parties GraphQL data surfaces."""

from __future__ import annotations

import importlib
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import RelationshipTuple, actor_context, system_context, to_object_ref, to_subject_ref, write_relationships

from angee.base.identity import public_subject_ref
from angee.graphql.publishing import change_feed
from angee.graphql.schema import SCHEMA_PART_KEYS, GraphQLSchemas
from angee.graphql.testing.documents import assert_private_hasura_insert_access, execute_schema
from angee.graphql.testing.documents import result_data as _data
from angee.graphql.testing.schemas import schema_addon as SchemaAddon
from angee.iam.testing import create_platform_admin as _platform_admin

Address = apps.get_model("parties", "Address")
Circle = apps.get_model("parties", "Circle")
CircleMember = apps.get_model("parties", "CircleMember")
Directory = apps.get_model("parties", "Directory")
Handle = apps.get_model("parties", "Handle")
Organization = apps.get_model("parties", "Organization")
Party = apps.get_model("parties", "Party")
Person = apps.get_model("parties", "Person")

Address = Address
Circle = Circle
Organization = Organization
Person = Person
Handle = Handle


# Import after the concrete test models are registered; the source schema resolves
# the composer-emitted runtime models through Django's app registry.
parties_schema = importlib.import_module("angee.parties.schema")
User = get_user_model()


def test_public_resource_metadata_declares_people_surface() -> None:
    """The composed public schema reports Person's Hasura resource contract."""

    schema = _schema("public")
    metadata = {item.model_label: item for item in schema.angee_resources}["parties.Person"]

    assert metadata.roots.list_name == "people"
    assert metadata.roots.detail_name == "people_by_pk"
    assert metadata.roots.aggregate_name == "people_aggregate"
    assert metadata.roots.group_name == "people_groups"
    assert metadata.roots.create_name == "insert_people_one"
    assert metadata.roots.update_name == "update_people_by_pk"
    assert metadata.roots.delete_name is None
    assert {name for name, field in metadata.query.fields.items() if field.filter} == {
        "has_open_decisions", "waits_on_me",
        "display_name",
        "created_at",
        "id",
        "family_name",
        "given_name",
        "updated_at",
    }
    assert {name for name, field in metadata.query.fields.items() if field.sort} == {
        "display_name",
        "created_at",
        "family_name",
        "given_name",
        "updated_at",
    }
    assert metadata.aggregate_fields == ("id",)
    assert set(metadata.query.axes) == {"display_name", "given_name", "family_name", "created_at"}
    # A repeated-values read leaves the null and blank name groups out through these filters.
    for name in ("display_name", "given_name", "family_name"):
        name_filter = metadata.query.fields[name].filter
        assert name_filter is not None
        assert name_filter.scalar == "String"
        assert {"isNull", "ne"} <= set(name_filter.operators)
    assert metadata.capabilities == (
        "list",
        "detail",
        "aggregate",
        "groups",
        "create",
        "update",
    )
    assert metadata.query.identity.field == "id"

    serialized = schema._schema.extensions["angee"]["resources"]
    person = {item["modelLabel"]: item for item in serialized}["parties.Person"]
    assert person["schemaName"] == "public"
    assert person["query"]["identity"]["field"] == "id"
    assert person["roots"]["list"] == "people"
    assert person["roots"]["detail"] == "people_by_pk"
    assert person["roots"]["aggregate"] == "people_aggregate"
    assert person["roots"]["groups"] == "people_groups"
    assert person["roots"]["groupsCount"] == "people_groups_count"
    assert person["roots"]["create"] == "insert_people_one"
    assert person["roots"]["update"] == "update_people_by_pk"
    assert person["roots"]["delete"] is None
    # The name axes come first, so the list offers them before "Created".
    assert list(person["query"]["axes"]) == ["display_name", "given_name", "family_name", "created_at"]
    group_dimensions = person["query"]["axes"]
    # The client lists repeated names only where a drill tells the null group apart.
    for name in ("display_name", "given_name", "family_name"):
        assert group_dimensions[name]["drill"]["nullMode"] == "isNull"
    assert {
        field: (
            dimension["server"]["input"],
            dimension["server"]["key"],
            dimension["kind"],
            dimension["drill"]["field"],
        )
        for field, dimension in group_dimensions.items()
    } == {
        "display_name": ("DISPLAY_NAME", "display_name", "column", "display_name"),
        "given_name": ("GIVEN_NAME", "given_name", "column", "given_name"),
        "family_name": ("FAMILY_NAME", "family_name", "column", "family_name"),
        "created_at": ("CREATED_AT", "created_at", "date", "created_at"),
    }
    created_at_extractions = {
        extraction["name"]: extraction for extraction in group_dimensions["created_at"]["extractions"]
    }
    assert created_at_extractions["month"] == {
        "name": "month",
        "input": "MONTH",
        "key": "created_at_month",
        "rangeKey": "created_at_month_range",
        "drill": {
            "kind": "range",
            "field": "created_at",
            "valueKey": "created_at_month",
            "rangeKey": "created_at_month_range",
            "jsonPath": None,
            "nullMode": "isNull",
            "valueTransform": None,
            "valueMap": [],
        },
    }
    assert person["defaultMeasures"] == [{"op": "count", "field": None, "input": None}]
    assert person["aggregateMeasures"] == []
    assert person["createFields"] == [
        "display_name",
        "notes",
        "name_prefix",
        "given_name",
        "additional_name",
        "family_name",
        "name_suffix",
        "nickname",
        "birthday",
        "anniversary",
        "languages",
        "occupation",
    ]
    assert person["requiredCreateFields"] == ["display_name"]
    assert person["updateFields"] == [
        "display_name",
        "notes",
        "name_prefix",
        "given_name",
        "additional_name",
        "family_name",
        "name_suffix",
        "nickname",
        "birthday",
        "anniversary",
        "languages",
        "occupation",
    ]
    display_name_field = {field["name"]: field for field in person["fields"]}["display_name"]
    assert display_name_field["creatable"] is True
    assert display_name_field["updatable"] is True
    assert display_name_field["requiredOnCreate"] is True


def test_resource_metadata_lists_the_concrete_kinds_of_an_mti_parent() -> None:
    """The Party parent names its exposed MTI children; kinds and plain models name none."""

    schema = _schema("public")
    resources = {item.model_label: item for item in schema.angee_resources}

    assert resources["parties.Party"].concrete_kinds == ("parties.Organization", "parties.Person")
    assert resources["parties.Person"].concrete_kinds == ()
    assert resources["parties.Handle"].concrete_kinds == ()

    wire = {item["modelLabel"]: item for item in schema._schema.extensions["angee"]["resources"]}
    assert wire["parties.Party"]["concreteKinds"] == ["parties.Organization", "parties.Person"]
    assert wire["parties.Handle"]["concreteKinds"] == []


def test_mti_children_read_their_parents_change_feed() -> None:
    """A kind without a feed of its own subscribes to, and publishes on, the Party feed: same key, same public id."""

    resources = {item.model_label: item for item in _schema("console").angee_resources}
    kinds = ("parties.Party", "parties.Person", "parties.Organization")

    assert {resources[label].roots.changes_name for label in kinds} == {"partyChanged"}
    assert "changes" not in resources["parties.Person"].capabilities
    assert change_feed(Person) is Party


def test_resource_metadata_omits_concrete_kinds_the_schema_does_not_expose() -> None:
    """A child without a resource in the built schema is not offered as a kind."""

    organization = parties_schema._ORGANIZATION_RESOURCE
    withheld = {id(organization.query), id(organization.mutation), *map(id, organization.types)}
    parts = {
        key: tuple(surface for surface in parties_schema.schemas["public"].get(key, ()) if id(surface) not in withheld)
        for key in SCHEMA_PART_KEYS
    }
    schema = GraphQLSchemas([SchemaAddon({"public": parts})]).build("public")
    resources = {item.model_label: item for item in schema.angee_resources}

    assert "parties.Organization" not in resources
    assert resources["parties.Party"].concrete_kinds == ("parties.Person",)


def test_contact_resource_metadata_uses_human_relation_labels() -> None:
    """Handle identity and association rows publish their human label fields."""

    resources = {item.model_label: item for item in _schema("public").angee_resources}

    assert resources["parties.Handle"].record_representation == "value"


def test_public_resource_metadata_converts_related_parties_surfaces() -> None:
    """The related contacts roots are Hasura resources, not handwritten paginated fields."""

    schema = _schema("public")
    resources = {item.model_label: item for item in schema.angee_resources}

    handle = resources["parties.Handle"]
    assert handle.roots.list_name == "handles"
    assert handle.roots.detail_name == "handles_by_pk"
    assert handle.roots.create_name is None
    assert handle.roots.update_name is None
    assert handle.roots.delete_name is None
    assert handle.create_fields == ()
    assert handle.update_fields == ()
    assert handle.capabilities == ("list", "detail", "aggregate", "groups")

    mutations = schema._schema.mutation_type.fields
    assert "insert_handles_one" not in mutations
    assert "update_handles_by_pk" not in mutations
    assert "delete_handles_by_pk" not in mutations
    assert {
        "propose_manual_contact",
        "confirm_party_statement",
        "dismiss_party_statement",
    } <= set(mutations)

    address = resources["parties.Address"]
    assert address.roots.list_name == "addresses"
    assert address.roots.detail_name == "addresses_by_pk"
    assert address.roots.create_name == "insert_addresses_one"
    assert address.roots.update_name == "update_addresses_by_pk"
    assert address.roots.delete_name == "delete_addresses_by_pk"
    assert {name for name, field in address.query.fields.items() if field.filter} == {
        "has_open_decisions", "waits_on_me",
        "id",
        "party",
        "label",
        "street",
        "city",
        "region",
        "postal_code",
        "created_at",
    }
    assert address.create_fields[0] == "party"
    country = {field.name: field for field in address.fields}["country"]
    assert country.kind == "enum"
    assert country.widget == "select"
    assert ("DE", "Germany") in {(value.value, value.description) for value in country.values}

    relationship = resources["parties.Relationship"]
    assert relationship.roots.list_name == "party_relationships"
    assert relationship.create_fields[:2] == ("party", "other_party")

    folder = resources["parties.Folder"]
    assert folder.roots.list_name == "contact_folders"
    assert folder.roots.detail_name == "contact_folders_by_pk"
    assert folder.capabilities == ("list", "detail", "aggregate")
    # The Folders page reads: a directory's sync creates and names each folder.
    assert (folder.roots.create_name, folder.roots.update_name, folder.roots.delete_name) == (None, None, None)
    assert folder.record_representation == "name"
    directory = {field.name: field for field in folder.fields}["directory"]
    assert (directory.kind, directory.relation_model_label) == ("relation", "parties.Directory")
    # The address book's RecordLink targets the folder, so its record lists that source.
    assert "integrate.RecordLink" in folder.record_edges


def test_person_hasura_insert_and_update(db: None) -> None:
    """Person writes use generated Hasura mutation roots and model-owned fields."""

    admin = _platform_admin("party-hasura-admin")
    schema = _schema("public")

    created = _data(
        execute_schema(
            schema,
            """
            mutation CreatePerson {
              insert_people_one(object: {display_name: "Ada", given_name: "Ada"}) {
                id
                display_name
                given_name
                family_name
              }
            }
            """,
            user=admin,
        )
    )["insert_people_one"]
    assert created == {
        "id": created["id"],
        "display_name": "Ada",
        "given_name": "Ada",
        "family_name": "",
    }

    updated = _data(
        execute_schema(
            schema,
            """
            mutation UpdatePerson($id: String!) {
              update_people_by_pk(pk_columns: {id: $id}, _set: {family_name: "Lovelace"}) {
                display_name
                family_name
              }
            }
            """,
            {"id": created["id"]},
            user=admin,
        )
    )["update_people_by_pk"]
    assert updated == {"display_name": "Ada", "family_name": "Lovelace"}

    with system_context(reason="test.parties.hasura_person_write.verify"):
        person = Person.objects.get(sqid=created["id"])
    assert person.display_name == "Ada"
    assert person.family_name == "Lovelace"


def test_handle_aggregate_includes_unresolved_rows(db: None) -> None:
    """Handle aggregate filters operate over the same visible row domain as lists."""

    admin = _platform_admin("party-handle-aggregate-admin")
    with system_context(reason="test.parties.handle_aggregate.seed"):
        party = Party.objects.create(display_name="Resolved party", created_by_id=admin.pk)
        Handle.objects.create(
            party=party,
            platform="email",
            value="resolved@example.com",
            normalized_value="resolved@example.com",
            created_by_id=admin.pk,
        )
        Handle.objects.create(
            platform="email",
            value="unresolved@example.com",
            normalized_value="unresolved@example.com",
            created_by_id=admin.pk,
        )

    result = _data(
        execute_schema(
            _schema("public"),
            """
            query HandleAggregateDomain {
              rows: handles(order_by: [{value: asc}]) { id value }
              all: handles_aggregate { aggregate { count } }
              unresolved: handles_aggregate(where: {party: {_is_null: true}}) {
                aggregate { count }
              }
              groups: handles_groups(group_by: [{field: PARTY}], limit: 10) {
                key { party_id }
                aggregate { count }
              }
              groups_count: handles_groups_count(group_by: [{field: PARTY}])
            }
            """,
            user=admin,
        )
    )

    assert [row["value"] for row in result["rows"]] == [
        "resolved@example.com",
        "unresolved@example.com",
    ]
    assert result["all"]["aggregate"]["count"] == 2
    assert result["unresolved"]["aggregate"]["count"] == 1
    assert {group["key"]["party_id"]: group["aggregate"]["count"] for group in result["groups"]} == {
        None: 1,
        party.sqid: 1,
    }
    assert result["groups_count"] == 2


def test_organizations_group_by_their_names_beside_domain_and_created() -> None:
    """Organization offers its names first, then its existing axes, each with its drill filter."""

    schema = _schema("public")
    resources = {item.model_label: item for item in schema.angee_resources}
    query = resources["parties.Organization"].query
    axes = query.axes

    assert list(axes) == ["display_name", "legal_name", "domain", "created_at"]
    assert all(axis.drill is not None and axis.drill.field == name for name, axis in axes.items())
    # What the client's repeated-values read relies on, as it reads it: a drill telling the
    # null group apart and text filters that leave out the null and the blank name.
    serialized = {item["modelLabel"]: item for item in schema._schema.extensions["angee"]["resources"]}
    organization = serialized["parties.Organization"]["query"]
    for name in ("display_name", "legal_name"):
        assert organization["axes"][name]["drill"]["nullMode"] == "isNull"
        assert organization["fields"][name]["filter"]["scalar"] == "String"
        assert {"isNull", "ne"} <= set(organization["fields"][name]["filter"]["operators"])


def test_repeated_organization_names_leave_out_single_and_empty_names(db: None) -> None:
    """By display or legal name, only names held more than once are listed; an empty name never is."""

    admin = _platform_admin("organizations-repeated-admin")
    with system_context(reason="test.parties.organizations_repeated.seed"):
        for display_name, legal_name in (
            ("Acme", "Acme Ltd"),
            ("Acme", "Acme Ltd"),
            ("Globex", ""),
            ("Initech", ""),
            ("Umbrella", "Umbrella Corp"),
        ):
            Organization.objects.create(display_name=display_name, legal_name=legal_name, created_by_id=admin.pk)

    result = _data(
        execute_schema(
            _schema("public"),
            """
            query RepeatedOrganizationNames {
              display: organizations_groups(
                group_by: [{field: DISPLAY_NAME}]
                where: {display_name: {_is_null: false, _neq: ""}}
                having: {count_gt: 1}
                limit: 10
              ) {
                key { display_name }
                aggregate { count }
              }
              legal: organizations_groups(
                group_by: [{field: LEGAL_NAME}]
                where: {legal_name: {_is_null: false, _neq: ""}}
                having: {count_gt: 1}
                limit: 10
              ) {
                key { legal_name }
                aggregate { count }
              }
              legal_count: organizations_groups_count(
                group_by: [{field: LEGAL_NAME}]
                where: {legal_name: {_is_null: false, _neq: ""}}
                having: {count_gt: 1}
              )
            }
            """,
            user=admin,
        )
    )

    assert {group["key"]["display_name"]: group["aggregate"]["count"] for group in result["display"]} == {"Acme": 2}
    # Globex and Initech share the empty legal name: a missing value is not a repeated one.
    assert {group["key"]["legal_name"]: group["aggregate"]["count"] for group in result["legal"]} == {"Acme Ltd": 2}
    assert result["legal_count"] == 1


def test_people_group_by_display_name_and_drill_to_a_groups_rows(db: None) -> None:
    """One group per stored name with its count; the drill reads exactly that group's rows."""

    admin = _platform_admin("people-name-groups-admin")
    with system_context(reason="test.parties.people_name_groups.seed"):
        first = Person.objects.create(display_name="Ada Lovelace", created_by_id=admin.pk)
        second = Person.objects.create(display_name="Ada Lovelace", created_by_id=admin.pk)
        Person.objects.create(display_name="Grace Hopper", created_by_id=admin.pk)

    result = _data(
        execute_schema(
            _schema("public"),
            """
            query PeopleByName {
              groups: people_groups(group_by: [{field: DISPLAY_NAME}], limit: 10) {
                key { display_name }
                aggregate { count }
              }
              groups_count: people_groups_count(group_by: [{field: DISPLAY_NAME}])
              ada: people(where: {display_name: {_eq: "Ada Lovelace"}}) { id }
            }
            """,
            user=admin,
        )
    )

    assert {group["key"]["display_name"]: group["aggregate"]["count"] for group in result["groups"]} == {
        "Ada Lovelace": 2,
        "Grace Hopper": 1,
    }
    assert result["groups_count"] == 2
    assert {row["id"] for row in result["ada"]} == {first.sqid, second.sqid}


def test_repeated_name_groups_count_only_the_rows_the_actor_reads(db: None) -> None:
    """A repeated-values read (count > 1, no empty name) counts the actor's rows, never the table.

    A name shared by one visible and one hidden person is not repeated for that actor:
    listing it would reveal that a hidden record of that name exists.
    """

    admin = _platform_admin("people-repeated-admin")
    reader = User.objects.create_user(audience="member", username="people-repeated-reader")
    with system_context(reason="test.parties.people_repeated.seed"):
        for name, readable in (
            ("Ada Lovelace", True),
            ("Ada Lovelace", False),
            ("Grace Hopper", True),
            ("Grace Hopper", True),
            ("", True),
            ("", True),
            ("Solo", True),
        ):
            person = Person.objects.create(display_name=name, created_by_id=admin.pk)
            if readable:
                _grant_reader(person.party_ptr, reader)

    query = """
        query RepeatedNames {
          groups: people_groups(
            group_by: [{field: DISPLAY_NAME}]
            where: {display_name: {_is_null: false, _neq: ""}}
            having: {count_gt: 1}
            limit: 10
          ) {
            key { display_name }
            aggregate { count }
          }
          groups_count: people_groups_count(
            group_by: [{field: DISPLAY_NAME}]
            where: {display_name: {_is_null: false, _neq: ""}}
            having: {count_gt: 1}
          )
        }
    """

    def repeated(user: Any) -> tuple[dict[str, int], int]:
        result = _data(execute_schema(_schema("public"), query, user=user))
        groups = {group["key"]["display_name"]: group["aggregate"]["count"] for group in result["groups"]}
        return groups, result["groups_count"]

    assert repeated(admin) == ({"Ada Lovelace": 2, "Grace Hopper": 2}, 2)
    assert repeated(reader) == ({"Grace Hopper": 2}, 1)


def test_a_merged_away_party_is_no_row_group_count_or_candidate_and_its_id_names_its_survivor(db: None) -> None:
    """Merged-away people and organizations leave every enumeration; a by-id read for the redirect resolves them.

    The lists, aggregates, groups (and their repeated-values HAVING), ``search_parties``,
    the People workbench's count and the parties picker read the same canonical rows,
    so the pager and "All people" agree. A trashed party that was never merged leaves
    them too, as the canonical scope's untrashed half says. ``party_record`` answers
    a merged-away id with its survivor, which the record redirect follows; handles,
    addresses and relationships keep their own canonical reads.
    """

    admin = _platform_admin("people-merged-away-admin")
    with system_context(reason="test.parties.merged_away.seed"):
        survivor = Person.objects.create(display_name="Ada Lovelace", created_by_id=admin.pk)
        merged = Person.objects.create(display_name="Ada Lovelace", created_by_id=admin.pk)
        other = Person.objects.create(display_name="Grace Hopper", created_by_id=admin.pk)
        trashed = Person.objects.create(display_name="Grace Hopper", created_by_id=admin.pk)
        kept = Organization.objects.create(display_name="Example Ltd", created_by_id=admin.pk)
        folded = Organization.objects.create(display_name="Example Ltd", created_by_id=admin.pk)
        address = Address.objects.create(party_id=merged.pk, city="Springfield", country="US", created_by_id=admin.pk)
        Party.objects.get(pk=trashed.pk).trash(reason="Entered twice.")
    with actor_context(admin):
        Party.objects.get(pk=survivor.pk).merge(records=[merged.public_id])
        Party.objects.get(pk=kept.pk).merge(records=[folded.public_id])

    result = _data(
        execute_schema(
            _schema("public"),
            """
            query MergedAway($merged: String!, $folded: String!, $other: String!) {
              people { id }
              people_aggregate { aggregate { count } }
              groups: people_groups(group_by: [{field: DISPLAY_NAME}], limit: 10) {
                key { display_name }
                aggregate { count }
              }
              repeated: people_groups(group_by: [{field: DISPLAY_NAME}], having: {count_gt: 1}, limit: 10) {
                key { display_name }
              }
              repeated_count: people_groups_count(group_by: [{field: DISPLAY_NAME}], having: {count_gt: 1})
              search: search_parties(query: "a") { id }
              workbench: people_workbench { all_count }
              organizations { id }
              organizations_aggregate { aggregate { count } }
              parties { id }
              merged_person: people_by_pk(id: $merged) { id }
              merged_record: party_record(id: $merged) { id concrete_kind }
              folded_record: party_record(id: $folded) { id concrete_kind }
              live_record: party_record(id: $other) { id concrete_kind }
              addresses { id party { id } }
            }
            """,
            variables={"merged": merged.sqid, "folded": folded.sqid, "other": other.sqid},
            user=admin,
        )
    )

    live_people = {survivor.sqid, other.sqid}
    assert {row["id"] for row in result["people"]} == live_people
    assert result["people_aggregate"]["aggregate"]["count"] == 2
    assert result["workbench"]["all_count"] == 2
    assert {group["key"]["display_name"]: group["aggregate"]["count"] for group in result["groups"]} == {
        "Ada Lovelace": 1,
        "Grace Hopper": 1,
    }
    assert result["repeated"] == [] and result["repeated_count"] == 0
    assert {row["id"] for row in result["search"]} == live_people
    assert {row["id"] for row in result["organizations"]} == {kept.sqid}
    assert result["organizations_aggregate"]["aggregate"]["count"] == 1
    assert {row["id"] for row in result["parties"]} == {*live_people, kept.sqid}
    # The concrete record roots read the same rows; the redirect reads its own field.
    assert result["merged_person"] is None
    assert result["merged_record"] == {"id": survivor.sqid, "concrete_kind": "PERSON"}
    assert result["folded_record"] == {"id": kept.sqid, "concrete_kind": "ORGANIZATION"}
    assert result["live_record"] == {"id": other.sqid, "concrete_kind": "PERSON"}
    assert result["addresses"] == [{"id": address.sqid, "party": {"id": survivor.sqid}}]


def test_a_reader_who_cannot_see_a_survivor_reads_one_people_total_in_every_read(db: None) -> None:
    """The People list, its total, the workbench count and the grouped reads agree for a restricted reader.

    The list resource and the workbench chain ``canonical()`` with the actor's
    scope applied at different points, and ``MergeableQuerySet.canonical`` builds
    its "survivor these rows do not reach" subquery from the queryset it is called
    on. For parties that subquery never decides: a party merge trashes the merged
    record, which the trash scope of ``canonical()`` drops first in either order,
    so a reader who could see only the merged copy reads it nowhere.
    """

    owner = User.objects.create_user(audience="member", username="people-restricted-owner")
    reader = User.objects.create_user(audience="member", username="people-restricted-reader")
    with system_context(reason="test.parties.restricted_reader.seed"):
        survivor = Person._base_manager.create(display_name="Ada Lovelace", created_by=owner)
        merged = Person._base_manager.create(display_name="Ada Lovelace", created_by=owner)
        namesake = Person._base_manager.create(display_name="Ada Lovelace", created_by=owner)
        other = Person._base_manager.create(display_name="Grace Hopper", created_by=owner)
    with actor_context(owner):
        for party in Party.objects.filter(pk__in=[merged.pk, namesake.pk, other.pk]):
            party.grant_record_access("viewer", reader)
        Party.objects.get(pk=survivor.pk).merge(records=[merged.public_id])

    result = _data(
        execute_schema(
            _schema("public"),
            """
            query RestrictedPeople {
              people { id }
              people_aggregate { aggregate { count } }
              groups: people_groups(group_by: [{field: DISPLAY_NAME}], limit: 10) {
                key { display_name }
                aggregate { count }
              }
              repeated: people_groups(group_by: [{field: DISPLAY_NAME}], having: {count_gt: 1}, limit: 10) {
                key { display_name }
              }
              repeated_count: people_groups_count(group_by: [{field: DISPLAY_NAME}], having: {count_gt: 1})
              workbench: people_workbench { all_count }
            }
            """,
            user=reader,
        )
    )

    listed = {row["id"] for row in result["people"]}
    groups = {group["key"]["display_name"]: group["aggregate"]["count"] for group in result["groups"]}
    assert listed == {namesake.sqid, other.sqid}
    assert result["people_aggregate"]["aggregate"]["count"] == len(listed)
    assert result["workbench"]["all_count"] == len(listed)
    assert groups == {"Ada Lovelace": 1, "Grace Hopper": 1}
    assert result["repeated"] == [] and result["repeated_count"] == 0


def test_a_repeated_name_counts_its_live_records_beside_a_merged_away_one(db: None) -> None:
    """A name stays repeated through a merge exactly while two live records share it.

    The grouped People list's "Repeated values only" must offer a survivor with its
    remaining namesake and never the record that was merged into it: of three people
    sharing a name, one merged away, the group holds the two live ones.
    """

    admin = _platform_admin("people-repeated-survivor-admin")
    with system_context(reason="test.parties.repeated_survivor.seed"):
        survivor = Person.objects.create(display_name="Ada Lovelace", created_by_id=admin.pk)
        merged = Person.objects.create(display_name="Ada Lovelace", created_by_id=admin.pk)
        namesake = Person.objects.create(display_name="Ada Lovelace", created_by_id=admin.pk)
    with actor_context(admin):
        Party.objects.get(pk=survivor.pk).merge(records=[merged.public_id])

    result = _data(
        execute_schema(
            _schema("public"),
            """
            query RepeatedSurvivor($name: String!) {
              repeated: people_groups(
                group_by: [{field: DISPLAY_NAME}]
                where: {display_name: {_is_null: false, _neq: ""}}
                having: {count_gt: 1}
                limit: 10
              ) {
                key { display_name }
                aggregate { count }
              }
              repeated_count: people_groups_count(
                group_by: [{field: DISPLAY_NAME}]
                where: {display_name: {_is_null: false, _neq: ""}}
                having: {count_gt: 1}
              )
              members: people(where: {display_name: {_eq: $name}}) { id }
            }
            """,
            variables={"name": "Ada Lovelace"},
            user=admin,
        )
    )

    assert result["repeated"] == [{"key": {"display_name": "Ada Lovelace"}, "aggregate": {"count": 2}}]
    assert result["repeated_count"] == 1
    assert {row["id"] for row in result["members"]} == {survivor.sqid, namesake.sqid}


@pytest.mark.parametrize(
    ("reads", "resolves"),
    [
        pytest.param(("merged",), False, id="a-reader-of-the-merged-record-only"),
        pytest.param(("survivor",), False, id="a-reader-of-the-survivor-only"),
        pytest.param((), False, id="a-stranger"),
        pytest.param(("merged", "survivor"), True, id="a-reader-of-both"),
    ],
)
def test_party_record_names_a_survivor_only_to_who_reads_both_records(
    db: None, reads: tuple[str, ...], resolves: bool
) -> None:
    """``party_record`` reads the id's row and the survivor each in the actor's own scope: a redirect reveals a
    survivor to nobody who could not read the record the id names, and nothing of a survivor they cannot read."""

    owner = User.objects.create_user(audience="member", username="party-record-owner")
    viewer = User.objects.create_user(audience="member", username="party-record-viewer")
    with system_context(reason="test.parties.party_record.seed"):
        survivor = Person.objects.create(display_name="Ada Lovelace", created_by_id=owner.pk)
        merged = Person.objects.create(display_name="Ada Lovelace", created_by_id=owner.pk)
        for name in reads:
            row = {"merged": merged, "survivor": survivor}[name]
            _grant_reader(Party._base_manager.get(pk=row.pk), viewer)
    with actor_context(owner):
        Party.objects.get(pk=survivor.pk).merge(records=[merged.public_id])

    result = _data(
        execute_schema(
            _schema("public"),
            "query($id: String!) { party_record(id: $id) { id concrete_kind } }",
            variables={"id": merged.sqid},
            user=viewer,
        )
    )

    expected = {"id": survivor.sqid, "concrete_kind": "PERSON"} if resolves else None
    assert result["party_record"] == expected


def test_circle_console_insert_establishes_private_creator_access(
    db: None,
) -> None:
    """A non-admin creator can create/read/write its private circle; an outsider cannot read it."""

    del db
    creator = User.objects.create_user(audience="member", username="circle-creator")
    outsider = User.objects.create_user(audience="member", username="circle-outsider")
    schema = _schema("console")

    created, readable, updated = assert_private_hasura_insert_access(
        schema,
        creator=creator,
        outsider=outsider,
        create_mutation="""
            mutation CreateCircle {
              insert_circles_one(object: {name: "Friends"}) {
                id
                name
              }
            }
            """,
        create_root="insert_circles_one",
        detail_query="""
            query Circle($id: String!) {
              circles_by_pk(id: $id) { id name description }
            }
            """,
        detail_root="circles_by_pk",
        update_mutation="""
            mutation UpdateCircle($id: String!) {
              update_circles_by_pk(
                pk_columns: {id: $id}
                _set: {description: "Creator write"}
              ) { id description }
            }
            """,
        update_root="update_circles_by_pk",
    )
    assert created["name"] == "Friends"
    assert readable == {"id": created["id"], "name": "Friends", "description": ""}
    assert updated == {"id": created["id"], "description": "Creator write"}


def test_a_persons_circle_add_is_their_decision_and_a_suggestion_waits_for_one(db: None) -> None:
    """The insert stores a person's add confirmed, in the confirmed-only reads at once.

    A suggester's row stays out of those reads until a person decides it; adding
    the same pair is that decision, and it keeps the suggester's confidence.
    """

    del db
    owner = User.objects.create_user(audience="member", username="circle-decider")
    with system_context(reason="test circle suggestion"):
        circle = Circle._base_manager.create(name="Friends", created_by=owner)
        added, suggested = (
            Person._base_manager.create(display_name=name, created_by=owner) for name in ("Ada", "Bob")
        )
        suggestion = CircleMember._base_manager.create(
            circle=circle, party=suggested, confidence=0.4, created_by=owner,
        )
    schema = _schema("console")

    def add(party: Any) -> dict[str, Any]:
        return _data(execute_schema(
            schema,
            """
            mutation AddCircleMember($circle: ID!, $party: ID!) {
              insert_circle_members_one(object: {circle: $circle, party: $party}) {
                id is_confirmed is_dismissed confidence
              }
            }
            """,
            {"circle": str(circle.sqid), "party": str(party.sqid)},
            user=owner,
        ))["insert_circle_members_one"]

    def confirmed_members() -> set[Any]:
        with actor_context(owner):
            return set(Party.objects.in_circle(circle, confirmed_only=True).values_list("pk", flat=True))

    assert add(added) | {"id": None} == {
        "id": None, "is_confirmed": True, "is_dismissed": False, "confidence": 1.0,
    }
    assert confirmed_members() == {added.pk}

    assert add(suggested) == {
        "id": str(suggestion.sqid), "is_confirmed": True, "is_dismissed": False, "confidence": 0.4,
    }
    assert confirmed_members() == {added.pk, suggested.pk}
    assert CircleMember._base_manager.filter(circle=circle).count() == 2


def _schema(name: str) -> Any:
    parts = {key: tuple(parties_schema.schemas[name].get(key, ())) for key in SCHEMA_PART_KEYS}
    return GraphQLSchemas([SchemaAddon({name: parts})]).build(name)


def _grant_reader(resource: Any, user: Any) -> None:
    """Grant one test user direct read access to ``resource``."""

    write_relationships(
        [
            RelationshipTuple(
                resource=to_object_ref(resource),
                relation="viewer",
                subject=to_subject_ref(user),
            )
        ]
    )


def test_contact_resources_accept_declared_consumer_fields(
    db: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model donor keeps read/query capabilities separate and relation writes scoped."""
    party = Party
    try:
        with monkeypatch.context() as patch:
            patch.setattr(party, "hasura_insertable_fields", ("first_met_note",), raising=False)
            patch.setattr(
                party,
                "hasura_updatable_fields",
                ("first_met_note", "introduced_by"),
                raising=False,
            )
            patch.setattr(party, "hasura_filterable_fields", ("notes",), raising=False)
            with pytest.raises(ImproperlyConfigured, match="field-gated reads"):
                importlib.reload(parties_schema)
            patch.setattr(party, "hasura_filterable_fields", ("updated_at",), raising=False)
            patch.setattr(party, "hasura_sortable_fields", ("id",), raising=False)
            patch.setattr(party, "hasura_groupable_fields", ("updated_at",), raising=False)
            importlib.reload(parties_schema)
            schema = _schema("public")
            resources = {item.model_label: item for item in schema.angee_resources}
            for label in ("parties.Party", "parties.Person", "parties.Organization"):
                resource = resources[label]
                # The shared Party type owns reads; model declarations extend
                # write/query capabilities without implicitly exposing fields.
                assert {"first_met_note", "notes", "addresses"} <= {
                    field.name for field in resource.fields if field.readable
                }
                assert {"first_met_note", "introduced_by"} <= set(resource.update_fields)
                filter_fields = schema._schema.get_type(resource.type_names.filter).fields
                assert "updated_at" in filter_fields
                assert "notes" not in filter_fields
                assert "first_met_note" not in filter_fields
                assert "addresses" not in filter_fields
                assert "updated_at" in resource.query.axes
                assert "notes" not in resource.query.axes
                assert "first_met_note" not in resource.query.axes
                assert "addresses" not in resource.query.axes
                order_fields = schema._schema.get_type(resource.type_names.order).fields
                assert "id" in order_fields
                assert "notes" not in order_fields
                if label != "parties.Party":
                    assert "first_met_note" in resources[label].create_fields

            admin = _platform_admin("party-extension-admin")
            with system_context(reason="test.parties.extension_relation.seed"):
                introducer = party.objects.create(display_name="Introducer", created_by_id=admin.pk)
                contact = party.objects.create(display_name="Contact", created_by_id=admin.pk)
            updated = _data(
                execute_schema(
                    schema,
                    """
                    mutation SetIntroducer($id: String!, $introducedBy: ID!) {
                      update_parties_by_pk(
                        pk_columns: {id: $id}
                        _set: {introduced_by: $introducedBy}
                      ) { id introduced_by { id } }
                    }
                    """,
                    {"id": contact.sqid, "introducedBy": introducer.sqid},
                    user=admin,
                )
            )["update_parties_by_pk"]
            assert updated == {
                "id": contact.sqid,
                "introduced_by": {"id": introducer.sqid},
            }
    finally:
        importlib.reload(parties_schema)


def test_a_confirmed_handle_reads_as_the_persons_statement_beside_its_producer(db: None) -> None:
    """The Identity tab's shape: confirming publishes the person's preferred statement; the producer keeps its row."""

    admin = _platform_admin("party-statement-confirmed-admin")
    with system_context(reason="test.parties.confirmed_statement.seed"):
        party = Party.objects.create(display_name="Ada Lovelace", created_by_id=admin.pk)
        handle = Handle.objects.create(
            platform="email",
            value="ada@example.com",
            normalized_value="ada@example.com",
            created_by_id=admin.pk,
        )
        rule = Party.objects.rule_source("display_name")
        producer = Party.objects.assert_handle(party, handle, asserted_by=rule, confidence=0.4)
        decision = producer.with_actor(admin).confirm()

    query = "query Statements { party_statements { id source_kind confidence is_confirmed is_dismissed } }"
    rows = _data(execute_schema(_schema("public"), query, user=admin))["party_statements"]

    assert rows == [
        {"id": decision.sqid, "source_kind": "PERSON", "confidence": 1.0, "is_confirmed": True, "is_dismissed": False}
    ]
    with system_context(reason="test.parties.confirmed_statement.read"):
        producer.refresh_from_db()
    assert (producer.source_kind, producer.confidence, producer.is_confirmed) == ("rule", 0.4, False)


def test_statement_reads_never_widen_what_the_party_reader_sees(db: None) -> None:
    """``asserted_by`` names a principal only when the reader may read it; evidence keeps its own gates."""

    from angee.integrate.testing.records import make_integration
    from angee.provenance.statements import (
        SourceKind,
    )

    admin = _platform_admin("statement-visibility-admin")
    reader = User.objects.create_user(audience="member", username="statement-visibility-reader")
    with system_context(reason="test.parties.statement_visibility.seed"):
        party = Party.objects.create(display_name="Ada Lovelace", created_by_id=admin.pk)
        private = Party.objects.create(display_name="Private", created_by_id=admin.pk)
        _grant_reader(party, reader)
        directory = make_integration("statement-visibility-directory", model=Directory)
        card_handle = Handle.objects.create(platform="email", value="card@example.com", created_by_id=reader.pk)
        own_handle = Handle.objects.create(platform="email", value="own@example.com", created_by_id=reader.pk)
        statement_model = Party.statements.model
        card = statement_model._base_manager.create(
            subject=party,
            handle=card_handle,
            aspect="handle",
            asserted_by=str(to_subject_ref(directory)),
            source_kind=SourceKind.DIRECTORY,
        )
        own = statement_model._base_manager.create(
            subject=party,
            handle=own_handle,
            aspect="handle",
            asserted_by=str(to_subject_ref(reader)),
            source_kind=SourceKind.PERSON,
            evidence=[
                {"model": "parties.Party", "id": party.public_id, "pointer": "/display_name"},
                {"model": "parties.Party", "id": private.public_id},
            ],
        )

    query = """
        query Statements {
          party_statements(order_by: [{created_at: asc}]) {
            id asserted_by evidence { model id pointer } subject { id } handle { id }
          }
        }
    """
    as_reader = _data(execute_schema(_schema("public"), query, user=reader))["party_statements"]
    assert as_reader == [
        {
            "id": card.sqid,
            "asserted_by": "directory",
            "evidence": [],
            "subject": {"id": party.sqid},
            "handle": {"id": card_handle.sqid},
        },
        {
            "id": own.sqid,
            "asserted_by": str(public_subject_ref(to_subject_ref(reader))),
            "evidence": [{"model": "parties.Party", "id": party.public_id, "pointer": "/display_name"}],
            "subject": {"id": party.sqid},
            "handle": {"id": own_handle.sqid},
        },
    ]
    as_admin = _data(execute_schema(_schema("public"), query, user=admin))["party_statements"]
    assert as_admin[0]["asserted_by"] == str(public_subject_ref(to_subject_ref(directory)))
    assert as_admin[1]["evidence"] == [
        {"model": "parties.Party", "id": party.public_id, "pointer": "/display_name"},
        {"model": "parties.Party", "id": private.public_id, "pointer": ""},
    ]


def test_a_statement_read_under_system_context_answers_as_its_reader_and_remembers_nothing(
    db: None,
) -> None:
    """Under system_context the statement read returns the same evidence as for a reader, and the memo stays empty."""

    from angee.provenance.statements import SourceKind

    admin = _platform_admin("statement-sudo-admin")
    reader = User.objects.create_user(audience="member", username="statement-sudo-reader")
    with system_context(reason="test.parties.statement_sudo.seed"):
        party = Party.objects.create(display_name="Ada Lovelace", created_by_id=admin.pk)
        private = Party.objects.create(display_name="Private", created_by_id=admin.pk)
        _grant_reader(party, reader)
        handle = Handle.objects.create(platform="email", value="sudo@example.com", created_by_id=reader.pk)
        statement_model = Party.statements.model
        statement = statement_model._base_manager.create(
            subject=party,
            handle=handle,
            aspect="handle",
            asserted_by=str(to_subject_ref(reader)),
            source_kind=SourceKind.PERSON,
            evidence=[
                {"model": "parties.Party", "id": party.public_id, "pointer": "/display_name"},
                {"model": "parties.Party", "id": private.public_id},
            ],
        )

    def answers(row: Any) -> tuple[Any, ...]:
        return (
            [(ref.model, ref.id, ref.pointer) for ref in row.readable_evidence(reader)],
            [(ref.model, ref.id, record.pk) for ref, record in row.readable_evidence_records(reader)],
            row.readable_asserting_source(reader),
        )

    [read] = statement_model.objects.for_reader(reader).filter(pk=statement.pk)
    expected = answers(read)
    assert expected == (
        [("parties.Party", party.public_id, "/display_name")],
        [("parties.Party", party.public_id, party.pk)],
        to_subject_ref(reader),
    )
    with system_context(reason="test.parties.statement_sudo.read"):
        [elevated] = statement_model.objects.for_reader(reader).filter(pk=statement.pk)
        assert "_provenance_readable_statement" not in vars(elevated)
        assert answers(elevated) == expected
        assert "_provenance_readable_statement" not in vars(elevated)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("row_count", [2, 8])
def test_statement_reference_reads_have_a_page_query_budget(
    django_assert_num_queries: Any,
    row_count: int,
) -> None:
    """Evidence and asserting principals add a fixed query count, not one per statement."""

    admin = _platform_admin(f"statement-query-budget-{row_count}")
    with system_context(reason="test.parties.statement_query_budget.seed"):
        for index in range(row_count):
            party = Party.objects.create(display_name=f"Party {index}", created_by=admin)
            handle = Handle.objects.create(
                platform="email",
                value=f"statement-query-{row_count}-{index}@example.test",
                created_by=admin,
            )
            Party.objects.assert_handle(
                party,
                handle,
                asserted_by=admin,
                evidence=[party],
            )
    schema = _schema("public")
    query = "query Statements { party_statements { asserted_by evidence { model id } } }"
    # The same count for 2 and 8 rows is the invariant: the page's evidence and asserting
    # principals are admitted in batches; nothing scales with the statement count.
    # 0.31 (15 -> 11): the revision witness, the page, and per batch its rows and one gated-field decision,
    # plus five witnesses of the platform admin's constant ``admin->member`` arm, one per scope that has it.
    # 0.31.5 (11 -> 9): the decision cache keeps the constant-arm witness for the two scopes whose
    # types read no model column; three witnesses remain, one per live scope.
    # 0.34.0 (9 -> 7): witnesses are decided and kept per arm. The platform admin's
    # ``admin->member`` arm reads no model column, so one witness serves the live scopes too.
    # 0.35 (7 -> 8): the operation's evaluator scope reads the admin's grant profile once. The
    # admin holds the constant arm, so no witness is saved in exchange.
    with django_assert_num_queries(8):
        rows = _data(execute_schema(schema, query, user=admin))["party_statements"]
    assert len(rows) == row_count


def test_party_statements_group_only_by_axes_the_party_reader_may_read() -> None:
    """No handle-column axis: its group keys would read handle rows the reader may not read."""

    sdl = str(_schema("public"))
    assert "HANDLE__VALUE" not in sdl
    assert "SUBJECT__DISPLAY_NAME" in sdl


def test_merge_scalar_fields_follow_the_party_and_person_projections(db: None) -> None:
    """Each projection declares the merge scalars it carries; a person adds its own."""

    del db
    admin = _platform_admin("party-merge-fields-admin")
    with system_context(reason="test.parties.merge_fields.seed"):
        person = Person.objects.create(display_name="Readable person", created_by=admin)
    data = _data(execute_schema(
        _schema("public"),
        """query MergeFields($id: String!) {
          parent: parties_by_pk(id: $id) { merge_scalar_fields }
          person: people_by_pk(id: $id) { merge_scalar_fields }
        }""",
        variables={"id": person.sqid}, user=admin,
    ))
    assert data["parent"]["merge_scalar_fields"] == list(person.merge_common_scalar_fields)
    assert data["person"]["merge_scalar_fields"] == list(person.merge_scalar_fields)
    assert set(person.merge_common_scalar_fields) < set(person.merge_scalar_fields)


_CERTAIN = """query Certain {
  certain_same_as_pairs(limit: 10) { normalized_value left { id } right { id } survivor { id } }
}"""

_PREVIEW = """query Preview($sets: [[ID!]!]!) {
  duplicate_set_previews(sets: $sets, certain: true) {
    members { id display_name created_at statements { source_kind handle { value } } }
    survivor { id }
    outcome
    reason
    digest
    disagreements { field values shown }
  }
}"""

_MERGE = """mutation Merge($sets: [[ID!]!]!, $digests: [String!]!) {
  merge_duplicates(sets: $sets, certain: true, digests: $digests) { members outcome reason survivor { id } }
}"""


def test_a_person_lists_previews_and_merges_a_certain_pair_through_the_schema(db: None) -> None:
    """A non-admin owner reads the certain pair, its preview and merges it; an anonymous request is refused."""

    del db
    owner = User.objects.create_user(audience="member", username="certain-pair-owner")
    with system_context(reason="test.parties.certain_pair"):
        handle = Handle._base_manager.create(platform="email", value="zoe@example.com", created_by=owner)
        older = Person._base_manager.create(display_name="Zoë Example", created_by=owner)
        Party.objects.assert_handle(older, handle, asserted_by=owner)
        newer = Person._base_manager.create(display_name="Zoe Example", created_by=owner)
        Party.objects.propose_claimed_handle_as_system(
            newer, handle, evidence=handle, reason="tests.claim",
        )
        Party.objects.reconcile_same_as()
    console = _schema("console")
    sets = {"sets": [[older.sqid, newer.sqid]]}

    anonymous = execute_schema(console, _MERGE, {**sets, "digests": [""]})
    assert [error.message for error in anonymous.errors or ()] == ["Authentication required."]

    assert _data(execute_schema(console, _CERTAIN, user=owner))["certain_same_as_pairs"] == [
        {"normalized_value": "zoe@example.com", "left": {"id": older.sqid}, "right": {"id": newer.sqid},
         "survivor": {"id": older.sqid}},
    ]
    (preview,) = _data(execute_schema(console, _PREVIEW, sets, user=owner))["duplicate_set_previews"]
    assert ([member["id"] for member in preview["members"]], preview["survivor"], preview["outcome"]) == (
        [older.sqid, newer.sqid], {"id": older.sqid}, None,
    )
    assert preview["disagreements"] == [
        {"field": "display_name", "values": ["Zoë Example", "Zoe Example"], "shown": "Zoë Example"},
    ]
    assert {row["source_kind"] for row in preview["members"][1]["statements"]} == {"RULE"}
    assert preview["digest"]
    merge = {**sets, "digests": [preview["digest"]]}
    assert _data(execute_schema(console, _MERGE, merge, user=owner))["merge_duplicates"] == [
        {"members": [older.sqid, newer.sqid], "outcome": "MERGED", "reason": "", "survivor": {"id": older.sqid}},
    ]


# What the batch merge dialog selects of each set (the web fragment's ``DuplicateSetPreviews``).
_DIALOG = """query DuplicateSetPreviews($sets: [[ID!]!]!) {
  duplicate_set_previews(sets: $sets) {
    outcome
    reason
    survivor { id }
    members {
      id display_name concrete_kind created_at first_met_note
      statements { id source_kind handle { id platform value } }
    }
    disagreements { field values shown }
  }
}"""


def test_the_dialog_read_costs_the_same_for_one_set_as_for_many_through_the_schema(db: None) -> None:
    """The whole dialog document costs as much for one pair as for fifty pairs or fifty sets of ten.

    The members reach the schema outside the optimizer: their kind and their
    statements' handles are batched, and every field gate is asked for the batch.
    """

    del db
    from angee.parties.tests.test_parties_duplicates import _people

    owner = User.objects.create_user(audience="member", username="dialog-read-owner")
    sets = [_people(owner, *(f"Zoe Example {index}" for _ in range(10)), value=f"zoe{index}@example.com")
            for index in range(50)]
    console = _schema("console")

    def read(chosen: list[list[Any]]) -> tuple[int, Any]:
        with CaptureQueriesContext(connection) as queries:
            data = _data(execute_schema(console, _DIALOG, {"sets": [[p.sqid for p in members] for members in chosen]},
                                        user=owner))
        return len(queries.captured_queries), data["duplicate_set_previews"]

    one, _previews = read([sets[0][:2]])
    pairs, previews = read([members[:2] for members in sets])
    tens, ten_previews = read(sets)

    assert one == pairs == tens
    assert [row["outcome"] for row in previews + ten_previews] == [None] * 100
    first = previews[0]
    assert [member["concrete_kind"] for member in first["members"]] == ["PERSON", "PERSON"]
    assert [{row["handle"]["value"] for row in member["statements"]} for member in first["members"]] == [
        {"zoe0@example.com"}, {"zoe0@example.com"},
    ]
