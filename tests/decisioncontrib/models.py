"""A review belongs to one retained scope and names its own reviewers."""

from collections.abc import Mapping
from typing import Any

from django.apps import apps
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django_compose.models import Composable

from angee.decisions.contracts import DecisionRequest


class Decision(Composable, extends="decisions.Decision"):
    review_scope = models.ForeignKey("extcontrib.Record", null=True, on_delete=models.PROTECT, related_name="+")
    review_assignees = models.ManyToManyField(settings.AUTH_USER_MODEL, related_name="assigned_reviews")
    system_fields = ("review_scope",)
    system_field_reasons = {"review_scope_id": ("decisions.ask",)}

    class Meta:
        abstract = True

    @classmethod
    def assignee_fields(cls) -> Mapping[str, tuple[str, ...]]:
        return {**super().assignee_fields(), "review_assignees": ("extension_review", "extension_recheck")}

    @classmethod
    def prepare_request(cls, request: DecisionRequest, *, actor: Any) -> dict[str, Any]:
        values = super().prepare_request(request, actor=actor)
        if request.kind in cls.assignee_fields()["review_assignees"]:
            if request.requester is not None:
                raise ValidationError({"requester": "A scoped review grants no requester access."})
            scope_model = apps.get_model("extcontrib", "Record")
            keys = {record.pk for record in request.records if isinstance(record, scope_model)}
            if len(keys) != 1:
                raise ValidationError({"review_scope": "A review requires exactly one scope."})
            values["review_scope"] = scope_model.system_queryset().get(pk=keys.pop())
        return values
