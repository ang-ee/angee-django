"""Runs and waiting decisions compose live source rows through real execution."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.apps import apps
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rebac import (
    RelationshipTuple,
    actor_context,
    generic_target,
    system_context,
    to_object_ref,
    to_subject_ref,
    write_relationships,
)
from tests.mtidemo.models import MtiChild, MtiParent

from angee.base.models.identity import public_id_of
from angee.base.signals import bulk_updated, change_published
from angee.base.testing.queries import capture_planner_memory, statement_startswith, supports_planner_memory
from angee.decisions.contracts import DecisionProposal, DecisionRequest
from angee.iam.testing import create_user
from angee.provenance.context import changeset
from angee.timeline.reading import Timeline
from angee.timeline.testing import read_timeline, timeline_entries
from angee.workflows.decision_steps import DecisionStep
from angee.workflows.states import RunStatus, WaitingKind
from angee.workflows.testing.drivers import decide, load_workflow, replay_decision_wakes, run_until
from angee.workflows.testing.review import review as review  # noqa: F401 -- shared real review driver
from angee.workflows.testing.review import start_review
from angee.workflows.testing.steps import document
from angee.workflows.timeline import RunKind, TimelineSelection

Decision = apps.get_model('decisions', 'Decision')
StepRecord = apps.get_model('workflows', 'StepRecord')
StepRun = apps.get_model('workflows', 'StepRun')
WorkflowRun = apps.get_model('workflows', 'WorkflowRun')

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("workflow_step_classes")]


@pytest.fixture(autouse=True)
def kinds(settings):
    settings.ANGEE_TIMELINE_KINDS = [
        "angee.workflows.timeline.timeline_kinds", "angee.decisions.timeline.timeline_kinds",
        "angee.provenance.timeline.timeline_kinds",
    ]


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("viewer", ["admin", "member"])
def test_timeline_read_planner_memory(review, settings, viewer, record_property):
    """Budget the actual page statement, with a waiting run and folded and standalone decisions."""
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL planner budget")
    assert supports_planner_memory(), "EXPLAIN MEMORY requires PostgreSQL 17 or later"
    settings.ANGEE_TIMELINE_KINDS = [
        "angee.workflows.timeline.timeline_kinds", "angee.decisions.timeline.timeline_kinds",
    ]
    admin, reviewers, _, question = review
    run, _step = start_review(review)
    member = reviewers[0]
    write_relationships([RelationshipTuple(to_object_ref(run.version.workflow), "viewer", to_subject_ref(member))])
    standalone = Decision.objects.ask(DecisionRequest(
        kind="standalone", records=(question.review_subject,), assignees=(admin, member),
        proposal=DecisionProposal(alternatives=[{"key": "done", "label": "Done", "outcome": "done"}]),
    ), actor=admin)
    actor = admin if viewer == "admin" else member

    def read():
        with actor_context(actor):
            timeline = Timeline(question.review_subject, actor)
            rows, children = timeline._read(kinds=None, needs_me=False, anchor=None, limit=25)
        assert {(row["_result_kind"], row["_result_pk"]) for row in rows} == {
            ("workflows.run", run.pk), ("decisions.decision", standalone.pk),
        }
        assert timeline.counts == {"workflows.run": (1, viewer == "member"), "decisions.decision": (1, 1)}
        assert sum(child.count for group in children.values() for child in group) == 1
        return rows

    read()  # Warm the same read, as in the console document budgets.
    with capture_planner_memory(lambda sql: '"timeline_source"' in sql) as plans:
        read()
    [plan] = plans
    memory = plan.allocated_kib
    record_property("planner_memory_used_kib", plan.used_kib)
    record_property("planner_memory_allocated_kib", memory)
    # Today's merged-policy cost (production + extcontrib fragments); lowers as rebac's compiler improves; never raised.
    assert 0 < memory <= 57_344, (
        f"Timeline planner allocated {memory} KiB; ceiling 57,344 KiB. "
        "Ratchet downward when cost falls; never raise to admit a regression."
    )


def test_timeline_without_open_questions_does_not_build_record_guards(review, monkeypatch):
    """No question rows means no guarded prefetch or reference population scan."""
    admin, _reviewers, _, question = review

    def unexpected_guard(*args, **kwargs):
        pytest.fail("A timeline with no open questions must not build a record guard")

    monkeypatch.setattr("angee.workflows.timeline.with_record_reference_access", unexpected_guard)
    with actor_context(admin):
        entries = list(TimelineSelection([question.review_subject], admin).entries([]))
    assert len(entries) == 1 and entries[0][1:] == ([], [])


@pytest.mark.parametrize("readable", [False, True])
@pytest.mark.parametrize("viewer", ["reviewer", "bystander"])
def test_run_attention_exposes_only_the_boolean_on_readable_runs(review, settings, readable, viewer):
    settings.ANGEE_TIMELINE_KINDS = ["angee.workflows.timeline.timeline_kinds"]
    admin, reviewers, _, question = review
    run, step = start_review(review)
    actor = reviewers[0] if viewer == "reviewer" else create_user("attention-bystander")
    if readable:
        write_relationships([RelationshipTuple(to_object_ref(run.version.workflow), "viewer", to_subject_ref(actor))])
    assert step.decision.with_actor(actor).has_access("write") is (viewer == "reviewer")
    # An unrelated ambient administrator must not lend the viewer read or act access.
    with actor_context(admin):
        timeline = Timeline(question.review_subject, actor)
        page = timeline.page()
    assert len(page.entries) == int(readable)
    assert page.needs_me == int(readable and viewer == "reviewer")
    if readable:
        assert page.entries[0].needs_me is (viewer == "reviewer")
        assert page.entries[0].target_id == public_id_of(run)
    assert timeline.counts.get("workflows.run", (0, 0)) == (int(readable), page.needs_me)


@pytest.mark.parametrize("redacted_run", [False, True])
def test_run_invalidation_reuses_its_audited_scope_and_reloads_relations(execution, redacted_run) -> None:
    actor, _sent = execution
    workflow = load_workflow(document("entry"), key="timeline-native-relations", actor=actor)
    run = WorkflowRun.objects.start(workflow, actor=actor)
    row = StepRun.system_queryset().get(run=run)
    StepRun.run.field.set_cached_value(row, None if redacted_run else run)
    kind = RunKind()
    with CaptureQueriesContext(connection) as captured:
        with system_context(reason="timeline.invalidate"):
            assert tuple(kind.targets(row)) == (run,)
            assert tuple(kind.records(run)) == ()
    queries = [query["sql"] for query in captured]
    assert sum(statement_startswith(sql, 'INSERT INTO "rebac_permissionauditevent"') for sql in queries) == 1
    assert sum(statement_startswith(sql, "SELECT") for sql in queries) == 2
    assert sum(f'FROM "{run._meta.db_table}"' in sql for sql in queries) == 1


def test_run_follows_execution_without_an_explicit_projection(execution) -> None:
    actor, _sent = execution
    subject = create_user("timeline-run-subject")
    workflow = load_workflow(
        document("entry"), key="timeline-run", actor=actor, subject_model=actor._meta.label, name="Timeline run",
    )
    run = WorkflowRun.objects.start(workflow, actor=actor, subject=subject)
    event, = timeline_entries(subject, actor, kind="workflows.run")
    assert (event.target_model, event.target_id) == ("workflows.WorkflowRun", public_id_of(run))
    assert event.title == "Timeline run" and event.detail == "In progress"
    assert all(line.target_id != public_id_of(run) for line in timeline_entries(run, actor))
    run_until(run)
    run.refresh_from_db()
    assert run.status == RunStatus.SUCCEEDED
    current, = timeline_entries(subject, actor, kind="workflows.run")
    assert current.key == event.key and current.detail == run.outcome_label == "Done"
    # Reading the subject is insufficient to see a run acting on it.
    data = read_timeline(subject, subject, kinds=["workflows.run"])
    assert data["timeline"]["entries"] == []
    assert next(kind["count"] for kind in data["timeline"]["kinds"] if kind["id"] == "workflows.run") == 0


def test_a_workflows_finished_runs_keep_a_line_per_subject(execution) -> None:
    """Two sources read by one workflow keep a line each; a source read again folds its earlier run."""
    actor, _sent = execution
    record = create_user("timeline-fold-record")
    text, attachment = create_user("timeline-fold-text"), create_user("timeline-fold-attachment")
    workflow = load_workflow(
        document("entry"), key="timeline-fold", actor=actor, subject_model=actor._meta.label, name="Read a source",
    )
    runs = []
    for subject in (text, attachment, text):
        run = WorkflowRun.objects.start(workflow, actor=actor, subject=subject)
        run_until(run)
        with system_context(reason="fixtures.load"):
            StepRecord.objects.create(
                run=run, step_run=StepRun.system_queryset().filter(run=run).first(), operation="read",
                **generic_target(record).lookups(StepRecord, "record"),
            )
        runs.append(run)

    lines = read_timeline(record, actor, kinds=["workflows.run"])["timeline"]["entries"]

    assert [line["target_id"] for line in lines] == [public_id_of(runs[2]), public_id_of(runs[1])]
    assert {"kind": "workflows.run", "count": 1} in lines[0]["children"]
    assert all(child["kind"] != "workflows.run" for child in lines[1]["children"])


@pytest.mark.django_db(transaction=True)
def test_waiting_run_folds_readable_children_and_computes_attention(review) -> None:
    actor, reviewers, sent, question = review
    batches = []

    def observed(sender, *, instances, **kwargs):
        batches.append(instances)

    bulk_updated.connect(observed, sender=StepRun)
    try:
        run, step = start_review(review)
    finally:
        bulk_updated.disconnect(observed, sender=StepRun)
    assert len(batches) == 1
    reviewer = reviewers[0]
    subject = question.review_subject
    with system_context(reason="test.timeline.run_reader"):
        write_relationships([
            RelationshipTuple(to_object_ref(run.version.workflow), "viewer", to_subject_ref(reviewer)),
        ])
    assert timeline_entries(run, reviewer, kind="decisions.decision")[0].target_id == public_id_of(step.decision)
    with system_context(reason="test.timeline.run_change"), changeset(fresh=True, origin=run):
        subject.name = "A run edit"
        subject.save(update_fields=["name"])

    with CaptureQueriesContext(connection) as queries:
        data = read_timeline(subject, reviewer, kinds=["workflows.run"], needsMe=True)
    (line,) = data["timeline"]["entries"]
    assert line["target_id"] == public_id_of(run) and line["needs_me"]
    assert {"kind": "decisions.decision", "count": 1} in line["children"]
    assert {"kind": "provenance.change", "count": 1} in line["children"]
    assert data["timeline_attention"] == data["timeline"]["needs_me"] == 1
    folded_groups = [
        query["sql"] for query in queries.captured_queries
        if 'AS "_timeline_fold_type"' in query["sql"] and "GROUP BY" in query["sql"]
    ]
    assert len(folded_groups) == 1

    bystander = create_user("timeline-fold-bystander")
    with system_context(reason="test.timeline.fold_reader"):
        write_relationships([
            RelationshipTuple(to_object_ref(subject), "viewer", to_subject_ref(bystander)),
            RelationshipTuple(to_object_ref(run.version.workflow), "viewer", to_subject_ref(bystander)),
        ])
    hidden = read_timeline(subject, bystander, kinds=["workflows.run"])
    (readable_run,) = hidden["timeline"]["entries"]
    assert not readable_run["needs_me"]
    assert all(child["kind"] != "decisions.decision" for child in readable_run["children"])
    assert hidden["timeline_attention"] == hidden["timeline"]["needs_me"] == 0

    decide(step.decision, actor=reviewer, chosen=["approve"])
    assert replay_decision_wakes(sent, step.decision_id) == [1]
    run_until(run)
    assert timeline_entries(subject, reviewer, kind="workflows.run")[0].detail == "Approved"
    assert read_timeline(subject, reviewer)["timeline_attention"] == 0


@pytest.mark.django_db(transaction=True)
def test_unreadable_or_missing_run_never_hides_a_readable_question_or_change(review) -> None:
    _, reviewers, sent, question = review
    run, step = start_review(review)
    subject, reviewer = question.review_subject, reviewers[0]
    with system_context(reason="test.timeline.hidden_run"), changeset(
        fresh=True, origin=run, change_reason="Private run edit",
    ):
        subject.name = "Changed by a private run"
        subject.save(update_fields=["name"])
    data = read_timeline(subject, reviewer)
    assert not any(line["kind"] == "workflows.run" for line in data["timeline"]["entries"])
    assert any(line["kind"] == "provenance.change" and line["detail"] == "Private run edit"
               for line in data["timeline"]["entries"])
    decision = next(line for line in data["timeline"]["entries"] if line["kind"] == "decisions.decision")
    assert decision["needs_me"] and decision["children"] == []
    assert data["timeline"]["needs_me"] == data["timeline_attention"] == 1
    assert next(kind["count"] for kind in data["timeline"]["kinds"] if kind["id"] == "decisions.decision") == 1
    decide(step.decision, actor=reviewer, chosen=["reject"])
    assert replay_decision_wakes(sent, step.decision_id) == [1]
    run_until(run)
    data = read_timeline(subject, reviewer, kinds=["decisions.decision"])
    assert len(data["timeline"]["entries"]) == 1
    assert not data["timeline"]["entries"][0]["needs_me"]


@pytest.mark.django_db(transaction=True)
def test_later_step_decision_link_folds_the_question_and_claims_are_silent(review) -> None:
    actor, reviewers, _, question = review
    subject = question.review_subject
    workflow = load_workflow(document("entry"), key="late-question", actor=actor, subject_model=subject._meta.label)
    run = WorkflowRun.objects.start(workflow, actor=actor, subject=subject)
    decision = Decision.objects.ask(DecisionRequest(
        kind="later", records=(subject,), assignees=reviewers,
        proposal=DecisionProposal.model_validate({
            "alternatives": [{"key": "done", "label": "Done", "outcome": "done"}],
        }),
    ), actor=actor)
    assert timeline_entries(subject, actor, kind="decisions.decision")[0].target_id == public_id_of(decision)
    published, batches = [], []

    def observed(sender, **kwargs):
        published.append(sender)

    def batch(sender, *, instances, **kwargs):
        batches.append(instances)

    change_published.connect(observed)
    bulk_updated.connect(batch, sender=StepRun)
    try:
        with system_context(reason="fixtures.load"):
            rows = StepRun.objects.filter(run=run)
            rows.to_running(timedelta(seconds=30), until=timezone.now() + timedelta(seconds=30))
            assert published == []
            rows.to_waiting(kind=WaitingKind.DECISION, decision_id=decision.pk)
    finally:
        change_published.disconnect(observed)
        bulk_updated.disconnect(batch, sender=StepRun)
    assert len(batches) == 1
    assert all({"input", "output", "state", "notes"} <= row.get_deferred_fields() for row in batches[0])
    assert published.count(WorkflowRun) == 0  # Run advancement publishes its completed state separately.
    assert published.count(Decision) == 1
    assert timeline_entries(subject, actor, kind="decisions.decision") == []
    line, = timeline_entries(subject, actor, kind="workflows.run")
    assert {child.kind: child.count for child in line.children}["decisions.decision"] == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("assigned", [True, False])
def test_each_committed_workflow_wait_refreshes_the_inherited_timeline(
    execution, register_step, assigned,
):
    """Inherited timelines refresh without declaring a model change feed."""

    actor, sent = execution
    with system_context(reason="test.timeline.inherited_subject"):
        subject = MtiChild.objects.create(title="Review twice")
        write_relationships([
            RelationshipTuple(to_object_ref(subject), "reader", to_subject_ref(actor)),
            RelationshipTuple(to_object_ref(MtiParent.objects.get(pk=subject.pk)), "reader", to_subject_ref(actor)),
        ])

    class Question(DecisionStep[None, None, None]):
        key = "timeline_commit_question"
        outcomes = {"done": "Continue"}

        def ask(self, ctx):
            return ctx.ask(DecisionRequest(
                kind="review", records=(subject,), assignees=(actor,) if assigned else (),
                proposal=DecisionProposal(alternatives=[{"key": "done", "label": "Continue", "outcome": "done"}]),
            ))

    register_step(Question)
    snapshots = []

    def broadcast(group, payload):
        if payload["model"] == MtiChild._meta.label:
            assert not connection.in_atomic_block
            assert payload["id"] == public_id_of(subject)
            # Read exactly when a subscriber receives the committed invalidation.
            snapshots.append(read_timeline(subject, actor))

    with patch("angee.timeline.events.broadcast_group", side_effect=broadcast):
        workflow = load_workflow({
            "nodes": {
                "first": {"step": Question.key, "label": "First review", "next": {"done": ["second"]}},
                "second": {"step": Question.key, "label": "Second review"},
            },
            "results": [{"from": "second", "when": ["done"], "as": "done"}],
        }, key="timeline-committed-waits", actor=actor)
        run = WorkflowRun.objects.start(workflow, actor=actor, subject=subject)
        for node in ("first", "second"):
            snapshots.clear()
            run_until(run)
            step = StepRun.system_queryset().get(run=run, node_key=node)
            event, = timeline_entries(subject, actor, kind="workflows.run")
            assert event.detail.startswith("Waiting for ") and event.detail.endswith(f": {step.label}")
            assert snapshots, "The child timeline must refresh after the source write commits."
            page = snapshots[-1]
            assert page["timeline_attention"] == page["timeline"]["needs_me"] == 1
            (line,) = page["timeline"]["entries"]
            assert line["detail"] == event.detail and line["needs_me"]
            assert {"kind": "decisions.decision", "count": 1 if node == "first" else 2} in line["children"]
            decide(step.decision, actor=actor, chosen=["done"])
            assert replay_decision_wakes(sent, step.decision_id) == [1]
        run_until(run)
        assert snapshots[-1]["timeline_attention"] == 0
        assert snapshots[-1]["timeline"]["entries"][0]["detail"] == "Done"
