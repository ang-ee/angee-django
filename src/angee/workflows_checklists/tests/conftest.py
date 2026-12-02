"""Load the support plugins and the shared world of this addon test host."""

from __future__ import annotations

from typing import Any

import pytest
from rebac import RelationshipTuple, system_context, to_object_ref, to_subject_ref, write_relationships

from angee.workflows.testing.drivers import load_workflow
from angee.workflows_checklists.testing.models import Survey

pytest_plugins = [
    "angee.provenance.testing.fixtures",
    "angee.workflows.testing.fixtures",
]

DEFINITION = {
    "nodes": {
        "items": {"step": "map", "body": {"step": "checklist_item"}, "next": {"failed": "unchecked"}},
        "unchecked": {
            "step": "checklist_unchecked",
            "input": {"items": {"from": "input", "path": ["items"]}, "results": {"from": "items"}},
        },
    },
    "results": [{"from": "items", "when": ["done", "failed"]}],
}
"""What a product declares: a map over the items, and a routed step for the ones that failed."""


class World:
    """The administrator who installs and answers, the workflow, and what the worker was sent."""

    def __init__(self, admin: Any, sent: list[Any], committing: Any) -> None:
        self.admin = admin
        self.sent = sent
        self.committing = committing
        self.workflow = load_workflow(
            DEFINITION, key=Survey.checklist_workflow_key, actor=admin, subject_model=Survey._meta.label,
        )

    def survey(self, **fields: Any) -> Any:
        """Create a survey its check workflow's principal can read and write."""
        with system_context(reason="tests.workflows_checklists.survey"):
            survey = Survey.objects.create(**{"title": "Harbour survey", **fields})
        write_relationships([RelationshipTuple(to_object_ref(survey), "checker", to_subject_ref(self.workflow))])
        return survey


@pytest.fixture
def world(execution: tuple[Any, list[Any]], django_capture_on_commit_callbacks: Any) -> World:
    return World(*execution, django_capture_on_commit_callbacks)
