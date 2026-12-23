"""List projections keep the same actor's answers without SQL per row."""

from __future__ import annotations

from datetime import timedelta
from functools import partial

import pytest
from django.apps import apps
from django.db import connection
from django.db.models import Prefetch
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rebac import actor_context, system_context

from angee.base.testing.queries import assert_flat_list_queries
from angee.graphql.testing.documents import execute_schema, measure_graphql_document, result_data
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.projects import schema as projects_schema
from angee.proposals import schema as proposals_schema

Task = apps.get_model("projects", "Task")
Project = apps.get_model("projects", "Project")
Milestone = apps.get_model("projects", "Milestone")
Call = apps.get_model("proposals", "Call")
Round = apps.get_model("proposals", "Round")
Note = apps.get_model("proposals", "Note")


@pytest.mark.django_db
@pytest.mark.parametrize("field", ["task_actions", "allowed_visibility"])
def test_task_list_annotation_hints_reach_rows_without_per_row_queries(field, monkeypatch, record_property):
    actor = create_user("task-list-reader")
    tasks = []

    def make_rows(size):
        with system_context(reason="tests.task_list.seed"):
            tasks.extend(Task.objects.create(title=f"Task {index:02}", owner=actor) for index in range(size))

    schema = addon_schema(projects_schema.schemas, "console")
    annotated = []
    resolve = projects_schema.row_annotations

    def observe(row, annotations, queryset):
        annotated.append(set(annotations).issubset(vars(row)))
        return resolve(row, annotations, queryset)

    monkeypatch.setattr(projects_schema, "row_annotations", observe)
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root="project_tasks", selection=f"id {field}",
        make_rows=make_rows, actor=actor,
    )
    assert all(annotated), "The list optimizer lost a selected field's annotations"
    assert [len(read.data["project_tasks"]) for read in reads] == [2, 12]
    assert {row["id"] for row in reads[1].data["project_tasks"]} == {task.sqid for task in tasks}
    record_property("queries_2_and_12", [read.statements for read in reads])


@pytest.mark.django_db
@pytest.mark.parametrize(("root", "field"), [
    ("projects", "display_name"), ("projects", "active_proposal_round { id }"),
    *(('proposal_notes', field) for field in ('created_by', 'created_by_label', 'updated_by', 'updated_by_label')),
])
def test_project_and_proposal_list_fields_are_flat(root, field, record_property):
    actor = create_user("proposal-list-reader")
    projects = []

    def make_rows(size):
        with system_context(reason="tests.proposal_list.seed"):
            for index in range(size):
                project = Project.objects.create(title=f"Project {index}", owner=actor)
                projects.append(project)
                round = Round.objects.create(
                    name=f"Round {index}", project=project, facilitator=actor,
                    call=Call.objects.create(name=f"Call {index}", owner=actor),
                    last_call_at=timezone.now() + timedelta(days=1),
                    submission_deadline=timezone.now() + timedelta(days=2),
                )
                Note.objects.create(round=round, body="Note", created_by=actor, updated_by=actor)

    schema = addon_schema(projects_schema.schemas, "console", proposals_schema.schemas)
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root=root, selection=f"id {field}",
        make_rows=make_rows, actor=actor,
    )
    if root == "proposal_notes":
        expected = actor.username if field.endswith("_label") else actor.sqid
        assert all(row[field] == expected for row in reads[1].data[root])
    elif field.startswith("active_proposal_round"):
        expected = {
            project.sqid: Round.objects.with_actor(actor).active_for_project(project).get().sqid
            for project in projects
        }
        assert {row["id"]: row["active_proposal_round"]["id"] for row in reads[1].data[root]} == expected
    record_property("queries_2_and_12", [read.statements for read in reads])


@pytest.mark.django_db
def test_selectable_milestones_rejects_lists(monkeypatch, record_property):
    actor = create_user("phase-list-reader")

    def make_rows(size):
        with system_context(reason="tests.phase_list.seed"):
            for index in range(size):
                Project.objects.create(title=f"Phases {index}", owner=actor)

    def unexpected_eligibility(row):
        pytest.fail("List refusal must precede per-project eligibility queries.")

    monkeypatch.setattr(Project, "selectable_milestones", unexpected_eligibility)
    schema = addon_schema(projects_schema.schemas, "console", proposals_schema.schemas)
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root="projects", selection="id",
        make_rows=make_rows, actor=actor,
    )
    document = "query($limit: Int!) { projects(limit: $limit) { id selectable_milestones { id } } }"
    counts = []
    for size in (2, 12):
        execute_schema(schema, document, {"limit": size}, user=actor)
        with CaptureQueriesContext(connection) as queries:
            result = execute_schema(schema, document, {"limit": size}, user=actor)
        assert result.errors
        assert all(error.extensions == {"code": "BAD_USER_INPUT", "kind": "refusal"} for error in result.errors)
        assert all("single-project reads such as projects_by_pk" in error.message for error in result.errors)
        counts.append(len(queries))
    assert counts[0] == counts[1]
    assert "Per-record" in schema._schema.get_type("ConsoleProjectType").fields["selectable_milestones"].description
    record_property("queries_2_and_12", [read.statements for read in reads])
    record_property("refusal_queries_2_and_12", counts)


@pytest.mark.django_db
def test_selectable_milestones_detail_keeps_eligibility():
    actor = create_user("phase-detail-reader")
    with system_context(reason="tests.phase_detail.seed"):
        project = Project.objects.create(title="Phases", owner=actor)
        phases = [Milestone.objects.create(project=project, name=name) for name in ("Start", "Finish")]
    with actor_context(actor):
        expected = {row.sqid for row in Project.objects.get(pk=project.pk).selectable_milestones()}
    assert expected == {row.sqid for row in phases}
    schema = addon_schema(projects_schema.schemas, "console", proposals_schema.schemas)
    data = result_data(execute_schema(schema, """
        query($id: String!) { projects_by_pk(id: $id) { id selectable_milestones { id } } }
    """, {"id": project.sqid}, user=actor))
    assert {row["id"] for row in data["projects_by_pk"]["selectable_milestones"]} == expected


@pytest.mark.django_db
def test_active_proposal_round_skips_newer_unreadable_rounds(record_property):
    actor, outsider = create_user("round-reader"), create_user("round-outsider")
    projects, expected, hidden = [], {}, []

    def make_rows(size):
        with system_context(reason="tests.active_round.seed"):
            call = Call.objects.create(name="Call", owner=actor)
            for index in range(size):
                project = Project.objects.create(title=f"Project {index}", owner=actor)
                projects.append(project)
                fields = {
                    "project": project, "call": call,
                    "last_call_at": timezone.now() + timedelta(days=1),
                    "submission_deadline": timezone.now() + timedelta(days=2),
                }
                readable = Round.objects.create(name="Readable", facilitator=actor, **fields) if index % 2 else None
                newer = Round.objects.create(name="Hidden", facilitator=outsider, **fields)
                hidden.append(newer.pk)
                assert readable is None or readable.created_at < newer.created_at
                expected[project.sqid] = {"id": readable.sqid} if readable is not None else None

    schema = addon_schema(projects_schema.schemas, "console", proposals_schema.schemas)
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root="projects", selection="id active_proposal_round { id }",
        make_rows=make_rows, actor=actor,
    )
    assert {row["id"]: row["active_proposal_round"] for row in reads[1].data["projects"]} == expected
    with actor_context(actor):
        assert not Round.objects.filter(pk__in=hidden).exists()
        for project in projects:
            round = Round.objects.active_for_project(project).first()
            assert ({"id": round.sqid} if round is not None else None) == expected[project.sqid]
            data = result_data(execute_schema(schema, """
                query($id: String!) { projects_by_pk(id: $id) { active_proposal_round { id } } }
            """, {"id": project.sqid}, user=actor))
            assert data["projects_by_pk"]["active_proposal_round"] == expected[project.sqid]
    record_property("queries_2_and_12", [read.statements for read in reads])


@pytest.mark.django_db
@pytest.mark.parametrize("reader", ["actor", "absent", "empty"])
def test_active_proposal_round_prefetch_redacts_missing_reader_or_project(reader):
    actor, outsider = create_user("round-prefetch-reader"), create_user("round-prefetch-outsider")
    with system_context(reason="tests.active_round.prefetch"):
        projects = [Project.objects.create(title=f"Project {owner.pk}", owner=owner) for owner in (actor, outsider)]
        rounds = [Round.objects.create(
            name="Readable round", project=project, facilitator=actor,
            call=Call.objects.create(name=f"Call {project.pk}", owner=actor),
            last_call_at=timezone.now() + timedelta(days=1),
            submission_deadline=timezone.now() + timedelta(days=2),
        ) for project in projects]
        queryset = Round.objects.with_actor(actor) if reader == "actor" else (
            Round.objects.none() if reader == "empty" else Round.objects.all()
        )
        rows = list(Project.objects.order_by("pk").prefetch_related(Prefetch(
            "_active_proposal_round", queryset=queryset, to_attr="_readable_active_proposal_round",
        )))
    assert len(rows) == 2
    assert {row.pk: row._readable_active_proposal_round for row in rows} == {
        projects[0].pk: rounds[0] if reader == "actor" else None, projects[1].pk: None,
    }
