"""Outcome-keyed run contracts and the configured await declaration boundary."""

from datetime import timedelta

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db.models.functions import Now
from pydantic import BaseModel, ConfigDict
from rebac import system_context

from angee.base.models.identity import public_id_of
from angee.base.schemas.references import schemas_match
from angee.base.validators import validator
from angee.iam.testing import create_user
from angee.workflows.awaits import AwaitRun, AwaitRunConfig, AwaitRunInput, _AwaitedRun
from angee.workflows.definition import Definition
from angee.workflows.runner import runner
from angee.workflows.states import INTERRUPTED_OUTCOME, RunStatus
from angee.workflows.steps import Done, EmptyOutput, Step
from angee.workflows.testing.drivers import load_workflow, run_until, start_run

StepAttempt = apps.get_model("workflows", "StepAttempt")
StepRun = apps.get_model("workflows", "StepRun")
Workflow = apps.get_model("workflows", "Workflow")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")


class Number(BaseModel):
    """A strict producer and successor value."""

    model_config = ConfigDict(extra="forbid")
    value: int


class NumberStep(Step[Number, Number, None]):
    """Offer two named outcomes sharing one data shape."""

    key = "await_number"
    outcomes = {"positive": "Positive", "negative": "Negative"}


class EmptyStep(Step[EmptyOutput, EmptyOutput, None]):
    """Consume an empty built-in terminal outcome."""

    key = "await_empty"

    def run(self, ctx):
        return ctx.done(ctx.input)


@pytest.fixture(autouse=True)
def steps(register_step):
    """Registry changes are restored by the shared fixture for every worker."""
    for step in (AwaitRun, NumberStep, EmptyStep):
        register_step(step)


def child_document():
    """A child advertises different projected outputs for its two outcomes."""
    return {
        "nodes": {"value": {"step": NumberStep.key}},
        "results": [
            {"from": "value", "when": ["positive"], "as": "accepted"},
            {"from": "value", "when": ["negative"], "as": "declined", "output": {"reason": {"value": "negative"}}},
        ],
    }


def parent_document(expects, outcomes=None):
    """Route each child result to a successor with exactly its typed contract."""
    config = {"expects": expects}
    if outcomes is not None:
        config["outcomes"] = outcomes
    return {"nodes": {
        "awaited": {"step": AwaitRun.key, "config": config, "next": {
            "accepted": "value", "declined": "empty", "done": "empty", "error": "empty", "canceled": "empty",
            "interrupted": "empty",
        }},
        "value": {"step": NumberStep.key},
        "empty": {"step": EmptyStep.key, "input": {"from": "input", "path": ["empty"]}},
    }}


def test_run_output_schemas_are_keyed_by_effective_result_outcome():
    """Projected aliases retain their actual schema, plus terminal empty defaults."""
    definition = Definition.model_validate(child_document())
    schemas = definition.output_schemas
    assert set(schemas) == {"accepted", "declined", "done", "error", "canceled", "interrupted"}
    assert schemas_match(schemas["accepted"], NumberStep.output_schema())
    assert validator(schemas["declined"]).is_valid({"reason": "negative"})
    assert not validator(schemas["declined"]).is_valid({"value": 1})
    for outcome in ("done", "error", "canceled", "interrupted"):
        assert validator(schemas[outcome]).is_valid({})
        assert not validator(schemas[outcome]).is_valid({"value": 1})


def test_shared_result_outcome_combines_projected_alternatives():
    """Two producers sharing an outcome contribute their individual projections."""
    document = child_document()
    document["results"][0]["as"] = "shared"
    document["results"][1]["as"] = "shared"
    schema = Definition.model_validate(document).output_schemas["shared"]
    assert "anyOf" in schema
    contract = validator(schema)
    assert contract.is_valid({"value": 2})
    assert contract.is_valid({"reason": "negative"})
    assert not contract.is_valid({})


def test_result_without_when_excludes_error_from_its_output_contract():
    """The same eligibility rule drives runtime results and declared output."""
    document = child_document()
    document["results"] = [{"from": "value"}]
    schemas = Definition.model_validate(document).output_schemas
    assert set(schemas) == {"positive", "negative", "done", "error", "canceled", "interrupted"}
    assert not validator(schemas["error"]).is_valid({"value": 3})


@pytest.mark.parametrize("outcome", ["done", "error", "canceled", "interrupted"])
def test_declared_result_coexists_with_native_empty_outcome_schema(outcome):
    """An authored projection cannot hide an empty native terminal settlement."""
    document = child_document()
    document["results"] = [{"from": "value", "when": ["positive"], "as": outcome}]
    schema = Definition.model_validate(document).output_schemas[outcome]
    assert validator(schema).is_valid({"value": 2})
    assert validator(schema).is_valid({})


def test_equal_result_contracts_do_not_add_duplicate_union_branches():
    """The native empty schema is reused when a result reports the same value."""
    document = {"nodes": {"empty": {"step": EmptyStep.key}}, "results": [{"from": "empty"}]}
    schema = Definition.model_validate(document).output_schemas["done"]
    assert schemas_match(schema, EmptyStep.output_schema())
    assert "anyOf" not in schema


def test_native_output_alternatives_preserve_nested_model_references(register_step):
    """Adding native fallbacks retains each model's root-local definition scope."""
    class Envelope(BaseModel):
        payload: Number

    class Nested(Step[None, Envelope, None]):
        key = "await_nested"

    register_step(Nested)
    definition = Definition.model_validate({"nodes": {"nested": {"step": Nested.key}},
                                           "results": [{"from": "nested"}]})
    contract = validator(definition.output_schemas["done"])
    assert contract.is_valid({})
    assert contract.is_valid({"payload": {"value": 3}})
    assert not contract.is_valid({"payload": {"value": "invalid"}})


def test_await_requires_published_expected_workflow(execution):
    """Absent and unpublished identities yield author-scoped publication issues."""
    actor, _ = execution
    parent = Workflow.objects.install_definition(
        key="await_missing_parent",
        name="Parent",
        draft=parent_document("missing"),
        publish=False,
        actor=actor,
    )
    saved = Workflow.objects.save_draft(
        parent,
        draft=parent_document("missing"),
        expected_revision=parent.draft_revision,
        actor=actor,
    )
    assert any(issue.code == "expected_workflow" and "published" in issue.message for issue in saved.issues)
    Workflow.objects.install_definition(
        key="unpublished",
        name="Unpublished",
        draft=child_document(),
        publish=False,
        actor=actor,
    )
    saved = Workflow.objects.save_draft(
        parent,
        draft=parent_document("unpublished"),
        expected_revision=saved.revision,
        actor=actor,
    )
    assert any(issue.code == "expected_workflow" and "published" in issue.message for issue in saved.issues)
    forged = parent_document("", {"done": EmptyStep.output_schema()})
    saved = Workflow.objects.save_draft(
        parent,
        draft=forged,
        expected_revision=saved.revision,
        actor=actor,
    )
    assert any(issue.code == "config" for issue in saved.issues)
    with pytest.raises(ValidationError):
        Workflow.objects.publish(
            parent,
            expected_revision=Workflow.system_queryset().values_list("draft_revision", flat=True).get(pk=parent.pk),
            actor=actor,
        )


@pytest.mark.parametrize("terminal", ["canceled", "interrupted"])
def test_await_requires_every_outcome_route_and_checks_successor_by_outcome(execution, terminal):
    """An accepted edge supplies Number while default failures remain empty."""
    actor, _ = execution
    workflow = load_workflow(child_document(), key="await_contract", actor=actor)
    document = parent_document(workflow.key, workflow.published.definition.output_schemas)
    definition, issues = Definition.check(document)
    assert issues == []
    assert schemas_match(definition.output_schema("awaited", {"accepted"}), NumberStep.input_schema())
    del document["nodes"]["awaited"]["next"][terminal]
    _, issues = Definition.check(document)
    assert any(issue.code == "required_outcome" and issue.path[-1] == terminal for issue in issues)
    document["nodes"]["awaited"]["next"][terminal] = "value"
    _, issues = Definition.check(document)
    assert any(issue.code == "input" and issue.node == "value" for issue in issues)


def test_await_checks_output_against_the_selected_child_outcome(execution):
    """An await can forward error, but cannot forward another outcome's shape."""
    actor, _ = execution
    workflow = load_workflow(child_document(), key="await_checks", actor=actor)
    config = AwaitRunConfig(expects=workflow.key, outcomes=workflow.published.definition.output_schemas)
    assert AwaitRun.check(Done(output={"value": 2}, outcome="accepted"), config=config).output == {"value": 2}
    assert AwaitRun.check(Done(output={}, outcome="error"), config=config).outcome == "error"
    assert AwaitRun.check(Done(output={}, outcome="canceled"), config=config).outcome == "canceled"
    assert AwaitRun.check(Done(output={}, outcome="interrupted"), config=config).outcome == "interrupted"
    with pytest.raises(ValidationError):
        AwaitRun.check(Done(output={"value": 2}, outcome="declined"), config=config)
    with pytest.raises(ValidationError, match="does not offer"):
        AwaitRun.check(Done(output={}, outcome="unknown"), config=config)
    wait = _AwaitedRun(run_id=123)
    assert AwaitRun.check(wait, config=config) is wait
    assert wait.completed is False
    done = _AwaitedRun(run_id=123, completed=True, outcome="accepted", output={"value": 3})
    checked = AwaitRun.check(done, config=config)
    assert isinstance(checked, _AwaitedRun) and checked.run_id == 123 and checked.completed


def test_historical_await_without_interrupted_keeps_its_frozen_contract():
    """Loading an older parent never silently adds an unauthored terminal route."""
    outcomes = dict(Definition.model_validate(child_document()).output_schemas)
    del outcomes["interrupted"]
    document = parent_document("historical_child", outcomes)
    del document["nodes"]["awaited"]["next"]["interrupted"]
    definition, issues = Definition.check(document)
    assert issues == []
    config = definition.node("awaited").parsed_config
    assert "interrupted" not in config.outcomes
    with pytest.raises(ValidationError, match="outside this published await contract"):
        AwaitRun.check(_AwaitedRun(run_id=123, completed=True, outcome="interrupted", output={}), config=config)


def test_interrupted_run_observer_without_reap_interrupted(execution):
    """An observer still routes a historical interrupted run through its retained contract."""
    actor, _ = execution
    workflow = load_workflow(child_document(), key="interrupted_child", actor=actor)
    child = start_run(workflow, actor=actor, input={"value": 3})
    parent_workflow = load_workflow({
        "nodes": {
            "awaited": {"step": AwaitRun.key, "config": {"expects": workflow.key},
                        "next": {outcome: "empty" for outcome in workflow.published.definition.output_schemas}},
            "empty": {"step": EmptyStep.key, "input": {"from": "input", "path": ["empty"]}},
        },
        "results": [{"from": "awaited", "when": list(workflow.published.definition.output_schemas)}],
    }, key="interrupted_observer", actor=actor)
    parent = start_run(parent_workflow, actor=actor, input={"run_id": public_id_of(child), "empty": {}})
    run_until(parent)
    assert parent.status == "waiting"
    assert not hasattr(WorkflowRun.objects, "reap_interrupted")
    with system_context(reason="fixtures.load"):
        WorkflowRun._base_manager.filter(pk=child.pk).update(
            status=RunStatus.INTERRUPTED,
            outcome=INTERRUPTED_OUTCOME,
            finished_at=Now(),
        )
    child.refresh_from_db()
    assert (child.status, child.outcome, child.output) == ("interrupted", "interrupted", {})
    runner.wake_runs(child.pk)
    run_until(parent)
    assert (parent.status, parent.outcome, parent.output) == ("succeeded", "interrupted", {})
    awaited = StepRun.system_queryset().get(run=parent, node_key="awaited")
    assert awaited.status == "succeeded" and awaited.awaited_run_id == child.pk


def test_await_successor_field_binding_uses_its_routed_outcome_contract(execution):
    """An accepted edge can bind accepted fields without admitting empty closures."""
    actor, _ = execution
    workflow = load_workflow(child_document(), key="await_field_binding", actor=actor)
    document = parent_document(workflow.key, workflow.published.definition.output_schemas)
    document["nodes"]["value"]["input"] = {"value": {"from": "awaited", "path": ["value"]}}
    _, issues = Definition.check(document)
    assert issues == []
    document["nodes"]["awaited"]["next"]["declined"] = "value"
    _, issues = Definition.check(document)
    assert any(issue.code == "binding" and issue.node == "value" for issue in issues)


@pytest.mark.parametrize("whole", [False, True])
def test_await_result_projection_uses_selected_outcome_contract(execution, whole):
    """A result's eligibility selects the same child shape as its binding."""
    actor, _ = execution
    workflow = load_workflow(child_document(), key="await_result_binding", actor=actor)
    document = parent_document(workflow.key, workflow.published.definition.output_schemas)
    binding = {"from": "awaited", "path": ["value"]}
    document["results"] = [{"from": "awaited", "when": ["accepted"], "as": "answer",
                            "output": binding if whole else {"answer": binding}}]
    definition, issues = Definition.check(document)
    assert issues == []
    assert validator(definition.output_schemas["answer"]).is_valid(3 if whole else {"answer": 3})


def test_await_whole_error_result_retains_the_publication_restriction(execution):
    """Dynamic empty outcomes do not remove the graph's universal error-binding rule."""
    actor, _ = execution
    workflow = load_workflow(child_document(), key="await_error_binding", actor=actor)
    document = parent_document(workflow.key, workflow.published.definition.output_schemas)
    document["results"] = [{"from": "awaited", "when": ["error"], "output": {"from": "awaited"}}]
    _, issues = Definition.check(document)
    assert any(issue.code == "binding" and "error" in issue.message for issue in issues)


@pytest.mark.parametrize("failed", [False, True])
def test_await_map_body_preserves_error_label_and_child_output(execution, register_step, failed):
    """Observing a child's failure succeeds; its error label is still its output contract."""
    class ProduceNumber(NumberStep):
        def run(self, ctx):
            return ctx.fail("Unavailable.") if failed else ctx.done(ctx.input, outcome="positive")

    register_step(ProduceNumber)
    actor, _ = execution
    document = child_document()
    document["results"][0]["as"] = "error"
    workflow = load_workflow(document, key="await_observed_error", actor=actor)
    child = start_run(workflow, actor=actor, input={"value": 3})
    run_until(child)
    assert child.outcome == "error"
    parent = load_workflow({
        "nodes": {"each": {"step": "map", "body": {
            "step": AwaitRun.key, "config": {"expects": workflow.key},
        }}}, "results": [{"from": "each"}],
    }, key="await_observer_map", actor=actor)
    assert parent.published.definition.node("each.body").parsed_config.outcomes == (
        workflow.published.definition.output_schemas
    )
    run = start_run(parent, actor=actor, input={"items": [{"run_id": public_id_of(child)}]})
    run_until(run)
    assert run.status == "succeeded", run.error
    assert run.output == [{"index": 0, "outcome": "error", "output": {} if failed else {"value": 3}}]
    assert StepRun.system_queryset().get(run=run, node_key="each.body").awaited_run_id == child.pk


def test_observing_already_failed_owned_child_preserves_its_open_rows(execution, register_step):
    """Immediate terminal observation counts as awaited when the parent finishes."""
    class Branch(Step[None, None, None]):
        key = "await_branch"

        def run(self, ctx):
            return ctx.done()

    class Park(Branch):
        key = "await_park"

        def run(self, ctx):
            return ctx.wait(until=ctx.now + timedelta(days=1))

    class Fail(Branch):
        key = "await_fail"

        def run(self, ctx):
            return ctx.fail("Unavailable.")

    for step in (Branch, Park, Fail):
        register_step(step)
    actor, _ = execution
    child_workflow = load_workflow({"nodes": {
        "branch": {"step": Branch.key, "next": {"done": ["park", "fail"]}},
        "park": {"step": Park.key}, "fail": {"step": Fail.key},
    }}, key="await_failed_child", actor=actor)
    admitted = []

    class StartOwned(Step[None, AwaitRunInput, None]):
        key = "await_start_owned"

        def run(self, ctx):
            child = ctx.start_run(child_workflow, relation="owned")
            admitted.append(child)
            return ctx.done({"run_id": public_id_of(child)})

    register_step(StartOwned)
    parent_workflow = load_workflow({"nodes": {
        "start": {"step": StartOwned.key, "next": {"done": "await"}},
        "await": {"step": AwaitRun.key, "config": {"expects": child_workflow.key},
                  "next": {outcome: "finish" for outcome in ("done", "error", "canceled", "interrupted")}},
        "finish": {"step": Branch.key},
    }}, key="await_failed_parent", actor=actor)
    parent = start_run(parent_workflow, actor=actor)
    runner.execute(StepRun.system_queryset().get(run=parent, node_key="start").pk)
    child = admitted[0]
    for key in ("branch", "park", "fail"):
        runner.execute(StepRun.system_queryset().get(run=child, node_key=key).pk)
    child.refresh_from_db()
    assert child.status == "failed"
    parked = StepRun.system_queryset().get(run=child, node_key="park")
    assert parked.status == "waiting"
    run_until(parent)
    assert parent.status == "succeeded"
    observed = StepRun.system_queryset().get(run=parent, node_key="await")
    assert observed.attempt == 1 and observed.awaited_run_id == child.pk
    parked.refresh_from_db()
    assert parked.status == "waiting"


def test_unpublishing_a_child_names_the_published_parents_awaiting_it(execution):
    """A parent's frozen await expects the child; unpublishing the child reports that parent."""
    actor, _ = execution
    child = load_workflow(child_document(), key="withdrawn_child", actor=actor)
    parent = load_workflow(parent_document(child.key), key="awaiting_parent", actor=actor)
    assert Workflow.objects.unpublish(child, actor=actor).dependents == (parent.key,)


def test_parent_retains_child_contract_and_reports_republish_dependency(execution, register_step):
    """A child change leaves the parent version fixed and names it for republishing."""

    class NewOutcome(Step[Number, Number, None]):
        key = "await_new_outcome"
        outcomes = {"surprise": "Surprise"}

        def run(self, ctx):
            return ctx.done(ctx.input, outcome="surprise")

    register_step(NewOutcome)
    actor, _ = execution
    child = load_workflow(child_document(), key="frozen_child", actor=actor)
    parent = load_workflow(parent_document(child.key), key="frozen_parent", actor=actor)
    original = parent.published
    frozen = original.definition.node("awaited").parsed_config.outcomes
    assert frozen == child.published.definition.output_schemas
    assert "outcomes" not in parent.draft["nodes"]["awaited"]["config"]

    revised = {"nodes": {"value": {"step": NewOutcome.key}}, "results": [{"from": "value"}]}
    saved = Workflow.objects.save_draft(child, draft=revised, expected_revision=child.draft_revision, actor=actor)
    assert not saved.issues
    published = Workflow.objects.publish(
        child,
        expected_revision=Workflow.system_queryset().values_list("draft_revision", flat=True).get(pk=child.pk),
        actor=actor,
    )
    assert published.dependents == (parent.key,)
    assert "surprise" in published.version.definition.output_schemas
    assert parent.published_id == original.pk
    assert parent.published.definition.node("awaited").parsed_config.outcomes == frozen
    assert Definition.check(original.document)[1] == []

    run = start_run(child, actor=actor, input={"value": 3})
    run_until(run)
    observer = start_run(parent, actor=actor, input={"run_id": public_id_of(run), "empty": {}})
    run_until(observer)
    awaited = StepRun.system_queryset().get(run=observer, node_key="awaited")
    assert awaited.status == "failed"
    assert "outside this published await contract" in StepAttempt.system_queryset().get(step_run=awaited).error


def test_draft_author_cannot_resolve_unreadable_child_contract(execution):
    """Write access to a parent does not disclose another workflow's outcomes."""
    admin, _ = execution
    child = load_workflow(child_document(), key="private_child", actor=admin)
    parent = load_workflow(parent_document(child.key), key="editable_parent", actor=admin)
    author = create_user("await-draft-author", audience="member")
    parent.with_actor(admin).grant_record_access("editor", author)
    saved = Workflow.objects.save_draft(
        parent,
        draft=parent_document(child.key),
        expected_revision=parent.draft_revision,
        actor=author,
    )
    assert saved.revision > 0
    assert any(issue.code == "expected_workflow" and "readable" in issue.message for issue in saved.issues)
    with pytest.raises(ValidationError, match="readable and published"):
        Workflow.objects.publish(
            parent,
            expected_revision=Workflow.system_queryset().values_list("draft_revision", flat=True).get(pk=parent.pk),
            actor=author,
        )
    child.with_actor(admin).grant_record_access("viewer", author)
    saved = Workflow.objects.save_draft(
        parent,
        draft=parent_document(child.key),
        expected_revision=saved.revision,
        actor=author,
    )
    assert not saved.issues
    assert (
        Workflow.objects.publish(
            parent,
            expected_revision=Workflow.system_queryset().values_list("draft_revision", flat=True).get(pk=parent.pk),
            actor=author,
        ).version.pk
        == parent.published_id
    )


def test_historical_await_contract_never_recurses_into_current_publications(execution):
    """A published parent uses its frozen contract even if a child later awaits it."""
    actor, _ = execution
    workflow = load_workflow(child_document(), key="await_recursive", actor=actor)
    parent = load_workflow(parent_document(workflow.key), key="await_parent", actor=actor)
    old_schemas = parent.published.definition.node("awaited").parsed_config.outcomes
    routes = {outcome: "finish" for outcome in parent.published.definition.output_schemas}
    replacement = {
        "nodes": {
            "awaited": {"step": AwaitRun.key, "config": {"expects": parent.key}, "next": routes},
            "finish": {"step": EmptyStep.key, "input": {"from": "input", "path": ["empty"]}},
        }
    }
    saved = Workflow.objects.save_draft(
        workflow,
        draft=replacement,
        expected_revision=workflow.draft_revision,
        actor=actor,
    )
    assert saved.revision > 0
    Workflow.objects.publish(
        workflow,
        expected_revision=Workflow.system_queryset().values_list("draft_revision", flat=True).get(pk=workflow.pk),
        actor=actor,
    )
    assert parent.published.definition.node("awaited").parsed_config.outcomes == old_schemas
