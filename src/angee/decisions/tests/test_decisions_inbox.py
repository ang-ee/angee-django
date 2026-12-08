"""Public inbox reads, filters, and the one verdict mutation."""

import pytest
from django.apps import apps
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import RelationshipTuple, to_object_ref, to_subject_ref, write_relationships

from angee.decisions import schema as decision_schema
from angee.decisions.contracts import DecisionProposal, DecisionRequest
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for

Decision = apps.get_model("decisions", "Decision")


@pytest.fixture
def inbox(db):
    requester, reviewer, outsider = (
        create_user(name, audience="member") for name in ("inbox-requester", "inbox-reviewer", "inbox-outsider")
    )
    subject = vault_for(requester)
    write_relationships([RelationshipTuple(to_object_ref(subject), "viewer", to_subject_ref(reviewer))])
    decision = Decision.objects.ask(
        DecisionRequest(
            kind="review_note",
            records=(subject,),
            assignees=(reviewer,),
            requester=requester,
            proposal=DecisionProposal(
                alternatives=[
                    {"key": "accept", "label": "Accept", "outcome": "accepted"},
                    {"key": "reject", "label": "Keep current record", "outcome": "rejected"},
                ]
            ),
        ),
        actor=requester,
    )
    return requester, reviewer, outsider, subject, decision


@pytest.mark.parametrize("viewer", [0, 1, 2])
def test_inbox_scope_and_permission_field(inbox, viewer):
    requester, reviewer, outsider, subject, decision = inbox
    schema = addon_schema(decision_schema.schemas, "console")
    data = result_data(
        execute_schema(
            schema, "{ decisions { id is_open verdict permissions records { record_id } } }", user=inbox[viewer]
        )
    )
    if viewer == 2:
        assert data == {"decisions": []}
    else:
        row = data["decisions"][0]
        assert row["id"] == decision.sqid and row["is_open"] and row["verdict"] is None
        assert ("write" in row["permissions"]) is (viewer == 1)
        assert row["records"] == [{"record_id": subject.sqid}]


def test_public_mutation_records_only_chosen_keys_and_audit(inbox):
    requester, reviewer, _, _, decision = inbox
    schema = addon_schema(decision_schema.schemas, "console")
    mutation = """mutation($id: ID!, $revision: Int!) {
      decide(id: $id, revision: $revision, chosen: ["accept"]) { __typename }
    }"""
    result = execute_schema(schema, mutation, {"id": decision.sqid, "revision": decision.revision}, user=reviewer)
    assert not result.errors
    decision.refresh_from_db()
    assert decision.verdict == ["accept"] and decision.answered_by_id == reviewer.pk
    result = result_data(
        execute_schema(schema, "{ decisions { is_open verdict answered_at answered_by { id } } }", user=reviewer)
    )
    row = result["decisions"][0]
    assert row["is_open"] is False and row["verdict"] == ["accept"] and row["answered_at"]


def test_decide_returns_one_optimized_reader_projection(inbox):
    requester, reviewer, _, subject, first = inbox
    second = Decision.objects.ask(DecisionRequest(
        kind="review_note", records=(subject,), assignees=(reviewer,), requester=requester,
        proposal=DecisionProposal.model_validate(first.proposal),
    ), actor=requester)
    schema = addon_schema(decision_schema.schemas, "console")
    brief = "id revision"
    full = """id kind kind_label revision created_at is_open context proposal
      verdict verdict_values verdict_label answered_at"""

    def answer(question, fields):
        query = f"""mutation($id: ID!, $revision: Int!) {{
          decide(id: $id, revision: $revision, chosen: ["accept"]) {{
            ok decision {{ {fields} }}
          }}
        }}"""
        with CaptureQueriesContext(connection) as statements:
            result = result_data(execute_schema(schema, query, {
                "id": question.sqid, "revision": question.revision,
            }, user=reviewer))["decide"]
        assert result["ok"] and result["decision"]["revision"] == question.revision + 1
        return len(statements), result["decision"]

    brief_count, _ = answer(first, brief)
    full_count, answered = answer(second, full)
    assert answered["id"] == second.sqid and answered["verdict"] == ["accept"]
    # The selected scalar fields share the actor-scoped decision read.
    assert full_count <= brief_count + 1, (brief_count, full_count)


def test_record_answer_history_returns_only_answered_decisions_for_the_readable_record(inbox):
    requester, reviewer, _, subject, answered = inbox
    answered.decide(actor=reviewer, chosen=["accept"])
    open_question = Decision.objects.ask(
        DecisionRequest(
            kind="second_review",
            records=(subject,),
            assignees=(reviewer,),
            requester=requester,
            proposal=DecisionProposal(alternatives=[
                {"key": "keep", "label": "Keep", "outcome": "accepted"},
                {"key": "change", "label": "Change", "outcome": "rejected"},
            ]),
        ),
        actor=requester,
    )
    schema = addon_schema(decision_schema.schemas, "console")

    data = result_data(execute_schema(
        schema,
        """query($model: String!, $id: ID!) {
          record_decision_answers(model: $model, id: $id) {
            id is_open verdict_label concerns_label answered_by { id display_name }
          }
        }""",
        {"model": subject._meta.label, "id": subject.sqid},
        user=reviewer,
    ))

    assert data == {"record_decision_answers": [{
        "id": answered.sqid,
        "is_open": False,
        "verdict_label": "Accept",
        # The concerned record's own label, for tables that cannot follow the records relation.
        "concerns_label": str(subject),
        "answered_by": {"id": reviewer.sqid, "display_name": reviewer.username},
    }]}
    assert open_question.is_open


def test_native_can_act_and_open_filters(inbox):
    _, reviewer, _, _, decision = inbox
    schema = addon_schema(decision_schema.schemas, "console")
    result = result_data(
        execute_schema(
            schema,
            """{
      decisions(where: {can_act: {_eq: true}, is_open: {_eq: true}}) { id }
    }""",
            user=reviewer,
        )
    )
    assert result == {"decisions": [{"id": decision.sqid}]}
