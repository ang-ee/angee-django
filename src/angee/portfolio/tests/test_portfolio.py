"""Portfolio rows use authenticated read scopes and retain ancestry invariants."""

from __future__ import annotations

import pytest
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ValidationError
from django.db import models, transaction
from rebac import actor_context, system_context
from rebac.models import active_relationship_model
from tests.hierdemo.models import HierNode

from angee.base.models.base import AngeeDataModel
from angee.iam.testing import create_user
from angee.portfolio.models import InitiativeProject

Product = apps.get_model("portfolio", "Product")


class InitiativePlacementRow(AngeeDataModel):
    """Minimal persisted placement exercising the portfolio ancestry invariant."""

    initiative = models.ForeignKey(HierNode, on_delete=models.CASCADE, related_name="+")
    project = models.ForeignKey(HierNode, on_delete=models.CASCADE, related_name="+")

    class Meta:
        app_label = "portfolio"


@pytest.mark.django_db
@pytest.mark.parametrize("lock", [False, True])
def test_placement_validates_current_ancestry_after_cached_initiative_moves(lock: bool) -> None:
    """A cached old path cannot admit a placement beneath the same project's ancestor."""

    with system_context(reason="test.portfolio.ancestry"), transaction.atomic():
        ancestor = HierNode.objects.create(name="Ancestor")
        retained = HierNode.objects.create(name="Retained")
        project = HierNode.objects.create(name="Project")
        InitiativePlacementRow.objects.create(initiative=ancestor, project=project)
        candidate = InitiativePlacementRow(initiative=retained, project=project)
        moved = HierNode.objects.get(pk=retained.pk)
        moved.parent = ancestor
        moved.save()

        assert candidate.initiative.path == retained.path
        assert not retained.path.startswith(ancestor.path)
        assert moved.path.startswith(ancestor.path)
        with pytest.raises(ValidationError, match="ancestry path"):
            InitiativeProject._validate_ancestry(candidate, lock=lock)


def test_portfolio_authenticated_reads_do_not_grant_write(db: None) -> None:
    """Real portfolio products are readable by signed-in actors without tuples."""

    del db
    reader = create_user("portfolio-reader")
    with system_context(reason="test.portfolio.product"):
        row = Product.objects.create(name="Shared")
        row.save()
        assert not active_relationship_model().objects.filter(
            resource_type="portfolio/product", resource_id=str(row.pk), relation="viewer",
        ).exists()
    with actor_context(reader):
        readable = Product.objects.get(pk=row.pk)
        assert readable.name == "Shared"
        assert not readable.has_access("write")
    with actor_context(AnonymousUser()):
        assert not Product.objects.filter(pk=row.pk).exists()
