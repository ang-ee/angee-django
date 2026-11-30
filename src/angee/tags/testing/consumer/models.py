"""Exercise a consumer's independent model field and GraphQL axes."""

from django.db import models
from django_compose.models import Composable


class TagConsumerFields(models.Model):
    """Add a marker that grants no authority over the shared vocabulary."""

    shared_marker = models.BooleanField(default=True)
    # Consumer declarations deliberately keep readable fields separate from query axes.
    hasura_readable_fields = ("shared_marker",)
    hasura_filterable_fields = ("color",)
    hasura_sortable_fields = ("attention",)
    hasura_aggregatable_fields = ("created_at",)
    hasura_groupable_fields = ("color",)
    hasura_insertable_fields = ("shared_marker",)
    hasura_updatable_fields = ("shared_marker",)

    class Meta:
        abstract = True


class ConsumerTag(TagConsumerFields, Composable, extends="tags.Tag"):
    """Compose the synthetic consumer through the native model seam."""

    class Meta:
        abstract = True
