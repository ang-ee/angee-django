"""A survey whose two checklist items are driven by its own fields, and a permit that extends a filing's table."""

from __future__ import annotations

from typing import Any

from django.apps import apps
from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models
from django.db.models.functions import Cast, Concat
from rebac import RelationshipTuple, current_actor, to_object_ref, to_subject_ref, write_relationships
from rebac.relationships import delete_relationships
from rebac.types import RelationshipFilter

from angee.base.expressions import TextSHA256
from angee.base.models.audit import AuditMixin
from angee.base.models.base import AngeeDataModel
from angee.base.models.identity import public_id_of
from angee.checklists.contracts import Checklist, ChecklistFinding, ChecklistItem, ChecklistStatus
from angee.checklists.models import ChecklistMixin
from angee.decisions.contracts import (
    Alternative,
    CallMethod,
    DecisionProposal,
    DecisionRequest,
    RecordActions,
    SetValue,
)
from angee.decisions.mixins import DecisionTargetMixin
from angee.workflows.states import RunStatus
from angee.workflows.subjects import RunSubject
from angee.workflows_checklists.subjects import ChecklistRunSubject

SEPARATOR = models.Value("\x1f")
CHECK_LOGIC_VERSION = 1
"""The version of the survey's item rules; a test raises it as a product does when it changes a rule."""


class Survey(RunSubject, ChecklistRunSubject, ChecklistMixin, AuditMixin, AngeeDataModel):
    """A record with a title that must be present and an owner that may have to be asked for.

    ``title``, ``owner_name`` and ``churn`` are its content; ``skipped`` is its
    selection; the other fields only steer the rules in tests and stay out of
    the content token.
    """

    sqid_prefix = "xsv_"
    checklist_workflow_key = "survey-checklist"

    grants_write_on_run = models.BooleanField(default=False)
    refuse_run = models.BooleanField(default=False)

    title = models.CharField(max_length=100, blank=True, default="")
    owner_name = models.CharField(max_length=100, blank=True, default="")
    churn = models.PositiveIntegerField(default=0)
    suggested_owner = models.CharField(max_length=100, blank=True, default="")
    """An owner the record can settle on by itself."""
    restless = models.CharField(max_length=20, blank=True, default="")
    """The item whose resolution writes on every call, so it never converges."""
    broken = models.BooleanField(default=False)
    """Make the title rule raise."""
    basis_note = models.CharField(max_length=100, blank=True, default="")
    """When set, the owner question is asked on this note and outlives other changes."""
    sealed_note = models.CharField(max_length=100, blank=True, default="")
    """A field only an administrator may write, which one answer sets."""
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+",
    )
    """Who the owner question is put to; an administrator answers when there is none."""
    skipped = models.JSONField(default=dict, blank=True)
    """The items switched off for this survey, each with the codes that say why; outside the content token."""

    class Meta(AngeeDataModel.Meta):
        abstract = False
        db_table = "test_workflows_checklists_survey"
        rebac_resource_type = "workflows_checklists_testing/survey"

    def admit_run(self, run: Any) -> None:
        """An optional subject-owned writer seat exists only while its executions are open."""
        if self.grants_write_on_run:
            write_relationships([RelationshipTuple(to_object_ref(self), "writer", to_subject_ref(run.run_as))])
        if self.refuse_run:
            raise ValidationError("The survey refuses this run.")

    def settle_run(self, run: Any, status: str) -> None:
        del status
        if not self.grants_write_on_run:
            return
        if apps.get_model("workflows", "WorkflowRun").system_queryset().for_subject(self).filter(
            run_as=run.run_as, parent_step__isnull=True,
        ).exclude(status__in=RunStatus.terminal_values()).exists():
            return
        target, subject = to_object_ref(self), to_subject_ref(run.run_as).object
        delete_relationships(RelationshipFilter(
            resource_type=target.resource_type, resource_id=target.resource_id, relation="writer",
            subject_type=subject.resource_type, subject_id=subject.resource_id,
        ))

    @classmethod
    def checklist(cls) -> Checklist:
        return super().checklist().extend(
            items=(ChecklistItem("title", "Title present", blocking=True), ChecklistItem("owner", "Owner known")),
            codes={"owner": ("no_owner",), None: {"on_request": "Switched off at the surveyor's request."}},
            logic_versions={"workflows_checklists_testing": CHECK_LOGIC_VERSION},
        )

    @classmethod
    def checklist_selection_expression(cls) -> models.Expression:
        return models.ExpressionWrapper(models.F("skipped"), output_field=models.JSONField())

    @classmethod
    def checklist_switched_off(cls, selection: Any) -> dict[str, tuple[str, ...]]:
        return {key: tuple(codes) for key, codes in (selection or {}).items()}

    @classmethod
    def checklist_revision_expression(cls) -> models.Expression:
        return TextSHA256(Concat(
            models.F("title"), SEPARATOR, models.F("owner_name"), SEPARATOR,
            Cast("churn", models.TextField()), SEPARATOR, models.Value(cls.checklist().logic_digest),
            output_field=models.TextField(),
        ))

    def checklist_finding(self, key: str, *, actor: Any) -> ChecklistFinding:
        del actor
        if key == "title":
            if self.broken:
                raise RuntimeError("The title rule is broken.")
            return (
                ChecklistFinding(key, ChecklistStatus.PASSED, "Title present.") if self.title
                else ChecklistFinding(key, ChecklistStatus.CONFLICT, "Title missing.")
            )
        return (
            ChecklistFinding(key, ChecklistStatus.PASSED, "Owner on file.") if self.owner_name
            else ChecklistFinding(key, ChecklistStatus.UNRESOLVED, "Owner unknown.", codes=("no_owner",))
        )

    def checklist_resolve(self, key: str, *, actor: Any) -> DecisionRequest | None:
        del actor
        if self.restless == key:
            self.churn += 1
            self.save(update_fields=["churn"])
            return None
        if key != "owner":
            return None
        if self.owner_name:
            return None
        if self.suggested_owner:
            self.owner_name = self.suggested_owner
            self.save(update_fields=["owner_name"])
            return None
        named = RecordActions(fields={"owner_name": SetValue(set="Harbour Board")})
        return DecisionRequest(
            kind="Confirm owner",
            records=(self,),
            assignees=(self.reviewer,) if self.reviewer is not None else (),
            proposal=DecisionProposal(alternatives=(
                Alternative(key="harbour", label="Harbour Board", outcome="done", actions={public_id_of(self): named}),
                Alternative(key="seal", label="Seal as unknown", outcome="done", actions={
                    public_id_of(self): RecordActions(fields={"sealed_note": SetValue(set="Owner unknown")}),
                }),
                Alternative(key="unknown", label="Leave unknown", outcome="done"),
            )),
        )

    def checklist_question_basis(self, key: str, *, actor: Any) -> str | None:
        del actor
        return f"owner:{self.basis_note}" if key == "owner" and self.basis_note else None



class Filing(ChecklistMixin, AuditMixin, AngeeDataModel):
    """A typed record that keeps the results of the models extending its table, and has no item rules itself."""

    sqid_prefix = "xfl_"

    reference = models.CharField(max_length=100, blank=True, default="")

    class Meta(AngeeDataModel.Meta):
        abstract = False
        db_table = "test_workflows_checklists_filing"
        rebac_resource_type = "workflows_checklists_testing/filing"


class Permit(ChecklistRunSubject, DecisionTargetMixin, Filing):
    """A record that extends the filing's table: its runs and results name the filing, its rules live here."""

    checklist_workflow_key = "permit-checklist"
    decision_methods = ("assign",)
    decision_guards = {"assign": "check_assign"}

    holder = models.CharField(max_length=100, blank=True, default="")
    reviewer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+",
    )
    """Who the holder question is put to; an administrator answers when there is none."""

    class Meta:
        db_table = "test_workflows_checklists_permit"
        rebac_resource_type = "workflows_checklists_testing/permit"

    @classmethod
    def checklist(cls) -> Checklist:
        return super().checklist().extend(items=(ChecklistItem("holder", "Holder known"),))

    @classmethod
    def checklist_revision_expression(cls) -> models.Expression:
        return TextSHA256(Concat(models.F("reference"), SEPARATOR, models.F("holder"), output_field=models.TextField()))

    def checklist_finding(self, key: str, *, actor: Any) -> ChecklistFinding:
        del actor
        return (
            ChecklistFinding(key, ChecklistStatus.PASSED, "Holder on file.") if self.holder
            else ChecklistFinding(key, ChecklistStatus.UNRESOLVED, "Holder unknown.")
        )

    def checklist_resolve(self, key: str, *, actor: Any) -> DecisionRequest | None:
        del key, actor
        if self.holder:
            return None
        named = RecordActions(
            model=self._meta.label, record=CallMethod(call="assign", arguments={"holder": "Harbour Board"}),
        )
        return DecisionRequest(
            kind="Name holder",
            records=(self,),
            assignees=(self.reviewer,) if self.reviewer is not None else (),
            proposal=DecisionProposal(alternatives=(
                Alternative(key="assign", label="Harbour Board", outcome="done", actions={public_id_of(self): named}),
                Alternative(key="leave", label="Leave open", outcome="done"),
            )),
        )

    def check_assign(self, holder: str) -> None:
        """Refuse a caller without the right to name the holder, which writing the permit does not give."""
        del holder
        if not self.with_actor(current_actor()).has_access("assign"):
            raise PermissionDenied("You may not name this permit's holder.")

    def assign(self, holder: str) -> None:
        """Name the holder; the guard decides here as it does when an answer is tested."""
        self.check_assign(holder)
        self.holder = holder
        self.save(update_fields=["holder"])
