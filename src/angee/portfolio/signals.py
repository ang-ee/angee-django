"""Keep the target health projection through Django's deletion collector."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.apps import apps
from django.db.models.signals import post_delete, pre_delete
from rebac import system_context

if TYPE_CHECKING:
    from angee.portfolio.models import Update


def connect() -> None:
    """Bind the report projection receivers to the concrete report model."""

    update_model = apps.get_model("portfolio", "Update")
    pre_delete.connect(lock_report_target, sender=update_model, dispatch_uid="portfolio.update.lock_target")
    post_delete.connect(refresh_report_target, sender=update_model, dispatch_uid="portfolio.update.refresh_target")


def lock_report_target(sender: Any, instance: Update, **kwargs: Any) -> None:
    """Take the report's delete locks, target first, on instance, queryset and cascade deletion."""

    with system_context(reason="portfolio.update.delete.target"):
        instance.lock_for_delete()


def refresh_report_target(sender: Any, instance: Update, **kwargs: Any) -> None:
    """Project the surviving latest report onto the deleted report's target."""

    with system_context(reason="portfolio.update.delete.latest"):
        if (target := instance.parent) is not None:
            type(instance).refresh_target_health(target)
