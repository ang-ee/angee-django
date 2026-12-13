"""Task list keys batch their actor-scoped queue relation."""

from functools import partial

import pytest
from django.apps import apps
from rebac import current_actor, system_context

from angee.base.testing.queries import assert_flat_list_queries
from angee.graphql.testing.documents import execute_schema, measure_graphql_document
from angee.graphql.testing.schemas import addon_schema
from angee.iam.testing import create_user
from angee.projects import schema as projects_schema
from angee.work import schema as work_schema

Task = apps.get_model("projects", "Task")
Queue = apps.get_model("work", "Queue")


@pytest.mark.django_db
def test_task_work_keys_are_flat_and_keep_queue_redaction(record_property):
    actor, outsider = create_user("key-reader"), create_user("key-outsider")
    tasks = []

    def make_rows(size):
        with system_context(reason="tests.work_key.seed"):
            for index in range(size):
                queue = Queue.objects.create(
                    key=f"Q{index}", name=f"Queue {index}", owner=actor if index % 2 else outsider,
                )
                tasks.append(Task.objects.create(title=f"Task {index}", queue=queue, owner=actor))

    schema = addon_schema(projects_schema.schemas, "console", work_schema.schemas)
    reads = assert_flat_list_queries(
        partial(measure_graphql_document, schema), root="project_tasks", selection="id work_key",
        make_rows=make_rows, actor=actor,
    )
    expected = {task.sqid: Task.objects.with_actor(actor).get(pk=task.pk).work_key for task in tasks}
    assert {row["id"]: row["work_key"] for row in reads[1].data["project_tasks"]} == expected
    assert any(value is None for value in expected.values())
    assert any(value is not None for value in expected.values())
    record_property("queries_2_and_12", [read.statements for read in reads])


@pytest.mark.django_db
def test_work_key_requires_a_guarded_queue_expression(monkeypatch, caplog):
    schema = addon_schema(projects_schema.schemas, "console", work_schema.schemas)
    monkeypatch.setattr(work_schema, "actor_scoped_relation_expression", lambda *args, **kwargs: None)
    result = execute_schema(schema, "{ project_tasks { work_key } }", user=create_user("key-reader"))
    assert result.data is None and result.errors[0].extensions == {"code": "INTERNAL"}
    assert "ImproperlyConfigured" in caplog.text


@pytest.mark.django_db
def test_work_key_annotation_does_not_cross_actors(monkeypatch):
    owner, outsider = create_user("key-cache-owner"), create_user("key-cache-outsider")
    with system_context(reason="tests.work_key.actors"):
        queue = Queue.objects.create(key="PRIVATE", name="Private queue", owner=owner)
        Task.objects.create(title="Private task", queue=queue, owner=owner)
    property = Task.work_key
    rows = []

    def read(row):
        rows.append(row)
        return property.fget(row)

    monkeypatch.setattr(Task, "work_key", type(property)(read))
    schema = addon_schema(projects_schema.schemas, "console", work_schema.schemas)
    measure_graphql_document(schema, "{ project_tasks { id work_key } }", {}, actor=owner)
    row = rows[-1]
    assert property.fget(row).startswith("PRIVATE-")
    row.with_actor(outsider)
    assert property.fget(row) is None


@pytest.mark.django_db
def test_work_key_fallback_preserves_system_context():
    with system_context(reason="tests.work_key.system"):
        queue = Queue.objects.create(key="SYSTEM", name="System queue")
        task = Task.objects.create(title="System task", queue=queue)
        row = Task.objects.get(pk=task.pk)
        assert row.actor() is None and current_actor() is None
        assert row.work_key == f"SYSTEM-{row.number}"
