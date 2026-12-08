"""Task ordering persists through the rank field's connection-aware save hooks."""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection
from rebac import system_context

from angee.base.fields.ordering import FractionalRankField
from angee.base.testing.queries import statement_body, statement_startswith

Project = apps.get_model("projects", "Project")
Task = apps.get_model("projects", "Task")


@pytest.mark.django_db
def test_task_ordering_allocation_retains_explicit_ranks() -> None:
    """An omitted rank appends once on save; explicit ranks survive repeated saves."""

    with system_context(reason="test.task_rank_allocation"):
        root = Task.objects.create(title="Root", sort_order=100.0)
        Task.objects.create(title="Existing tail", parent=root, sort_order=200.0, sub_sort_order=4096.0)
        task = Task(title="Append child order", parent=root, sort_order=12.5)
        allocations: list[str] = []

        def record_rank_reads(
            execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any],
        ) -> Any:
            # Observe the real contextual tail lookup rather than replacing its owner.
            if (statement_startswith(sql, "SELECT")
                    and statement_body(sql).split(" FROM ", 1)[0].endswith(' AS "sub_sort_order"')):
                allocations.append(context["connection"].alias)
            return execute(sql, params, many, context)

        with connection.execute_wrapper(record_rank_reads):
            task.save(using=connection.alias)
            assert task.sort_order == 12.5
            assert task.sub_sort_order == 4096.0 + FractionalRankField.STEP
            task.save(using=connection.alias)

        assert allocations == [connection.alias]
        task.refresh_from_db(using=connection.alias)
        assert task.sort_order == 12.5
        assert task.sub_sort_order == 4096.0 + FractionalRankField.STEP


@pytest.mark.django_db
def test_nullable_ordering_context_save_keeps_fk_types() -> None:
    """The saved-row owner moves scope; collection writes cannot bypass it."""

    with system_context(reason="test.task_rank.null_contexts"):
        project = Project.objects.create(title="Project")
        task = Task.objects.create(title="Project task", project=project)
        with pytest.raises(ValidationError, match="saved-row owner"):
            Task._base_manager.filter(pk=task.pk).update(project=None, parent=None)
        task.project = None
        task.parent = None
        task.save(update_fields=("project", "parent"))
    task.refresh_from_db()
    assert task.project_id is None
    assert task.parent_id is None


@pytest.mark.django_db
def test_deleting_project_clears_task_ordering_context() -> None:
    """Django's SET_NULL collector clears task projects through the ordering queryset."""

    with system_context(reason="test.task_rank.project_deletion"):
        project = Project.objects.create(title="Project")
        tasks = [
            Task.objects.create(title=f"Task {index}", project=project, sort_order=index * 1024) for index in (1, 2)
        ]
        Project._base_manager.filter(pk=project.pk).delete()

    assert not Project._base_manager.filter(pk=project.pk).exists()
    assert list(
        Task._base_manager.filter(pk__in=[task.pk for task in tasks]).order_by("pk").values_list("pk", "project_id")
    ) == [(task.pk, None) for task in tasks]


@pytest.mark.django_db
def test_rank_rebalance_preserves_order_with_an_exhausted_tail():
    with system_context(reason="tests.rank.rebalance"):
        first = Task.objects.create(title="First", sort_order=1.0)
        second = Task.objects.create(title="Second", sort_order=math.nextafter(1.0, math.inf))
        third = Task.objects.create(title="Last", sort_order=1e308)
        field = Task._meta.get_field("sort_order")
        with Task.ordering_write(project_ids=(None,)):
            field.rebalance(Task.system_queryset())
        assert list(Task._base_manager.order_by("sort_order").values_list("pk", "sort_order")) == [
            (first.pk, 1024), (second.pk, 2048), (third.pk, 3072),
        ]
