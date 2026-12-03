"""Workflow service identity lifecycle across the IAM relationship."""

from django.apps import apps
from django.contrib.auth import get_user_model
from rebac import system_context

Workflow = apps.get_model("workflows", "Workflow")


def test_workflow_service_user_tracks_identity_and_deactivates_on_delete(db: None) -> None:
    """A workflow's non-login principal survives rename and retained attribution."""
    with system_context(reason="test.workflow.principal"):
        workflow = Workflow.objects.create(key="principal-lifecycle", name="Before")
        user_id = workflow.user_id
        assert user_id is not None
        workflow.name = "After"
        workflow.save(update_fields={"name"})
        user = get_user_model()._base_manager.get(pk=user_id)
        assert (user.username, user.first_name, user.kind) == (f"workflow-{workflow.sqid}", "After", "service")
        assert not user.has_usable_password()
        Workflow.objects.filter(pk=workflow.pk).delete()
        user.refresh_from_db()
        assert not user.is_active
