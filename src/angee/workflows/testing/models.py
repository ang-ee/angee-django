"""Synthetic workflow subject for native Django test database setup."""

from typing import Any

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import models
from django_compose.models import Composable
from rebac import to_object_ref

from angee.base.models.base import AngeeDataModel
from angee.workflows.subjects import RunSubject
from angee.workflows.triggers import RecordChangedOptIn, TriggerGrantTarget


class RunSubjectRecord(RunSubject, AngeeDataModel):
    """Persist hook observations and refusals for generic lifecycle proofs."""

    admissions = models.PositiveIntegerField(default=0)
    settlements = models.JSONField(default=list)
    refuse_admission = models.BooleanField(default=False)
    refuse_settlement = models.BooleanField(default=False)

    def admit_run(self, run: Any) -> None:
        """Retain each admission unless the record refuses the run."""
        if self.refuse_admission:
            raise ValidationError("The subject refuses admission.")
        self.admissions += 1
        self.save(update_fields=["admissions"])

    def settle_run(self, run: Any, status: str) -> None:
        """Record terminal facts, optionally refusing after the write to prove rollback."""
        self.settlements.append({"run": run.pk, "status": status, "output": run.output})
        self.save(update_fields=["settlements"])
        if self.refuse_settlement:
            raise ValidationError("The subject refuses settlement.")

    class Meta(AngeeDataModel.Meta):
        """Keep test-only subject state in the optional testing app."""

        abstract = False
        app_label = "workflows_testing"
        db_table = "test_workflows_subject"
        rebac_resource_type = "workflows_testing/subject"


def __getattr__(name: str) -> Any:
    """Resolve historical imports through the registry of the installed test host."""
    if name in {"Workflow", "WorkflowVersion", "WorkflowRun", "StepRun", "StepAttempt", "StepRecord",
                "StepWatch", "Trigger", "TriggerEvent"}:
        return apps.get_model("workflows", name)
    raise AttributeError(name)


class _KnowledgeObservation(RecordChangedOptIn):
    """Supply explicit opt-in and grant targets for trigger test records."""

    @classmethod
    def record_changed_grant_targets(cls, trigger):
        return (
            TriggerGrantTarget(
                to_object_ref(vault),
                "viewer",
                "write",
                to_object_ref(trigger.workflow),
            )
            for vault in apps.get_model("knowledge", "Vault").system_queryset().order_by("pk")
        )


class TestVaultObservation(_KnowledgeObservation, Composable, extends="knowledge.Vault"):
    """Exercise the workflow trigger against a composed vault."""

    class Meta:
        abstract = True


class TestPageObservation(_KnowledgeObservation, Composable, extends="knowledge.Page"):
    """Exercise the workflow trigger against a composed page."""

    class Meta:
        abstract = True
