"""Lifecycle claims for native REBAC relationships."""

from __future__ import annotations

from collections.abc import Collection, Iterable
from itertools import batched

from django.db import models
from rebac.models import RelationshipRegistry, active_relationship_model

from angee.base.batching import query_batch_size


class GrantOriginQuerySet(models.QuerySet["GrantOrigin"]):
    """Read and update claims while the grant writer holds the native tuple locks."""

    def relationship_ids(self) -> models.QuerySet:
        """Select the native relationship IDs retained by these claims."""
        return self.values_list(f"{self.model.relationship_field()}_id", flat=True)

    def claims(self, ids: Collection[int]) -> dict[int, set[str]]:
        """Group existing origins by native relationship ID."""
        field = f"{self.model.relationship_field()}_id"
        claims: dict[int, set[str]] = {pk: set() for pk in ids}
        for batch in batched(ids, query_batch_size(self)):
            for pk, origin in self.filter(**{f"{field}__in": batch}).values_list(field, "origin"):
                claims[pk].add(origin)
        return claims

    def attach(self, claims: Iterable[tuple[int, str]]) -> None:
        """Attach the supplied claims to native relationships."""
        field = f"{self.model.relationship_field()}_id"
        self.bulk_create([self.model(**{field: pk}, origin=origin) for pk, origin in claims])

    def detach(self, ids: Collection[int], mark: str) -> None:
        """Remove only the named claim from the selected native relationships."""
        field = f"{self.model.relationship_field()}_id"
        rows = self.filter(origin=mark)
        for batch in batched(ids, query_batch_size(rows)):
            rows.filter(**{f"{field}__in": batch}).delete()


class GrantOrigin(models.Model):
    """One claim on a native tuple. The empty origin represents a standing grant."""

    MAX_MARK_LENGTH = 255

    relationship = models.ForeignKey("rebac.Relationship", null=True, on_delete=models.CASCADE, related_name="+")
    registry_relationship = models.ForeignKey(
        "rebac.RelationshipRegistry", null=True, on_delete=models.CASCADE, related_name="+",
    )
    origin = models.CharField(max_length=MAX_MARK_LENGTH)

    objects = GrantOriginQuerySet.as_manager()

    class Meta:
        constraints = (
            models.CheckConstraint(
                condition=(
                    models.Q(relationship__isnull=False, registry_relationship__isnull=True)
                    | models.Q(relationship__isnull=True, registry_relationship__isnull=False)
                ),
                name="base_grant_origin_one_layout",
            ),
            models.UniqueConstraint(fields=("relationship", "origin"), name="base_grant_origin_relationship"),
            models.UniqueConstraint(fields=("registry_relationship", "origin"), name="base_grant_origin_registry"),
        )

    @classmethod
    def relationship_field(cls) -> str:
        """Return the claim's foreign key for the configured native layout."""
        if active_relationship_model() is RelationshipRegistry:
            return "registry_relationship"
        return "relationship"
