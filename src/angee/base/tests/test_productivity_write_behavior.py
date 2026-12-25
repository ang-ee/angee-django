"""A deferred stage record still resolves its default stage and scope."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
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
def test_a_deferred_record_resolves_its_default_stage_and_scope(productivity_tables: None) -> None:
    container = RoutingStageContainer.objects.create()
    stage = RoutingPipelineStage.objects.create(container_id=container.pk, name="Ready")
    RoutingStageContainer.objects.filter(pk=container.pk).update(default_stage_id=stage.pk)
    record = RoutingStageRecord.objects.create(container_id=container.pk, stage_id=stage.pk)
    record = RoutingStageRecord.objects.only("pk").get(pk=record.pk)
    assert record.resolve_default_stage().pk == stage.pk
    record.validate_stage_scope()
