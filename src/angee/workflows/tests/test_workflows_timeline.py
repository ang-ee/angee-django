"""Record work, holds and the linear projection share the execution owners."""

from datetime import timedelta

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.models.functions import Now
from django.test.utils import CaptureQueriesContext
from rebac import RelationshipTuple, actor_context, system_context, to_object_ref, to_subject_ref, write_relationships

from angee.decisions.contracts import DecisionContext, DecisionProposal, DecisionRecordReference, DecisionRequest
from angee.graphql.testing.documents import execute_schema, result_data
from angee.iam.testing import create_user
from angee.knowledge.testing import vault_for
from angee.workflows.decision_steps import AskDecision, DecisionStep
from angee.workflows.runner import runner
from angee.workflows.steps import Step
from angee.workflows.testing.drivers import (
    decide,
    load_workflow,
    replay_cancel,
    replay_decision_wakes,
    run_until,
    start_run,
)
from angee.workflows.testing.review import questions, start_review
from angee.workflows.testing.review import review as review
from angee.workflows.testing.review import review_schema as review_schema
from angee.workflows.testing.triggers import capture
from angee.workflows.testing.triggers import trigger_resource_schema as trigger_resource_schema
from angee.workflows.testing.triggers import trigger_setup as trigger_setup
from angee.workflows.tests.test_workflows_run_graph import graph_nodes

Decision = apps.get_model("decisions", "Decision")
StepAttempt = apps.get_model("workflows", "StepAttempt")
StepRecord = apps.get_model("workflows", "StepRecord")
StepRun = apps.get_model("workflows", "StepRun")
Trigger = apps.get_model("workflows", "Trigger")
WorkflowRun = apps.get_model("workflows", "WorkflowRun")

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("workflow_step_classes")]


def timeline(schema, actor, records):
    return result_data(execute_schema(schema, """query($records:[TimelineRecordInput!]!) {
      record_timeline(records:$records) { open_decision_count records { record_id
        decisions { id } runs { id parent_step { id run { id } } graph { nodes { key plan step_run_id } }
          graph_step_runs { id hold notes { tone message } records { operation record_id } child_runs { id } } } } }
    }""", {"records": [{"model": record._meta.label, "id": record.sqid} for record in records]}, user=actor))[
        "record_timeline"
    ]


RUN_GRAPHS = """query($records:[TimelineRecordInput!]!, $limit:Int!) {
  record_timeline(records: $records, run_limit: $limit) { records { runs {
    id can_cancel
    graph {
      edges { source outcome target taken }
      nodes { key plan item_counts { status count } item_attempts step_run_id }
    }
    graph_step_runs {
      id status hold outcome_label failure_reason wait_reason attempt page_index map_total map_settled
      can_retry requires_duplicate_acknowledgement
      awaited_run { id display_name status } child_runs { id display_name status }
      records { id label operation record_model record_id } decision { id kind_label }
      map_steps { id can_retry requires_duplicate_acknowledgement records { id } decision { id } }
    }
  } } }
}"""


def test_record_timeline_run_graphs_cost_the_same_for_one_or_five_runs(schema, review):
    """A run list reads its graphs, selected step details and cancel facts once, not once per run."""
    actor, reviewers, _, question = review
    subject = question.review_subject
    workflow = load_workflow({"nodes": {"review": {"step": "question"}}}, actor=actor)
    runs = []
    for _ in range(5):
        run = WorkflowRun.objects.start(workflow, actor=actor, subject=subject)
        run_until(run)
        runs.append(run)

    def measure(query, *, cancelable):
        counts = []
        for limit in (1, 5):
            with CaptureQueriesContext(connection) as queries:
                rows = result_data(execute_schema(schema, query, {"records": [{
                    "model": subject._meta.label, "id": subject.sqid,
                }], "limit": limit}, user=actor))["record_timeline"]["records"][0]["runs"]
            counts.append(len(queries))
            assert len(rows) == limit and [row["can_cancel"] for row in rows] == [cancelable] * limit
            assert all(node["step_run"]["decision"] for row in rows for node in graph_nodes(row))
        assert counts[0] == counts[1], counts

    for query in (RUN_GRAPHS, RUN_GRAPHS.replace(" can_retry", "")):
        measure(query, cancelable=True)
    for run in runs:
        step = StepRun.system_queryset().get(run=run, node_key="review")
        decide(step.decision, actor=reviewers[0], chosen=["reject"])
        runner.wake_decisions(step.decision_id)
        run_until(run)
    for query in (RUN_GRAPHS, RUN_GRAPHS.replace(" can_retry", "")):
        measure(query, cancelable=False)


def test_record_timeline_reads_its_runs_once_for_one_or_five_records(schema, review):
    """Every record of a selection shares one run read, not one per record."""
    actor = review[0]
    workflow = load_workflow({"nodes": {"review": {"step": "question"}}}, actor=actor)
    records = [vault_for(actor, name=f"Timeline record {index}") for index in range(5)]
    for record in records:
        run_until(WorkflowRun.objects.start(workflow, actor=actor, subject=record))
    with_runs = """query($records:[TimelineRecordInput!]!) {
      record_timeline(records: $records) { records { record_id runs { id graph_step_runs { id } } } }
    }"""
    without_runs = """query($records:[TimelineRecordInput!]!) {
      record_timeline(records: $records) { records { record_id } }
    }"""

    def statements(document, selected):
        variables = {"records": [{"model": record._meta.label, "id": record.sqid} for record in selected]}
        execute_schema(schema, document, variables, user=actor)
        with CaptureQueriesContext(connection) as queries:
            data = result_data(execute_schema(schema, document, variables, user=actor))
        return len(queries), data["record_timeline"]["records"]

    costs = []
    for selected in (records[:1], records):
        read, rows = statements(with_runs, selected)
        assert [len(row["runs"]) for row in rows] == [1] * len(selected)
        costs.append(read - statements(without_runs, selected)[0])
    assert costs[0] == costs[1], costs


def test_record_timeline_reads_its_questions_contexts_and_labels_in_one_batch(schema):
    """Selecting each listed question's ``context`` and ``concerns_label`` costs the same for one question or three."""
    issuer, reviewer = (
        create_user("timeline-context-issuer", audience="member"),
        create_user("timeline-context-reviewer", audience="member"),
    )
    record = vault_for(issuer, name="Timeline context")
    write_relationships([RelationshipTuple(to_object_ref(record), "viewer", to_subject_ref(reviewer))])
    document = """query($records:[TimelineRecordInput!]!) {
      record_timeline(records: $records) { records { decisions { id %s } } }
    }"""
    variables = {"records": [{"model": record._meta.label, "id": record.sqid}]}

    def statements(fields):
        with CaptureQueriesContext(connection) as queries:
            result_data(execute_schema(schema, document % fields, variables, user=reviewer))
        return len(queries)

    costs = []
    for _ in range(3):
        Decision.objects.ask(DecisionRequest(
            kind="timeline_context", records=(record,), assignees=(reviewer,), requester=issuer,
            proposal=DecisionProposal(alternatives=[{"key": "keep", "label": "Keep", "outcome": "kept"}]),
            context=DecisionContext(reason="Check", references=(DecisionRecordReference.of(record),)),
        ), actor=issuer)
        costs.append((statements("context") - statements(""), statements("concerns_label") - statements("")))
    assert costs[0] == costs[2], costs


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("operation,canceled", [("read", False), ("created", True), ("changed", True)])
def test_deletion_only_enqueues_active_runs_that_modify_the_record(review, register_step, operation, canceled):
    actor, _, sent, question = review
    target = vault_for(actor, name="Deletion target")

    class Touch(question):
        key = "deletion_touch"

        def ask(self, ctx):
            ctx.record(target, operation=operation)
            return super().ask(ctx)

    register_step(Touch)
    workflow = load_workflow({"nodes": {"entry": {"step": Touch.key}}}, actor=actor)
    run = start_run(workflow, actor=actor, subject=question.review_subject, input={})
    run_until(run)
    assert run.status == "waiting", [(s.status, s.output) for s in StepRun.system_queryset().filter(run=run)]
    sent.clear()
    type(target).system_queryset().filter(pk=target.pk).delete()
    cancellations = [payload for name, payload in sent if name == "cancel"]
    assert cancellations == ([(run.pk, None)] if canceled else [])
    run.refresh_from_db()
    assert run.status == "waiting"
    for payload in cancellations:
        replay_cancel(*payload)
    run.refresh_from_db()
    assert (run.status == "canceled") is canceled


def test_timeline_bounds_inputs_and_calls_the_set_owner_once(schema, review, monkeypatch):
    actor, _, _, question = review
    run, _ = start_review(review)
    from angee.workflows.managers import WorkflowRunQuerySet

    calls = []
    original = WorkflowRunQuerySet.about

    def about(self, records, **kwargs):
        calls.append(records)
        return original(self, records, **kwargs)

    monkeypatch.setattr(WorkflowRunQuerySet, "about", about)
    record = question.review_subject
    assert timeline(schema, actor, [record, record])["records"][0]["runs"][0]["id"] == run.sqid
    assert len(calls) == 1 and len(calls[0]) == 2
    latest = [start_run(run.version.workflow, actor=actor, subject=record, input={}, request_key=f"bounded-{index}")
              for index in range(22)]
    result = timeline(schema, actor, [record])["records"][0]["runs"]
    assert len(result) == 20 and result[-1]["id"] == latest[-1].sqid
    assert run.sqid not in {item["id"] for item in result}
    limited = result_data(execute_schema(
        schema,
        """query($records:[TimelineRecordInput!]!) {
          record_timeline(records:$records, run_limit:2) { records { runs { id } } }
        }""",
        {"records": [{"model": record._meta.label, "id": record.sqid}]},
        user=actor,
    ))["record_timeline"]["records"][0]["runs"]
    assert [item["id"] for item in limited] == [latest[-2].sqid, latest[-1].sqid]
    result = execute_schema(
        schema, "query($records:[TimelineRecordInput!]!) { record_timeline(records:$records) { open_decision_count } }",
        {"records": [{"model": record._meta.label, "id": record.sqid}] * 101}, user=actor,
    )
    assert result.errors and "at most 100" in result.errors[0].message


def test_attention_read_does_not_load_the_run_graph(schema, review, monkeypatch):
    actor, _, _, question = review
    start_review(review)
    from angee.workflows import schema as timeline_schema

    def refuse_graph(*args, **kwargs):
        raise AssertionError("The eager probe must not materialize runs")

    monkeypatch.setattr(timeline_schema, "run_type_get_queryset", refuse_graph)
    record = question.review_subject
    result = result_data(execute_schema(schema, """query($records:[TimelineRecordInput!]!) {
      record_timeline(records:$records, include_runs:false) { has_runs open_decision_count
        records { record_id runs { id } decisions { id is_open proposal } } }
    }""", {"records": [{"model": record._meta.label, "id": record.sqid}]}, user=actor))["record_timeline"]
    assert result["has_runs"] and result["open_decision_count"] == 1
    assert result["records"][0]["runs"] == []


@pytest.mark.parametrize("include_runs", [True, False])
def test_timeline_open_decision_records_are_readable(schema, review, include_runs):
    _actor, people, _, question = review
    _, step = start_review(review)
    record = question.review_subject
    data = result_data(execute_schema(schema, """query($records:[TimelineRecordInput!]!, $include_runs:Boolean!) {
      record_timeline(records:$records, include_runs:$include_runs) { records {
        decisions { id is_open records { record_model record_id } }
      } }
    }""", {"records": [{"model": record._meta.label, "id": record.sqid}], "include_runs": include_runs},
        user=people[0]))["record_timeline"]["records"][0]
    assert data["decisions"] == [{
        "id": questions(step)[0].sqid, "is_open": True,
        "records": [{"record_model": record._meta.label, "record_id": record.sqid}],
    }]


@pytest.mark.parametrize("include_runs", [False, True])
def test_timeline_selection_owner_matches_graphql_and_keeps_empty_records(schema, review, include_runs):
    """Domain grouping preserves deduplication, record order and optional run reads."""

    from angee.workflows.timeline import TimelineSelection

    actor, _, _, question = review
    run, step = start_review(review)
    record = question.review_subject
    unrelated = vault_for(actor, name="No workflow runs")
    with actor_context(actor):
        selection = TimelineSelection([record, record, unrelated], actor, run_limit=1)
        entries = list(selection.entries(list(selection.runs) if include_runs else []))
        count = selection.open_decision_count
    assert [target.object_id for target, _, _ in entries] == [record.pk, unrelated.pk]
    assert [[row.pk for row in runs] for _, runs, _ in entries] == ([[run.pk], []] if include_runs else [[], []])
    assert [[row.pk for row in decisions] for _, _, decisions in entries] == [[questions(step)[0].pk], []]
    assert count == 1
    result = result_data(execute_schema(schema, """query($records:[TimelineRecordInput!]!, $include:Boolean!) {
      record_timeline(records:$records, include_runs:$include, run_limit:1) {
        open_decision_count has_runs records { record_id runs { id } decisions { id } }
      }
    }""", {"records": [{"model": item._meta.label, "id": item.sqid} for item in [record, record, unrelated]],
            "include": include_runs}, user=actor))["record_timeline"]
    assert result == {"open_decision_count": 1, "has_runs": True, "records": [
        {"record_id": record.sqid, "runs": [{"id": run.sqid}] if include_runs else [],
         "decisions": [{"id": questions(step)[0].sqid}]},
        {"record_id": unrelated.sqid, "runs": [], "decisions": []},
    ]}


def test_about_uses_separate_indexed_identity_queries(review):
    actor, _, _, question = review
    run, _ = start_review(review)
    with CaptureQueriesContext(connection) as captured:
        assert WorkflowRun.objects.with_actor(actor).about(question.review_subject).get().pk == run.pk
    sql = "\n".join(query["sql"] for query in captured)
    assert 'JOIN "test_workflows_step_record"' not in sql
    assert '"content_type_id"' in sql and '"subject_content_type_id"' in sql


def test_timeline_projects_run_subject_trigger_records_and_decision(schema, trigger_setup, register_step):
    actor, _, record, _ = trigger_setup

    class Question(DecisionStep[None, None, None]):
        key = "timeline_trigger_question"

        def ask(self, ctx):
            return ctx.ask(DecisionRequest(
                kind="Confirm", records=(ctx.subject,), assignees=(actor,),
                proposal=DecisionProposal(alternatives=[{"key": "keep", "label": "Keep", "outcome": "done"}]),
            ))

    register_step(Question)
    workflow = load_workflow({"nodes": {"entry": {"step": Question.key}}},
                             key="timeline-trigger", actor=actor, subject_model=record._meta.label)
    with actor_context(actor):
        trigger = Trigger.objects.create(workflow=workflow, source="record_changed", model_label=record._meta.label)
    Trigger.objects.enable(trigger, actor=actor)
    capture(record)
    assert Trigger.objects.drain() == 1
    run = WorkflowRun.objects.with_actor(actor).get(trigger_event__trigger=trigger)
    run_until(run)
    query = """query($records: [TimelineRecordInput!]!) {
      record_timeline(records: $records) { records { decisions { id } runs {
        id subject_model subject_id trigger_event { record_model record_id trigger { display_name } }
        graph { nodes { key rank step_run_id } }
        graph_step_runs { id hold records { record_model record_id }
          decision { id is_open records { record_model record_id } } }
      } } }
    }"""
    data = result_data(execute_schema(schema, query, {"records": [
        {"model": record._meta.label, "id": record.sqid},
    ]}, user=actor))["record_timeline"]["records"][0]
    result = data["runs"][0]
    assert (result["subject_model"], result["subject_id"]) == (record._meta.label, record.sqid)
    assert (result["trigger_event"]["record_model"], result["trigger_event"]["record_id"]) == (
        record._meta.label, record.sqid,
    )
    step = graph_nodes(result)[0]["step_run"]
    assert step["hold"] == "decision" and step["decision"]["is_open"]
    assert step["records"][0]["record_id"] == record.sqid
    assert step["decision"]["records"][0]["record_id"] == record.sqid
    assert data["decisions"] == [{"id": step["decision"]["id"]}]
    concern = (record._meta.label, record.sqid)

    def concerns(row):
        return {(ref.model_label, ref.public_id) for ref in row.change_related_records()}

    with system_context(reason="tests.timeline.change_concerns"):
        stored = WorkflowRun.objects.get(sqid=run.sqid)
        assert concern in concerns(stored)
        assert concern in concerns(stored.step_runs.get(node_key="entry"))
        assert concern in concerns(stored.step_runs.get(node_key="entry").decision)
    outsider = create_user("timeline-concern-outsider", audience="member")
    assert concern in concerns(WorkflowRun.system_queryset().get(pk=run.pk).with_actor(outsider))


@pytest.mark.django_db(transaction=True)
def test_symbolic_subject_actions_ask_hold_apply_and_record_both_directions(review, register_step, schema):
    actor, people, sent, question = review
    register_step(AskDecision)
    target = question.review_subject
    workflow = load_workflow({"nodes": {"ask": {"step": "ask_decision", "config": {
        "kind": "rename", "assignees": [people[0].sqid],
        "proposal": {"alternatives": [{"key": "rename", "label": "Rename", "outcome": "renamed",
            "actions": {"subject": {"fields": {"name": {"set": "Chosen"}}}}}]},
    }}}, "results": [{"from": "ask", "when": ["renamed"], "as": "renamed"}]}, actor=actor)
    run = start_run(workflow, actor=actor, subject=target)
    run_until(run)
    step = StepRun.system_queryset().get(run=run)
    assert step.hold == "decision"
    decision = step.decision
    assert target.sqid in decision.proposal["alternatives"][0]["actions"]
    decision.decide(actor=people[0], chosen=["rename"])
    assert replay_decision_wakes(sent, decision.pk) == [1]
    run_until(run)
    target.refresh_from_db()
    assert target.name == "Chosen" and run.status == "succeeded" and run.outcome == "renamed"
    operations = StepRecord.objects.with_actor(actor).filter(step_run=step).values_list("operation", flat=True)
    assert set(operations) == {"read", "changed"}
    assert WorkflowRun.objects.with_actor(actor).about(target).get().pk == run.pk
    data = timeline(schema, actor, [target])
    assert data["records"][0]["runs"][0]["id"] == run.sqid


def test_three_holds_are_queryable(schema, review, child_graph, register_step):
    actor, _, _, _ = review
    decision_run, _ = start_review(review)
    _, _, _, build = child_graph
    parent, _ = build()
    run_until(parent)
    class Fail(Step[None, None, None]):
        key = "timeline_fail"
        def run(self, ctx):
            raise ValueError("Needs retry")
    register_step(Fail)
    failed = start_run(load_workflow({"nodes": {"fail": {"step": Fail.key}}}, actor=actor), actor=actor)
    run_until(failed)
    query = "query($where:steprun_bool_exp) { steprun(where:$where) { hold } }"
    for hold in ("decision", "run", "error"):
        data = result_data(execute_schema(schema, query, {"where": {"hold": {"_eq": hold}}}, user=actor))
        assert data["steprun"] and all(row["hold"] == hold for row in data["steprun"])
    expected = {decision_run.sqid: "decision", parent.sqid: "run", failed.sqid: "error"}
    assert {run: WorkflowRun.system_queryset().get(sqid=run).hold for run in expected} == expected
    # The incidents view: runs held on an operator's error or on another run.
    incidents = result_data(execute_schema(
        schema, "query { workflowrun(where: {is_incident: {_eq: true}}) { id hold } }", user=actor,
    ))["workflowrun"]
    assert {row["id"]: row["hold"] for row in incidents} == {parent.sqid: "run", failed.sqid: "error"}
    by_hold = result_data(execute_schema(
        schema, 'query { workflowrun(where: {hold: {_in: ["error", "run"]}}) { id } }', user=actor,
    ))["workflowrun"]
    assert {row["id"] for row in by_hold} == {parent.sqid, failed.sqid}
    # A replacement drains its predecessor's hold and carries its own.
    replacement = WorkflowRun.objects.reprocess(failed, actor=actor)
    run_until(replacement)
    assert WorkflowRun.system_queryset().get(pk=failed.pk).hold is None
    assert WorkflowRun.system_queryset().get(pk=replacement.pk).hold == "error"
    incidents = result_data(execute_schema(
        schema, "query { workflowrun(where: {is_incident: {_eq: true}}) { id } }", user=actor,
    ))["workflowrun"]
    assert {row["id"] for row in incidents} == {parent.sqid, replacement.sqid}


def test_a_run_holds_on_its_most_urgent_step_hold(review, register_step):
    class Fail(Step[None, None, None]):
        key = "timeline_parallel_failure"
        def run(self, ctx):
            raise ValueError("Needs an operator")
    register_step(Fail)
    run, step = start_review(review, graph={"nodes": {
        "entry": {"step": "echo", "next": {"done": ["review", "pause"]}},
        "review": {"step": "question", "input": {}},
        "pause": {"step": "pause", "next": {"done": "failure"}},
        "failure": {"step": Fail.key, "input": {}},
    }})
    assert step.hold == "decision" and WorkflowRun.system_queryset().get(pk=run.pk).hold == "decision"
    runner.tick()
    assert run_until(run).status == "failed"
    holds = {row.node_key: row.hold for row in StepRun.system_queryset().filter(run=run)}
    assert holds["review"] == "decision" and holds["failure"] == "error"
    assert WorkflowRun.system_queryset().get(pk=run.pk).hold == "error"


def test_a_routed_failure_is_done_and_does_not_hold_the_next_question(review, schema, register_step):
    actor, _people, _sent, question = review
    class Fail(Step[None, None, None]):
        key = "timeline_routed_failure"
        def run(self, ctx):
            raise ValueError("Use the fallback")
    register_step(Fail)
    run, _step = start_review(review, graph={"nodes": {
        "failure": {"step": Fail.key, "next": {"error": "review"}},
        "review": {"step": "question", "input": {}},
    }})
    failed = StepRun.system_queryset().get(run=run, node_key="failure")
    assert run.status == "waiting" and failed.hold is None
    data = timeline(schema, actor, [question.review_subject])["records"][0]["runs"][0]
    assert {node["key"]: node["plan"] for node in data["graph"]["nodes"]} == {"failure": "done", "review": "current"}
    assert graph_nodes(data)[0]["step_run"]["hold"] is None
    filtered = result_data(execute_schema(schema, '{ steprun(where:{hold:{_eq:"error"}}) { id hold } }', user=actor))
    assert filtered["steprun"] == []


def test_timeline_child_ancestors_and_record_selection(child_graph, schema):
    actor, _, admitted, build = child_graph
    record = vault_for(actor)
    other = vault_for(actor, name="Other record")
    parent, _ = build(subject=record)
    run_until(parent)
    child = admitted[0]
    second = start_run(load_workflow({"nodes": {"entry": {"step": "echo"}}}, actor=actor), actor=actor, subject=record)
    run_until(second)
    data = timeline(schema, actor, [record, other])
    assert len(data["records"]) == 2
    assert [run["id"] for run in data["records"][0]["runs"]] == [parent.sqid, child.sqid, second.sqid]
    assert data["records"][1]["runs"] == []


def test_linear_plan_certain_join_and_optional_branches(review, register_step, schema):
    actor, _, _, question = review
    class End(Step[None, None, None]):
        key = "timeline_end"
        def run(self, ctx):
            ctx.note("Used the saved value", tone="info")
            return ctx.done(ctx.input)
    register_step(End)
    run, _ = start_review(review, graph={"nodes": {
        "review": {"step": "question", "next": {"approved": "left", "rejected": "right", "done": "finish"}},
        "left": {"step": End.key, "next": {"done": "finish"}},
        "right": {"step": End.key, "next": {"done": "finish"}}, "finish": {"step": End.key, "input": {}},
    }})
    nodes = timeline(schema, actor, [question.review_subject])["records"][0]["runs"][0]["graph"]["nodes"]
    assert {node["key"]: node["plan"] for node in nodes} == {
        "review": "current", "left": "optional", "right": "optional", "finish": "certain",
    }


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("retired_actor", [False, True])
def test_open_question_and_attempts_survive_retention_then_record_deletion_withdraws(review, settings, retired_actor):
    actor, _, sent, question = review
    run, step = start_review(review)
    settings.ANGEE_WORKFLOW_RETENTION_DAYS = 1
    WorkflowRun.system_queryset().filter(pk=run.pk).update(created_at=Now() - timedelta(days=40))
    assert WorkflowRun.objects.prune() == 0
    assert StepAttempt.system_queryset().filter(step_run=step).exists()
    if retired_actor:
        type(actor).system_queryset().filter(pk=actor.pk).update(is_active=False)
    with system_context(reason="test delete reviewed record"):
        question.review_subject.delete()
    for name, payload in sent:
        if name == "cancel":
            replay_cancel(*payload)
    run.refresh_from_db()
    assert run.status == "canceled"
    decision = questions(step)[0]
    assert decision.verdict == [] and decision.answered_by_id == actor.pk
    assert runner.wake_decisions() == 0


def test_terminal_withdrawal_allows_retention_to_prune_the_failed_run(review, settings, register_step):
    class Fail(Step[None, None, None]):
        key = "timeline_parallel_failure"
        def run(self, ctx):
            raise ValueError("Needs retry")
    register_step(Fail)
    run, step = start_review(review, graph={"nodes": {
        "entry": {"step": "echo", "next": {"done": ["review", "z_failure"]}},
        "review": {"step": "question"}, "z_failure": {"step": Fail.key},
    }})
    assert run.status == "failed" and not questions(step)[0].is_open
    settings.ANGEE_WORKFLOW_RETENTION_DAYS = 1
    WorkflowRun.system_queryset().filter(pk=run.pk).update(finished_at=Now() - timedelta(days=40))
    assert WorkflowRun.objects.prune() == 1
    assert not StepAttempt.system_queryset().filter(step_run__run_id=run.pk).exists()


def test_stop_error_hold_disables_retry_and_removes_the_future_plan(execution, register_step):
    actor, _sent = execution
    class Fail(Step[None, None, None]):
        key = "timeline_stop_error"
        def run(self, ctx):
            raise ValueError("Needs retry")
    register_step(Fail)
    run = start_run(load_workflow({"nodes": {
        "failure": {"step": Fail.key, "next": {"done": "finish"}}, "finish": {"step": "echo", "input": {}},
    }}, actor=actor), actor=actor)
    run_until(run)
    step = StepRun.system_queryset().get(run=run)
    assert step.hold == "error" and step.can_retry(actor) and run.can_cancel(actor)
    WorkflowRun.objects.cancel(run, actor=actor)
    run.refresh_from_db()
    step.refresh_from_db()
    assert run.status == "failed" and run.stopped_at is not None
    assert step.hold is None and not step.can_retry(actor) and not run.can_cancel(actor)
    assert {node.node.key: node.plan for node in run.graph(actor).nodes} == {"failure": "done", "finish": "not_run"}
    with pytest.raises(ValidationError, match="cannot be retried"):
        StepRun.objects.retry_step(step, actor=actor)
