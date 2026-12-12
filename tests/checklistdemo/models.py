"""A checklist type and an evidence type for the checklists tests."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, ClassVar, Self

from django.db import models
from django.db.models.functions import Concat

from angee.base.expressions import TextSHA256
from angee.base.models.base import AngeeDataModel
from angee.base.querysets import row_lock_queryset
from angee.checklists.contracts import Checklist, ChecklistCategory, ChecklistItem
from angee.checklists.models import ChecklistMixin


class Inspection(ChecklistMixin, AngeeDataModel):
    """A record whose name and notes the checklist reads; its ``state`` is lifecycle only."""

    sqid_prefix = "xin_"
    name = models.CharField(max_length=100)
    notes = models.TextField(blank=True, default="")
    state = models.CharField(max_length=20, default="open")

    class Meta(AngeeDataModel.Meta):
        abstract = False
        db_table = "test_checklistdemo_inspection"
        rebac_resource_type = "checklistdemo/inspection"

    @classmethod
    def checklist(cls) -> Checklist:
        return (
            super()
            .checklist()
            .extend(
                categories=(
                    ChecklistCategory("identity", "Identity"),
                    ChecklistCategory("content", "Content"),
                    ChecklistCategory("archive", "Archive"),
                ),
                items=(
                    ChecklistItem("owner", "Owner known", category="identity", blocking=True),
                    ChecklistItem("signature", "Signature present", category="identity"),
                    ChecklistItem("totals", "Totals agree", category="content", blocking=True),
                    ChecklistItem("marker", "Printed marker", category="content"),
                ),
                codes={None: ("not_set_up",), "totals": ("sum_differs", "line_missing")},
            )
        )

    @classmethod
    def checklist_revision_expression(cls) -> models.Expression:
        return TextSHA256(
            Concat(models.F("name"), models.Value("\x1f"), models.F("notes"), output_field=models.TextField())
        )


class Report(AngeeDataModel):
    """A record that produces checklist results, with its own readers."""

    sqid_prefix = "xrp_"
    name = models.CharField(max_length=100)

    class Meta(AngeeDataModel.Meta):
        abstract = False
        db_table = "test_checklistdemo_report"
        rebac_resource_type = "checklistdemo/report"


class CraneInspection(Inspection):
    """A multi-table child that declares further items on the rows its parent carries, as a document child does."""

    lift_rating = models.CharField(max_length=20, default="")

    class Meta:
        db_table = "test_checklistdemo_crane_inspection"
        rebac_resource_type = "checklistdemo/crane_inspection"

    @classmethod
    def checklist(cls) -> Checklist:
        """Add an item, and a code to the parent's ``totals``, as a composed donor extends another's checklist."""
        return super().checklist().extend(
            items=(ChecklistItem("load", "Load rating", category="content"),),
            codes={"totals": ("load_excluded",), "load": ("over_rating",)},
        )


class Notice(ChecklistMixin, AngeeDataModel):
    """A checklist type anyone may read, signed in or not; its writers record."""

    sqid_prefix = "xnt_"
    text = models.TextField(default="")

    class Meta(AngeeDataModel.Meta):
        abstract = False
        db_table = "test_checklistdemo_notice"
        rebac_resource_type = "checklistdemo/notice"

    @classmethod
    def checklist(cls) -> Checklist:
        return super().checklist().extend(items=(ChecklistItem("wording", "Wording reviewed"),))

    @classmethod
    def checklist_revision_expression(cls) -> models.Expression:
        return TextSHA256(models.F("text"))


class Depot(AngeeDataModel):
    """A parent row that a shipment's lock owner takes before the shipment."""

    sqid_prefix = "xdp_"
    name = models.CharField(max_length=100)

    class Meta(AngeeDataModel.Meta):
        abstract = False
        db_table = "test_checklistdemo_depot"
        rebac_resource_type = "checklistdemo/depot"


class Shipment(ChecklistMixin, AngeeDataModel):
    """A checked record whose lock owner locks its depot first, as a record under a shared parent row does."""

    sqid_prefix = "xsh_"
    depot = models.ForeignKey(Depot, on_delete=models.PROTECT, related_name="shipments")
    contents = models.TextField(blank=True, default="")
    parent_locked: ClassVar[Callable[[], None] | None] = None
    """A test's hook, called between the depot's lock and the shipment's."""

    class Meta(AngeeDataModel.Meta):
        abstract = False
        db_table = "test_checklistdemo_shipment"
        rebac_resource_type = "checklistdemo/shipment"

    @classmethod
    def checklist(cls) -> Checklist:
        return super().checklist().extend(
            items=(ChecklistItem("packed", "Packed"), ChecklistItem("weighed", "Weighed")),
        )

    @classmethod
    def checklist_revision_expression(cls) -> models.Expression:
        return TextSHA256(models.F("contents"))

    def lock_subject(self, members: Any = None) -> Self:
        row_lock_queryset(Depot).get(pk=self.depot_id)
        if type(self).parent_locked is not None:
            type(self).parent_locked()
        return super().lock_subject(members)
