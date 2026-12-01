"""Drive a real review from admission through the decision wake."""

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from rebac import RelationshipTuple, system_context, to_object_ref, to_subject_ref, write_relationships
from rebac.actors import is_sudo

from angee.base.models.identity import public_id_of
from angee.decisions import schema as decision_schema
from angee.decisions.contracts import DecisionProposal, DecisionRequest
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.schemas import schema_addon
from angee.knowledge.testing import vault_for
from angee.workflows import schema as workflow_schema
from angee.workflows.decision_steps import DecisionStep
from angee.workflows.testing.drivers import decide, load_workflow, run_until


@pytest.fixture
def review(execution, register_step):
    Workflow = apps.get_model('workflows', 'Workflow')
    actor, sent = execution
    with system_context(reason="review participants"):
        people = tuple(get_user_model().objects.create_user(username=f"reviewer-{index}") for index in range(2))
    reference = vault_for(actor)
    write_relationships(
        [RelationshipTuple(to_object_ref(reference), "viewer", to_subject_ref(person)) for person in people]
    )

    class Question(DecisionStep[None, None, None]):
        key = "question"
        outcomes = {"approved": "Approved", "rejected": "Rejected", "done": "Chosen outcomes"}
        review_subject = reference

        def ask(self, ctx):
            return ctx.ask(
                DecisionRequest(
                    kind="question", records=(self.review_subject,), assignees=people,
                    proposal=DecisionProposal(
                        multiple=ctx.input.get("multiple", False), alternatives=[
                            {"key": "approve", "label": "Approve", "outcome": "approved",
                             "actions": {public_id_of(self.review_subject): {"fields": {"name": (
                                 {"choose": {}} if ctx.input.get("choose") else {"set": "Applied"}
                             )}}}},
                            {"key": "reject", "label": "Keep current record", "outcome": "rejected"},
                        ],
                    ),
                ), state={"value": 17},
            )

        def continue_with(self, ctx, decision, outcome):
            assert not is_sudo() and ctx.actor.pk == ctx.run.run_as_id
            assert ctx.state == {"value": 17}
            if ctx.input.get("invalid"):
                Workflow.objects.filter(pk=ctx.run.version.workflow_id).update(name="Rolled back")
                raise ValidationError("Application unavailable.")
            return super().continue_with(ctx, decision, outcome)

    register_step(Question)
    return actor, people, sent, Question


def start_review(review, *, input=None, graph=None):
    StepRun = apps.get_model('workflows', 'StepRun')
    WorkflowRun = apps.get_model('workflows', 'WorkflowRun')
    actor, _people, _sent, question = review
    workflow = load_workflow(
        graph
        or {
            "nodes": {"review": {"step": "question"}},
            "results": [
                {"from": "review", "when": [outcome], "as": outcome} for outcome in ("approved", "rejected", "done")
            ],
        },
        actor=actor,
    )
    run = WorkflowRun.objects.start(workflow, actor=actor, subject=question.review_subject, input=input or {})
    run_until(run)
    return run, StepRun.system_queryset().get(run=run, node_key="review")


def questions(step):
    Decision = apps.get_model('decisions', 'Decision')
    StepRun = apps.get_model('workflows', 'StepRun')
    return [Decision.system_queryset().get(pk=StepRun.system_queryset().get(pk=step.pk).decision_id)]


def answer(decision, person, key="approve"):
    return decide(decision, actor=person, chosen=[key])


@pytest.fixture(name="schema")
def review_schema():
    """Compose native decision and workflow input and output donors."""

    return GraphQLSchemas(
        [schema_addon(decision_schema.schemas), schema_addon(workflow_schema.schemas)]
    ).build("console")
