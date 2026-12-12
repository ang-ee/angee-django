"""Connect contribution cleanup to the native workflow lifetime."""

from typing import Any

from django.apps import AppConfig, apps
from django.db.models.signals import pre_delete


def end_contributions(sender: Any, *, run: Any, **kwargs: Any) -> None:
    """Dispatch terminal cleanup to the run's contribution owner."""

    run.release_contribution_grants()


def end_deleted_contributions(sender: Any, *, instance: Any, **kwargs: Any) -> None:
    instance.release_contribution_grants()


class WorkflowsKnowledgeConfig(AppConfig):
    """Name the addon readably: its steps are grouped under this name in Studio."""

    name = "angee.workflows_knowledge"
    verbose_name = "Knowledge"
    default = True

    def ready(self) -> None:
        from angee.workflows.signals import isolated_run_cleanup, run_stopping

        run_stopping.connect(
            isolated_run_cleanup(end_contributions),
            dispatch_uid="workflows_knowledge.run_stopping",
            weak=False,
        )

        pre_delete.connect(
            end_deleted_contributions, sender=apps.get_model("workflows", "WorkflowRun"),
            dispatch_uid="workflows_knowledge.run_delete", weak=False,
        )
