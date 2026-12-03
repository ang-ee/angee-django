"""Composition preserves the work write invariants on emitted tasks and stages."""

from __future__ import annotations

from typing import Any

import pytest
import strawberry_django
from django.core.exceptions import ValidationError
from django.utils import timezone
from rebac import system_context
from strawberry import auto

from angee.graphql.data.hasura import AngeeHasuraWriteBackend, hasura_model_resource
from angee.graphql.node import AngeeNode
from angee.graphql.schema import GraphQLSchemas
from angee.graphql.testing.documents import execute_schema, result_data
from angee.graphql.testing.schemas import schema_addon
from angee.iam.testing import create_user
from angee.work.testing.campaign import Queue, Stage, Task
from angee.work.testing.campaign import work_case as work_case


@strawberry_django.type(Task)
class CreateTaskType(AngeeNode):
    title: auto
    status: auto


@strawberry_django.type(Stage)
class CreateStageType(AngeeNode):
    name: auto
    category: auto


@pytest.fixture
def productivity_create_case(work_case):
    """Exercise the generic caller with the host's emitted Task and Stage."""
    admin, queue = work_case
    resources = [
        hasura_model_resource(
            node,
            model=model,
            name=name,
            filterable=["id"],
            sortable=["id"],
            aggregatable=["id"],
            insertable=fields,
            update=False,
            delete=False,
            write_backend=AngeeHasuraWriteBackend(model, public_id_fields=relations),
        )
        for node, model, name, fields, relations in (
            (
                CreateTaskType,
                Task,
                "create_tasks",
                ["title", "project", "queue", "stage"],
                ("project", "queue", "stage"),
            ),
            (CreateStageType, Stage, "create_stages", ["queue", "name", "category"], ("queue",)),
        )
    ]
    schema = GraphQLSchemas(
        [
            schema_addon(
                {
                    "public": {
                        "query": [resource.query for resource in resources],
                        "mutation": [resource.mutation for resource in resources],
                        "types": [
                            CreateTaskType,
                            CreateStageType,
                            *(item for resource in resources for item in resource.types),
                        ],
                    }
                }
            )
        ]
    ).build("public")
    return schema, admin, queue


def test_graphql_task_create_preserves_stage_projected_status(productivity_create_case: tuple[Any, Any, Queue]) -> None:
    """Graphql task create preserves stage projected status."""
    schema, actor, queue = productivity_create_case
    stage = Stage.objects.as_user(actor).get(queue=queue, category="completed")
    created = result_data(
        execute_schema(
            schema,
            """
            mutation CreateTask($stage: ID!) {
              insert_create_tasks_one(object: {title: "Completed on create", stage: $stage}) { id status }
            }
            """,
            {"stage": stage.sqid},
            user=actor,
        )
    )["insert_create_tasks_one"]
    assert created["status"] == "DONE"
    task = Task.objects.as_user(actor).get(sqid=created["id"])
    assert task.queue_id == queue.pk
    assert task.stage_id == stage.pk
    assert task.status == Task.TaskStatus.DONE
    assert task.done_at is not None
    assert task.number == 1


@pytest.mark.parametrize("category", ("TRIAGE", "DUPLICATE"))
def test_graphql_stage_create_keeps_system_category_guard(
    productivity_create_case: tuple[Any, Any, Queue], category: str
) -> None:
    """Graphql stage create keeps system category guard."""
    schema, actor, queue = productivity_create_case
    with system_context(reason="tests.productivity.create.remove_reserved_stage"):
        Stage.objects.filter(queue=queue, category=category.lower()).delete()
    result = execute_schema(
        schema,
        """
        mutation CreateStage($object: create_stages_insert_input!) {
          insert_create_stages_one(object: $object) { id }
        }
        """,
        {"object": {"queue": queue.sqid, "name": "User reserved stage", "category": category}},
        user=actor,
    )
    assert result.errors is not None
    assert isinstance(result.errors[0].original_error, ValidationError)
    assert "Triage and duplicate stages are system-provisioned." in result.errors[0].message
    assert not Stage.objects.as_user(actor).filter(queue=queue, category=category.lower()).exists()


def test_noop_refresh_preserves_authored_work_state_and_loaded_queue() -> None:
    task = Task(status="done")
    task.queue_id = 2
    task._work_loaded_queue_id = 1
    task.refresh_from_db(fields=[])
    assert task.status == Task.TaskStatus.DONE
    assert task._work_loaded_queue_id == 1
    with pytest.raises(ValidationError, match="Set stage instead"):
        task.save()


@pytest.mark.django_db
def test_due_wake_clears_only_the_selected_holds() -> None:
    """The work queryset wakes the rows its caller selected, through the composed task."""

    now = timezone.now()
    with system_context(reason="tests.productivity.wake"):
        owner = create_user("productivity-wake-owner")
        rows = []
        for title in ("Selected", "Other"):
            row = Task(title=title, snoozed_at=now, snoozed_until=now, snoozed_by=owner)
            row.sudo(reason="tests.productivity.wake.create").save(ownerless=True)
            rows.append(row)
        assert Task.work.filter(pk=rows[0].pk).wake_due_snoozes(now=now) == 1
    selected, other = (Task._base_manager.get(pk=row.pk) for row in rows)
    assert (selected.snoozed_at, selected.snoozed_until, selected.snoozed_by_id) == (None, None, None)
    assert (other.snoozed_at, other.snoozed_until, other.snoozed_by_id) == (now, now, owner.pk)


@pytest.mark.parametrize("status", ["open", "done", "dropped"])
def test_work_constructor_status_cannot_be_cleaned_or_saved(status) -> None:
    task = Task(status=status)
    assert task.status == status
    for write in (task.clean, task.save):
        with pytest.raises(ValidationError, match="Set stage instead"):
            write()
