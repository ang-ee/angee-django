"""Parties take part in projects and tasks; their owners read the rows a party is involved in."""

from __future__ import annotations

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from rebac import system_context

from angee.base.testing.permissions import grant_test_relation as grant
from angee.iam.testing import create_user

Organization = apps.get_model("parties", "Organization")
Participant = apps.get_model("projects", "Participant")
Project = apps.get_model("projects", "Project")
Task = apps.get_model("projects", "Task")

pytestmark = pytest.mark.django_db


def test_tasks_and_projects_involving_parties_are_read_newest_first_in_the_readers_scope() -> None:
    owner, reader = create_user("involving-owner"), create_user("involving-reader")
    with system_context(reason="tests.projects.involving_parties"):
        supplier = Organization.objects.create(display_name="Supplier", owner=owner)
        other = Organization.objects.create(display_name="Other", owner=owner)
        project = Project.objects.create(title="Named project", owner=owner)
        through_task = Project.objects.create(title="Project of a named task", owner=owner)
        older = Task.objects.create(title="Older", owner=owner, project=project)
        newer = Task.objects.create(title="Newer", owner=owner, project=through_task)
        restricted = Task.objects.create(title="Restricted", owner=owner, project=project, visibility="restricted")
        unrelated = Task.objects.create(title="Unrelated", owner=owner, project=project)
        for task in (older, newer, restricted):
            Participant.objects.create(task=task, party=supplier)
        Participant.objects.create(task=unrelated, party=other)
        Participant.objects.create(project=project, party=supplier, kind="counterparty")
    grant(project, "viewer", reader)
    grant(through_task, "viewer", reader)

    assert list(Task.objects.with_actor(reader).involving_parties([supplier])) == [newer, older]
    assert list(Task.objects.with_actor(owner).involving_parties([supplier.pk])) == [restricted, newer, older]
    assert list(Project.objects.with_actor(reader).involving_parties([supplier, other])) == [project]


def test_a_participant_takes_part_in_exactly_one_project_or_task() -> None:
    owner = create_user("one-container-owner")
    with system_context(reason="tests.projects.participant_container"):
        party = Organization.objects.create(display_name="Party", owner=owner)
        project = Project.objects.create(title="Project", owner=owner)
        task = Task.objects.create(title="Task", owner=owner, project=project)
        for containers in ({}, {"project": project, "task": task}):
            with pytest.raises(ValidationError):
                Participant(party=party, **containers).full_clean()
        Participant.objects.create(task=task, party=party)
        with pytest.raises(ValidationError):
            Participant(task=task, party=party).full_clean()
