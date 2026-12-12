"""A model-owned narrow reference grant and a checked selection."""

from typing import Any, ClassVar

from django.conf import settings
from django.db import models

from angee.base.expressions import TextSHA256
from angee.base.models.base import AngeeDataModel
from angee.base.models.identity import public_id_for, public_id_of
from angee.checklists.contracts import Checklist, ChecklistFinding, ChecklistItem, ChecklistStatus
from angee.checklists.models import ChecklistMixin
from angee.decisions.contracts import DecisionContext, DecisionProposal, DecisionRecordReference, DecisionRequest
from angee.provenance.evidence import EvidenceReference, readable_records
from angee.provenance.statements import Aspect, StatementRecords, StatementsMixin


class Reference(AngeeDataModel):
    """Ordinary read descends to children; reference_read belongs only to the cited row."""

    sqid_prefix = "xrf_"
    reference_permissions: ClassVar[frozenset[str]] = frozenset({"reference_read"})
    name = models.CharField(max_length=100)
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.CASCADE, related_name="children")

    class Meta(AngeeDataModel.Meta):
        abstract = False
        rebac_resource_type = "referencepermissions/reference"


class ReferenceChild(Reference):
    """A concrete child shares its parent's identity and allow-list."""

    reference_permissions: ClassVar[frozenset[str]] = frozenset()
    detail = models.CharField(max_length=100, default="Child detail")

    class Meta:
        app_label = "referencepermissions"
        rebac_resource_type = "referencepermissions/child"


class Selection(ChecklistMixin, StatementsMixin, AngeeDataModel, concrete=True):
    """A named input and its selected output, stated by a person and checked by one service."""

    sqid_prefix = "xsl_"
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

    def checklist_finding(self, key: str, *, actor: Any) -> ChecklistFinding:
        if key == "label":
            return ChecklistFinding(key, ChecklistStatus.PASSED, self.name)
        if self.selected_id is None:
            return ChecklistFinding(key, ChecklistStatus.UNRESOLVED, "No selection yet.")
        reference = readable_records(
            [EvidenceReference(model=Reference._meta.label, id=public_id_for(Reference, self.selected_id))],
            (actor,), reference=True, role="evidence",
        )[0]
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
