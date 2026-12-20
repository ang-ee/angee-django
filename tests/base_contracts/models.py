from __future__ import annotations

from typing import Any

from django.conf import settings
from django.db import models

from angee.base.models import (
    AngeeModel,
    ArchiveMixin,
    NestedLinesMixin,
    OptimisticLockMixin,
    OwnerMixin,
    PublicIdentity,
    RevisionMixin,
    SharingMixin,
    Stage,
    StagedModelMixin,
    TrashMixin,
)


class Record(models.Model):
    title = models.TextField()
    other = models.TextField(default="retained")

    class Meta:
        abstract = True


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


class VisibilityRow(SharingMixin, OptimisticLockMixin, TrashMixin, ArchiveMixin, OwnerMixin, AngeeModel, concrete=True):
    rebac_grantable = {"viewer": "share", "editor": "manage"}

    class Meta:
        rebac_resource_type = "contracts/row"


class DocumentStage(Stage):
    container_field_name = "owner"
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("owner", "position"), name="document_stage_position")]


class Document(StagedModelMixin, NestedLinesMixin, OwnerMixin, AngeeModel, concrete=True):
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
