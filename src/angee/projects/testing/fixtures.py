"""Native project records for shared access scenarios."""

from typing import Any

import pytest
from django.apps import apps
from rebac import actor_context, system_context

from angee.iam.testing import create_user


@pytest.fixture
def record_access_target(db: None) -> tuple[Any, Any, Any]:
    """Provide a real owner-backed resource with no actor pinned to its instance."""

    project_model = apps.get_model("projects", "Project")
    owner, outsider = create_user("access-owner"), create_user("access-outsider")
    with actor_context(owner):
        project = project_model.objects.create(title="Access contract")
    return project_model._base_manager.get(pk=project.pk), owner, outsider


@pytest.fixture
def activity_catalog(db: None) -> None:
    """Load project activity types and the native completion subtype."""

    del db
    resource_model = apps.get_model("resources", "Resource")
    subtype_model = apps.get_model("messaging", "MessageSubtype")
    activity_model = apps.get_model("projects", "ActivityType")
    with system_context(reason="tests.projects.activity_catalog"):
        resource_model.objects.load_xref("angee.projects.activity_done", model=subtype_model)
        activity_model.objects.create(key="todo", name="To do", glyph="circle-check")
        activity_model.objects.create(key="call", name="Call", glyph="phone")
