"""Base's own test models; Django creates their tables for the test database."""
from __future__ import annotations

from typing import Any, ClassVar

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models

from angee.base.managers import AngeeManager
from angee.base.models import (
    AngeeDataModel,
    AngeeModel,
    ArchiveMixin,
    ItemOwnershipMixin,
    NestedLinesMixin,
    OptimisticLockMixin,
    OwnerMixin,
    PublicIdentity,
    RevisionMixin,
    RowLockMixin,
    SharingMixin,
    Stage,
    StagedModelMixin,
    TimestampMixin,
    TrashMixin,
)
from angee.base.models.hierarchy import HierarchyMixin, HierarchyQuerySet
from angee.base.querysets import AngeeQuerySet


class Record(models.Model):
    title = models.TextField()
    other = models.TextField(default="retained")

    class Meta:
        abstract = True


class TimestampRow(TimestampMixin, Record):
    pass


class CounterRow(RevisionMixin, Record):
    pass


class OptimisticRow(OptimisticLockMixin, Record):
    pass


class OptimisticChild(OptimisticRow):
    child_id = models.IntegerField(primary_key=True)
    detail = models.TextField(default="child")


class NamedCounter(OptimisticLockMixin, Record):
    revision = None
    REVISION_FIELD = "save_count"
    save_count = models.PositiveIntegerField(default=1, editable=False)


class VisibilityRow(SharingMixin, OptimisticLockMixin, TrashMixin, ArchiveMixin, OwnerMixin, AngeeModel):
    rebac_grantable = {"viewer": "share", "editor": "manage"}

    class Meta:
        rebac_resource_type = "contracts/row"


class DocumentStage(Stage):
    container_field_name = "owner"
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("owner", "position"), name="document_stage_position")]


class Document(StagedModelMixin, NestedLinesMixin, OwnerMixin, AngeeModel):
    stage_container_field_name = "owner"
    stage = models.ForeignKey(DocumentStage, on_delete=models.PROTECT)

    class Meta:
        rebac_resource_type = "contracts/document"

    def apply_input_extensions(self, **values: Any) -> None:
        if "items" in values:
            self.replace_lines("lines", values.pop("items"))
        super().apply_input_extensions(**values)


class DocumentLine(PublicIdentity):
    document = models.ForeignKey(Document, related_name="lines", on_delete=models.CASCADE)
    text = models.TextField()


class LockedRow(RowLockMixin, AngeeDataModel):
    """A pinned row is a system row: its label is locked, and only system writers create or delete it."""

    sqid_prefix = "lck_"
    label = models.CharField(max_length=200)
    quantity = models.IntegerField(default=1)
    pinned = models.BooleanField(default=False)

    class Meta(AngeeDataModel.Meta):
        abstract = False

    def locked_fields(self) -> tuple[str, ...]:
        return ("label",) if self.pinned else ()


class OwnershipContainer(ItemOwnershipMixin):
    pass


class OwnedRow(OwnerMixin, AngeeModel):
    owner_container = "container"
    container = models.ForeignKey(OwnershipContainer, null=True, on_delete=models.CASCADE)
    title = models.CharField(max_length=40, default="owned")

    class Meta:
        rebac_resource_type = "base_suite/owned_row"


class TrashRow(TrashMixin, AngeeModel):
    title = models.CharField(max_length=40, default="kept")

    class Meta:
        rebac_resource_type = "base_suite/trash_row"


class TreeNodeQuerySet(HierarchyQuerySet["TreeNode"], AngeeQuerySet["TreeNode"]):
    pass


class TreeNode(HierarchyMixin, AngeeDataModel):
    sqid_prefix = "tre_"
    name = models.CharField(max_length=100, blank=True, default="")
    objects = AngeeManager.from_queryset(TreeNodeQuerySet)()

    class Meta(HierarchyMixin.Meta):
        abstract = False


class PagedThing(AngeeModel):
    name = models.CharField(max_length=32)


class PipelineContainer(models.Model):
    """A container with the optional explicit default the primitive reads."""

    default_stage = models.ForeignKey("base_suite.PipelineStage", null=True, on_delete=models.SET_NULL)


class PipelineStage(Stage):
    """A stage that may apply to records of one kind only and reserves ``Closed`` for a verb."""

    container_field_name = "container"
    container = models.ForeignKey(PipelineContainer, on_delete=models.CASCADE)
    only_kind = models.CharField(max_length=20, blank=True)

    admissions: ClassVar[list[dict[str, Any]]] = []

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=("container", "position"), name="pipeline_stage_container_position",
        )]

    @classmethod
    def for_record(cls, record: StagedModelMixin[Any]) -> models.QuerySet[PipelineStage]:
        if getattr(record, "every_kind", False):
            return super().for_record(record)
        kind = getattr(record, "kind", "")
        return super().for_record(record).filter(models.Q(only_kind="") | models.Q(only_kind=kind))

    @classmethod
    def validate_transition(
        cls,
        previous: PipelineStage | None,
        following: PipelineStage | None,
        *,
        manual: bool,
        admitted: bool,
        adding: bool,
    ) -> None:
        cls.admissions.append({
            "previous": previous.name if previous is not None else None,
            "following": following.name if following is not None else None,
            "manual": manual,
            "admitted": admitted,
            "adding": adding,
        })
        if following is not None and following.name == "Closed" and not admitted:
            raise ValidationError({"stage": "Use close to enter Closed."})


class PipelineRecord(StagedModelMixin[PipelineStage], models.Model):
    """A record whose kind decides which stages apply to it; its note decides nothing."""

    stage_container_field_name = "container"
    stage_scope_fields = ("kind",)
    container = models.ForeignKey(PipelineContainer, on_delete=models.CASCADE)
    stage = models.ForeignKey(PipelineStage, null=True, on_delete=models.SET_NULL)
    kind = models.CharField(max_length=20, default="task")
    note = models.CharField(max_length=40, blank=True)

    every_kind: bool = False
    """An instance fact, not a column: this write may rest in a stage of any kind."""

    def carry_instance_facts(self, stored: PipelineRecord) -> None:
        stored.every_kind = self.every_kind


class ExprContainer(models.Model):
    title = models.CharField(max_length=80)


class ExprEntry(models.Model):
    container = models.ForeignKey(ExprContainer, on_delete=models.CASCADE)
    position = models.IntegerField()
    title = models.CharField(max_length=80)


class ExprDetail(models.Model):
    entry = models.ForeignKey(ExprEntry, on_delete=models.CASCADE)
    title = models.CharField(max_length=80)
