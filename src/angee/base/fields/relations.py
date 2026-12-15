"""Retention policy for reverse generic links."""

from collections.abc import Sequence

from django.contrib.contenttypes.fields import GenericRelation
from django.db import DEFAULT_DB_ALIAS, models


class RetainedGenericRelation(GenericRelation):
    """A reverse relation whose links survive deletion of the referenced row."""

    def bulk_related_objects(
        self, objs: Sequence[models.Model], using: str = DEFAULT_DB_ALIAS,
    ) -> models.QuerySet[models.Model]:
        # The deletion collector asks private relation fields for this queryset.
        del objs
        return self.related_model._base_manager.using(using).none()
