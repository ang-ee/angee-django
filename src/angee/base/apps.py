"""Django configuration for Angee's runtime foundation."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from django import conf
from django.apps import AppConfig, apps
from django.core import checks

from angee.base.hooks import check_hooks

if TYPE_CHECKING:
    from django_compose.provision import ProvisionContext

check_settings = partial(check_hooks, ("ANGEE_MERGE_GUARDS",))


class BaseConfig(AppConfig):
    """Register checks shared by every composed application."""

    default = True
    name = "angee.base"
    requires_apps = ('django.contrib.contenttypes', 'django.contrib.auth', 'rebac')
    # Moving the Python package must not rename Django's persisted app label:
    # migrations, content types, and the test-model schema all retain ``base``.
    label = "base"

    def compose_provision(self, context: ProvisionContext) -> None:
        """Synchronize the selected database after its native migrations complete.

        Every security-tagged system check (``angee.iam.E001`` among them) gates the
        sync: a refused permission schema is never written. Django's ``check`` refuses
        an unregistered tag, so a composition without one syncs directly.
        """

        if checks.tag_exists(checks.Tags.security):
            context.call('check', tags=[checks.Tags.security])
        context.call('rebac', 'sync', database=context.database, prune_stale=True, yes=True,
                     force_overwrite=conf.settings.ANGEE_REBAC_FORCE_OVERWRITE, skip_checks=True)

    def ready(self) -> None:
        """Validate runtime safety and persistence independently of API addons."""

        super().ready()
        # django-compose publishes snapshot settings only in composed hosts.
        if getattr(conf.settings, "COMPOSE_SNAPSHOT", None) is not None:
            from django_compose.serving import artifact_path

            from angee.base.permissions import bind_rebac_schema, declared_schema_path, merged_schema_relpath

            for config in apps.get_app_configs():
                if declared_schema_path(config) is not None:
                    bind_rebac_schema(config, artifact_path(merged_schema_relpath(config.name)))
        from django.contrib.contenttypes.fields import GenericRelation
        from django.db.models.signals import pre_delete, pre_save
        from rebac.field_backing import canonical_model

        from angee.base.models.locks import RowLockMixin, refuse_locked_row_delete
        from angee.base.models.refs import delete_record_refs
        from angee.base.models.rules import PersistenceRulesMixin, refuse_persistence_delete, refuse_raw_persistence
        from angee.base.signals import connect_for_models

        connect_for_models(
            pre_delete,
            delete_record_refs,
            applies=lambda model: canonical_model(model) is not None
            or any(isinstance(field, GenericRelation) for field in model._meta.private_fields),
            dispatch_uid="angee.record_refs.target_delete",
        )

        connect_for_models(
            pre_delete, refuse_locked_row_delete,
            applies=lambda model: issubclass(model, RowLockMixin),
            dispatch_uid="angee.row_lock.delete",
        )
        connect_for_models(
            pre_delete, refuse_persistence_delete,
            applies=lambda model: issubclass(model, PersistenceRulesMixin) and "delete" in model.system_written,
            dispatch_uid="angee.persistence.delete",
        )
        connect_for_models(
            pre_save, refuse_raw_persistence,
            applies=lambda model: issubclass(model, PersistenceRulesMixin),
            dispatch_uid="angee.persistence.raw",
        )

        # Model-owned checks require completed app population.
        from angee.base.checks import (
            check_database_routers,
            check_display_fields,
            check_merge_moves,
            check_ownership,
            check_parent_permission_drift,
            check_parent_permissions,
            check_parent_record_refs,
            check_public_origin,
            check_rebac_caveats,
            check_reference_permissions,
            check_sqid_prefixes,
            check_stored_impl_keys,
        )

        checks.register(check_settings, checks.Tags.models)
        checks.register(check_database_routers, checks.Tags.models)
        checks.register(check_public_origin, checks.Tags.security)
        checks.register(check_sqid_prefixes, checks.Tags.models)
        checks.register(check_display_fields, checks.Tags.models)
        checks.register(check_stored_impl_keys, checks.Tags.database)

        checks.register(check_ownership, checks.Tags.models)
        checks.register(check_rebac_caveats, checks.Tags.models)
        checks.register(check_reference_permissions, checks.Tags.models)
        checks.register(check_parent_permissions, checks.Tags.security)
        checks.register(check_parent_record_refs, checks.Tags.models)
        checks.register(check_merge_moves, checks.Tags.models)
        checks.register(check_parent_permission_drift, checks.Tags.security)
