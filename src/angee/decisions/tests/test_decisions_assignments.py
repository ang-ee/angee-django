"""A composed consumer owns assignment and admission without borrowing generic grants."""

from types import SimpleNamespace

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured, PermissionDenied, ValidationError
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from rebac import (
    RelationshipTuple,
    actor_context,
    check_permission,
    delete_relationship,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from rebac.actors import current_sudo_reason

from angee.base.testing.signals import observe
from angee.decisions import schema as decision_schema
from angee.decisions.contracts import DecisionRecordReference, DecisionRequest
from angee.decisions.signals import decision_asked
from angee.decisions.timeline import DecisionKind
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema, schema_addon
from angee.iam.testing import create_user
from angee.provenance.evidence import EvidenceReference

Decision = apps.get_model("decisions", "Decision")
DecisionRecord = apps.get_model("decisions", "DecisionRecord")
Record = apps.get_model("extcontrib", "Record")


def grant(record, relation, *people):
    write_relationships([
        RelationshipTuple(to_object_ref(record), relation, to_subject_ref(person)) for person in people
    ])


@pytest.fixture
def world(db):
    asker, first, second, outsider = [
        create_user(f"assignment-{name}") for name in ("asker", "first", "second", "other")
    ]
    with system_context(reason="test.assignment.scope"):
        scope = Record.objects.create(name="Review scope")
    grant(scope, "writer", asker, first, second)
    grant(scope, "reader", outsider)
    return SimpleNamespace(asker=asker, first=first, second=second, outsider=outsider, scope=scope)


def request(world, **changes):
    return DecisionRequest(**{
        "kind": "extension_review", "records": (world.scope,), "assignees": (world.first,),
        "assigned_only": True,
        "proposal": {"alternatives": [{"key": "accept", "label": "Accept", "outcome": "accepted"}]},
        **changes,
    })


def assignments(question, field):
    manager = getattr(question, field)
    return set(manager.through._base_manager.filter(**{manager.source_field_name: question.pk}).values_list(
        manager.target_field_name, flat=True,
    ))


def test_admission_selects_one_relation_and_keeps_ordinary_grants(world, monkeypatch):
    prepare = Decision.prepare_request
    observed = []

    def preparing(cls, request, *, actor):
        observed.append((connection.in_atomic_block, current_sudo_reason(), actor))
        return prepare(request, actor=actor)

    monkeypatch.setattr(Decision, "prepare_request", classmethod(preparing))
    custom = Decision.objects.ask(request(world), actor=world.asker)
    assert observed == [(True, None, world.asker)]
    assert custom.review_scope_id == world.scope.pk and custom.requester_id is None
    assert assignments(custom, "review_assignees") == {world.first.pk}
    assert assignments(custom, "assignees") == set()
    assert check_permission("write", custom, actor=world.first).allowed
    assert not check_permission("write", custom, actor=world.second).allowed
    grant(world.scope, "reader", world.first)
    delete_relationship(RelationshipTuple(to_object_ref(world.scope), "writer", to_subject_ref(world.first)))
    assert not check_permission("write", custom, actor=world.first).allowed

    with actor_context(world.asker):
        ordinary = Decision.objects.ask(
            request(world, kind="ordinary_review", requester=world.asker), actor=world.asker,
        )
    assert ordinary.owner_id == world.asker.pk and ordinary.requester_id == world.asker.pk
    assert assignments(ordinary, "assignees") == {world.first.pk}
    assert assignments(ordinary, "review_assignees") == set()
    assert check_permission("manage", ordinary, actor=world.asker).allowed
    assert check_permission("write", ordinary, actor=world.first).allowed


def test_routed_ownerless_admission_cannot_outlive_authority(world):
    """Workflow Ask's explicit ownership contract also serves direct routed consumers."""
    with actor_context(world.asker):
        question = Decision.objects.ask(
            request(world, assignees=(world.asker,)), actor=world.asker, ownerless=True,
        )
    assert question.owner_id is None and question.requester_id is None
    assert question.with_actor(world.asker).has_access("write")
    delete_relationship(RelationshipTuple(to_object_ref(world.scope), "writer", to_subject_ref(world.asker)))
    assert assignments(question, "review_assignees") == {world.asker.pk}
    assert not question.with_actor(world.asker).has_access("write")
    assert not question.has_access("read")


def test_assignment_queries_select_the_kind_owner(world):
    mine = Decision.objects.ask(request(world), actor=world.asker)
    theirs = Decision.objects.ask(request(world, assignees=(world.second,)), actor=world.asker)
    empty = Decision.objects.ask(request(world, assignees=()), actor=world.asker)
    generic = Decision.objects.ask(request(world, kind="ordinary_review"), actor=world.asker)
    rows = Decision.system_queryset().filter(pk__in=[mine.pk, theirs.pk, empty.pk, generic.pk])
    assert set(rows.waiting_on(world.first).values_list("pk", flat=True)) == {mine.pk, generic.pk}
    assert set(rows.put_to(world.first).values_list("pk", flat=True)) == {mine.pk, generic.pk}
    assert {pk: [person.pk for person in people] for pk, people in rows.deciders().items()} == {
        mine.pk: [world.first.pk], theirs.pk: [world.second.pk], empty.pk: [], generic.pk: [world.first.pk],
    }
    # Unassigned questions are still waiting when their own policy permits the reader to answer.
    grant(empty, "editor", world.first)
    assert empty.pk in set(rows.waiting_on(world.first).values_list("pk", flat=True))
    assert empty.pk not in set(rows.put_to(world.first).values_list("pk", flat=True))


def test_replacement_preserves_custom_participants_and_compares_structurally(world):
    original = Decision.objects.ask(request(world), actor=world.asker)
    assert not get_user_model().objects.with_actor(world.outsider).filter(pk=world.first.pk).exists()
    with actor_context(world.outsider):
        assert original.asks_the_same(request(world))
        assert not original.asks_the_same(request(world, assignees=(world.second,)))
    with system_context(reason="test.assignment.replace"):
        retained = original.replacement_request(due_at=None, remind_after=None)
        assert retained.kind == original.kind and retained.records == (world.scope,)
        assert retained.assignees == (world.first,)
        replacement = Decision.objects.supersede(original, retained, actor=world.asker, reason="Review again")
        again = replacement.replacement_request(due_at=None, remind_after=None)
    assert replacement.asks_the_same(again)
    assert replacement.review_scope_id == world.scope.pk
    assert assignments(replacement, "review_assignees") == {world.first.pk}
    assert not assignments(replacement, "assignees")
    assert list(Decision.system_queryset().open().values_list("pk", flat=True)) == [replacement.pk]


@pytest.mark.parametrize("addressed", [False, True])
def test_answer_evidence_checks_custom_participants(world, addressed):
    question = Decision.objects.ask(request(world, assignees=(world.first, world.second), assigned_only=addressed),
                                    actor=world.asker)
    with system_context(reason="test.assignment.evidence"):
        evidence = Record.objects.create(name="Answer evidence")
    grant(evidence, "reader", world.first)
    with pytest.raises(PermissionDenied):
        question.decide(actor=world.first, chosen=["accept"], evidence=(EvidenceReference.of(evidence),))
    question.refresh_from_db()
    assert question.is_open
    grant(evidence, "reader", world.second)
    answered = question.decide(actor=world.first, chosen=["accept"], evidence=(EvidenceReference.of(evidence),))
    assert answered.answer_evidence == [DecisionRecordReference.of(evidence).model_dump(mode="json")]


@pytest.mark.parametrize("refusal", ["scope", "conflicting_scope", "requester", "ineligible"])
def test_refused_admission_rolls_back_every_owned_row_and_event(world, refusal):
    with system_context(reason="test.assignment.other_scope"):
        other = Record.objects.create(name="Other scope")
    grant(other, "reader", world.asker, world.first)
    changes = {
        "scope": {"records": (world.asker,), "assignees": ()},
        "conflicting_scope": {"records": (world.scope, other)},
        "requester": {"requester": world.asker},
        "ineligible": {"assignees": (world.outsider,)},
    }[refusal]
    asked = []

    def collect(sender, decision, **kwargs):
        asked.append(decision.pk)

    decision_asked.connect(collect, weak=False)
    try:
        with observe(Decision) as published, pytest.raises(ValidationError):
            Decision.objects.ask(request(world, **changes), actor=world.asker)
    finally:
        decision_asked.disconnect(collect)
    assert not Decision.system_queryset().exists() and not DecisionRecord.system_queryset().exists()
    assert not Decision.assignees.through._base_manager.exists()
    assert not Decision.review_assignees.through._base_manager.exists()
    assert asked == [] and published == []


def test_duplicate_concerns_and_receiver_rollback(world, django_capture_on_commit_callbacks):
    committed = []

    def refuse(sender, decision, **kwargs):
        assert decision.review_scope_id == world.scope.pk
        assert assignments(decision, "review_assignees") == {world.first.pk}
        assert not assignments(decision, "assignees")
        transaction.on_commit(lambda: committed.append(decision.pk))
        raise ValidationError("The asking owner refused.")

    decision_asked.connect(refuse, weak=False)
    try:
        with django_capture_on_commit_callbacks(execute=True), pytest.raises(ValidationError, match="asking owner"):
            Decision.objects.ask(request(world, records=(world.scope, world.scope)), actor=world.asker)
    finally:
        decision_asked.disconnect(refuse)
    assert committed == [] and not Decision.system_queryset().exists()
    assert not DecisionRecord.system_queryset().exists()
    assert not Decision.review_assignees.through._base_manager.exists()


@pytest.mark.parametrize("field", ["kind", "requester", "requester_id", "proposal", "assigned_only", "context",
                                   "due_at", "remind_after", "assignees", "review_assignees", "unknown", "is_open",
                                   "id", "verdict", "owner_id"])
def test_preparation_cannot_override_request_fields_or_write_relations(world, monkeypatch, field):
    monkeypatch.setattr(Decision, "prepare_request", classmethod(lambda cls, request, *, actor: {field: None}))
    with pytest.raises(ImproperlyConfigured, match="contributor-owned concrete fields"):
        Decision.objects.ask(request(world), actor=world.asker)
    assert not Decision.system_queryset().exists()


def test_preparation_accepts_a_contributed_foreign_key_attname_only_once(world, monkeypatch):
    monkeypatch.setattr(Decision, "prepare_request", classmethod(
        lambda cls, request, *, actor: {"review_scope_id": world.scope.pk},
    ))
    question = Decision.objects.ask(request(world), actor=world.asker)
    assert question.review_scope_id == world.scope.pk
    monkeypatch.setattr(Decision, "prepare_request", classmethod(
        lambda cls, request, *, actor: {"review_scope": world.scope, "review_scope_id": world.scope.pk},
    ))
    with pytest.raises(ImproperlyConfigured, match="distinct contributor-owned concrete fields"):
        Decision.objects.ask(request(world), actor=world.asker)
    assert Decision.system_queryset().count() == 1


@pytest.mark.parametrize("during_prepare", [False, True])
def test_preparation_writes_share_the_admission_rollback(world, monkeypatch, during_prepare):
    prepare = Decision.prepare_request

    def preparing(cls, request, *, actor):
        with system_context(reason="test.assignment.preparation"):
            Record.objects.create(name="Preparation receipt")
        if during_prepare:
            raise ValidationError("Preparation refused.")
        return prepare(request, actor=actor)

    monkeypatch.setattr(Decision, "prepare_request", classmethod(preparing))
    with pytest.raises(ValidationError):
        Decision.objects.ask(request(world, assignees=(world.outsider,)), actor=world.asker)
    assert not Record.system_queryset().filter(name="Preparation receipt").exists()
    assert not Decision.system_queryset().exists()


@pytest.mark.parametrize("declaration", [
    {"absent": ("custom",)}, {"requester": ("custom",)}, {"assignees": ("custom",)},
    {"review_assignees": ()}, {"review_assignees": ("",)}, {"review_assignees": ("  ",)},
    {"review_assignees": (1,)}, {"review_assignees": ("custom", "custom")},
])
def test_bad_assignment_declarations_are_django_check_errors(monkeypatch, declaration):
    monkeypatch.setattr(Decision, "assignee_fields", classmethod(lambda cls: declaration))
    errors = [error for error in Decision.check() if error.id == "decisions.E004"]
    assert len(errors) == 1


def test_custom_assignments_are_batched_in_graphql_and_timeline(world):
    schema = addon_schema(decision_schema.schemas, "console")
    document = "query { decisions(order_by: [{id: asc}], limit: 50) { id assignees { id display_name } } }"
    kind = DecisionKind()
    counts = {"graphql": [], "timeline": []}
    for size in (1, 8):
        while Decision.system_queryset().count() < size:
            Decision.objects.ask(request(world), actor=world.asker)
        # Warm the policy and schema caches outside the measured reads.
        result_data(execute_schema(schema, document, user=world.first))
        kind.present(kind.queryset(world.scope, world.first))
        with CaptureQueriesContext(connection) as queries:
            shown = result_data(execute_schema(schema, document, user=world.first))["decisions"]
        counts["graphql"].append(len(queries))
        assert len(shown) == size
        assert all([person["id"] for person in row["assignees"]] == [world.first.sqid] for row in shown)
        with CaptureQueriesContext(connection) as queries:
            presented = kind.present(kind.queryset(world.scope, world.first))
        counts["timeline"].append(len(queries))
        assert len(presented) == size
        assert all(item.detail == "Waiting on assignment-first" for item in presented.values())
    assert counts["graphql"][0] == counts["graphql"][1]
    assert counts["timeline"][0] == counts["timeline"][1]
    # A decision's reader does not gain read access to its named user.
    private = result_data(execute_schema(schema, document, user=world.outsider))["decisions"]
    assert len(private) == 8 and all(row["assignees"] == [] for row in private)


@pytest.mark.parametrize(("where", "expected"), [
    ('{assignees: {_eq: "%s"}}', {"mine", "generic"}),
    ('{assignees: {_in: ["%s"]}}', {"mine", "generic"}),
    ('{assignees: {_neq: "%s"}}', {"theirs", "empty"}),
    ('{assignees: {_nin: ["%s"]}}', {"theirs", "empty"}),
    ('{_not: {assignees: {_eq: "%s"}}}', {"theirs", "empty"}),
    ('{_and: [{assignees: {_eq: "%s"}}, {_not: {kind: {_eq: "ordinary_review"}}}]}', {"mine"}),
    ('{_or: [{assignees: {_eq: "%s"}}, {assignees: {_is_null: true}}]}', {"mine", "generic", "empty"}),
])
def test_graphql_assignment_filters_keep_native_operators_and_public_ids(world, where, expected):
    questions = {
        "mine": Decision.objects.ask(request(world), actor=world.asker),
        "theirs": Decision.objects.ask(request(world, assignees=(world.second,)), actor=world.asker),
        "empty": Decision.objects.ask(request(world, assignees=()), actor=world.asker),
        "generic": Decision.objects.ask(
            request(world, kind="ordinary_review", requester=world.asker), actor=world.asker,
        ),
    }
    schema = addon_schema(decision_schema.schemas, "console")
    predicate = where % world.first.sqid
    document = ("query { decisions(where: PREDICATE) { id } "
                "decisions_groups(where: PREDICATE, group_by: []) { aggregate { count } } }")
    data = result_data(execute_schema(schema, document.replace("PREDICATE", predicate), user=world.asker))
    assert {row["id"] for row in data["decisions"]} == {questions[name].sqid for name in expected}
    assert data["decisions_groups"][0]["aggregate"]["count"] == len(expected)


def test_stored_assignment_filter_retains_the_executing_read_scope(world):
    custom = Decision.objects.ask(request(world), actor=world.asker)
    generic = Decision.objects.ask(request(world, kind="ordinary_review"), actor=world.asker)
    schemas = GraphQLSchemas([schema_addon(decision_schema.schemas)])
    condition = schemas.resource_filter(Decision, {"_and": [
        {"assignees": {"_eq": world.first.sqid}}, {"is_open": {"_eq": True}},
    ]})
    assert set(condition(Decision.objects.with_actor(world.first)).values_list("pk", flat=True)) == {
        custom.pk, generic.pk,
    }
    assert list(condition(Decision.objects.with_actor(world.outsider)).values_list("pk", flat=True)) == [custom.pk]
    delete_relationship(RelationshipTuple(to_object_ref(world.scope), "reader", to_subject_ref(world.outsider)))
    assert not condition(Decision.objects.with_actor(world.outsider)).exists()
