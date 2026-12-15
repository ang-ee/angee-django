"""Named Django managers for the scoped and structural sides of a record."""

from django.db import models
from rebac.managers import RebacManager

from angee.base.querysets import AngeeQuerySet, AngeeUnscopedQuerySet, MergeableUnscopedQuerySet


class AngeeManager(RebacManager.from_queryset(AngeeQuerySet)):
    """Read through REBAC, preserving actor pins on Django reverse managers."""


class AngeeUnscopedManager(models.Manager.from_queryset(AngeeUnscopedQuerySet)):
    """Django's unfiltered base manager for relations and the deletion collector."""


class MergeableUnscopedManager(models.Manager.from_queryset(MergeableUnscopedQuerySet)):
    """Structural reads with explicit redirect operations."""
