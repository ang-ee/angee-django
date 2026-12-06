"""Execution display projections remain scoped and batched through nested decisions."""

import pytest
from django.apps import apps
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rebac import RelationshipTuple, to_object_ref, to_subject_ref, write_relationships

from angee.decisions.contracts import DecisionContext, DecisionProposal, DecisionRecordReference, DecisionRequest
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for
from angee.workflows.decision_steps import DecisionStep
from angee.workflows.testing.drivers import load_workflow, run_until, start_run
from angee.workflows.testing.review import review_schema as review_schema

Decision = apps.get_model("decisions", "Decision")
StepRun = apps.get_model("workflows", "StepRun")


@pytest.fixture
def nested_reviews(execution, register_step):
    """Reach evidence and concern links only through real review admission."""
    admin, _sent = execution
    owner, operator, assignee = (
        create_user(name, audience="member")
        for name in (
            "nested-owner",
            "nested-operator",
            "nested-assignee",
        )
    )
    reference = vault_for(owner)
    write_relationships(
        [
            RelationshipTuple(to_object_ref(reference), "viewer", to_subject_ref(assignee)),
        ]
    )

    class Question(DecisionStep[None, None, None]):
        key = "nested_display_review"
        outcomes = {"accepted": "Accepted"}

        def ask(self, ctx):
            return ctx.ask(
                DecisionRequest(
                    kind="nested_display_review",
                    records=(reference,),
                    assignees=(assignee,),
                    proposal=DecisionProposal(
                        alternatives=[{"key": "accept", "label": "Accept", "outcome": "accepted"}]
                    ),
                    context=DecisionContext(
                        references=(
                            DecisionRecordReference(
                                model=reference._meta.label,
                                id=reference.sqid,
                            ),
                        )
                    ),
                )
            )

        def continue_with(self, ctx, decision, outcome):
            return ctx.done(outcome=outcome)

    register_step(Question)
    workflow = load_workflow(
        {
            "nodes": {"review": {"step": Question.key}},
            "results": [{"from": "review", "when": ["accepted"], "as": "accepted"}],
        },
        actor=admin,
        name="Nested review",
    )
    workflow.with_actor(admin).grant_record_access("commenter", owner)
    workflow.with_actor(admin).grant_record_access("editor", operator)

    def admit():
        run = start_run(workflow, actor=owner)
        run_until(run)
        step = StepRun.system_queryset().get(run=run)
        assert step.status == "waiting"
        decision = Decision.system_queryset().get(requesting_steps=step)
        decision.with_actor(admin).grant_record_access("viewer", operator)
        return decision

    return workflow, owner, operator, assignee, admit


@pytest.mark.parametrize("viewer_index", [1, 2, 3])
def test_nested_question_uses_the_step_read_scope(schema, nested_reviews, viewer_index):
    _, _, _, _, admit = nested_reviews
    decision = admit()
    result = result_data(execute_schema(schema, "{ steprun { decision { id } } }", user=nested_reviews[viewer_index]))
    assert result == {"steprun": [] if viewer_index == 3 else [{"decision": {"id": decision.sqid}}]}

def test_nested_question_read_is_batched(schema, nested_reviews):
    _, owner, _, _, admit = nested_reviews
    query = "{ steprun { decision { id is_open } } }"
    def measure():
        result_data(execute_schema(schema, query, user=owner))
        with CaptureQueriesContext(connection) as captured:
            result = result_data(execute_schema(schema, query, user=owner))
        return len(captured), result["steprun"]
    admit()
    one_count, one = measure()
    for _ in range(4):
        admit()
    many_count, many = measure()
    assert len(one) == 1 and len(many) == 5
    assert many_count == one_count
