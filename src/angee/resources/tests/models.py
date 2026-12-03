"""Seed targets for the resource addon's standalone suite."""

from django.contrib.contenttypes.models import ContentType
from django.db import models


class ContentTypeRow(models.Model):
    """Seed target whose content-type relations take model labels beside an xref relation."""

    name = models.CharField(max_length=40)
    content_type = models.ForeignKey(ContentType, null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    content_types = models.ManyToManyField(ContentType, blank=True, related_name="+")
    parent = models.ForeignKey("self", null=True, blank=True, on_delete=models.CASCADE, related_name="+")

    class Meta:
        app_label = "resources_testing"
