"""Lifecycle origins attached to native REBAC grants, never an authorization store."""

from django.db import models
from rebac.models import RelationshipRegistry, active_relationship_model


class GrantOrigin(models.Model):
    """One retained reason for a native tuple; an empty origin is a standing share.

    Both native storage layouts have a real cascading foreign key. Revoking or
    replacing a native tuple therefore cannot leave a claim on a later grant.
    Only the foundation's grant writer manages these bookkeeping rows.
    """

    relationship = models.ForeignKey("rebac.Relationship", null=True, on_delete=models.CASCADE, related_name="+")
    registry_relationship = models.ForeignKey(
        "rebac.RelationshipRegistry", null=True, on_delete=models.CASCADE, related_name="+",
    )
    origin = models.CharField(max_length=255)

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
            models.UniqueConstraint(
                fields=("registry_relationship", "origin"), name="base_grant_origin_registry",
            ),
        )

    @classmethod
    def relationship_field(cls) -> str:
        """Use the native storage selector for this deployment."""

        return "registry_relationship" if active_relationship_model() is RelationshipRegistry else "relationship"
