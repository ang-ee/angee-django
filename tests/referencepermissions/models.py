"""A narrow reference grant, a checked selection, and their composed decision policy."""

from typing import Any, ClassVar

from django.conf import settings
from django.db import models
from django_compose.models import Composable
from rebac import to_subject_ref

from angee.base.expressions import TextSHA256
from angee.base.models.base import AngeeDataModel
from angee.base.models.identity import public_id_for, public_id_of
from angee.base.permissions import actor_user_id
from angee.checklists.contracts import Checklist, ChecklistFinding, ChecklistItem, ChecklistStatus
from angee.checklists.models import ChecklistMixin
from angee.decisions.contracts import DecisionContext, DecisionProposal, DecisionRecordReference, DecisionRequest
from angee.provenance.statements import Aspect, StatementRecords, StatementsMixin


class Reference(AngeeDataModel):
    """Ordinary read descends to children; reference_read belongs only to the cited row."""

    sqid_prefix = "xrf_"
    name = models.CharField(max_length=100)
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.CASCADE, related_name="children")

    class Meta(AngeeDataModel.Meta):
        abstract = False
        rebac_resource_type = "referencepermissions/reference"


class Selection(ChecklistMixin, StatementsMixin, AngeeDataModel, concrete=True):
    """A named input and its selected output, stated by a person and checked by one service."""

    sqid_prefix = "xsl_"
    reference_permission: ClassVar[str] = "reference_read"
    name = models.CharField(max_length=100)
    automation = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    reviewer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    candidate = models.ForeignKey(Reference, on_delete=models.PROTECT, related_name="+")
    selected = models.ForeignKey(Reference, null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    statements = StatementRecords(aspects={"selection": Aspect(fields=("selected",))}, sqid_prefix="xst_")

    class Meta(AngeeDataModel.Meta):
        abstract = True
        rebac_resource_type = "referencepermissions/selection"

    @classmethod
    def checklist(cls) -> Checklist:
        return super().checklist().extend(items=(
            ChecklistItem("selection", "Selection confirmed"), ChecklistItem("label", "Input named"),
        ))

    @classmethod
    def checklist_revision_expression(cls) -> models.Expression:
        # The named input is checked; selected is the answer produced by that check.
        return TextSHA256(models.F("name"))

    def checklist_evidence_permission(self, key: str, *, actor: Any, model: type[models.Model]) -> str:
        if key == "selection" and actor_user_id(to_subject_ref(actor)) == self.automation_id and model is Reference:
            return self.reference_permission
        return super().checklist_evidence_permission(key, actor=actor, model=model)

    def checklist_finding(self, key: str, *, actor: Any) -> ChecklistFinding:
        if key == "label":
            return ChecklistFinding(key, ChecklistStatus.PASSED, self.name)
        if self.selected_id is None:
            return ChecklistFinding(key, ChecklistStatus.UNRESOLVED, "No selection yet.")
        reference = Reference.objects.with_actor(actor).with_action(
            self.checklist_evidence_permission(key, actor=actor, model=Reference),
        ).get(pk=self.selected_id)
        return ChecklistFinding(key, ChecklistStatus.PASSED, "Selection confirmed.", (reference,))

    def question(self, *, choose: bool = False) -> DecisionRequest:
        identity = public_id_for(Reference, self.candidate_id)
        return DecisionRequest(
            kind="reference_selection", records=(self,), assignees=(self.reviewer,),
            context=DecisionContext(references=(DecisionRecordReference(model=Reference._meta.label, id=identity),)),
            proposal=DecisionProposal(alternatives=[{
                "key": "select", "label": "Select reference", "outcome": "done",
                "actions": {public_id_of(self): {"fields": {
                    "selected": {"choose": {}} if choose else {"set": identity},
                }}},
            }]),
        )


class Decision(Composable, extends="decisions.Decision"):
    """Only this question's exact service principal may cite the narrow reference."""

    class Meta:
        abstract = True

    @classmethod
    def asking_reference_permission(cls, request: DecisionRequest, *, actor: Any, model: type[models.Model]) -> str:
        if request.kind == "reference_selection" and model is Reference:
            for record in request.records:
                if isinstance(record, Selection) and record.automation_id == actor_user_id(to_subject_ref(actor)):
                    return record.reference_permission
        return super().asking_reference_permission(request, actor=actor, model=model)
