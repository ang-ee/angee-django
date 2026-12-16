"""IAM models."""

from __future__ import annotations

from django.db import models

from angee.base.models.base import AngeeDataModel


class Group(AngeeDataModel, concrete=True):
    """A named set of users."""

    sqid_prefix = "igr_"

    name = models.CharField(max_length=150, unique=True)
    description = models.TextField(blank=True, default="")

    class Meta:
        abstract = True

    def __str__(self) -> str:
        return self.name
