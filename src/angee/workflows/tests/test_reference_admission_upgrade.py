"""Upgrade populated workflow versions through the project's native migration history."""

from contextlib import contextmanager

import pytest
from django.apps import apps
from django.db import connection
from django.db.migrations.state import ProjectState
from rebac import system_context
from tests.referencepermissions.fixtures import install
from tests.referencepermissions.fixtures import references as references
from tests.referencepermissions.models import ReferenceChild

from angee.base.testing.migrations import INITIAL, project_history
from angee.workflows.compose_migrations.workflows import reference_admission as template

Workflow = apps.get_model("workflows", "Workflow")
Version = apps.get_model("workflows", "WorkflowVersion")
FIELDS = ((Workflow, "reference_admission"), (Version, "reference_admission"), (Version, "subject_model"))

pytestmark = pytest.mark.django_db(transaction=True)


def columns(model):
    with connection.cursor() as cursor:
        return {column.name for column in connection.introspection.get_table_description(cursor, model._meta.db_table)}


@contextmanager
def previous_release():
    state = ProjectState.from_apps(apps)
    for model, name in FIELDS:
        del state.models["workflows", model._meta.model_name].fields[name]
        state.reload_model("workflows", model._meta.model_name)
    with connection.schema_editor() as editor:
        for model, name in FIELDS:
            editor.remove_field(model, model._meta.get_field(name))
    try:
        yield state
    finally:
        with connection.schema_editor() as editor:
            for model, name in FIELDS:
                if name not in columns(model):
                    editor.add_field(model, model._meta.get_field(name))


def test_existing_versions_pin_subject_on_upgrade_and_reverse(references, tmp_path):
    workflow = install(references, policy={}, subject_model=ReferenceChild._meta.label)
    version = workflow.published
    with system_context(reason="tests.reference_admission.upgrade"):
        ordinary = Workflow.objects.install_definition(
            key="subjectless", name="Subjectless", draft={"nodes": {"idle": {"step": "test_reference_idle"}}},
        )
    with previous_release() as before, project_history(tmp_path) as history:
        history.start(before, "workflows")
        history.copy("workflows", template, "0002_reference_admission", {"0000_workflows_leaf": INITIAL})
        history.migrate("workflows", "0002_reference_admission")
        pinned = Version._base_manager.get(pk=version.pk)
        assert pinned.subject_model == ReferenceChild._meta.label
        assert pinned.document == version.document and pinned.content_hash == version.content_hash
        assert pinned.reference_admission == {}
        assert Version._base_manager.get(pk=ordinary.published_id).subject_model == ""
        assert Workflow._base_manager.get(pk=workflow.pk).reference_admission == {}
        with system_context(reason="tests.reference_admission.upgrade"):
            same = Workflow.objects.publish(workflow, expected_revision=workflow.draft_revision).version
        assert same.pk == version.pk
        history.migrate("workflows", INITIAL)
        assert "subject_model" not in columns(Version)
        retained = before.apps.get_model("workflows", "WorkflowVersion")._base_manager.get(pk=version.pk)
        assert retained.document == version.document and retained.content_hash == version.content_hash
