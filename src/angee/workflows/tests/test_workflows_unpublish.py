"""Unpublishing withdraws the served version and what depends on it, and keeps the record."""

from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import CommandError, call_command
from django.db.models import CharField, Value
from django.utils import timezone
from rebac import actor_context, system_context
from rebac.roles import grant as grant_role

from angee.iam.testing import create_user
from angee.workflows.definition import SourcedWorkflowExtension, WorkflowExtension
from angee.workflows.managers import PublicationHeld
from angee.workflows.testing.drivers import load_workflow, publish_draft, start_run
from angee.workflows.testing.steps import document

Trigger = apps.get_model("workflows", "Trigger")
Workflow = apps.get_model("workflows", "Workflow")

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("workflow_step_classes")]


def history_rows(workflow: Any) -> int:
    with system_context(reason="tests.workflows.unpublish history"):
        return Workflow.system_queryset().get(pk=workflow.pk).history.count()


def test_a_publisher_unpublishes_once_and_the_workflow_cannot_start(execution: tuple[Any, Any]) -> None:
    """``publish`` holders unpublish; a writer without it is refused; a second unpublish writes nothing."""
    admin, _sent = execution
    workflow = load_workflow(document("entry"), key="withdrawn", actor=admin)
    with system_context(reason="tests.workflows.unpublish users"):
        role_editor = create_user("unpublish_role_editor", audience="member")
        publisher = create_user("unpublish_publisher", audience="member")
    with system_context(reason="tests.workflows.unpublish grants"):
        grant_role(actor=role_editor, role="workflows/role:editor")
    workflow.with_actor(admin).grant_record_access("editor", publisher)

    with pytest.raises(PermissionDenied):
        Workflow.objects.unpublish(workflow, actor=role_editor)
    result = Workflow.objects.unpublish(workflow, actor=publisher)
    assert (result.withdrawn, result.disabled_triggers, result.dependents) == (True, 0, ())
    recorded = history_rows(workflow)
    again = Workflow.objects.unpublish(workflow, actor=publisher)
    assert not again.withdrawn and history_rows(workflow) == recorded
    with pytest.raises(ValidationError, match="published version of this workflow is required"):
        start_run(Workflow.system_queryset().get(pk=workflow.pk), actor=admin, input={})


def test_unpublishing_disables_enabled_triggers_and_releases_their_grants(execution: tuple[Any, Any]) -> None:
    """A trigger cannot admit events for an unpublished workflow, so unpublishing disables it with its reason."""
    admin, _sent = execution
    workflow = load_workflow(document("entry"), key="scheduled_withdrawn", actor=admin)
    with actor_context(admin):
        trigger = Trigger.objects.create(
            workflow=workflow, source="schedule", recurrence="FREQ=DAILY",
            recurrence_start=(timezone.now() + timedelta(days=1)).replace(microsecond=0),
        )
    assert Trigger.objects.enable(trigger, actor=admin).enabled

    assert Workflow.objects.unpublish(workflow, actor=admin).disabled_triggers == 1
    stored = Trigger.system_queryset().get(pk=trigger.pk)
    assert not stored.enabled and stored.next_occurrence_at is None and stored.granted_targets == []
    assert stored.disabled_reason == "The workflow was unpublished; publish it and enable this trigger again."
    with pytest.raises(ValidationError, match="Publish the workflow before enabling its trigger"):
        Trigger.objects.enable(stored, actor=admin)


def test_a_workflow_whose_subject_model_was_removed_unpublishes_and_keeps_its_label(
    execution: tuple[Any, Any],
) -> None:
    """The stored label of a removed addon's model survives unpublishing and its history; a new one is refused."""
    admin, _sent = execution
    workflow = load_workflow(document("entry"), key="removed_subject", actor=admin)
    with system_context(reason="tests.workflows.unpublish removed subject model"):
        Workflow._base_manager.filter(pk=workflow.pk).update(
            subject_model=Value("removed_addon.GoneModel", output_field=CharField()),
        )
    recorded = history_rows(workflow)

    assert Workflow.objects.unpublish(workflow, actor=admin).withdrawn
    with system_context(reason="tests.workflows.unpublish removed subject model"):
        stored = Workflow.system_queryset().get(pk=workflow.pk)
        latest = stored.history.order_by("-history_date", "-history_id").first()
    assert stored.published_id is None and stored.subject_model == "removed_addon.GoneModel"
    assert history_rows(workflow) == recorded + 1 and latest.subject_model == "removed_addon.GoneModel"
    with system_context(reason="tests.workflows.unpublish removed subject model"), pytest.raises(
        ValidationError, match="Unknown model label",
    ):
        Workflow._base_manager.filter(pk=workflow.pk).update(subject_model="removed_addon.OtherModel")


def test_a_publication_hold_refuses_unpublishing(execution: tuple[Any, Any]) -> None:
    """A held publication cannot be withdrawn, and the refusal changes nothing."""
    admin, _sent = execution
    workflow = load_workflow(document("entry"), key="held_withdrawn", actor=admin)
    held = {workflow.pk: workflow.published_id}
    Workflow.objects.acquire_publication_hold(held, token=uuid4(), actor=admin)
    with pytest.raises(PublicationHeld):
        Workflow.objects.unpublish(workflow, actor=admin)
    assert Workflow.system_queryset().get(pk=workflow.pk).published_id == workflow.published_id


def test_republishing_after_unpublishing_keeps_the_composed_extensions(execution: tuple[Any, Any]) -> None:
    """The withdrawn version still carries the contributed fragments a later publish composes again."""
    admin, _sent = execution
    base = {
        "nodes": {"entry": {"step": "echo", "next": {"done": "finish"}}, "finish": {"step": "echo"}},
        "points": {"after_entry": {"after": "entry"}},
        "results": [{"from": "finish"}],
    }
    contributed = SourcedWorkflowExtension("consumer.audit", WorkflowExtension.model_validate({
        "extends": "extensible_withdrawn", "at": "after_entry", "nodes": {"audit": {"step": "echo"}},
    }))
    workflow = Workflow.objects.install_definition(
        key="extensible_withdrawn", name="Extensible", draft=base, actor=admin, extensions=(contributed,),
    )
    assert "audit" in workflow.published.definition.nodes

    Workflow.objects.unpublish(workflow, actor=admin)
    republished = publish_draft(Workflow.system_queryset().get(pk=workflow.pk), draft=base, actor=admin)
    assert "audit" in republished.version.definition.nodes


def test_the_command_unpublishes_all_keys_or_none(execution: tuple[Any, Any]) -> None:
    """An unknown key or a held workflow refuses the whole command; a known key is reported once withdrawn."""
    admin, _sent = execution
    first = load_workflow(document("entry"), key="command_first", actor=admin)
    second = load_workflow(document("entry"), key="command_second", actor=admin)
    with pytest.raises(CommandError, match="No workflow has the key absent"):
        call_command("unpublish_workflow", "command_first", "absent")
    token = uuid4()
    Workflow.objects.acquire_publication_hold({second.pk: second.published_id}, token=token, actor=admin)
    with pytest.raises(CommandError, match="Nothing was unpublished"):
        call_command("unpublish_workflow", "command_first", "command_second")
    assert Workflow.system_queryset().get(pk=first.pk).published_id == first.published_id
    Workflow.objects.release_publication_hold({second.pk: second.published_id}, token=token, actor=admin)

    call_command("unpublish_workflow", "command_first", "command_second")
    assert not Workflow.system_queryset().filter(pk__in=[first.pk, second.pk], published__isnull=False).exists()
