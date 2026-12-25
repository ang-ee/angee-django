"""Django configuration for the Angee model foundation."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from django.apps import AppConfig
from django.conf import settings
from django.core import checks

from angee.base.conf import check_callable_settings

if TYPE_CHECKING:
    from django_compose.provision import ProvisionContext

check_settings = partial(check_callable_settings, multiple=("ANGEE_MERGE_GUARDS",))


class BaseConfig(AppConfig):
    """The foundation app. It owns no tables; it supplies the abstract record models."""

    default = True
    name = "angee.base"
    label = "base"
    requires_apps = ("django.contrib.contenttypes", "django.contrib.auth", "rebac")

    def ready(self) -> None:
        """Register checks and apply edge-owner deletion policy once per target."""
        from django.contrib.contenttypes.fields import GenericRelation
        from django.db.models.signals import pre_delete
        from rebac.field_backing import canonical_model

        from angee.base.checks import check_database_routers, check_permission_declarations, check_stored_impl_keys
        from angee.base.models.refs import delete_record_refs

        checks.register(check_settings, checks.Tags.models, checks.Tags.security)
        checks.register(check_permission_declarations, checks.Tags.security)
        checks.register(check_database_routers, checks.Tags.models)
        checks.register(check_stored_impl_keys, checks.Tags.database)
        for model in self.apps.get_models():
            if canonical_model(model) is not None or any(
                isinstance(field, GenericRelation) for field in model._meta.private_fields
            ):
                pre_delete.connect(delete_record_refs, sender=model, dispatch_uid="angee.record_refs.target_delete")

    def compose_provision(self, context: ProvisionContext) -> None:
        """Load every app's ``permissions.zed`` into the database after migrations."""

        # Models also own permission gates, including OwnerMixin's transfer check.
        context.call("check", tags=[checks.Tags.security, checks.Tags.models])
        context.call(
            "rebac", "sync", database=context.database, yes=True, prune_stale=True,
            force_overwrite=getattr(settings, "ANGEE_REBAC_FORCE_OVERWRITE", False), skip_checks=True,
        )
