"""The shared stage primitive checks defaulting and container scope."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from django.core.exceptions import ValidationError
from django.db import models

from angee.base.models.stages import Stage as OrderedStage
from angee.base.models.stages import StagedModelMixin
from angee.base.testing.tables import model_tables


class RoutingStageContainer(models.Model):
    """Small native container for stage defaults and scope validation."""

    default_stage = models.ForeignKey("tests.RoutingPipelineStage", null=True, on_delete=models.SET_NULL)

    class Meta:
        app_label = "tests"


class RoutingPipelineStage(OrderedStage):
    """A stage with the production native container seam."""

    container_field_name = "container"
    container = models.ForeignKey(RoutingStageContainer, on_delete=models.CASCADE)

    class Meta:
        app_label = "tests"
        constraints = [models.UniqueConstraint(
            fields=("container", "position"), name="routing_stage_container_position",
        )]


class RoutingStageRecord(StagedModelMixin[RoutingPipelineStage], models.Model):
    """A record whose stage and container IDs can both be deferred."""

    stage_container_field_name = "container"
    container = models.ForeignKey(RoutingStageContainer, on_delete=models.CASCADE)
    stage = models.ForeignKey(RoutingPipelineStage, null=True, on_delete=models.SET_NULL)

    class Meta:
        app_label = "tests"


@pytest.fixture
def productivity_tables(db: None) -> Iterator[None]:
    """Create native stage rows for behavior regressions."""
    test_models = (RoutingStageContainer, RoutingPipelineStage, RoutingStageRecord)
    with model_tables(test_models):
        yield


@pytest.mark.django_db(transaction=True)
def test_deferred_stage_default_and_validation_call_hooks(
    productivity_tables: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    container = RoutingStageContainer.objects.create()
    stage = RoutingPipelineStage.objects.create(container_id=container.pk, name="Ready")
    RoutingStageContainer.objects.filter(pk=container.pk).update(default_stage_id=stage.pk)
    record = RoutingStageRecord.objects.create(container_id=container.pk, stage_id=stage.pk)
    record = RoutingStageRecord.objects.only("pk").get(pk=record.pk)
    assert RoutingStageRecord.objects.filter(pk=record.pk).exists()
    original_default = RoutingPipelineStage.resolve_default
    original_stages = RoutingPipelineStage.for_container
    seen = []

    def legacy_default(cls: Any, container: Any, **kwargs: Any) -> Any:
        seen.append(("default", container._state.db))
        return original_default(container, **kwargs)

    def legacy_stages(cls: Any, container: Any) -> Any:
        seen.append(("stages", container._state.db))
        return original_stages(container)

    monkeypatch.setattr(RoutingPipelineStage, "resolve_default", classmethod(legacy_default))
    monkeypatch.setattr(RoutingPipelineStage, "for_container", classmethod(legacy_stages))
    assert record.resolve_default_stage().pk == stage.pk
    record.validate_stage_scope()
    # The applicable stages are read once for the default and once for the scope check.
    assert seen == [("stages", "default"), ("default", "default"), ("stages", "default")]


@pytest.mark.django_db(transaction=True)
def test_stage_scope_rejects_foreign_container(productivity_tables: None) -> None:
    first = RoutingStageContainer.objects.create()
    second = RoutingStageContainer.objects.create()
    stage = RoutingPipelineStage.objects.create(container_id=first.pk, name="Ready")
    record = RoutingStageRecord(container_id=second.pk, stage_id=stage.pk)
    with pytest.raises(ValidationError, match="record's container"):
        record.validate_stage_scope()
