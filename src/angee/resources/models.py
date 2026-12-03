"""Abstract source model for the resource import ledger, and its move between addons in a data migration."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django.db import models, transaction

from angee.base.fields.state import StateField
from angee.base.fields.text import ModelLabelField
from angee.base.models.base import AngeeModel
from angee.base.models.identity import instance_from_public_id
from angee.resources.entries import resolve_model
from angee.resources.exceptions import ResourceLoadError
from angee.resources.managers import ResourceManager
from angee.resources.tiers import ResourceTier


def move_seed_ledger(
    apps: Any, schema_editor: Any, *, xrefs: Iterable[str], from_addon: str, to_addon: str,
    allow_same_target: bool = False,
) -> None:
    """Hand seed rows' ledger identities to the addon that now ships them, in a data migration.

    A seed file that moves between addons keeps its ledger row, target and content
    hash, so the next load skips the row instead of adopting and re-applying it.
    Refuses, before changing anything, an xref the receiving addon already ledgers.
    With ``allow_same_target``, an xref both addons already ledger to the same
    nonempty target is no clash: both rows stay as they are.
    """

    alias = schema_editor.connection.alias
    ledger = apps.get_model("resources", "Resource")._base_manager.using(alias)
    with transaction.atomic(using=alias):
        sources: dict[str, Any] = {}
        destinations: dict[str, Any] = {}
        for row in ledger.select_for_update().filter(
            source_addon__in=(from_addon, to_addon), xref__in=tuple(xrefs),
        ).order_by("pk"):
            (sources if row.source_addon == from_addon else destinations)[row.xref] = row
        clashes = sorted(
            xref
            for xref in sources.keys() & destinations.keys()
            if not (
                allow_same_target
                and sources[xref].target_id
                and (sources[xref].target_model, sources[xref].target_id)
                == (destinations[xref].target_model, destinations[xref].target_id)
            )
        )
        if clashes:
            raise RuntimeError(
                f"Both {from_addon} and {to_addon} own {', '.join(clashes)}; reconcile the ledger identities "
                "before applying this migration. No resource target was changed."
            )
        ledger.filter(pk__in=[sources[xref].pk for xref in sources.keys() - destinations.keys()]).update(
            source_addon=to_addon,
        )


class Resource(AngeeModel, concrete=True):
    """Ledger row linking source resource xrefs to imported targets."""


    Tier = ResourceTier
    """Tier enum used by resource declarations and ledger rows."""

    source_addon = models.CharField(max_length=200)
    """Dotted addon name that declared the source resource row."""

    source_path = models.CharField(max_length=300)
    """Resource path or URL that supplied the source row."""

    tier = StateField(choices_enum=ResourceTier)
    """Tier selected when the source row was loaded."""

    xref = models.CharField(max_length=160)
    """Addon-local external reference for the source row."""

    content_hash = models.CharField(max_length=71)
    """Hash of updateable source values, excluding identity and initial state (transition-owned or ``create_only``)."""

    target_model = ModelLabelField(max_length=120)
    """Django model label for the imported target row."""

    target_id = models.CharField(max_length=120, blank=True, default="")
    """Public identifier for the imported target row."""

    loaded_at = models.DateTimeField(auto_now=True)
    """Timestamp when the ledger row was last written."""

    objects = ResourceManager()
    """Manager with validate, load, and diff operations."""

    def require_target_model(self, model: type[models.Model]) -> None:
        """Refuse this ledger row for another target model.

        The row may name ``model`` or one of its multi-table parents: a row moved
        onto a child keeps its parent's ledger until the child is saved.
        """

        expected = model._meta.label
        parents = {parent._meta.label for parent in model._meta.get_parent_list()}
        if self.target_model != expected and self.target_model not in parents:
            raise ResourceLoadError(
                f"xref collision in {self.source_addon}: {self.xref!r} "
                f"already targets {self.target_model}, not {expected}"
            )

    def target_instance(self, *, queryset: models.QuerySet[Any] | None = None) -> models.Model | None:
        """Resolve the stored identity, retaining a supplied queryset's actor/action scope."""

        if not self.target_id:
            return None

        model = resolve_model(self.target_model)
        if queryset is not None and not issubclass(queryset.model, model):
            raise ValueError(f"target queryset must select {model._meta.label}")
        return instance_from_public_id(model, self.target_id, queryset=queryset)

    class Meta:
        """Django model options for the abstract resource ledger."""

        abstract = True
        ordering = ("source_addon", "source_path", "xref", "target_model")
        constraints = (
            models.UniqueConstraint(
                fields=("source_addon", "xref"),
                name="%(app_label)s_%(class)s_addon_xref",
            ),
        )
