"""The manager every Angee record shares."""

from __future__ import annotations

from django.db import models
from rebac import RebacManager

from angee.base.querysets import AngeeQuerySet


class AngeeManager[T: models.Model](RebacManager.from_queryset(AngeeQuerySet)[T]):
    """The default manager: every query is scoped to the acting user."""
