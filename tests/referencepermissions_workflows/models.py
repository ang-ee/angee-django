"""Only the workflow/checklist host installs the automated selection contract."""

from typing import Any

from django_compose.models import Composable

from angee.decisions.contracts import DecisionRequest
from angee.workflows_checklists.subjects import ChecklistRunSubject


class Selection(ChecklistRunSubject, Composable, extends="referencepermissions.Selection"):
    checklist_workflow_key = "reference-selection-checklist"

    class Meta:
        abstract = True

    def checklist_resolve(self, key: str, *, actor: Any) -> DecisionRequest | None:
        return self.question() if self.selected_id is None else None
