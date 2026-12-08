"""Shared party identity stays readable while contact fields require write access."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from graphql import parse, validate
from rebac import (
    PermissionDenied,
    RelationshipTuple,
    actor_context,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.backends import backend
from rebac.backends.local import LocalBackend
from rebac.evaluator import evaluator_scope
from rebac.resources import model_resource_type

from angee.base.testing.queries import statement_startswith
from angee.graphql.data.hasura import hasura_model_resource
from angee.graphql.testing.documents import execute_schema, result_data
from angee.messaging.testing.schemas import nexus_console_schema as nexus_schema
from angee.parties.tests.test_parties_graphql import parties_schema

Handle = apps.get_model("parties", "Handle")
Organization = apps.get_model("parties", "Organization")
Party = apps.get_model("parties", "Party")
Person = apps.get_model("parties", "Person")
Tie = apps.get_model("nexus", "Tie")

PARTY_PRIVATE: dict[str, Any] = {
    "notes": "Private notes",
    "first_met_note": "Private introduction",
    "handle_count": 7,
}
PERSON_PRIVATE: dict[str, Any] = {
    **PARTY_PRIVATE,
    "birthday": date(1990, 2, 3),
    "anniversary": date(2020, 4, 5),
}
NICKNAME = "Addie"
"""A person's nickname is identity: whoever reads the person reads it, as the name parts."""
PARTY_SELECTION = "id display_name notes first_met_note handle_count"
PERSON_SELECTION = f"{PARTY_SELECTION} nickname birthday anniversary"


@pytest.fixture
def redaction_schema(db: Any) -> Iterator[None]:
    """Reuse the real composed permission fragments, including messaging and spaces, with redacted reads."""

    with override_settings(REBAC_FIELD_READ_MODE="redact"):
        yield


@pytest.fixture(scope="module")
def identity_graphql() -> Any:
    """Reuse the existing parties/messaging/nexus GraphQL composition."""

    return nexus_schema()


def _grant(row: Any, actor: Any, relation: str = "viewer") -> None:
    write_relationships([RelationshipTuple(to_object_ref(row), relation, to_subject_ref(actor))])


def _allowed(row: Any, actor: Any, action: str = "read") -> bool:
    return bool(
        backend()
        .check_access(
            subject=to_subject_ref(actor),
            action=action,
            resource=to_object_ref(row),
        )
        .allowed
    )


@pytest.mark.parametrize("model", (Party, Person, Organization))
def test_viewer_grant_reaches_mti_without_private_fields_or_write_access(
    redaction_schema: None, model: type,
) -> None:
    users = get_user_model()
    owner = users.objects.create_user(audience="member", username="selected-identity-owner")
    reader = users.objects.create_user(audience="member", username="selected-identity-reader", kind="service")
    outsider = users.objects.create_user(audience="member", username="selected-identity-outsider")
    with system_context(reason="fixtures.load"):
        selected = model.objects.create(display_name="Selected identity", created_by=owner, **PARTY_PRIVATE)
        other = Party.objects.create(display_name="Unselected identity", created_by=owner)
        parent = Party.objects.get(pk=selected.pk)
        handle = Handle.objects.create(platform="email", value="private@example.test", party=parent, created_by=owner)
    if model is not Party:
        # The canonical Party owns the one share surface; an MTI child declares none.
        with pytest.raises(ValueError, match="viewer"):
            selected.with_actor(owner).grant_record_access("viewer", reader)
    parent.with_actor(owner).grant_record_access("viewer", reader)
    # Repeating the share is idempotent.
    parent.grant_record_access("viewer", reader)
    assert len(parent.direct_record_access(("viewer",))) == 1
    for row in (parent, selected):
        assert _allowed(row, reader)
        assert type(row).objects.with_actor(reader).filter(pk=row.pk).exists()
        for action in ("read__notes", "read__first_met_note", "read__handle_count", "write"):
            assert not _allowed(row, reader, action)
    assert _allowed(handle, reader)
    assert not _allowed(other, reader)
    with pytest.raises(PermissionDenied):
        parent.with_actor(reader).grant_record_access("viewer", outsider)
    parent.with_actor(owner).revoke_record_access("viewer", reader)
    assert not _allowed(parent, reader)
    assert not _allowed(selected, reader)


@pytest.fixture
def shared_parties(redaction_schema: None) -> SimpleNamespace:
    """Seed viewer and editor shares, and unrelated private identities."""

    user_model = get_user_model()
    owner = user_model.objects.create_user(audience="member", username="identity-owner")
    reader = user_model.objects.create_user(audience="member", username="identity-reader")
    other_reader = user_model.objects.create_user(audience="member", username="other-party-reader")
    outsider = user_model.objects.create_user(audience="member", username="identity-outsider")
    private_reader = user_model.objects.create_user(audience="member", username="private-reader")
    account = user_model.objects.create_user(audience="member", username="shared-account")
    with system_context(reason="fixtures.load"):
        person = Person.objects.create(
            display_name="Shared account",
            user=account,
            created_by=owner,
            updated_by=owner,
            nickname=NICKNAME,
            **PERSON_PRIVATE,
        )
        accountless = Person.objects.create(display_name="Shared accountless party", created_by=owner, **PERSON_PRIVATE)
        party = Party.objects.create(display_name="Shared party", created_by=owner, **PARTY_PRIVATE)
        unshared = Person.objects.create(display_name="Unshared", created_by=owner, **PERSON_PRIVATE)
        other = Person.objects.create(display_name="Other shared party", created_by=owner, **PERSON_PRIVATE)
        parent = Party.objects.get(pk=person.pk)
        for row in (parent, accountless.party_ptr, party):
            _grant(row, reader)
        _grant(other.party_ptr, other_reader)
        _grant(parent, private_reader, "editor")
    return SimpleNamespace(
        owner=owner,
        reader=reader,
        other_reader=other_reader,
        outsider=outsider,
        private_reader=private_reader,
        person=person,
        accountless=accountless,
        party=party,
        parent=parent,
        unshared=unshared,
        other=other,
    )


def test_scoped_queryset_agrees_with_checks_for_viewers_editors_and_owners(shared_parties: SimpleNamespace) -> None:
    """Viewer, unrelated, anonymous, owner and editor grants stay distinct."""

    f = shared_parties
    cases: tuple[tuple[Any, set[int], set[int]], ...] = (
        (f.reader, {f.person.pk, f.accountless.pk, f.party.pk}, set()),
        (f.other_reader, {f.other.pk}, set()),
        (f.outsider, set(), set()),
        (AnonymousUser(), set(), set()),
        (
            f.owner,
            {f.person.pk, f.accountless.pk, f.party.pk, f.unshared.pk, f.other.pk},
            {f.person.pk, f.accountless.pk, f.party.pk, f.unshared.pk, f.other.pk},
        ),
        (f.private_reader, {f.person.pk}, {f.person.pk}),
    )
    for model in (Party, Person):
        with system_context(reason="fixtures.load"):
            rows = list(model.objects.all())
        candidates = {row.pk for row in rows}
        for actor, readable, private in cases:
            for action, expected in (("read", readable), ("write", private)):
                expected = expected & candidates
                scoped = set(model.objects.with_actor(actor).with_action(action).scoped().values_list("pk", flat=True))
                checked = {row.pk for row in rows if _allowed(row, actor, action)}
                assert scoped == checked == expected, (model.__name__, actor, action)


def test_share_scopes_compile_without_enumeration_and_fetch_fifty_rows_at_fixed_cost(
    shared_parties: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Both MTI paths and private intersections compile; 2/50-row SQL costs stay fixed."""

    f = shared_parties
    with system_context(reason="fixtures.load"):
        rows = [Person.objects.create(display_name=f"Page {index:02d}", created_by=f.owner) for index in range(50)]
        for row in rows:
            _grant(row.party_ptr, f.reader)
        tie = Tie.objects.create(party_a=rows[0], party_b=rows[1])

    def no_enumeration(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("Follower SQL scoping must not enumerate accessible resource IDs")

    with actor_context(f.reader), evaluator_scope():
        local = backend()
        assert isinstance(local, LocalBackend)
        local.schema()
        monkeypatch.setattr(LocalBackend, "accessible", no_enumeration)
        for model in (Party, Person, Tie):
            resource_type = model_resource_type(model)
            assert resource_type is not None
            for action in ("read", "write") if model != Tie else ("read",):
                scoped = model.objects.with_actor(f.reader).with_action(action).scoped()
                counts = []
                for size in (2, 50):
                    ids = [row.pk for row in rows[:size]] if model != Tie else [tie.pk]
                    query = scoped.filter(pk__in=ids).values_list("pk", flat=True)
                    sql, parameters = query.query.sql_with_params()
                    assert "SELECT" in sql and parameters
                    (tmp_path / f"{model.__name__}-{action}-{size}.sql").write_text(
                        f"{sql}\n-- parameters: {parameters!r}\n",
                        encoding="utf-8",
                    )
                    with evaluator_scope(), CaptureQueriesContext(connection) as captured:
                        result = set(query)
                    counts.append(len(captured))
                    # 0.31 compiles the scope inline (Tie 4, read 26, read_private 3 -> 2): the revision
                    # witness and the one row SELECT; memberships and arrow sources are its predicates.
                    # 0.35 (2 -> 3): the evaluator scope opened around this read reads the reader's
                    # grant profile once. It returns the stored relation kinds that name the reader,
                    # never resource ids, and its size does not grow with the page.
                    assert len(captured) == 3, captured.captured_queries
                    assert sum("rebac_profile" in query["sql"] for query in captured.captured_queries) == 1
                    assert (
                        sum(
                            statement_startswith(query["sql"], f'SELECT "{model._meta.db_table}".')
                            for query in captured.captured_queries
                        )
                        == 1
                    )
                    assert result == (set(ids) if action == "read" else set())
                assert counts[0] == counts[1]
        for model in (Party, Person):
            # Also exercise the native public queryset, with enumeration forbidden.
            assert set(model.objects.filter(pk__in=[row.pk for row in rows]).values_list("pk", flat=True)) == {
                row.pk for row in rows
            }


def test_viewer_gets_identity_but_every_private_native_field_is_null(shared_parties: SimpleNamespace) -> None:
    """Lossless carriers and MTI-inherited fields cannot bypass GraphQL redaction."""

    f = shared_parties
    for model, fields in ((Party, PARTY_PRIVATE), (Person, PERSON_PRIVATE)):
        row = model.objects.with_actor(f.reader).get(pk=f.person.pk)
        assert row.display_name == f.person.display_name
        assert {name: getattr(row, name) for name in fields} == dict.fromkeys(fields)
        assert row.created_by_id == f.owner.pk
        assert row.updated_by_id == f.owner.pk
        for actor in (f.owner, f.private_reader):
            row = model.objects.with_actor(actor).get(pk=f.person.pk)
            assert {name: getattr(row, name) for name in fields} == fields


def test_parties_and_people_roots_redact_private_fields_but_preserve_owner_values(
    shared_parties: SimpleNamespace,
    identity_graphql: Any,
) -> None:
    """Root lists preserve readable identity and attribution without private contact data."""

    f = shared_parties
    query = f"""query Identity($id: String!) {{
      parties(where: {{id: {{_eq: $id}}}}) {{
        {PARTY_SELECTION} redacted_fields created_by updated_by created_by_label updated_by_label
      }}
      people(where: {{id: {{_eq: $id}}}}) {{ {PERSON_SELECTION} }}
    }}"""
    for actor in (f.reader, f.owner, f.private_reader):
        data = result_data(execute_schema(identity_graphql, query, {"id": f.person.sqid}, user=actor))
        for root, fields in (
            ("parties", ("notes", "first_met_note", "handle_count")),
            ("people", ("notes", "first_met_note", "handle_count", "birthday", "anniversary")),
        ):
            assert len(data[root]) == 1
            row = data[root][0]
            assert row["id"] == f.person.sqid
            assert row["display_name"] == f.person.display_name
            expected = {
                name: (
                    PERSON_PRIVATE[name].isoformat() if isinstance(PERSON_PRIVATE[name], date) else PERSON_PRIVATE[name]
                )
                for name in fields
            }
            assert {name: row[name] for name in fields} == (dict.fromkeys(fields) if actor == f.reader else expected)
        assert data["people"][0]["nickname"] == NICKNAME
        assert data["parties"][0]["created_by"] is not None
        assert data["parties"][0]["updated_by"] is not None
        assert data["parties"][0]["created_by_label"] == f.owner.username
        assert data["parties"][0]["updated_by_label"] == f.owner.username
        if actor == f.reader:
            assert set(PARTY_PRIVATE) <= set(data["parties"][0]["redacted_fields"])
        else:
            assert data["parties"][0]["redacted_fields"] == []


def test_hidden_introducer_is_null_without_losing_people_or_parties(
    shared_parties: SimpleNamespace,
    identity_graphql: Any,
) -> None:
    """An unreadable to-one target retains its identity without hiding readable neighbors."""

    f = shared_parties
    with system_context(reason="fixtures.load"):
        for person, introducer in (
            (f.person, f.unshared),
            (f.accountless, f.party),
        ):
            person.introduced_by = introducer
            person.save(update_fields=["introduced_by"])
    data = result_data(
        execute_schema(
            identity_graphql,
            """{
      people { id introduced_by { id } }
      parties { id introduced_by { id } }
    }""",
            user=f.reader,
        )
    )
    people = {row["id"]: row for row in data["people"]}
    assert people == {
        f.person.sqid: {"id": f.person.sqid, "introduced_by": {"id": f.unshared.sqid}},
        f.accountless.sqid: {
            "id": f.accountless.sqid,
            "introduced_by": {"id": f.party.sqid},
        },
    }
    parties = {row["id"]: row for row in data["parties"]}
    assert parties[f.person.sqid]["introduced_by"] == {"id": f.unshared.sqid}
    assert parties[f.accountless.sqid]["introduced_by"] == {"id": f.party.sqid}


def test_organization_inherits_the_guarded_introducer(shared_parties: SimpleNamespace, identity_graphql: Any) -> None:
    """An independently readable organization exposes only its hidden introducer's identity."""

    f = shared_parties
    with system_context(reason="fixtures.load"):
        organization = Organization.objects.create(
            display_name="Organization",
            created_by=f.reader,
            introduced_by=f.unshared,
        )
    data = result_data(execute_schema(identity_graphql, "{ organizations { id introduced_by { id } } }", user=f.reader))
    assert data["organizations"] == [{"id": organization.sqid, "introduced_by": {"id": f.unshared.sqid}}]


def test_embedded_party_projections_keep_private_fields_redacted(
    shared_parties: SimpleNamespace, identity_graphql: Any
) -> None:
    """A readable handle supplies no extra authority over its referenced party."""

    f = shared_parties
    with system_context(reason="fixtures.load"):
        for index, party in enumerate((f.person, f.accountless, f.party, f.unshared)):
            Handle.objects.create(
                platform="email", value=f"identity-{index}@example.test", party=party, created_by=f.reader
            )
    data = result_data(
        execute_schema(identity_graphql, f"{{ handles {{ party {{ {PARTY_SELECTION} }} }} }}", user=f.reader)
    )
    rows = [row["party"] for row in data["handles"]]
    assert {row["id"] for row in rows} == {f.person.sqid, f.accountless.sqid, f.party.sqid, f.unshared.sqid}
    for row in rows:
        if row["id"] == f.unshared.sqid:
            assert row["display_name"] == f"parties.Party {f.unshared.public_id}"
        else:
            assert row["display_name"]
            assert {name: row[name] for name in ("notes", "first_met_note", "handle_count")} == {
                "notes": None,
                "first_met_note": None,
                "handle_count": None,
            }


@pytest.mark.parametrize("axis", ("filterable", "sortable", "groupable", "aggregatable"))
def test_gated_contact_fields_are_refused_as_query_axes(axis: str) -> None:
    """Consumer resource declarations cannot expose private columns as query axes."""

    for model, node, fields in (
        (Party, parties_schema.PartyType, PARTY_PRIVATE),
        (Person, parties_schema.PersonType, PERSON_PRIVATE),
    ):
        for field in fields:
            axes: dict[str, Any] = {"filterable": (), "sortable": (), "groupable": (), "aggregatable": ()}
            axes[axis] = (field,)
            with pytest.raises(ImproperlyConfigured, match="field-gated reads"):
                hasura_model_resource(node, model=model, **axes)


def test_shipped_query_inputs_and_metadata_have_no_private_axes(identity_graphql: Any) -> None:
    """The public contract omits forbidden filters, sorts, groups and aggregates."""

    resources = {resource.model_label: resource for resource in identity_graphql.angee_resources}
    for label, private in (("parties.Party", PARTY_PRIVATE), ("parties.Person", PERSON_PRIVATE)):
        resource = resources[label]
        for type_name in (resource.type_names.filter, resource.type_names.order):
            assert set(private).isdisjoint(identity_graphql._schema.get_type(type_name).fields)
        assert set(private).isdisjoint(resource.query.axes)
        assert set(private).isdisjoint(resource.aggregate_fields)
    for name in ("PartyType", "PersonType"):
        assert {"raw_vcard", "extensions"}.isdisjoint(identity_graphql._schema.get_type(name).fields)


def test_graphql_refuses_private_filter_sort_and_group_operations(identity_graphql: Any) -> None:
    """Wire-level operations cannot infer a gated value through an input or group key."""

    for root, fields in (
        ("parties", ("notes", "first_met_note", "handle_count")),
        ("people", ("notes", "first_met_note", "handle_count", "birthday", "anniversary")),
    ):
        assert not validate(identity_graphql._schema, parse(f"{{ {root} {{ id display_name }} }}"))
        for field in fields:
            for operation, rejected in (
                (f"{{ {root}(where: {{{field}: {{_is_null: false}}}}) {{ id }} }}", field),
                (f"{{ {root}(order_by: {{{field}: asc}}) {{ id }} }}", field),
                (
                    f"{{ {root}_groups(group_by: [{{field: {field.upper()}}}]) {{ aggregate {{ count }} }} }}",
                    field.upper(),
                ),
            ):
                errors = validate(identity_graphql._schema, parse(operation))
                assert errors and any(rejected in error.message for error in errors), operation










def test_nexus_graph_omits_redacted_handle_count_and_private_edges(
    shared_parties: SimpleNamespace,
    identity_graphql: Any,
) -> None:
    """Identity graph nodes omit count metadata; readable zero is distinct from hidden."""

    f = shared_parties
    with system_context(reason="fixtures.load"):
        zero = Party.objects.create(display_name="Zero handles", handle_count=0, created_by=f.owner)
        Tie.objects.create(party_a=f.person, party_b=zero)
    query = "query Graph($id: ID!) { party_graph(root_id: $id) { nodes edges } }"
    graph = result_data(execute_schema(identity_graphql, query, {"id": f.person.sqid}, user=f.reader))["party_graph"]
    assert graph["edges"] == []
    assert len(graph["nodes"]) == 1
    node = graph["nodes"][0]
    assert node["id"] == f.person.sqid
    assert "detail" not in node
    assert "handle_count" not in node["meta"]
    graph = result_data(execute_schema(identity_graphql, query, {"id": f.person.sqid}, user=f.owner))["party_graph"]
    nodes = {node["id"]: node for node in graph["nodes"]}
    assert nodes[f.person.sqid]["meta"]["handle_count"] == 7
    assert nodes[f.person.sqid]["detail"] == "7 handles"
    assert nodes[zero.sqid]["meta"]["handle_count"] == 0
    assert nodes[zero.sqid]["detail"] == "0 handles"




