"""Django config for Angee's platform addon."""

from __future__ import annotations

from django.apps import AppConfig
from django.core import checks
from django.db.models.signals import post_migrate


class PlatformConfig(AppConfig):
    """Source app manifest for the platform console.

    The platform console is the home for Angee's admin surfaces. It owns the
    "platform menu" — a schema/metadata explorer that reflects the composed
    runtime (the addon registry, concrete models, fields, and relation edges) —
    and hosts the sections other base addons contribute into it (``resources``
    contributes the import ledger, ``operator`` contributes the daemon console).
    ``Addon`` is its one table, the addon catalogue mirror; runtime introspection
    reads are gated by the table-less ``platform/explorer`` REBAC anchor.
    """

    default = True
    name = "angee.platform"

    def ready(self) -> None:
        """Register the reconcile receiver + the installer-backend system check."""

        super().ready()
        from angee.platform import signals
        from angee.platform.installer import check_installer_backend_selection

        checks.register(check_installer_backend_selection)
        post_migrate.connect(
            signals.reconcile_addons, sender=self, dispatch_uid="angee.platform.reconcile_addons",
        )
