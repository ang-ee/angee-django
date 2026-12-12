"""Django identity and system checks for checklist items run as workflow steps."""

from django.apps import AppConfig
from django.core import checks


class WorkflowsChecklistsConfig(AppConfig):
    """Register the record-side contract's system check and the announcement after a check run."""

    default = True
    name = "angee.workflows_checklists"
    verbose_name = "Checklists"

    def ready(self) -> None:
        super().ready()
        from angee.workflows_checklists.signals import connect
        from angee.workflows_checklists.subjects import check_checklist_run_subjects

        checks.register(check_checklist_run_subjects, checks.Tags.models)
        connect()
